"""Admin "Mark as paid" for payments taken outside Paystack.

Covers POST /api/v1/admin/orders/{id}/mark-paid and the guard that stops the
status override from moving unpaid orders along the delivery flow.
"""

import uuid
from types import SimpleNamespace
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

TOTAL = Decimal("25000.00")


@pytest.fixture
def quiet_side_effects(monkeypatch):
    """Stop emails, websockets and carrier calls; record what would have been sent."""
    import app.api.v1.admin_orders as admin_orders_api
    import app.api.v1.payments as payments_api
    import app.services.shipping.shipbubble_booking as shipbubble_booking
    from app.services.email_service import email_service

    sent: dict[str, list] = {"receipt": [], "confirmation": [], "vendor": [], "shipbubble": []}

    async def _receipt(**kwargs):
        sent["receipt"].append(kwargs)
        return True

    async def _confirmation(db, order_id):
        sent["confirmation"].append(order_id)
        return True

    async def _vendor(db, order_id, *args, **kwargs):
        sent["vendor"].append(order_id)
        return True

    async def _shipbubble(session, *, order_id):
        sent["shipbubble"].append(order_id)
        return None

    async def _noop_notify(self, order, new_status, pickup_details=None):
        return None

    class _NoopConnectionManager:
        def get_connection_count(self, order_id: str) -> int:
            return 0

        async def send_order_update(self, order_id: str, data: dict):
            return None

    monkeypatch.setattr(email_service, "send_payment_receipt_email", _receipt)
    monkeypatch.setattr(payments_api, "send_order_confirmation_after_payment", _confirmation)
    monkeypatch.setattr(payments_api, "send_vendor_notifications_after_payment", _vendor)
    monkeypatch.setattr(
        shipbubble_booking, "record_shipbubble_selection_on_paid_order", _shipbubble
    )
    monkeypatch.setattr(
        admin_orders_api.OrderNotificationService, "notify_status_change", _noop_notify
    )
    monkeypatch.setattr(
        admin_orders_api, "get_connection_manager", lambda: _NoopConnectionManager()
    )
    return sent


async def _create_order(
    db_session: AsyncSession,
    customer_user,
    vendor_user,
    *,
    payment_status=None,
    fulfillment_status=None,
    stock: int | None = None,
):
    """Unpaid NGN order with one item. stock=N makes the item stock-managed."""
    from app.models.address import Address, AddressType
    from app.models.order import FulfillmentStatus, Order, OrderItem, PaymentStatus
    from app.models.product import ModerationStatus, Product, ProductStatus

    address = Address(
        id=uuid.uuid4(),
        user_id=customer_user["user"].id,
        address_type=AddressType.SHIPPING,
        full_name="Transfer Customer",
        phone_number="08000000000",
        address_line1="1 Bank Transfer Way",
        city="Lagos",
        state="Lagos",
        postal_code="100001",
        country="Nigeria",
        is_default=True,
    )
    db_session.add(address)
    product = Product(
        id=uuid.uuid4(),
        vendor_id=vendor_user["vendor"].id,
        title="Ankara Wrap Dress",
        description="Paid by transfer",
        base_price=TOTAL,
        currency="NGN",
        total_stock=5 if stock is None else stock,
        status=ProductStatus.ACTIVE,
        moderation_status=ModerationStatus.APPROVED,
    )
    db_session.add(product)
    await db_session.flush()

    order = Order(
        id=uuid.uuid4(),
        order_number=f"SHP-MANUAL-{uuid.uuid4().hex[:8].upper()}",
        customer_id=customer_user["user"].id,
        shipping_address_id=address.id,
        billing_address_id=address.id,
        currency="NGN",
        subtotal=TOTAL,
        shipping_cost=Decimal("0.00"),
        tax_amount=Decimal("0.00"),
        discount_amount=Decimal("0.00"),
        total_amount=TOTAL,
        payment_status=payment_status or PaymentStatus.PENDING,
        fulfillment_status=fulfillment_status or FulfillmentStatus.ORDER_RECEIVED,
    )
    db_session.add(order)
    await db_session.flush()

    stock_fields = {}
    if stock is not None:
        stock_fields = dict(
            inventory_policy="stock_managed",
            inventory_subject_kind="product",
            inventory_subject_id=product.id,
            inventory_source_product_id=product.id,
            inventory_source_catalogue_version="v1",
            inventory_source_evidence_hash="b" * 64,
            inventory_policy_snapshot_at=datetime.now(UTC),
        )
    db_session.add(
        OrderItem(
            id=uuid.uuid4(),
            order_id=order.id,
            product_id=product.id,
            vendor_id=vendor_user["vendor"].id,
            product_title=product.title,
            unit_price=TOTAL,
            currency="NGN",
            quantity=1,
            subtotal=TOTAL,
            commission_rate=Decimal("15.00"),
            commission_amount=Decimal("3750.00"),
            vendor_payout=Decimal("21250.00"),
            fulfillment_status=FulfillmentStatus.ORDER_RECEIVED,
            **stock_fields,
        )
    )
    await db_session.commit()
    # Plain values: a refused request rolls back the shared session and expires ORM objects.
    return SimpleNamespace(id=order.id, order_number=order.order_number)


def _body(**overrides):
    body = {
        "method": "bank_transfer",
        "amount": str(TOTAL),
        "reference": f"TRF-{uuid.uuid4().hex[:10]}",
        "note": "Confirmed on GTBank statement",
    }
    body.update(overrides)
    return body


async def _mark_paid(client: AsyncClient, admin_user, order, **overrides):
    return await client.post(
        f"/api/v1/admin/orders/{order.id}/mark-paid",
        headers=admin_user["headers"],
        json=_body(**overrides),
    )


@pytest.mark.asyncio
async def test_mark_paid_releases_order_to_vendor(
    client, db_session, admin_user, customer_user, vendor_user, quiet_side_effects
):
    from app.models.audit_log import AuditLog
    from app.models.order import Order, PaymentStatus
    from app.models.vendor_pickup import VendorPickup

    order = await _create_order(db_session, customer_user, vendor_user)

    response = await _mark_paid(client, admin_user, order, reference="  GTB  12345 ")

    assert response.status_code == 200, response.text
    assert response.json()["payment_status"].upper() == "PAID"

    refreshed = await db_session.scalar(
        select(Order).where(Order.id == order.id).execution_options(populate_existing=True)
    )
    assert refreshed.payment_status == PaymentStatus.PAID
    assert "Manual payment recorded: bank transfer" in (refreshed.admin_notes or "")

    pickups = (
        await db_session.scalars(select(VendorPickup).where(VendorPickup.order_id == order.id))
    ).all()
    assert len(pickups) == 1

    audit = await db_session.scalar(
        select(AuditLog).where(
            AuditLog.entity_id == order.id,
            AuditLog.action == "order_manual_payment_recorded",
        )
    )
    assert audit is not None
    assert audit.user_id == admin_user["user"].id
    assert audit.new_values["reference"] == "GTB 12345"
    assert audit.new_values["amount"] == str(TOTAL)
    assert audit.old_values == {"payment_status": "PENDING"}

    assert quiet_side_effects["confirmation"] == [order.id]
    assert quiet_side_effects["vendor"] == [order.id]
    assert quiet_side_effects["receipt"][0]["payment_method"] == "Bank transfer"

    # The vendor dashboard now lists it
    vendor_orders = await client.get("/api/v1/vendor/orders", headers=vendor_user["headers"])
    assert vendor_orders.status_code == 200
    assert order.order_number in {o["order_number"] for o in vendor_orders.json()["orders"]}


@pytest.mark.asyncio
async def test_mark_paid_works_for_failed_card_attempt(
    client, db_session, admin_user, customer_user, vendor_user, quiet_side_effects
):
    from app.models.order import PaymentStatus

    order = await _create_order(
        db_session, customer_user, vendor_user, payment_status=PaymentStatus.FAILED
    )
    response = await _mark_paid(client, admin_user, order)
    assert response.status_code == 200, response.text


@pytest.mark.asyncio
@pytest.mark.parametrize("amount", ["24999.99", "25000.01", "12500"])
async def test_mark_paid_rejects_amount_that_is_not_the_total(
    client, db_session, admin_user, customer_user, vendor_user, quiet_side_effects, amount
):
    from app.models.order import Order, PaymentStatus

    order = await _create_order(db_session, customer_user, vendor_user)
    response = await _mark_paid(client, admin_user, order, amount=amount)

    assert response.status_code == 400
    assert response.json()["detail"]["code"] == "amount_mismatch"
    refreshed = await db_session.scalar(
        select(Order).where(Order.id == order.id).execution_options(populate_existing=True)
    )
    assert refreshed.payment_status == PaymentStatus.PENDING
    assert quiet_side_effects["vendor"] == []


@pytest.mark.asyncio
async def test_mark_paid_rejects_reused_reference(
    client, db_session, admin_user, customer_user, vendor_user, quiet_side_effects
):
    first = await _create_order(db_session, customer_user, vendor_user)
    second = await _create_order(db_session, customer_user, vendor_user)

    ok = await _mark_paid(client, admin_user, first, reference="TRF-SAME-1")
    assert ok.status_code == 200, ok.text

    again = await _mark_paid(client, admin_user, second, reference="trf-same-1")
    assert again.status_code == 409
    assert again.json()["detail"]["code"] == "duplicate_reference"


@pytest.mark.asyncio
async def test_mark_paid_refuses_paid_and_cancelled_orders(
    client, db_session, admin_user, customer_user, vendor_user, quiet_side_effects
):
    from app.models.order import FulfillmentStatus, PaymentStatus

    paid = await _create_order(
        db_session, customer_user, vendor_user, payment_status=PaymentStatus.PAID
    )
    cancelled = await _create_order(
        db_session,
        customer_user,
        vendor_user,
        fulfillment_status=FulfillmentStatus.CANCELLED,
    )

    paid_response = await _mark_paid(client, admin_user, paid)
    assert paid_response.status_code == 409
    assert paid_response.json()["detail"]["code"] == "already_paid"

    cancelled_response = await _mark_paid(client, admin_user, cancelled)
    assert cancelled_response.status_code == 409
    assert cancelled_response.json()["detail"]["code"] == "cancelled"


@pytest.mark.asyncio
async def test_mark_paid_refuses_when_stock_ran_out(
    client, db_session, admin_user, customer_user, vendor_user, quiet_side_effects
):
    order = await _create_order(db_session, customer_user, vendor_user, stock=0)
    response = await _mark_paid(client, admin_user, order)

    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "out_of_stock"


@pytest.mark.asyncio
async def test_mark_paid_leaves_legacy_stock_alone(
    client, db_session, admin_user, customer_user, vendor_user, quiet_side_effects
):
    """Legacy checkouts took their stock when the order was placed."""
    from app.models.audit_log import AuditLog
    from app.models.order import OrderItem
    from app.models.product import Product

    order = await _create_order(db_session, customer_user, vendor_user, stock=3)
    product_id = await db_session.scalar(
        select(OrderItem.product_id).where(OrderItem.order_id == order.id)
    )
    response = await _mark_paid(client, admin_user, order)
    assert response.status_code == 200, response.text

    audit = await db_session.scalar(select(AuditLog).where(AuditLog.entity_id == order.id))
    assert audit.new_values["stock_deducted"] == []
    assert audit.new_values["stock_not_deducted"] == []
    db_session.expire_all()
    assert await db_session.scalar(
        select(Product.total_stock).where(Product.id == product_id)
    ) == 3


async def _enforced_order(client, db_session, vendor_user, customer_user, monkeypatch, quantity):
    from tests.test_checkout_payment_bridge_prerequisites import create_enforced_checkout

    order, product = await create_enforced_checkout(
        client, db_session, vendor_user, customer_user, monkeypatch, quantity=quantity
    )
    return (
        SimpleNamespace(id=order.id, order_number=order.order_number),
        product.id,
        str(order.total_amount),
        int(product.total_stock),
    )


async def _stock(db_session, product_id) -> int:
    from app.models.product import Product

    db_session.expire_all()
    return int(
        await db_session.scalar(select(Product.total_stock).where(Product.id == product_id))
    )


@pytest.mark.asyncio
async def test_mark_paid_takes_stock_off_ready_to_wear_items(
    client, db_session, admin_user, customer_user, vendor_user, quiet_side_effects, monkeypatch
):
    from app.models.audit_log import AuditLog
    from app.models.stock_payment_persistence import StockReservation
    from app.models.vendor_pickup import VendorPickup

    order, product_id, total, initial_stock = await _enforced_order(
        client, db_session, vendor_user, customer_user, monkeypatch, quantity=2
    )
    reservation = await db_session.scalar(
        select(StockReservation).where(StockReservation.order_id == order.id)
    )
    assert reservation is not None and reservation.state == "active"

    response = await _mark_paid(client, admin_user, order, amount=total)
    assert response.status_code == 200, response.text

    assert await _stock(db_session, product_id) == initial_stock - 2

    reservations = (
        await db_session.scalars(
            select(StockReservation).where(StockReservation.order_id == order.id)
        )
    ).all()
    assert {(r.state, r.terminal_reason) for r in reservations} == {
        ("released", "manual_payment_recorded")
    }

    audit = await db_session.scalar(select(AuditLog).where(AuditLog.entity_id == order.id))
    assert len(audit.new_values["stock_deducted"]) == 1
    assert audit.new_values["stock_deducted"][0].endswith(" x2")
    [deduction] = audit.new_values["stock_deductions"]
    assert deduction["quantity"] == 2
    assert deduction["subject_id"] == str(product_id)
    assert audit.new_values["stock_not_deducted"] == []

    pickups = (
        await db_session.scalars(select(VendorPickup).where(VendorPickup.order_id == order.id))
    ).all()
    assert len(pickups) == 1

    # A second attempt is refused and does not take stock twice.
    again = await _mark_paid(client, admin_user, order, amount=total)
    assert again.status_code == 409
    assert await _stock(db_session, product_id) == initial_stock - 2


@pytest.mark.asyncio
async def test_cancelling_manually_paid_order_puts_stock_back(
    client, db_session, admin_user, customer_user, vendor_user, quiet_side_effects, monkeypatch
):
    order, product_id, total, initial_stock = await _enforced_order(
        client, db_session, vendor_user, customer_user, monkeypatch, quantity=1
    )
    assert (await _mark_paid(client, admin_user, order, amount=total)).status_code == 200
    assert await _stock(db_session, product_id) == initial_stock - 1

    cancelled = await client.post(
        f"/api/v1/orders/{order.id}/cancel",
        headers=customer_user["headers"],
        json={"cancellation_reason": "Changed my mind"},
    )
    assert cancelled.status_code == 200, cancelled.text
    assert await _stock(db_session, product_id) == initial_stock

    from app.models.audit_log import AuditLog

    restored = await db_session.scalar(
        select(AuditLog).where(
            AuditLog.entity_id == order.id,
            AuditLog.action == "order_manual_payment_stock_restored",
        )
    )
    assert restored is not None
    assert restored.new_values["stock_restored"][0]["quantity"] == 1


async def _start_paystack_checkout(client, db_session, customer_user, monkeypatch, order_id):
    """Customer opens Paystack: the order gets a call_started payment attempt."""
    from app.api.v1 import payments
    from app.models.stock_payment_persistence import PaymentAttempt

    monkeypatch.setattr(payments, "PAYSTACK_SECRET_KEY", "sk_test_placeholder")

    class _Response:
        status_code = 200
        text = ""

        def __init__(self, reference):
            self.reference = reference

        def json(self):
            return {
                "status": True,
                "data": {
                    "authorization_url": "https://paystack.invalid/authorize",
                    "access_code": "manual",
                    "reference": self.reference,
                },
            }

    class _Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def post(self, _url, **kwargs):
            return _Response(kwargs["json"]["reference"])

    monkeypatch.setattr(payments.httpx, "AsyncClient", _Client)
    response = await client.post(
        "/api/v1/payments/initialize",
        headers=customer_user["headers"],
        json={
            "order_id": str(order_id),
            "email": customer_user["user"].email,
            "payment_gateway": "paystack",
            "currency": "NGN",
        },
    )
    assert response.status_code == 200, response.text
    db_session.expire_all()
    attempt = await db_session.scalar(
        select(PaymentAttempt).where(PaymentAttempt.order_id == order_id)
    )
    assert attempt.state == "call_started"
    return attempt.id


async def _age_checkout(db_session, order_id, *, state: str | None = None):
    """Fixture-only trigger bypass: pretend the checkout was opened two days ago.

    The database clock cannot be moved in a fast test, so the attempt's and the
    reservations' deadlines are moved back instead. Every transition the test
    asserts runs after the triggers are back on.
    """
    from sqlalchemy import text

    await db_session.execute(text("SET LOCAL session_replication_role = replica"))
    await db_session.execute(
        text(
            "WITH anchor AS (SELECT clock_timestamp()-interval '2 days' AS opened_at) "
            "UPDATE payment_attempts SET created_at=anchor.opened_at, "
            "expires_at=anchor.opened_at+payment_window_seconds*interval '1 second', "
            "authorization_deadline_at=anchor.opened_at"
            "+(payment_window_seconds+authorization_grace_seconds)*interval '1 second', "
            "call_started_at=CASE WHEN call_started_at IS NULL THEN NULL ELSE anchor.opened_at END, "
            "claim_expires_at=CASE WHEN claim_expires_at IS NULL THEN NULL "
            "ELSE anchor.opened_at+claim_ttl_seconds*interval '1 second' END"
            " FROM anchor WHERE order_id=:order_id"
        ),
        {"order_id": order_id},
    )
    if state == "pending":
        await db_session.execute(
            text(
                "UPDATE payment_attempts SET state='pending', lease_token=NULL, "
                "call_started_at=NULL, claim_expires_at=NULL WHERE order_id=:order_id"
            ),
            {"order_id": order_id},
        )
    await db_session.execute(
        text(
            "WITH anchor AS (SELECT clock_timestamp()-interval '2 days' AS opened_at) "
            "UPDATE stock_reservations SET created_at=anchor.opened_at, "
            "expires_at=anchor.opened_at+ttl_seconds*interval '1 second' "
            "FROM anchor WHERE order_id=:order_id"
        ),
        {"order_id": order_id},
    )
    await db_session.execute(text("SET LOCAL session_replication_role = origin"))
    await db_session.commit()


@pytest.mark.asyncio
async def test_mark_paid_refuses_while_paystack_checkout_is_open_and_says_until_when(
    client, db_session, admin_user, customer_user, vendor_user, quiet_side_effects, monkeypatch
):
    from app.models.order import Order, PaymentStatus

    order, product_id, total, initial_stock = await _enforced_order(
        client, db_session, vendor_user, customer_user, monkeypatch, quantity=1
    )
    await _start_paystack_checkout(client, db_session, customer_user, monkeypatch, order.id)

    response = await _mark_paid(client, admin_user, order, amount=total)

    assert response.status_code == 409, response.text
    detail = response.json()["detail"]
    assert detail["code"] == "payment_in_progress"
    assert "It closes at" in detail["message"]
    assert "(Lagos time)" in detail["message"]
    refreshed = await db_session.scalar(
        select(Order).where(Order.id == order.id).execution_options(populate_existing=True)
    )
    assert refreshed.payment_status == PaymentStatus.PENDING
    assert await _stock(db_session, product_id) == initial_stock


@pytest.mark.asyncio
@pytest.mark.parametrize("attempt_state", ["call_started", "pending"])
async def test_mark_paid_closes_a_paystack_checkout_left_open_for_days(
    client,
    db_session,
    admin_user,
    customer_user,
    vendor_user,
    quiet_side_effects,
    monkeypatch,
    attempt_state,
):
    """Chioma's case: the customer opened Paystack on Saturday and never paid."""
    from app.models.stock_payment_persistence import PaymentAttempt, StockReservation

    order, product_id, total, initial_stock = await _enforced_order(
        client, db_session, vendor_user, customer_user, monkeypatch, quantity=1
    )
    attempt_id = await _start_paystack_checkout(
        client, db_session, customer_user, monkeypatch, order.id
    )
    await _age_checkout(
        db_session, order.id, state="pending" if attempt_state == "pending" else None
    )

    response = await _mark_paid(client, admin_user, order, amount=total)

    assert response.status_code == 200, response.text
    assert response.json()["payment_status"].upper() == "PAID"
    db_session.expire_all()
    attempt = await db_session.get(PaymentAttempt, attempt_id)
    assert attempt.state == "expired"
    assert attempt.terminal_at is not None
    reservations = (
        await db_session.scalars(
            select(StockReservation).where(StockReservation.order_id == order.id)
        )
    ).all()
    assert {(r.state, r.terminal_reason) for r in reservations} == {
        ("expired", "authorization_deadline_elapsed")
    }
    assert await _stock(db_session, product_id) == initial_stock - 1


async def _place_enforced_order(client, customer_user, address_id, *product_ids):
    """Another enforced checkout for existing products (flags already patched)."""
    created = await client.post(
        "/api/v1/orders",
        headers=customer_user["headers"],
        json={
            "items": [
                {"product_id": str(product_id), "quantity": 1}
                for product_id in product_ids
            ],
            "shipping_address_id": str(address_id),
            "currency": "NGN",
        },
    )
    assert created.status_code == 201, created.text
    order_id = created.json()["id"]
    estimated = await client.post(
        f"/api/v1/orders/{order_id}/checkout-estimates",
        headers={**customer_user["headers"], "X-Idempotency-Key": f"e-{uuid.uuid4()}"},
    )
    assert estimated.status_code == 201, estimated.text
    estimate = estimated.json()
    selected = await client.post(
        f"/api/v1/orders/{order_id}/checkout-estimates/{estimate['id']}"
        f"/options/{estimate['options'][0]['id']}/select",
        headers={**customer_user["headers"], "X-Idempotency-Key": f"s-{uuid.uuid4()}"},
    )
    assert selected.status_code == 200, selected.text
    return uuid.UUID(order_id)


@pytest.mark.asyncio
async def test_abandoned_checkouts_on_other_orders_do_not_block_stock(
    client, db_session, admin_user, customer_user, vendor_user, quiet_side_effects, monkeypatch
):
    """Chioma's second case: stock showed available but Mark as paid refused.

    Earlier customers opened Paystack for the same item and never paid. The
    database kept counting those holds, so taking the item's stock off was
    refused even though only this order held it.
    """
    from app.models.order import Order
    from app.models.stock_payment_persistence import PaymentAttempt

    order, product_id, total, initial_stock = await _enforced_order(
        client, db_session, vendor_user, customer_user, monkeypatch, quantity=1
    )
    assert initial_stock == 2
    address_id = await db_session.scalar(
        select(Order.shipping_address_id).where(Order.id == order.id)
    )
    abandoned = []
    for _ in range(2):
        other_id = await _place_enforced_order(client, customer_user, address_id, product_id)
        await _start_paystack_checkout(client, db_session, customer_user, monkeypatch, other_id)
        await _age_checkout(db_session, other_id)
        abandoned.append(other_id)

    response = await _mark_paid(client, admin_user, order, amount=total)

    assert response.status_code == 200, response.text
    assert await _stock(db_session, product_id) == initial_stock - 1
    db_session.expire_all()
    states = set(
        await db_session.scalars(
            select(PaymentAttempt.state).where(PaymentAttempt.order_id.in_(abandoned))
        )
    )
    assert states == {"expired"}


@pytest.mark.asyncio
async def test_scheduled_sweep_closes_abandoned_checkouts(
    client, db_session, customer_user, vendor_user, monkeypatch
):
    from contextlib import asynccontextmanager

    from app.models.stock_payment_persistence import PaymentAttempt, StockReservation
    from app.services.payments.attempt_expiry import expire_lapsed_payment_attempts_once

    from app.models.order import Order

    stale_order, product_id, _, _ = await _enforced_order(
        client, db_session, vendor_user, customer_user, monkeypatch, quantity=1
    )
    address_id = await db_session.scalar(
        select(Order.shipping_address_id).where(Order.id == stale_order.id)
    )
    stale_attempt = await _start_paystack_checkout(
        client, db_session, customer_user, monkeypatch, stale_order.id
    )
    await _age_checkout(db_session, stale_order.id)
    live_order_id = await _place_enforced_order(client, customer_user, address_id, product_id)
    live_attempt = await _start_paystack_checkout(
        client, db_session, customer_user, monkeypatch, live_order_id
    )

    @asynccontextmanager
    async def _same_session():
        yield db_session

    counts = await expire_lapsed_payment_attempts_once(session_factory=_same_session)

    assert counts["expired"] == 1 and counts["failed"] == 0
    db_session.expire_all()
    assert (await db_session.get(PaymentAttempt, stale_attempt)).state == "expired"
    assert (await db_session.get(PaymentAttempt, live_attempt)).state == "call_started"
    stale_holds = set(
        await db_session.scalars(
            select(StockReservation.state).where(StockReservation.order_id == stale_order.id)
        )
    )
    assert stale_holds == {"expired"}

    # A second sweep finds nothing left to do.
    again = await expire_lapsed_payment_attempts_once(session_factory=_same_session)
    assert again == {"expired": 0, "released": 0, "skipped": 0, "failed": 0}


async def _move_hold_deadline(db_session, order_id, seconds: int):
    """Set this order's holds to expire ``seconds`` from now (triggers off briefly)."""
    from sqlalchemy import text

    await db_session.execute(text("SET LOCAL session_replication_role = replica"))
    await db_session.execute(
        text(
            "WITH target AS (SELECT clock_timestamp()+:seconds*interval '1 second' AS at) "
            "UPDATE stock_reservations SET expires_at=target.at, "
            "created_at=target.at-ttl_seconds*interval '1 second' FROM target "
            "WHERE order_id=:order_id AND state='active'"
        ),
        {"order_id": order_id, "seconds": seconds},
    )
    await db_session.execute(text("SET LOCAL session_replication_role = origin"))
    await db_session.commit()


@pytest.mark.asyncio
async def test_scheduled_sweep_releases_holds_that_outlive_their_checkout(
    client, db_session, customer_user, vendor_user, monkeypatch
):
    """Hold times shortened between checkout and payment: the checkout's deadline
    passes before its stock hold's. The hold can't be expired early, so a later
    sweep has to come back for it, or the customer's payment retry is refused."""
    from contextlib import asynccontextmanager

    from app.models.stock_payment_persistence import PaymentAttempt, StockReservation
    from app.services.payments.attempt_expiry import expire_lapsed_payment_attempts_once

    order, _, _, _ = await _enforced_order(
        client, db_session, vendor_user, customer_user, monkeypatch, quantity=1
    )
    attempt_id = await _start_paystack_checkout(
        client, db_session, customer_user, monkeypatch, order.id
    )
    await _age_checkout(db_session, order.id)
    await _move_hold_deadline(db_session, order.id, 3600)

    @asynccontextmanager
    async def _same_session():
        yield db_session

    first = await expire_lapsed_payment_attempts_once(session_factory=_same_session)
    assert first == {"expired": 1, "released": 0, "skipped": 0, "failed": 0}

    async def _hold_states():
        db_session.expire_all()
        return set(
            await db_session.scalars(
                select(StockReservation.state).where(StockReservation.order_id == order.id)
            )
        )

    assert (await db_session.get(PaymentAttempt, attempt_id)).state == "expired"
    assert await _hold_states() == {"active"}  # its own deadline hasn't passed yet

    await _move_hold_deadline(db_session, order.id, -60)
    second = await expire_lapsed_payment_attempts_once(session_factory=_same_session)
    assert second == {"expired": 0, "released": 1, "skipped": 0, "failed": 0}
    assert await _hold_states() == {"expired"}

    third = await expire_lapsed_payment_attempts_once(session_factory=_same_session)
    assert third == {"expired": 0, "released": 0, "skipped": 0, "failed": 0}


@pytest.mark.asyncio
async def test_mark_paid_claims_stock_locks_before_closing_checkouts(
    client, db_session, admin_user, customer_user, vendor_user, quiet_side_effects, monkeypatch
):
    """Two admins marking orders for the same item paid must queue, not deadlock.

    Closing a checkout and taking stock off both claim the item's coordinator
    lock. It has to be claimed before either, in the same order catalog
    moderation uses, so check it is already held when the first close runs.
    """
    from sqlalchemy import text

    import app.services.payments.manual_payment as manual_payment

    order, product_id, total, _ = await _enforced_order(
        client, db_session, vendor_user, customer_user, monkeypatch, quantity=1
    )
    original = manual_payment.expire_lapsed_payment_attempts
    claimed_at_expiry: list[set[str]] = []

    async def _checking_expiry(session, **kwargs):
        rows = await session.execute(
            text(
                "SELECT subject_kind FROM stock_payment_lock_coordinator "
                "WHERE claimed_txid = txid_current() AND subject_id = ANY(:ids)"
            ),
            {"ids": [order.id, product_id]},
        )
        claimed_at_expiry.append({row.subject_kind for row in rows})
        return await original(session, **kwargs)

    monkeypatch.setattr(manual_payment, "expire_lapsed_payment_attempts", _checking_expiry)

    response = await _mark_paid(client, admin_user, order, amount=total)

    assert response.status_code == 200, response.text
    assert claimed_at_expiry and all(
        kinds == {"order", "product"} for kinds in claimed_at_expiry
    ), claimed_at_expiry


async def _copy_product(db_session, product_id, *, stock: int):
    """A second stock-managed product like the first, from the same vendor."""
    from sqlalchemy import inspect as sa_inspect

    from app.models.product import Product

    source = await db_session.get(Product, product_id)
    columns = {
        attr.key: getattr(source, attr.key)
        for attr in sa_inspect(Product).column_attrs
        if attr.key not in {"id", "created_at", "updated_at", "slug"}
    }
    columns.update(id=uuid.uuid4(), title=f"{source.title} (second)", total_stock=stock)
    if hasattr(Product, "slug"):
        columns["slug"] = f"second-{uuid.uuid4().hex[:12]}"
    copy = Product(**columns)
    db_session.add(copy)
    await db_session.commit()
    return copy.id


async def _claimed_here(session, subject_ids) -> set[str]:
    from sqlalchemy import text

    rows = await session.execute(
        text(
            "SELECT subject_kind, subject_id FROM stock_payment_lock_coordinator "
            "WHERE claimed_txid = txid_current() AND subject_id = ANY(:ids)"
        ),
        {"ids": list(subject_ids)},
    )
    return {(row.subject_kind, row.subject_id) for row in rows}


@pytest.mark.asyncio
async def test_mark_paid_claims_every_item_an_abandoned_checkout_held(
    client, db_session, admin_user, customer_user, vendor_user, quiet_side_effects, monkeypatch
):
    """An abandoned checkout for this item and another must not deadlock a catalog edit.

    Closing that checkout claims the coordinator for both items. If only this
    order's item were claimed first, a product edit holding the other item and
    waiting on this one would deadlock with Mark as paid.
    """
    import app.services.payments.manual_payment as manual_payment
    from app.models.order import Order
    from app.models.stock_payment_persistence import PaymentAttempt

    order, product_id, total, _ = await _enforced_order(
        client, db_session, vendor_user, customer_user, monkeypatch, quantity=1
    )
    other_product_id = await _copy_product(db_session, product_id, stock=5)
    address_id = await db_session.scalar(
        select(Order.shipping_address_id).where(Order.id == order.id)
    )
    abandoned_id = await _place_enforced_order(
        client, customer_user, address_id, product_id, other_product_id
    )
    await _start_paystack_checkout(client, db_session, customer_user, monkeypatch, abandoned_id)
    await _age_checkout(db_session, abandoned_id)

    original = manual_payment.expire_lapsed_attempts
    claimed_at_expiry: list[set] = []

    async def _checking_expiry(session, attempts, **kwargs):
        # Read the claims on the call that closes the abandoned checkout, before
        # its flush could claim anything itself.
        if any(order_id == abandoned_id for order_id, _ in attempts):
            claimed_at_expiry.append(
                await _claimed_here(session, [abandoned_id, product_id, other_product_id])
            )
        return await original(session, attempts, **kwargs)

    monkeypatch.setattr(manual_payment, "expire_lapsed_attempts", _checking_expiry)

    response = await _mark_paid(client, admin_user, order, amount=total)

    assert response.status_code == 200, response.text
    assert claimed_at_expiry == [
        {
            ("order", abandoned_id),
            ("product", product_id),
            ("product", other_product_id),
        }
    ]
    db_session.expire_all()
    states = set(
        await db_session.scalars(
            select(PaymentAttempt.state).where(PaymentAttempt.order_id == abandoned_id)
        )
    )
    assert states == {"expired"}


@pytest.mark.asyncio
async def test_mark_paid_leaves_checkouts_it_did_not_claim(
    client, db_session, admin_user, customer_user, vendor_user, quiet_side_effects, monkeypatch
):
    """A checkout that lapses after the locks are chosen is left for the sweep.

    Expiring it would take its order's coordinator after the item locks are
    held, so two admins marking orders paid at once could deadlock.
    """
    import app.services.payments.manual_payment as manual_payment
    from app.models.order import Order
    from app.models.stock_payment_persistence import PaymentAttempt
    from app.services.payments.attempt_expiry import LapsedAttemptLockScope

    order, product_id, total, initial_stock = await _enforced_order(
        client, db_session, vendor_user, customer_user, monkeypatch, quantity=1
    )
    assert initial_stock == 2
    address_id = await db_session.scalar(
        select(Order.shipping_address_id).where(Order.id == order.id)
    )
    late_id = await _place_enforced_order(client, customer_user, address_id, product_id)
    await _start_paystack_checkout(client, db_session, customer_user, monkeypatch, late_id)
    await _age_checkout(db_session, late_id)

    original = manual_payment.lapsed_attempt_lock_scope
    claimed_after: list[set] = []

    async def _scope_before_it_lapsed(session, **kwargs):
        real = await original(session, **kwargs)
        return LapsedAttemptLockScope(
            attempts=[pair for pair in real.attempts if pair[0] != late_id],
            order_ids=[order_id for order_id in real.order_ids if order_id != late_id],
            subjects=set(),
        )

    original_expiry = manual_payment.expire_lapsed_attempts

    async def _recording_expiry(session, attempts, **kwargs):
        result = await original_expiry(session, attempts, **kwargs)
        claimed_after.append(await _claimed_here(session, [late_id]))
        return result

    monkeypatch.setattr(manual_payment, "lapsed_attempt_lock_scope", _scope_before_it_lapsed)
    monkeypatch.setattr(manual_payment, "expire_lapsed_attempts", _recording_expiry)

    response = await _mark_paid(client, admin_user, order, amount=total)

    assert response.status_code == 200, response.text
    assert claimed_after == [set()]
    db_session.expire_all()
    state = await db_session.scalar(
        select(PaymentAttempt.state).where(PaymentAttempt.order_id == late_id)
    )
    assert state == "call_started"
    assert await _stock(db_session, product_id) == initial_stock - 1


@pytest.mark.asyncio
async def test_mark_paid_tries_again_when_a_checkout_lapses_while_it_runs(
    client, db_session, admin_user, customer_user, vendor_user, quiet_side_effects, monkeypatch
):
    """Checkouts that lapse after the locks are chosen can make the stock write fail.

    Their holds still count in the database, so taking the stock off is refused.
    Mark as paid then tries again in a fresh transaction, which closes them first.
    """
    import app.services.payments.manual_payment as manual_payment
    from app.models.order import Order
    from app.models.stock_payment_persistence import PaymentAttempt
    from app.services.payments.attempt_expiry import LapsedAttemptLockScope

    order, product_id, total, initial_stock = await _enforced_order(
        client, db_session, vendor_user, customer_user, monkeypatch, quantity=1
    )
    assert initial_stock == 2
    address_id = await db_session.scalar(
        select(Order.shipping_address_id).where(Order.id == order.id)
    )
    late_ids = []
    for _ in range(2):
        late_id = await _place_enforced_order(client, customer_user, address_id, product_id)
        await _start_paystack_checkout(client, db_session, customer_user, monkeypatch, late_id)
        await _age_checkout(db_session, late_id)
        late_ids.append(late_id)

    original_scope = manual_payment.lapsed_attempt_lock_scope
    scope_calls = 0

    async def _first_scope_before_they_lapsed(session, **kwargs):
        nonlocal scope_calls
        scope_calls += 1
        real = await original_scope(session, **kwargs)
        if scope_calls > 1:
            return real
        return LapsedAttemptLockScope(
            attempts=[pair for pair in real.attempts if pair[0] not in late_ids],
            order_ids=[order_id for order_id in real.order_ids if order_id not in late_ids],
            subjects=set(),
        )

    original_record = manual_payment.record_manual_payment
    tries: list[str] = []

    async def _counting_record(session, **kwargs):
        try:
            result = await original_record(session, **kwargs)
        except manual_payment.ManualPaymentError as exc:
            tries.append(f"{exc.code} retryable={exc.retryable}")
            raise
        tries.append("recorded")
        return result

    monkeypatch.setattr(
        manual_payment, "lapsed_attempt_lock_scope", _first_scope_before_they_lapsed
    )
    monkeypatch.setattr(manual_payment, "record_manual_payment", _counting_record)

    response = await _mark_paid(client, admin_user, order, amount=total)

    assert response.status_code == 200, response.text
    assert tries == ["stock_update_refused retryable=True", "recorded"]
    assert await _stock(db_session, product_id) == initial_stock - 1
    db_session.expire_all()
    states = set(
        await db_session.scalars(
            select(PaymentAttempt.state).where(PaymentAttempt.order_id.in_(late_ids))
        )
    )
    assert states == {"expired"}


@pytest.mark.asyncio
async def test_mark_paid_does_not_retry_a_refusal_it_cannot_explain(
    client, db_session, admin_user, customer_user, vendor_user, quiet_side_effects, monkeypatch
):
    """With no lapsed checkout left on the items, a refused stock write is final."""
    import app.services.payments.manual_payment as manual_payment
    from sqlalchemy.exc import DBAPIError

    order, _, total, _ = await _enforced_order(
        client, db_session, vendor_user, customer_user, monkeypatch, quantity=1
    )
    calls = 0

    async def _refused(*args, **kwargs):
        nonlocal calls
        calls += 1
        raise manual_payment.ManualPaymentError(
            409,
            "stock_update_refused",
            "refused",
            retryable=kwargs.get("unclaimed_lapsed", False),
        ) from DBAPIError("UPDATE", {}, Exception("refused"))

    monkeypatch.setattr(manual_payment, "_deduct_stock", _refused)

    response = await _mark_paid(client, admin_user, order, amount=total)

    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "stock_update_refused"
    assert calls == 1


@pytest.mark.asyncio
async def test_mark_paid_gives_up_after_three_tries_with_a_pause_between(
    client, db_session, admin_user, customer_user, vendor_user, quiet_side_effects,
    monkeypatch, caplog,
):
    """A refusal that keeps coming back ends in a 409 after exactly 3 tries."""
    import logging

    import app.services.payments.manual_payment as manual_payment

    order, product_id, total, initial_stock = await _enforced_order(
        client, db_session, vendor_user, customer_user, monkeypatch, quantity=1
    )
    calls = 0
    pauses: list[int] = []

    async def _always_refused(*args, **kwargs):
        nonlocal calls
        calls += 1
        raise manual_payment.ManualPaymentError(
            409, "stock_update_refused", "refused", retryable=True
        )

    async def _pause(attempt):
        pauses.append(attempt)

    monkeypatch.setattr(manual_payment, "_deduct_stock", _always_refused)
    monkeypatch.setattr(manual_payment, "retry_pause", _pause)

    with caplog.at_level(logging.WARNING):
        response = await _mark_paid(client, admin_user, order, amount=total)

    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "stock_update_refused"
    assert calls == manual_payment.MANUAL_PAYMENT_TRIES == 3
    assert pauses == [1, 2]
    assert any("giving up" in record.getMessage() for record in caplog.records)
    assert await _stock(db_session, product_id) == initial_stock


def _db_error(message: str, sqlstate: str):
    from sqlalchemy.exc import DBAPIError

    class _DriverError(Exception):
        pass

    orig = _DriverError(message)
    orig.sqlstate = sqlstate
    return DBAPIError("UPDATE", {}, orig)


@pytest.mark.parametrize(
    "sqlstate,message,unclaimed,unconfirmed,code,retryable",
    [
        # A deadlock or lock timeout clears in a fresh transaction.
        ("40P01", "deadlock detected", False, [], "stock_update_refused", True),
        ("40001", "could not serialize access", False, [], "stock_update_refused", True),
        ("55P03", "could not obtain lock", False, [], "stock_update_refused", True),
        # A hold from a checkout that lapsed mid-run: the retry closes it.
        ("P0001", "inventory cannot be reduced below active reservations", True, [],
         "stock_update_refused", True),
        # A hold from a checkout Paystack never confirmed: no retry clears it.
        ("P0001", "inventory cannot be reduced below active reservations", False,
         ["SS-1"], "stock_held_by_unconfirmed_checkout", False),
        # Any other refusal fails the same way every time.
        ("P0001", "stock/payment coordinator preflight required", True, [],
         "stock_update_refused", False),
        ("23514", "check constraint", True, [], "stock_update_refused", False),
    ],
)
def test_stock_write_error_retries_only_what_a_retry_can_clear(
    sqlstate, message, unclaimed, unconfirmed, code, retryable
):
    from app.services.payments.manual_payment import _stock_write_error

    error = _stock_write_error(
        _db_error(message, sqlstate),
        unclaimed_lapsed=unclaimed,
        unconfirmed_orders=unconfirmed,
    )

    assert (error.code, error.retryable) == (code, retryable)
    if unconfirmed:
        assert "SS-1" in error.message and "Paystack" in error.message


@pytest.mark.asyncio
async def test_mark_paid_does_not_retry_when_other_checkouts_could_not_be_claimed(
    client, db_session, admin_user, customer_user, vendor_user, quiet_side_effects, monkeypatch
):
    """When the other checkouts' items can't be claimed, a retry fails the same way."""
    import app.services.payments.manual_payment as manual_payment
    from app.models.order import Order

    order, product_id, total, _ = await _enforced_order(
        client, db_session, vendor_user, customer_user, monkeypatch, quantity=1
    )
    address_id = await db_session.scalar(
        select(Order.shipping_address_id).where(Order.id == order.id)
    )
    other_id = await _place_enforced_order(client, customer_user, address_id, product_id)
    await _start_paystack_checkout(client, db_session, customer_user, monkeypatch, other_id)
    await _age_checkout(db_session, other_id)

    original_claim = manual_payment._claim_stock_coordinator

    async def _other_item_gone(session, *, order_ids, subjects):
        if len(order_ids) > 1:
            raise ValueError("an item left the catalog")
        return await original_claim(session, order_ids=order_ids, subjects=subjects)

    seen: list[bool] = []

    async def _refused(*args, **kwargs):
        seen.append(kwargs.get("unclaimed_lapsed", False))
        raise manual_payment.ManualPaymentError(
            409, "stock_update_refused", "refused", retryable=kwargs["unclaimed_lapsed"]
        )

    monkeypatch.setattr(manual_payment, "_claim_stock_coordinator", _other_item_gone)
    monkeypatch.setattr(manual_payment, "_deduct_stock", _refused)

    response = await _mark_paid(client, admin_user, order, amount=total)

    assert response.status_code == 409, response.text
    assert seen == [False]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "unconfirmed_sql",
    [
        pytest.param(
            "state='abandoned_unknown', terminal_evidence_id=gen_random_uuid(), "
            "terminal_at=clock_timestamp()",
            id="abandoned_unknown",
        ),
        # Older checkouts can carry no cohort at all; NULL must not hide them.
        pytest.param("workflow_cohort=NULL", id="legacy_call_started_null_cohort"),
    ],
)
async def test_mark_paid_names_the_unconfirmed_checkout_holding_the_stock(
    client,
    db_session,
    admin_user,
    customer_user,
    vendor_user,
    quiet_side_effects,
    monkeypatch,
    unconfirmed_sql,
):
    """A card checkout Paystack never confirmed keeps its hold; say which order it is."""
    from sqlalchemy import text

    import app.services.payments.manual_payment as manual_payment
    from app.models.order import Order

    order, product_id, total, initial_stock = await _enforced_order(
        client, db_session, vendor_user, customer_user, monkeypatch, quantity=1
    )
    address_id = await db_session.scalar(
        select(Order.shipping_address_id).where(Order.id == order.id)
    )
    unconfirmed = []
    for _ in range(2):
        other_id = await _place_enforced_order(client, customer_user, address_id, product_id)
        await _start_paystack_checkout(client, db_session, customer_user, monkeypatch, other_id)
        await _age_checkout(db_session, other_id)
        unconfirmed.append(other_id)
    # Fixture-only trigger bypass: Paystack never answered these two checkouts.
    await db_session.execute(text("SET LOCAL session_replication_role = replica"))
    await db_session.execute(
        text(f"UPDATE payment_attempts SET {unconfirmed_sql} WHERE order_id = ANY(:ids)"),
        {"ids": unconfirmed},
    )
    await db_session.execute(text("SET LOCAL session_replication_role = origin"))
    await db_session.commit()
    numbers = set(
        await db_session.scalars(select(Order.order_number).where(Order.id.in_(unconfirmed)))
    )
    tries = 0
    original_record = manual_payment.record_manual_payment

    async def _counting_record(session, **kwargs):
        nonlocal tries
        tries += 1
        return await original_record(session, **kwargs)

    monkeypatch.setattr(manual_payment, "record_manual_payment", _counting_record)

    response = await _mark_paid(client, admin_user, order, amount=total)

    assert response.status_code == 409, response.text
    detail = response.json()["detail"]
    assert detail["code"] == "stock_held_by_unconfirmed_checkout"
    assert all(number in detail["message"] for number in numbers)
    assert tries == 1
    assert await _stock(db_session, product_id) == initial_stock


@pytest.mark.asyncio
async def test_same_reference_cannot_be_recorded_twice_even_past_the_check(
    client, db_session, admin_user, customer_user, vendor_user, quiet_side_effects, monkeypatch
):
    """Two admins, one reference, same moment: the database lets only one through."""
    from sqlalchemy import func

    import app.services.payments.manual_payment as manual_payment
    from app.models.audit_log import AuditLog

    first = await _create_order(db_session, customer_user, vendor_user)
    second = await _create_order(db_session, customer_user, vendor_user)
    assert (
        await _mark_paid(client, admin_user, first, reference="TRF-RACE-1")
    ).status_code == 200

    # The second admin's duplicate check ran before the first payment committed.
    original_scalar = AsyncSession.scalar

    async def _check_misses_it(self, statement, *args, **kwargs):
        sql = str(statement)
        if "audit_logs.entity_id" in sql and "lower(" in sql:
            return None
        return await original_scalar(self, statement, *args, **kwargs)

    monkeypatch.setattr(AsyncSession, "scalar", _check_misses_it)
    response = await _mark_paid(client, admin_user, second, reference="trf-race-1")
    monkeypatch.setattr(AsyncSession, "scalar", original_scalar)

    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "duplicate_reference"
    db_session.expire_all()
    recorded = await db_session.scalar(
        select(func.count())
        .select_from(AuditLog)
        .where(AuditLog.action == manual_payment.MANUAL_PAYMENT_AUDIT_ACTION)
    )
    assert recorded == 1


@pytest.mark.asyncio
async def test_scheduled_sweep_skips_holds_whose_size_was_deleted(
    client, db_session, customer_user, vendor_user, monkeypatch
):
    """A leftover hold on a size-stock row that was since deleted can't be written:
    the database can no longer work out its locks. The sweep leaves it instead of
    failing on it every run; it no longer counts against any stock."""
    from contextlib import asynccontextmanager

    from sqlalchemy import text

    from app.models.stock_payment_persistence import StockReservation
    from app.services.payments.attempt_expiry import expire_lapsed_payment_attempts_once

    order, _, _, _ = await _enforced_order(
        client, db_session, vendor_user, customer_user, monkeypatch, quantity=1
    )
    await _start_paystack_checkout(client, db_session, customer_user, monkeypatch, order.id)
    await _age_checkout(db_session, order.id)
    await _move_hold_deadline(db_session, order.id, 3600)

    @asynccontextmanager
    async def _same_session():
        yield db_session

    first = await expire_lapsed_payment_attempts_once(session_factory=_same_session)
    assert first["expired"] == 1 and first["failed"] == 0

    # Point the leftover hold at a size-stock row that no longer exists.
    await db_session.execute(text("SET LOCAL session_replication_role = replica"))
    await db_session.execute(
        text(
            "UPDATE stock_reservations SET size_stock_id=:gone, "
            "expires_at=clock_timestamp()-interval '1 minute', "
            "created_at=clock_timestamp()-interval '1 minute'-ttl_seconds*interval '1 second' "
            "WHERE order_id=:order_id AND state='active'"
        ),
        {"order_id": order.id, "gone": uuid.uuid4()},
    )
    await db_session.execute(text("SET LOCAL session_replication_role = origin"))
    await db_session.commit()

    second = await expire_lapsed_payment_attempts_once(session_factory=_same_session)
    assert second == {"expired": 0, "released": 0, "skipped": 0, "failed": 0}
    db_session.expire_all()
    states = set(
        await db_session.scalars(
            select(StockReservation.state).where(StockReservation.order_id == order.id)
        )
    )
    assert states == {"active"}


@pytest.mark.asyncio
async def test_mark_paid_validates_input_and_requires_admin(
    client, db_session, admin_user, customer_user, vendor_user, quiet_side_effects
):
    order = await _create_order(db_session, customer_user, vendor_user)

    blank = await _mark_paid(client, admin_user, order, reference="   ")
    assert blank.status_code == 422

    bad_method = await _mark_paid(client, admin_user, order, method="crypto")
    assert bad_method.status_code == 422

    as_vendor = await client.post(
        f"/api/v1/admin/orders/{order.id}/mark-paid",
        headers=vendor_user["headers"],
        json=_body(),
    )
    assert as_vendor.status_code in (401, 403)

    missing = await client.post(
        f"/api/v1/admin/orders/{uuid.uuid4()}/mark-paid",
        headers=admin_user["headers"],
        json=_body(),
    )
    assert missing.status_code == 404


@pytest.mark.asyncio
async def test_status_override_cannot_move_unpaid_order_along(
    client, db_session, admin_user, customer_user, vendor_user, quiet_side_effects
):
    order = await _create_order(db_session, customer_user, vendor_user)

    blocked = await client.patch(
        f"/api/v1/admin/orders/{order.id}/status",
        headers=admin_user["headers"],
        json={"fulfillment_status": "preparing_for_pickup"},
    )
    assert blocked.status_code == 409
    assert "Mark as paid" in blocked.json()["detail"]

    cancel = await client.patch(
        f"/api/v1/admin/orders/{order.id}/status",
        headers=admin_user["headers"],
        json={"fulfillment_status": "cancelled"},
    )
    assert cancel.status_code == 200, cancel.text


@pytest.mark.asyncio
async def test_status_override_still_works_after_mark_paid(
    client, db_session, admin_user, customer_user, vendor_user, quiet_side_effects
):
    order = await _create_order(db_session, customer_user, vendor_user)
    assert (await _mark_paid(client, admin_user, order)).status_code == 200

    moved = await client.patch(
        f"/api/v1/admin/orders/{order.id}/status",
        headers=admin_user["headers"],
        json={"fulfillment_status": "preparing_for_pickup"},
    )
    assert moved.status_code == 200, moved.text
    assert moved.json()["fulfillment_status"] == "preparing_for_pickup"
