"""Admins get one email when a shipping partner reports an order delivered."""

import uuid
from datetime import datetime, timezone
from decimal import Decimal

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1 import admin_orders
from app.core.config import settings
from app.models.order import FulfillmentStatus, Order, PaymentStatus
from app.services.email_service import EmailService
from app.services.order_notification_service import OrderNotificationService


def _order(customer_id, *, payment_status=PaymentStatus.PAID, status=FulfillmentStatus.DELIVERED):
    return Order(
        id=uuid.uuid4(),
        order_number=f"SHP-TEST-DLV-{uuid.uuid4().hex[:6].upper()}",
        customer_id=customer_id,
        currency="NGN",
        subtotal=Decimal("15000.00"),
        shipping_cost=Decimal("0.00"),
        tax_amount=Decimal("0.00"),
        discount_amount=Decimal("0.00"),
        total_amount=Decimal("15000.00"),
        payment_status=payment_status,
        fulfillment_status=status,
        delivery_provider="dhl",
        tracking_number="1234567890",
        delivered_at=datetime(2026, 12, 15, 10, 30, tzinfo=timezone.utc),
    )


class _RecordingEmailService(EmailService):
    def __init__(self):
        super().__init__()
        self.delivered_calls = []

    async def send_admin_order_delivered_email(self, **kwargs):
        self.delivered_calls.append(kwargs)
        return True

    async def send_email(self, *args, **kwargs):  # vendor/customer status mail
        return True

    async def send_order_status_update_email(self, *args, **kwargs):
        return True


@pytest.mark.asyncio
async def test_email_goes_to_every_recipient(monkeypatch):
    sent_to = []

    async def fake_send_email(to_email, to_name, subject, html_content, *args, **kwargs):
        sent_to.append((to_email, subject))
        return True

    service = EmailService()
    monkeypatch.setattr(service, "send_email", fake_send_email)

    ok = await service.send_admin_order_delivered_email(
        recipients=[
            {"email": "a@example.com", "name": "A"},
            {"email": "b@example.com", "name": "B"},
        ],
        order_id=str(uuid.uuid4()),
        order_number="SHP-1",
        customer_name="Ada <script>",
        customer_email="ada@example.com",
        delivered_at=datetime(2026, 12, 15, 10, 30, tzinfo=timezone.utc),
        delivery_provider="shipbubble",
        tracking_number="TRK1",
    )

    assert ok is True
    assert sent_to == [
        ("a@example.com", "Order delivered · SHP-1"),
        ("b@example.com", "Order delivered · SHP-1"),
    ]


@pytest.mark.asyncio
async def test_email_with_no_recipients_sends_nothing(monkeypatch):
    service = EmailService()

    async def fail_send(*args, **kwargs):
        raise AssertionError("must not send")

    monkeypatch.setattr(service, "send_email", fail_send)
    ok = await service.send_admin_order_delivered_email(
        recipients=[],
        order_id="x",
        order_number="SHP-2",
        customer_name=None,
        customer_email=None,
        delivered_at=None,
    )
    assert ok is False


@pytest.mark.asyncio
async def test_paid_delivered_order_emails_admins_and_admin_email(
    db_session: AsyncSession, admin_user, customer_user, monkeypatch
):
    monkeypatch.setattr(settings, "ADMIN_EMAIL", "ops@shopsoma.test")
    order = _order(customer_user["user"].id)
    db_session.add(order)
    await db_session.commit()

    email_service = _RecordingEmailService()
    service = OrderNotificationService(db_session, email_service)

    assert await service.notify_admins_order_delivered(order) is True
    assert len(email_service.delivered_calls) == 1
    call = email_service.delivered_calls[0]
    emails = {r["email"] for r in call["recipients"]}
    assert emails == {admin_user["user"].email, "ops@shopsoma.test"}
    assert call["order_number"] == order.order_number
    assert call["delivery_provider"] == "dhl"


@pytest.mark.asyncio
async def test_unpaid_order_is_skipped(db_session: AsyncSession, admin_user, customer_user):
    order = _order(customer_user["user"].id, payment_status=PaymentStatus.PENDING)
    db_session.add(order)
    await db_session.commit()

    email_service = _RecordingEmailService()
    service = OrderNotificationService(db_session, email_service)

    assert await service.notify_admins_order_delivered(order) is False
    assert email_service.delivered_calls == []


@pytest.mark.asyncio
async def test_order_not_delivered_is_skipped(db_session: AsyncSession, admin_user, customer_user):
    order = _order(customer_user["user"].id, status=FulfillmentStatus.IN_TRANSIT)
    db_session.add(order)
    await db_session.commit()

    email_service = _RecordingEmailService()
    service = OrderNotificationService(db_session, email_service)

    assert await service.notify_admins_order_delivered(order) is False
    assert email_service.delivered_calls == []


@pytest.mark.parametrize(
    "old_status, new_status, expected_calls",
    [
        (FulfillmentStatus.OUT_FOR_DELIVERY, FulfillmentStatus.DELIVERED, 1),
        (FulfillmentStatus.IN_TRANSIT, FulfillmentStatus.DELIVERED, 1),
        # Repeat partner update for an order that is already delivered: no second email.
        (FulfillmentStatus.DELIVERED, FulfillmentStatus.DELIVERED, 0),
        (FulfillmentStatus.PICKED_UP, FulfillmentStatus.IN_TRANSIT, 0),
        (None, FulfillmentStatus.DELIVERED, 0),
    ],
)
@pytest.mark.asyncio
async def test_partner_status_change_triggers_admin_email_once(
    db_session: AsyncSession, monkeypatch, old_status, new_status, expected_calls
):
    order = _order(uuid.uuid4(), status=new_status)
    calls = []

    async def fake_notify_status_change(self, order, new_status, pickup_details=None):
        return {"vendor_notified": False, "customer_notified": False}

    async def fake_notify_admins(self, order):
        calls.append(order.order_number)
        return True

    monkeypatch.setattr(OrderNotificationService, "notify_status_change", fake_notify_status_change)
    monkeypatch.setattr(OrderNotificationService, "notify_admins_order_delivered", fake_notify_admins)

    await admin_orders._notify_order_status_change(db_session, order=order, old_status=old_status)

    assert len(calls) == expected_calls


@pytest.mark.asyncio
async def test_admin_email_failure_does_not_break_partner_update(db_session: AsyncSession, monkeypatch):
    order = _order(uuid.uuid4())

    async def fake_notify_status_change(self, order, new_status, pickup_details=None):
        return {}

    async def boom(self, order):
        raise RuntimeError("email provider down")

    monkeypatch.setattr(OrderNotificationService, "notify_status_change", fake_notify_status_change)
    monkeypatch.setattr(OrderNotificationService, "notify_admins_order_delivered", boom)

    # Must not raise: the carrier webhook or sync still completes.
    await admin_orders._notify_order_status_change(
        db_session, order=order, old_status=FulfillmentStatus.OUT_FOR_DELIVERY
    )
