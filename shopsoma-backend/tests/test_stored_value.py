import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import select, update
from sqlalchemy.exc import DBAPIError

from app.models.order import Order, OrderItem, PaymentStatus
from app.models.payment import Payment, PaymentGateway, TransactionStatus
from app.models.stored_value import ValueEntry
from app.services import stored_value as ledger
from tests.conftest import TestSessionLocal
from tests.test_admin_manual_payment import _create_order


@pytest.fixture
async def checkout(db_session, customer_user, vendor_user):
    order = await _create_order(db_session, customer_user, vendor_user)
    owner = customer_user["user"].id
    item = await db_session.scalar(
        select(OrderItem).where(OrderItem.order_id == order.id)
    )
    return owner, order.id, item.id


async def test_issue_and_expiry(db_session, customer_user):
    owner = customer_user["user"].id
    args = {
        "owner_id": owner,
        "source": "purchase:1",
        "kind": "gift",
        "currency": "USD",
        "amount": 1000,
    }
    card = await ledger.issue(db_session, **args)
    assert (await ledger.issue(db_session, **args)).id == card.id
    assert card.expires_at is None
    with pytest.raises(ledger.ValueConflict):
        await ledger.issue(db_session, **{**args, "amount": 2000})
    for amount in (999, 50001):
        with pytest.raises(ledger.ValueConflict):
            await ledger.issue(db_session, **{**args, "amount": amount})
    promo = await ledger.issue(
        db_session,
        owner_id=owner,
        source="promo:1",
        kind="promotion",
        currency="NGN",
        amount=50,
    )
    assert (
        timedelta(days=89) < promo.expires_at - datetime.now(UTC) <= timedelta(days=90)
    )
    with pytest.raises(ledger.ValueConflict):
        await ledger.expire(db_session, owner_id=owner, value_id=card.id, key="expiry")


async def test_unclaimed_gift(db_session, checkout):
    owner, order, _ = checkout
    args = {
        "owner_id": None,
        "kind": "gift",
        "currency": "NGN",
        "source": "purchase:unclaimed",
        "amount": 1000000,
    }
    card = await ledger.issue(db_session, **args)
    with pytest.raises(ledger.ValueConflict):
        await ledger.hold(
            db_session,
            owner_id=owner,
            order_id=order,
            value_id=card.id,
            key="hold",
            amount=1,
        )
    await ledger.claim(db_session, owner_id=owner, value_id=card.id)
    assert (await ledger.issue(db_session, **args)).id == card.id
    with pytest.raises(ledger.ValueConflict):
        await ledger.claim(db_session, owner_id=uuid4(), value_id=card.id)


async def test_racing_holds_and_release(db_session, checkout):
    owner, order, _ = checkout
    card = await ledger.issue(
        db_session,
        owner_id=owner,
        source="refund:1",
        kind="refund",
        currency="NGN",
        amount=100,
    )
    await db_session.commit()

    async def reserve(key):
        async with TestSessionLocal.begin() as session:
            return await ledger.hold(
                session,
                owner_id=owner,
                value_id=card.id,
                order_id=order,
                key=key,
                amount=80,
            )

    results = await asyncio.gather(
        reserve("first"), reserve("second"), return_exceptions=True
    )
    assert sum(isinstance(x, ledger.ValueConflict) for x in results) == 1
    held = next(x for x in results if isinstance(x, ValueEntry))
    assert (await reserve(held.key)).id == held.id
    assert (await ledger.balance(db_session, card.id)).available == 20
    with pytest.raises(DBAPIError, match="Invalid stored value hold"):
        async with db_session.begin_nested():
            db_session.add(
                ValueEntry(
                    value_id=card.id,
                    order_id=order,
                    parent_id=held.id,
                    amount=held.amount - 1,
                    operation="capture",
                    key="bad-capture",
                )
            )
            await db_session.flush()
    with pytest.raises(ledger.ValueConflict):
        await ledger.release(
            db_session, owner_id=uuid4(), hold_id=held.id, key="release"
        )
    for _ in range(2):
        await ledger.release(db_session, owner_id=owner, hold_id=held.id, key="release")
    assert (await ledger.balance(db_session, card.id)).available == 100
    # A retried reservation must not report released funds as still held.
    with pytest.raises(ledger.ValueConflict, match="Hold already closed"):
        await ledger.hold(
            db_session,
            owner_id=owner,
            value_id=card.id,
            order_id=order,
            key=held.key,
            amount=80,
        )


async def test_split_fx_and_refund(db_session, checkout):
    owner, order, item = checkout
    card = await ledger.issue(
        db_session,
        owner_id=owner,
        source="purchase:2",
        kind="gift",
        currency="USD",
        amount=2500,
    )
    held = await ledger.hold(
        db_session,
        owner_id=owner,
        value_id=card.id,
        order_id=order,
        key="reserve",
        amount=1000,
    )
    payment = Payment(
        order_id=order,
        payment_gateway=PaymentGateway.PAYSTACK,
        currency="NGN",
        amount=10000,
        status=TransactionStatus.COMPLETED,
    )
    db_session.add(payment)
    await db_session.flush()
    quote = ledger.Quote("approved:1", Decimal(1500), datetime.now(UTC))
    args = {
        "owner_id": owner,
        "order_id": order,
        "components": [ledger.Component("item", 2500000, item)],
        "tenders": [ledger.Tender(held.id, quote)],
        "payment_id": payment.id,
    }
    order_record = await db_session.get(Order, order)
    order_record.payment_status = PaymentStatus.PAID
    await db_session.flush()
    with pytest.raises(ledger.ValueConflict, match="already paid"):
        await ledger.settle(db_session, **args)
    order_record.payment_status = PaymentStatus.PENDING
    await db_session.flush()
    rows = await ledger.settle(db_session, **args)
    order_record.payment_status = PaymentStatus.PAID
    await db_session.flush()
    assert {a.id for a in await ledger.settle(db_session, **args)} == {
        a.id for a in rows
    }
    gift = next(a for a in rows if a.capture_id)
    assert (gift.source_amount, gift.checkout_amount) == (1000, 1500000)
    assert (await ledger.liabilities(db_session))["USD"].outstanding == 1500
    for _ in range(2):
        await ledger.restore(
            db_session, owner_id=owner, allocation_id=gift.id, key="return:1"
        )
    with pytest.raises(ledger.ValueConflict):
        await ledger.restore(
            db_session, owner_id=owner, allocation_id=gift.id, key="return:2"
        )
    assert (await ledger.liabilities(db_session))["USD"].outstanding == 2500
    for status, cancelled_at in (
        (PaymentStatus.REFUNDED, None),
        (PaymentStatus.PAID, datetime.now(UTC)),
    ):
        order_record.payment_status = status
        order_record.cancelled_at = cancelled_at
        await db_session.flush()
        assert {a.id for a in await ledger.settle(db_session, **args)} == {
            a.id for a in rows
        }
        with pytest.raises(ledger.ValueConflict, match="Conflicting settlement"):
            await ledger.settle(db_session, **{**args, "payment_id": None})
        assert (await ledger.liabilities(db_session))["USD"].outstanding == 2500
    with pytest.raises(DBAPIError, match="Stored value history is immutable"):
        async with db_session.begin_nested():
            await db_session.execute(
                update(ValueEntry).where(ValueEntry.id == held.id).values(amount=1)
            )


async def test_concurrent_settlement_replays_once(db_session, checkout):
    owner, order, item = checkout
    card = await ledger.issue(
        db_session,
        owner_id=owner,
        source="concurrent",
        kind="gift",
        currency="NGN",
        amount=2500000,
    )
    hold = await ledger.hold(
        db_session,
        owner_id=owner,
        value_id=card.id,
        order_id=order,
        key="hold",
        amount=2500000,
    )
    await db_session.commit()

    async def settle():
        async with TestSessionLocal.begin() as session:
            rows = await ledger.settle(
                session,
                owner_id=owner,
                order_id=order,
                components=[ledger.Component("item", 2500000, item)],
                tenders=[ledger.Tender(hold.id)],
            )
            return [row.id for row in rows]

    first, second = await asyncio.gather(settle(), settle())
    assert first == second
    assert await ledger.balance(db_session, card.id) == ledger.Balance(
        issued=2500000, redeemed=2500000
    )


async def test_full_coverage_and_partial_return(db_session, checkout):
    owner, order_id, item = checkout
    order = await db_session.get(Order, order_id)
    order.shipping_cost = Decimal(5000)
    order.total_amount = Decimal(30000)
    await db_session.flush()
    tenders = []
    for source in ("first", "second"):
        card = await ledger.issue(
            db_session,
            owner_id=owner,
            source=source,
            kind="gift",
            currency="NGN",
            amount=1500000,
        )
        hold = await ledger.hold(
            db_session,
            owner_id=owner,
            value_id=card.id,
            order_id=order_id,
            key="hold",
            amount=1500000,
        )
        tenders.append(ledger.Tender(hold.id))
    components = [
        ledger.Component("item", 2500000, item),
        ledger.Component("delivery", 500000),
    ]
    args = {
        "owner_id": owner,
        "order_id": order_id,
        "components": components,
        "tenders": tenders,
    }
    with pytest.raises(ledger.ValueConflict):
        await ledger.settle(db_session, **{**args, "tenders": tenders[:1]})
    assert (await ledger.liabilities(db_session))["NGN"].held == 3000000
    payment = Payment(
        order_id=order_id,
        payment_gateway=PaymentGateway.PAYSTACK,
        currency="NGN",
        amount=30000,
        status=TransactionStatus.COMPLETED,
    )
    db_session.add(payment)
    await db_session.flush()
    with pytest.raises(ledger.ValueConflict, match="Unexpected external payment"):
        await ledger.settle(db_session, **args)
    assert (await ledger.liabilities(db_session))["NGN"].held == 3000000
    payment.status = TransactionStatus.FAILED
    await db_session.flush()
    rows = await ledger.settle(db_session, **args)
    with pytest.raises(ledger.ValueConflict, match="Conflicting settlement"):
        await ledger.settle(db_session, **{**args, "tenders": tenders[::-1]})
    assert len(rows) == 4
    for row in rows:
        if row.item_id == item:
            await ledger.restore(
                db_session, owner_id=owner, allocation_id=row.id, key="return"
            )
    report = (await ledger.liabilities(db_session))["NGN"]
    assert (report.held, report.redeemed, report.refunded, report.outstanding) == (
        0,
        3000000,
        2500000,
        2500000,
    )


async def test_promotion_expiry(db_session, checkout, monkeypatch):
    owner, order, _ = checkout
    expiry = datetime.now(UTC) + timedelta(days=1)
    promo = await ledger.issue(
        db_session,
        owner_id=owner,
        source="grant",
        kind="promotion",
        currency="NGN",
        amount=500,
        expires_at=expiry,
    )

    class Later(datetime):
        @classmethod
        def now(cls, tz=None):
            return expiry

    monkeypatch.setattr(ledger, "datetime", Later)
    with pytest.raises(ledger.ValueConflict):
        await ledger.hold(
            db_session,
            owner_id=owner,
            value_id=promo.id,
            order_id=order,
            key="hold",
            amount=1,
        )
    for _ in range(2):
        await ledger.expire(db_session, owner_id=owner, value_id=promo.id, key="expire")
    assert (await ledger.balance(db_session, promo.id)).outstanding == 0


@pytest.mark.parametrize("kind", ["gift", "promotion"])
async def test_verified_retry_settles_reserved_value(
    db_session, checkout, monkeypatch, kind
):
    """A declined first charge or a grant expiring mid-payment must not strand a charge."""
    owner, order_id, item = checkout
    order = await db_session.get(Order, order_id)
    order.payment_status = PaymentStatus.FAILED
    expiry = datetime.now(UTC) + timedelta(minutes=5) if kind == "promotion" else None
    value = await ledger.issue(
        db_session,
        owner_id=owner,
        source=kind,
        kind=kind,
        currency="NGN",
        amount=1000000,
        expires_at=expiry,
    )
    hold = await ledger.hold(
        db_session,
        owner_id=owner,
        value_id=value.id,
        order_id=order_id,
        key="hold",
        amount=1000000,
    )
    payment = Payment(
        order_id=order_id,
        payment_gateway=PaymentGateway.PAYSTACK,
        currency="NGN",
        amount=15000,
        status=TransactionStatus.COMPLETED,
    )
    db_session.add(payment)
    await db_session.flush()
    if expiry:

        class Later(datetime):
            @classmethod
            def now(cls, tz=None):
                return expiry + timedelta(minutes=1)

        monkeypatch.setattr(ledger, "datetime", Later)
        with pytest.raises(ledger.ValueConflict, match="Release outstanding holds"):
            await ledger.expire(
                db_session, owner_id=owner, value_id=value.id, key="expire"
            )
    await ledger.settle(
        db_session,
        owner_id=owner,
        order_id=order_id,
        components=[ledger.Component("item", 2500000, item)],
        tenders=[ledger.Tender(hold.id)],
        payment_id=payment.id,
    )
    assert (await ledger.balance(db_session, value.id)).outstanding == 0


def test_rounding_and_stale_rate():
    assert ledger.proportional(2, [1, 1, 1]) == [1, 1, 0]
    quote = ledger.Quote(
        "approval", Decimal(1500), datetime.now(UTC) - timedelta(minutes=16)
    )
    with pytest.raises(ledger.ValueConflict):
        quote.convert(100, "USD", "NGN")
