"""Internal services. Call inside a single READ COMMITTED transaction and roll back on error."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from uuid import UUID, uuid4

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.models.stored_value import StoredValue, ValueAllocation, ValueEntry


class ValueConflict(ValueError):
    pass


@dataclass(frozen=True)
class Balance:
    issued: int = 0
    held: int = 0
    redeemed: int = 0
    refunded: int = 0
    expired: int = 0

    @property
    def outstanding(self):
        return self.issued - self.redeemed + self.refunded - self.expired

    @property
    def available(self):
        return self.outstanding - self.held


async def balance(db: AsyncSession, value_id: UUID) -> Balance:
    rows = await db.execute(
        select(ValueEntry.operation, func.sum(ValueEntry.amount))
        .where(ValueEntry.value_id == value_id)
        .group_by(ValueEntry.operation)
    )
    amounts = {op: int(amount) for op, amount in rows}
    return _balance(amounts)


def _balance(amounts):
    def get(op):
        return amounts.get(op, 0)

    return Balance(
        get("issue"),
        get("hold") - get("release") - get("capture"),
        get("capture"),
        get("refund"),
        get("expire"),
    )


def _amount(amount: int):
    if type(amount) is not int or not 0 < amount < 2**63:
        raise ValueConflict("Expected positive minor units")


def _key(key: str):
    if not key or not key.strip() or len(key) > 160:
        raise ValueConflict("Invalid operation reference")


async def issue(
    db: AsyncSession,
    *,
    owner_id: UUID | None,
    source: str,
    kind: str,
    currency: str,
    amount: int,
    expires_at: datetime | None = None,
) -> StoredValue:
    """Source is the stable purchase-line, approved refund or promotion grant reference."""
    _key(source)
    if owner_id is None and kind != "gift":
        raise ValueConflict("Credit requires an owner")
    _amount(amount)
    if currency not in ("NGN", "USD") or kind not in ("gift", "refund", "promotion"):
        raise ValueConflict("Unsupported instrument")
    if kind == "gift":
        low, high = (1_000_000, 50_000_000) if currency == "NGN" else (1000, 50000)
        if not low <= amount <= high:
            raise ValueConflict("Gift amount outside permitted range")
    if expires_at is not None and (
        kind != "promotion" or expires_at.utcoffset() is None
    ):
        raise ValueConflict("Only promotional credit accepts a timezone-aware expiry")
    # Serialize issuance even before a row exists. The unique source is a second fence.
    await db.execute(
        select(
            func.pg_advisory_xact_lock(
                func.hashtextextended("stored-value:" + source, 0)
            )
        )
    )
    existing = await db.scalar(select(StoredValue).where(StoredValue.source == source))
    if existing:
        original = await balance(db, existing.id)
        original_owner = None if existing.claimed_at else existing.owner_id
        if (original_owner, existing.kind, existing.currency, original.issued) != (
            owner_id,
            kind,
            currency,
            amount,
        ) or (expires_at is not None and expires_at != existing.expires_at):
            raise ValueConflict("Conflicting issuance")
        return existing
    now = datetime.now(UTC)
    if kind == "promotion":
        expires_at = expires_at or now + timedelta(days=90)
        if expires_at <= now:
            raise ValueConflict("Expiry must be in the future")
    value = StoredValue(
        owner_id=owner_id,
        source=source,
        kind=kind,
        currency=currency,
        expires_at=expires_at,
    )
    db.add(value)
    await db.flush()
    db.add(ValueEntry(value_id=value.id, operation="issue", key="issue", amount=amount))
    await db.flush()
    return value


async def claim(db: AsyncSession, *, value_id: UUID, owner_id: UUID):
    """Bind a gift once after the caller verifies recipient identity and claim proof."""
    if not owner_id:
        raise ValueConflict("Owner required")
    value = await db.scalar(
        select(StoredValue)
        .where(StoredValue.id == value_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if not value or value.kind != "gift" or value.owner_id not in (None, owner_id):
        raise ValueConflict("Gift unavailable")
    if value.owner_id is None:
        value.owner_id = owner_id
        value.claimed_at = datetime.now(UTC)
        await db.flush()
    return value


async def _lock(db, value_id, owner_id):
    if not owner_id:
        raise ValueConflict("Owner required")
    value = await db.scalar(
        select(StoredValue)
        .where(StoredValue.id == value_id, StoredValue.owner_id == owner_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if value is None:
        raise ValueConflict("Instrument unavailable")
    return value


async def _replay(db, value_id, key, **expected):
    _key(key)
    entry = await db.scalar(
        select(ValueEntry).where(ValueEntry.value_id == value_id, ValueEntry.key == key)
    )
    if entry and any(
        getattr(entry, field) != amount for field, amount in expected.items()
    ):
        raise ValueConflict("Conflicting operation reference")
    return entry


async def _append(db, value_id, key, **fields):
    entry = ValueEntry(value_id=value_id, key=key, **fields)
    db.add(entry)
    await db.flush()
    return entry


def _spendable(value):
    if value.expires_at and value.expires_at <= datetime.now(UTC):
        raise ValueConflict("Instrument unavailable")


async def hold(
    db: AsyncSession,
    *,
    owner_id: UUID,
    value_id: UUID,
    order_id: UUID,
    key: str,
    amount: int,
):
    from app.models.order import Order, PaymentStatus

    _amount(amount)
    order = await db.scalar(
        select(Order)
        .where(Order.id == order_id, Order.customer_id == owner_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if not order:
        raise ValueConflict("Order unavailable")
    value = await _lock(db, value_id, owner_id)
    fields = {"operation": "hold", "amount": amount, "order_id": order_id}
    existing = await _replay(db, value_id, key, **fields)
    if existing:
        if await db.scalar(
            select(ValueEntry.id).where(
                ValueEntry.parent_id == existing.id,
                ValueEntry.operation.in_(("capture", "release")),
            )
        ):
            raise ValueConflict("Hold already closed")
        return existing
    # A declined charge leaves the order FAILED while the customer retries payment.
    if (
        order.payment_status not in (PaymentStatus.PENDING, PaymentStatus.FAILED)
        or order.cancelled_at
        or await db.scalar(
            select(ValueAllocation.id)
            .where(ValueAllocation.order_id == order_id)
            .limit(1)
        )
    ):
        raise ValueConflict("Order unavailable")
    _spendable(value)
    if (await balance(db, value_id)).available < amount:
        raise ValueConflict("Insufficient balance")
    return await _append(db, value_id, key, **fields)


async def release(db: AsyncSession, *, owner_id: UUID, hold_id: UUID, key: str):
    return await _close(db, owner_id, hold_id, key, "release")


async def _close(db, owner_id, hold_id, key, operation, *, entry_id=None):
    reservation = await db.get(ValueEntry, hold_id)
    if not reservation or reservation.operation != "hold":
        raise ValueConflict("Unknown hold")
    value = await _lock(db, reservation.value_id, owner_id)
    fields = {
        "operation": operation,
        "amount": reservation.amount,
        "order_id": reservation.order_id,
        "parent_id": hold_id,
    }
    existing = await _replay(db, value.id, key, **fields)
    if existing:
        return existing
    if await db.scalar(select(ValueEntry.id).where(ValueEntry.parent_id == hold_id)):
        raise ValueConflict("Hold already closed")
    # Capture honours a hold placed before expiry, since the customer may already be
    # charged for the remainder. expire() cannot run while the hold is open.
    return await _append(db, value.id, key, id=entry_id, **fields)


async def expire(db: AsyncSession, *, owner_id: UUID, value_id: UUID, key: str):
    value = await _lock(db, value_id, owner_id)
    if not value.expires_at or value.expires_at > datetime.now(UTC):
        raise ValueConflict("Credit has not expired")
    existing = await _replay(db, value_id, key, operation="expire")
    if existing:
        return existing
    current = await balance(db, value_id)
    if current.held:
        raise ValueConflict("Release outstanding holds first")
    if current.available:
        return await _append(
            db, value_id, key, operation="expire", amount=current.available
        )
    return None


@dataclass(frozen=True)
class Quote:
    approval: str
    rate: Decimal  # NGN per USD
    quoted_at: datetime

    def convert(self, amount: int, source: str, target: str) -> int:
        if (
            (source, target) not in (("USD", "NGN"), ("NGN", "USD"))
            or not self.approval.strip()
            or len(self.approval) > 160
        ):
            raise ValueConflict("Invalid FX approval")
        if (
            not self.rate.is_finite()
            or not 0 < self.rate < 10**14
            or self.rate.as_tuple().exponent < -10
        ):
            raise ValueConflict("Invalid FX rate")
        if self.quoted_at.utcoffset() is None or not timedelta(0) <= datetime.now(
            UTC
        ) - self.quoted_at < timedelta(minutes=15):
            raise ValueConflict("Expired or invalid FX quote")
        converted = amount * self.rate if source == "USD" else amount / self.rate
        return int(converted.to_integral_value(rounding=ROUND_HALF_UP))


def proportional(total: int, weights: list[int]) -> list[int]:
    """Largest remainder, with ties resolved by the caller's stable component order."""
    denominator = sum(weights)
    if not denominator or any(w < 0 for w in weights) or total < 0:
        raise ValueConflict("Invalid allocation")
    parts = [divmod(total * w, denominator) for w in weights]
    result = [part[0] for part in parts]
    ranking = sorted(range(len(parts)), key=lambda i: -parts[i][1])
    for i in ranking[: total - sum(result)]:
        result[i] += 1
    return result


@dataclass(frozen=True)
class Component:
    kind: str
    amount: int
    item_id: UUID | None = None


@dataclass(frozen=True)
class Tender:
    hold_id: UUID
    quote: Quote | None = None


async def settle(
    db: AsyncSession,
    *,
    owner_id: UUID,
    order_id: UUID,
    components: list[Component],
    tenders: list[Tender],
    payment_id: UUID | None = None,
):
    """Allocate the trusted, final checkout breakdown in the same transaction as payment.
    Supply tenders in customer-selected spending order. Never pass client-supplied prices.
    """
    from app.models.order import Order, OrderItem, PaymentStatus
    from app.models.payment import Payment, TransactionStatus

    order = await db.scalar(
        select(Order)
        .where(Order.id == order_id, Order.customer_id == owner_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if not order:
        raise ValueConflict("Order unavailable")
    if not tenders or len({t.hold_id for t in tenders}) != len(tenders):
        raise ValueConflict("Expected distinct holds")
    parts = sorted(components, key=lambda c: (str(c.item_id), c.kind))
    if len({(c.kind, c.item_id) for c in parts}) != len(parts):
        raise ValueConflict("Duplicate component")
    for part in parts:
        _amount(part.amount)
    previous = list(
        await db.scalars(
            select(ValueAllocation).where(ValueAllocation.order_id == order_id)
        )
    )
    if previous:
        captures = {
            r.id: (r.parent_id, r.key)
            for r in await db.scalars(
                select(ValueEntry).where(
                    ValueEntry.order_id == order_id, ValueEntry.operation == "capture"
                )
            )
        }
        if (
            set(captures.values())
            != {
                (t.hold_id, f"capture:{position}:{t.hold_id}")
                for position, t in enumerate(tenders)
            }
            or any(a.payment_id and a.payment_id != payment_id for a in previous)
            or bool(payment_id) != any(a.payment_id for a in previous)
        ):
            raise ValueConflict("Conflicting settlement")
        quotes = {
            t.hold_id: (
                (t.quote.rate, t.quote.approval, t.quote.quoted_at)
                if t.quote
                else (None, None, None)
            )
            for t in tenders
        }
        amounts = {}
        for allocation in previous:
            if allocation.capture_id:
                hold_id, _ = captures[allocation.capture_id]
                if quotes[hold_id] != (
                    allocation.fx_rate,
                    allocation.fx_approval,
                    allocation.quoted_at,
                ):
                    raise ValueConflict("Conflicting quote")
            component = (allocation.component, allocation.item_id)
            amounts[component] = amounts.get(component, 0) + allocation.checkout_amount
        if {(c.kind, c.item_id): c.amount for c in parts} != amounts:
            raise ValueConflict("Conflicting components")
        return previous
    if order.cancelled_at or order.payment_status not in (
        PaymentStatus.PENDING,
        PaymentStatus.FAILED,
    ):
        raise ValueConflict("Order already paid or unavailable")
    items = list(
        await db.scalars(
            select(OrderItem)
            .where(OrderItem.order_id == order_id)
            .order_by(OrderItem.id)
            .execution_options(populate_existing=True)
        )
    )
    prices = [int(item.subtotal * 100) for item in items]
    eligible = [
        price if not (item.variant_details or {}).get("sale_type") else 0
        for item, price in zip(items, prices, strict=True)
    ]
    discount = int(order.discount_amount * 100)
    if sum(prices) != order.subtotal * 100 or discount > sum(eligible):
        raise ValueConflict("Invalid order pricing")
    discounts = proportional(discount, eligible) if discount else [0] * len(items)
    shipping = int(order.shipping_cost * 100)
    weights = prices + [shipping]
    taxes = (
        proportional(int(order.tax_amount * 100), weights)
        if order.tax_amount
        else [0] * len(weights)
    )
    expected = {}
    for i, item in enumerate(items):
        expected["item", item.id] = prices[i] - discounts[i]
        expected["item_tax", item.id] = taxes[i]
    expected["delivery", None] = shipping
    expected["delivery_tax", None] = taxes[-1]
    if (
        any(amount < 0 for amount in expected.values())
        or sum(expected.values()) != order.total_amount * 100
    ):
        raise ValueConflict("Invalid order total")
    if {(c.kind, c.item_id): c.amount for c in parts} != {
        k: v for k, v in expected.items() if v
    }:
        raise ValueConflict("Components do not reconcile")
    reservations = [await db.get(ValueEntry, t.hold_id) for t in tenders]
    if any(
        not r or r.operation != "hold" or r.order_id != order_id for r in reservations
    ):
        raise ValueConflict("Invalid hold")
    values = {
        v: await _lock(db, v, owner_id)
        for v in sorted({r.value_id for r in reservations})
    }
    if (
        len(values) != len(tenders)
        or sum(v.kind == "gift" for v in values.values()) > 5
    ):
        raise ValueConflict("Duplicate instrument or gift card limit exceeded")
    closing = aliased(ValueEntry)
    open_holds = await db.scalars(
        select(ValueEntry.id)
        .outerjoin(closing, closing.parent_id == ValueEntry.id)
        .where(
            ValueEntry.order_id == order_id,
            ValueEntry.operation == "hold",
            closing.id.is_(None),
        )
    )
    if set(open_holds) != {t.hold_id for t in tenders}:
        raise ValueConflict("Settlement must include all open holds")
    remaining = [c.amount for c in parts]
    rows = []

    def allocate(credit, debit, currency, **source):
        _amount(credit)
        if credit > sum(remaining):
            raise ValueConflict("Overpayment")
        shares = proportional(credit, remaining)
        debits = proportional(debit, shares)
        for i, share in enumerate(shares):
            if share:
                remaining[i] -= share
                rows.append(
                    ValueAllocation(
                        order_id=order_id,
                        item_id=parts[i].item_id,
                        component=parts[i].kind,
                        currency=order.currency,
                        source_currency=currency,
                        source_amount=debits[i],
                        checkout_amount=share,
                        **source,
                    )
                )

    captures = []
    for tender, reservation in zip(tenders, reservations, strict=True):
        currency = values[reservation.value_id].currency
        quote = tender.quote
        if (currency != order.currency) != bool(quote):
            raise ValueConflict("FX quote required only for cross-currency settlement")
        credit = (
            quote.convert(reservation.amount, currency, order.currency)
            if quote
            else reservation.amount
        )
        capture_id = uuid4()
        captures.append((reservation, capture_id))
        allocate(
            credit,
            reservation.amount,
            currency,
            capture_id=capture_id,
            fx_rate=quote.rate if quote else None,
            fx_approval=quote.approval if quote else None,
            quoted_at=quote.quoted_at if quote else None,
        )
    # A completed charge may exist before the order's paid transition.
    payments = list(
        await db.scalars(
            select(Payment)
            .where(
                Payment.order_id == order_id,
                Payment.status.in_(
                    (TransactionStatus.COMPLETED, TransactionStatus.REFUNDED)
                ),
            )
            .execution_options(populate_existing=True)
        )
    )
    if [p.id for p in payments] != ([payment_id] if payment_id else []):
        raise ValueConflict("Unexpected external payment")
    if payment_id:
        payment = payments[0]
        if (
            not payment
            or payment.order_id != order_id
            or payment.currency != order.currency
            or payment.status != TransactionStatus.COMPLETED
            or payment.amount * 100 != sum(remaining)
        ):
            raise ValueConflict("Unverified or mismatched payment")
        allocate(sum(remaining), sum(remaining), order.currency, payment_id=payment_id)
    if sum(remaining):
        raise ValueConflict("Unfunded order")
    # A rejected second hold must roll back the first even if the caller catches the error.
    async with db.begin_nested():
        for position, (reservation, capture_id) in enumerate(captures):
            await _close(
                db,
                owner_id,
                reservation.id,
                f"capture:{position}:{reservation.id}",
                "capture",
                entry_id=capture_id,
            )
        db.add_all(rows)
        await db.flush()
    return rows


async def restore(db: AsyncSession, *, owner_id: UUID, allocation_id: UUID, key: str):
    """Restore one complete component share. A return calls this for its item and tax only."""
    allocation = await db.get(ValueAllocation, allocation_id)
    if not allocation or not allocation.capture_id:
        raise ValueConflict("Stored value allocation required")
    capture = await db.get(ValueEntry, allocation.capture_id)
    value = await _lock(db, capture.value_id, owner_id)
    fields = {
        "operation": "refund",
        "amount": allocation.source_amount,
        "order_id": allocation.order_id,
        "parent_id": capture.id,
        "allocation_id": allocation_id,
    }
    existing = await _replay(db, value.id, key, **fields)
    if existing:
        return existing
    if await db.scalar(
        select(ValueEntry.id).where(ValueEntry.allocation_id == allocation_id)
    ):
        raise ValueConflict("Already restored")
    if not allocation.source_amount:
        return None
    entry = await _append(db, value.id, key, **fields)
    if value.expires_at and value.expires_at <= datetime.now(UTC):
        await _append(
            db, value.id, f"expiry:{entry.id}", operation="expire", amount=entry.amount
        )
    return entry


async def liabilities(db: AsyncSession) -> dict[str, Balance]:
    result = await db.execute(
        select(StoredValue.currency, ValueEntry.operation, func.sum(ValueEntry.amount))
        .join(ValueEntry, ValueEntry.value_id == StoredValue.id)
        .group_by(StoredValue.currency, ValueEntry.operation)
    )
    totals = {"NGN": {}, "USD": {}}
    for currency, operation, amount in result:
        totals[currency][operation] = int(amount)
    return {currency: _balance(amounts) for currency, amounts in totals.items()}
