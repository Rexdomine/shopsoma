"""Customer order lists show paid orders only by default.

GET /api/v1/orders (the My Orders page) and GET /api/v1/users/me/orders (the
Returns page order picker) list a customer's PAID and REFUNDED orders. Unpaid
orders (PENDING, FAILED) are left out of both lists but still open by direct
link, which is how the payment reminder email reaches them.
"""

import uuid

import pytest
from sqlalchemy import update

from app.core.security import create_access_token
from app.models.order import Order, PaymentStatus
from app.models.user import User, UserRole
from tests.test_checkout_estimate_api import _domestic_catalogue


async def _create_orders(client, db_session, vendor_user, customer, statuses):
    """Create one real order per status through the API, then set its payment status.

    Each order gets its own catalogue product, because stock changes go through
    the checkout coordinator and a test product only holds a little stock.
    Returns the order ids in creation order (oldest first).
    """
    order_ids = []
    for payment_status in statuses:
        address, product = await _domestic_catalogue(db_session, vendor_user, customer)
        created = await client.post(
            "/api/v1/orders",
            headers=customer["headers"],
            json={
                "items": [{"product_id": str(product.id), "quantity": 1}],
                "shipping_address_id": str(address.id),
                "currency": "NGN",
            },
        )
        assert created.status_code == 201, created.text
        order_id = created.json()["id"]
        await db_session.execute(
            update(Order)
            .where(Order.id == uuid.UUID(order_id))
            .values(payment_status=payment_status)
        )
        await db_session.commit()
        order_ids.append(order_id)
    return order_ids


async def _second_customer(db_session):
    user = User(
        id=uuid.uuid4(),
        email="second-customer@test.com",
        hashed_password="unused-test-hash",
        full_name="Second Customer",
        role=UserRole.CUSTOMER,
        email_verified=True,
        is_active=True,
    )
    db_session.add(user)
    await db_session.commit()
    token = create_access_token(
        data={"sub": str(user.id), "email": user.email, "role": user.role.value}
    )
    return {"user": user, "token": token, "headers": {"Authorization": f"Bearer {token}"}}


ALL_STATUSES = [
    PaymentStatus.PENDING,
    PaymentStatus.PAID,
    PaymentStatus.FAILED,
    PaymentStatus.REFUNDED,
]


@pytest.mark.asyncio
async def test_order_history_defaults_to_paid_and_refunded(
    client, db_session, vendor_user, customer_user
):
    pending, paid, failed, refunded = await _create_orders(
        client, db_session, vendor_user, customer_user, ALL_STATUSES
    )

    response = await client.get("/api/v1/orders", headers=customer_user["headers"])

    assert response.status_code == 200, response.text
    body = response.json()
    assert {order["id"] for order in body["orders"]} == {paid, refunded}
    assert body["total"] == 2


@pytest.mark.asyncio
async def test_order_history_pages_over_paid_orders_only(
    client, db_session, vendor_user, customer_user
):
    older_paid, unpaid, newer_paid = await _create_orders(
        client, db_session, vendor_user, customer_user,
        [PaymentStatus.PAID, PaymentStatus.PENDING, PaymentStatus.PAID],
    )

    first = await client.get(
        "/api/v1/orders", params={"page": 1, "page_size": 1},
        headers=customer_user["headers"],
    )
    second = await client.get(
        "/api/v1/orders", params={"page": 2, "page_size": 1},
        headers=customer_user["headers"],
    )

    assert first.status_code == 200, first.text
    assert second.status_code == 200, second.text
    assert first.json()["total"] == 2
    assert [o["id"] for o in first.json()["orders"]] == [newer_paid]
    assert [o["id"] for o in second.json()["orders"]] == [older_paid]


@pytest.mark.asyncio
async def test_order_history_with_only_unpaid_orders_is_empty(
    client, db_session, vendor_user, customer_user
):
    await _create_orders(
        client, db_session, vendor_user, customer_user,
        [PaymentStatus.PENDING, PaymentStatus.FAILED],
    )

    response = await client.get("/api/v1/orders", headers=customer_user["headers"])

    assert response.status_code == 200, response.text
    assert response.json()["orders"] == []
    assert response.json()["total"] == 0


@pytest.mark.asyncio
async def test_explicit_status_filter_still_lists_that_status(
    client, db_session, vendor_user, customer_user
):
    pending, *_ = await _create_orders(
        client, db_session, vendor_user, customer_user, ALL_STATUSES
    )

    response = await client.get(
        "/api/v1/orders",
        params={"status": PaymentStatus.PENDING.value},
        headers=customer_user["headers"],
    )

    assert response.status_code == 200, response.text
    assert [order["id"] for order in response.json()["orders"]] == [pending]


@pytest.mark.asyncio
async def test_unpaid_order_still_opens_by_direct_link(
    client, db_session, vendor_user, customer_user
):
    (pending,) = await _create_orders(
        client, db_session, vendor_user, customer_user, [PaymentStatus.PENDING]
    )

    response = await client.get(
        f"/api/v1/orders/{pending}", headers=customer_user["headers"]
    )

    assert response.status_code == 200, response.text
    assert response.json()["payment_status"] == PaymentStatus.PENDING.value


@pytest.mark.asyncio
async def test_each_customer_sees_only_their_own_paid_orders(
    client, db_session, vendor_user, customer_user
):
    other = await _second_customer(db_session)
    first_paid, _ = await _create_orders(
        client, db_session, vendor_user, customer_user,
        [PaymentStatus.PAID, PaymentStatus.PENDING],
    )
    other_paid, _ = await _create_orders(
        client, db_session, vendor_user, other,
        [PaymentStatus.PAID, PaymentStatus.PENDING],
    )

    mine = await client.get("/api/v1/orders", headers=customer_user["headers"])
    theirs = await client.get("/api/v1/orders", headers=other["headers"])

    assert mine.status_code == 200, mine.text
    assert theirs.status_code == 200, theirs.text
    assert [o["id"] for o in mine.json()["orders"]] == [first_paid]
    assert [o["id"] for o in theirs.json()["orders"]] == [other_paid]


@pytest.mark.asyncio
async def test_returns_order_picker_lists_paid_orders_only(
    client, db_session, vendor_user, customer_user
):
    pending, paid, failed, refunded = await _create_orders(
        client, db_session, vendor_user, customer_user, ALL_STATUSES
    )

    response = await client.get(
        "/api/v1/users/me/orders", headers=customer_user["headers"]
    )

    assert response.status_code == 200, response.text
    assert {order["id"] for order in response.json()} == {paid, refunded}
