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
