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


async def _claim_count(session: AsyncSession, order_id) -> int:
    from sqlalchemy import func, select

    from app.models.audit_log import AuditLog
    from app.services.order_notification_service import ADMIN_DELIVERED_EMAIL_ACTION

    return await session.scalar(
        select(func.count())
        .select_from(AuditLog)
        .where(AuditLog.action == ADMIN_DELIVERED_EMAIL_ACTION, AuditLog.entity_id == order_id)
    )


@pytest.mark.asyncio
async def test_second_delivery_update_for_same_order_sends_nothing(
    db_session: AsyncSession, admin_user, customer_user
):
    """A webhook and a tracking sync can both report the same delivery: one email only."""
    order = _order(customer_user["user"].id)
    db_session.add(order)
    await db_session.commit()

    email_service = _RecordingEmailService()
    service = OrderNotificationService(db_session, email_service)

    assert await service.notify_admins_order_delivered(order) is True
    assert await service.notify_admins_order_delivered(order) is False
    assert len(email_service.delivered_calls) == 1
    assert await _claim_count(db_session, order.id) == 1


@pytest.mark.asyncio
async def test_each_order_gets_its_own_email(db_session: AsyncSession, admin_user, customer_user):
    first = _order(customer_user["user"].id)
    second = _order(customer_user["user"].id)
    db_session.add_all([first, second])
    await db_session.commit()

    email_service = _RecordingEmailService()
    service = OrderNotificationService(db_session, email_service)

    assert await service.notify_admins_order_delivered(first) is True
    assert await service.notify_admins_order_delivered(second) is True
    assert [c["order_number"] for c in email_service.delivered_calls] == [
        first.order_number,
        second.order_number,
    ]


@pytest.mark.asyncio
async def test_concurrent_delivery_updates_send_one_email(
    db_session: AsyncSession, admin_user, customer_user
):
    """Two sessions reporting the same delivery at the same moment: the database lets one send."""
    import asyncio

    from sqlalchemy import select

    from tests.conftest import TestSessionLocal

    order = _order(customer_user["user"].id)
    db_session.add(order)
    await db_session.commit()

    sent_by = []

    class _SlowRecordingEmailService(_RecordingEmailService):
        async def send_admin_order_delivered_email(self, **kwargs):
            await asyncio.sleep(0.05)
            sent_by.append(kwargs["order_number"])
            return True

    async def deliver(session: AsyncSession) -> bool:
        loaded = await session.scalar(select(Order).where(Order.id == order.id))
        service = OrderNotificationService(session, _SlowRecordingEmailService())
        return await service.notify_admins_order_delivered(loaded)

    async with TestSessionLocal() as webhook_session, TestSessionLocal() as sync_session:
        results = await asyncio.gather(deliver(webhook_session), deliver(sync_session))

    assert sorted(results) == [False, True]
    assert sent_by == [order.order_number]
    assert await _claim_count(db_session, order.id) == 1


class _FailingEmailService(_RecordingEmailService):
    def __init__(self, *, raise_error: bool):
        super().__init__()
        self.raise_error = raise_error

    async def send_admin_order_delivered_email(self, **kwargs):
        self.delivered_calls.append(kwargs)
        if self.raise_error:
            raise RuntimeError("email provider down")
        return False


@pytest.mark.parametrize("raise_error", [False, True])
@pytest.mark.asyncio
async def test_failed_send_releases_claim_so_a_retry_can_send(
    db_session: AsyncSession, admin_user, customer_user, raise_error
):
    order = _order(customer_user["user"].id)
    db_session.add(order)
    await db_session.commit()

    failing = OrderNotificationService(db_session, _FailingEmailService(raise_error=raise_error))
    if raise_error:
        with pytest.raises(RuntimeError):
            await failing.notify_admins_order_delivered(order)
    else:
        assert await failing.notify_admins_order_delivered(order) is False
    assert await _claim_count(db_session, order.id) == 0

    working_email = _RecordingEmailService()
    working = OrderNotificationService(db_session, working_email)
    assert await working.notify_admins_order_delivered(order) is True
    assert len(working_email.delivered_calls) == 1
    assert await _claim_count(db_session, order.id) == 1


@pytest.mark.asyncio
async def test_skipped_orders_leave_no_claim(db_session: AsyncSession, admin_user, customer_user):
    unpaid = _order(customer_user["user"].id, payment_status=PaymentStatus.PENDING)
    db_session.add(unpaid)
    await db_session.commit()

    service = OrderNotificationService(db_session, _RecordingEmailService())
    assert await service.notify_admins_order_delivered(unpaid) is False
    assert await _claim_count(db_session, unpaid.id) == 0


@pytest.mark.asyncio
async def test_deactivated_admins_get_no_delivered_email(
    db_session: AsyncSession, admin_user, customer_user, monkeypatch
):
    from app.models.user import User, UserRole

    monkeypatch.setattr(settings, "ADMIN_EMAIL", "ops@shopsoma.test")
    db_session.add(
        User(
            id=uuid.uuid4(),
            email="former-admin@shopsoma.test",
            full_name="Former Admin",
            role=UserRole.ADMIN,
            is_active=False,
            email_verified=True,
        )
    )
    order = _order(customer_user["user"].id)
    db_session.add(order)
    await db_session.commit()

    email_service = _RecordingEmailService()
    service = OrderNotificationService(db_session, email_service)

    assert await service.notify_admins_order_delivered(order) is True
    emails = {r["email"] for r in email_service.delivered_calls[0]["recipients"]}
    assert emails == {admin_user["user"].email, "ops@shopsoma.test"}


@pytest.mark.asyncio
async def test_shipbubble_webhook_route_sends_one_admin_email_per_order(
    client, db_session: AsyncSession, admin_user, customer_user, monkeypatch
):
    """Drive the real signed ShipBubble webhook: one admin email and one claim, repeats send nothing."""
    import hashlib
    import hmac
    import json

    from app.models.shipbubble_shipment import ShipbubbleShipment

    api_key = "sb_sandbox_delivered_email_route_test"
    monkeypatch.setattr(settings, "SHIPBUBBLE_API_KEY", api_key)
    sent = []

    async def record_delivered(self, **kwargs):
        sent.append(kwargs["order_number"])
        return True

    async def quiet_send(self, *args, **kwargs):
        return True

    monkeypatch.setattr(EmailService, "send_admin_order_delivered_email", record_delivered)
    monkeypatch.setattr(EmailService, "send_email", quiet_send)

    order = _order(customer_user["user"].id, status=FulfillmentStatus.IN_TRANSIT)
    order.delivered_at = None
    order.delivery_provider = "shipbubble:GIG Logistics"
    db_session.add(order)
    await db_session.flush()
    db_session.add(
        ShipbubbleShipment(
            id=uuid.uuid4(),
            order_id=order.id,
            request_token="tok_dlv_route",
            courier_id="gigl",
            service_code="gigl",
            courier_name="GIG Logistics",
            shipbubble_order_id="SB-DLV-ROUTE",
            status="in_transit",
            shipping_fee=Decimal("0.00"),
            currency="NGN",
        )
    )
    await db_session.commit()

    async def deliver(nonce: str):
        body = json.dumps(
            {"event": "shipment.status.changed", "order_id": "SB-DLV-ROUTE", "status": "delivered", "n": nonce}
        ).encode("utf-8")
        signature = hmac.new(api_key.encode("utf-8"), body, hashlib.sha512).hexdigest()
        return await client.post(
            "/api/v1/shipping/webhooks/shipbubble",
            content=body,
            headers={"x-ship-signature": signature},
        )

    assert (await deliver("first")).status_code == 200
    assert (await deliver("second")).status_code == 200

    await db_session.refresh(order)
    assert order.fulfillment_status == FulfillmentStatus.DELIVERED
    assert sent == [order.order_number]
    assert await _claim_count(db_session, order.id) == 1
