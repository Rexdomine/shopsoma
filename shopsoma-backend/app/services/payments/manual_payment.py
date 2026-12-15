"""Admin-recorded payments taken outside Paystack (e.g. direct bank transfer).

The payment bridge only marks an order PAID after a provider verifies it. Some
customers pay ShopSoma directly, so an admin needs a way to record that money
arrived and release the order to vendors exactly as a verified payment would.

Safety rules kept here:
- the amount must equal the order total, so a partial transfer cannot release goods;
- an order with an open provider checkout is refused (the database also blocks it);
  a checkout past its deadline is closed first, so an abandoned one cannot block it;
- a transfer reference can be used once, so one transfer cannot pay two orders;
- stock-managed items must still be available, so the order is not oversold;
- every manual payment is written to the audit log with the admin who recorded it.

Stock: the database only lets a verified provider attempt *consume* a
reservation, so a manual payment instead releases the order's own reservations
and takes the stock off directly. The exact deductions are kept in the audit
log entry, which is what a later cancellation reads to put the stock back.
Only domestic_checkout_v1 orders need this: legacy orders already took their
stock when they were placed, and made-to-order items have no stock count.
"""

from __future__ import annotations

import asyncio
import random
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Optional
from zoneinfo import ZoneInfo

from sqlalchemy import and_, func, or_, select, tuple_, update
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.audit_log import AuditLog
from app.models.order import FulfillmentStatus, Order, OrderItem, PaymentStatus
from app.models.product import Product, ProductVariant, SizeStock
from app.models.stock_payment_persistence import (
    PaymentAttempt,
    PaymentAttemptReservation,
    StockReservation,
    coordinate_catalog_write,
)
from app.services.payments.attempt_expiry import (
    DOMESTIC_CHECKOUT_COHORT,
    expire_lapsed_attempts,
    expire_lapsed_payment_attempts,
    lapsed_attempt_lock_scope,
)
from app.services.checkout.reservations import (
    _lock_and_available,
    release_active_order_reservations,
)
from app.services.promo_code_service import record_order_promo_redemption

MANUAL_PAYMENT_AUDIT_ACTION = "order_manual_payment_recorded"
MANUAL_STOCK_RESTORED_AUDIT_ACTION = "order_manual_payment_stock_restored"
MANUAL_PAYMENT_METHODS = ("bank_transfer", "card_outside_paystack", "cash", "other")
OPEN_PROVIDER_ATTEMPT_STATES = ("pending", "call_started", "abandoned_unknown")
_CENT = Decimal("0.01")
ENFORCED_STOCK_COHORT = "domestic_checkout_v1"
RESERVATION_RELEASE_REASON = "manual_payment_recorded"
# How many times the route runs Mark as paid when the stock write failed for a
# reason a fresh transaction can clear (see ManualPaymentError.retryable).
MANUAL_PAYMENT_TRIES = 3
# Seconds to wait before a retry, so the lock that caused it has time to clear.
MANUAL_PAYMENT_RETRY_PAUSE = (0.1, 0.3)
# Postgres errors a fresh transaction can clear: deadlock, serialization
# failure, lock not available.
TRANSIENT_SQLSTATES = frozenset({"40P01", "40001", "55P03"})
# The stock triggers' refusal when holds still count against the stock.
STOCK_BELOW_HOLDS_MESSAGE = "inventory cannot be reduced below active reservations"
# Partial unique index that stops one transfer reference paying two orders.
MANUAL_REFERENCE_INDEX = "uq_audit_logs_manual_payment_reference"
LAGOS_TZ = ZoneInfo("Africa/Lagos")
_STOCK_COLUMNS = {
    "product": (Product, Product.total_stock),
    "product_variant": (ProductVariant, ProductVariant.stock),
    "size_stock": (SizeStock, SizeStock.stock),
}


class ManualPaymentError(Exception):
    """Business-rule failure safe to show to an admin.

    ``retryable`` marks a failure that a fresh transaction may not hit: the
    caller rolls back and runs the whole thing again.
    """

    def __init__(
        self, status_code: int, code: str, message: str, *, retryable: bool = False
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.retryable = retryable


@dataclass(frozen=True, slots=True)
class ManualPaymentResult:
    order: Order
    stock_deducted: list[str]
    stock_items_to_adjust: list[str]
    deductions: list[dict]


async def retry_pause(attempt: int) -> None:
    """Wait a little before retry ``attempt + 1``, longer after each try."""
    low, high = MANUAL_PAYMENT_RETRY_PAUSE
    await asyncio.sleep(random.uniform(low, high) * attempt)


def _sqlstate(exc: DBAPIError) -> Optional[str]:
    """The Postgres error code behind a driver error, if it has one."""
    orig = getattr(exc, "orig", None)
    for source in (orig, getattr(orig, "__cause__", None)):
        for attr in ("sqlstate", "pgcode"):
            code = getattr(source, attr, None)
            if isinstance(code, str) and code:
                return code
    return None


def _is_stock_below_holds(exc: DBAPIError) -> bool:
    return STOCK_BELOW_HOLDS_MESSAGE in str(getattr(exc, "orig", exc))


def normalize_reference(reference: str) -> str:
    """Trim and collapse whitespace; references are compared case-insensitively."""
    return " ".join((reference or "").split())


def _to_money(value: object) -> Decimal:
    try:
        return Decimal(str(value)).quantize(_CENT)
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise ManualPaymentError(400, "invalid_amount", "Amount is not a valid number.") from exc


def _status_value(value: object) -> str:
    return str(getattr(value, "value", value) or "").lower()


async def _own_active_claim(
    session: AsyncSession, *, order_id: uuid.UUID, item: OrderItem
) -> int:
    """Quantity this order itself still holds on the subject (counted as a claim)."""
    claimed = await session.scalar(
        select(func.coalesce(func.sum(StockReservation.quantity), 0)).where(
            StockReservation.order_id == order_id,
            StockReservation.order_item_id == item.id,
            StockReservation.state == "active",
            StockReservation.expires_at > func.clock_timestamp(),
        )
    )
    return int(claimed or 0)


def _attempt_closes_at(attempt: PaymentAttempt) -> Optional[datetime]:
    """When the database lets this provider attempt be expired."""
    if attempt.state == "pending":
        return attempt.expires_at
    if attempt.state == "call_started":
        return attempt.authorization_deadline_at
    return None


def _format_lagos_time(value: datetime) -> str:
    local = value.astimezone(LAGOS_TZ)
    hour = local.strftime("%I").lstrip("0") or "12"
    return f"{hour}:{local:%M} {local:%p} on {local.day} {local:%b} (Lagos time)"


def _open_attempt_error(attempt: PaymentAttempt) -> ManualPaymentError:
    if attempt.state == "abandoned_unknown":
        return ManualPaymentError(
            409,
            "payment_unconfirmed",
            "Paystack has not yet confirmed whether the customer's card payment for "
            "this order went through. Check the order in the Paystack dashboard "
            "before recording another payment.",
        )
    if (
        attempt.state == "call_started"
        and attempt.workflow_cohort != DOMESTIC_CHECKOUT_COHORT
    ):
        # The legacy checkout flow has no automatic close for a started call.
        return ManualPaymentError(
            409,
            "payment_unconfirmed",
            "The customer's Paystack checkout for this order was never finished, and "
            "checkouts on older orders can't be closed automatically. Check the order "
            "in the Paystack dashboard before recording another payment.",
        )
    closes_at = _attempt_closes_at(attempt)
    when = (
        f" It closes at {_format_lagos_time(closes_at)}; try again after that."
        if closes_at is not None
        else " Try again once it has closed."
    )
    return ManualPaymentError(
        409,
        "payment_in_progress",
        "The customer still has an open Paystack checkout for this order." + when,
    )


def _ids(subjects: set[tuple[str, uuid.UUID]], kind: str) -> list[uuid.UUID]:
    return sorted(
        (subject_id for subject_kind, subject_id in subjects if subject_kind == kind),
        key=str,
    )


async def _claim_stock_coordinator(
    session: AsyncSession,
    *,
    order_ids: list[uuid.UUID],
    subjects: set[tuple[str, uuid.UUID]],
) -> None:
    """Claim the stock/payment coordinator for these orders and items up front.

    Expiring a checkout claims the coordinator for every item it held, and
    taking stock off claims it again after locking the stock row. Claiming the
    whole set here, before either, keeps the order the same as catalog
    moderation uses (coordinator first, then stock rows), so two admins marking
    orders for the same item paid wait for each other instead of deadlocking.
    Raises ValueError when a subject is no longer in the catalog.
    """
    await coordinate_catalog_write(
        session,
        order_ids=order_ids,
        product_ids=_ids(subjects, "product"),
        product_variant_ids=_ids(subjects, "product_variant"),
        size_stock_ids=_ids(subjects, "size_stock"),
        lock_only=True,
    )


def _item_label(item: OrderItem) -> str:
    return f"{item.product_title} x{item.quantity}"


def _out_of_stock(item: OrderItem, available: int) -> ManualPaymentError:
    return ManualPaymentError(
        409,
        "out_of_stock",
        f"{item.product_title} no longer has enough stock "
        f"({max(available, 0)} available, {item.quantity} ordered).",
    )


async def _deduct_stock(
    session: AsyncSession,
    order: Order,
    items: list[OrderItem],
    *,
    unclaimed_lapsed: bool = False,
    unconfirmed_orders: Optional[list[str]] = None,
) -> list[dict]:
    """Release this order's own holds and take its stock off directly.

    Returns one deduction record per item: what a cancellation needs to undo it.
    The order_items rows are deliberately not written here: a completed
    domestic checkout's items are bound to their reservation coverage.
    ``unclaimed_lapsed`` says another checkout on these items has lapsed but
    was not closed here; if the database then refuses the write, that hold is
    the likely cause and a fresh try will close it first. ``unconfirmed_orders``
    names other orders whose card checkout Paystack never confirmed and which
    still hold these items; no retry clears those, so the admin is told.
    """
    if not items:
        return []
    try:
        await release_active_order_reservations(
            session, order=order, terminal_reason=RESERVATION_RELEASE_REASON
        )
        await coordinate_catalog_write(
            session,
            order_ids=[order.id],
            product_ids=[
                item.inventory_subject_id
                for item in items
                if item.inventory_subject_kind == "product"
            ],
            product_variant_ids=[
                item.inventory_subject_id
                for item in items
                if item.inventory_subject_kind == "product_variant"
            ],
            size_stock_ids=[
                item.inventory_subject_id
                for item in items
                if item.inventory_subject_kind == "size_stock"
            ],
        )
        deductions: list[dict] = []
        for item in items:
            available = await _lock_and_available(session, item)
            if available < item.quantity:
                raise _out_of_stock(item, available)
            model, column = _STOCK_COLUMNS[item.inventory_subject_kind]
            await session.execute(
                update(model)
                .where(model.id == item.inventory_subject_id)
                .values({column.key: column - item.quantity})
                .execution_options(synchronize_session=False)
            )
            deductions.append(
                {
                    "order_item_id": str(item.id),
                    "subject_kind": item.inventory_subject_kind,
                    "subject_id": str(item.inventory_subject_id),
                    "quantity": int(item.quantity),
                    "label": _item_label(item),
                }
            )
    except DBAPIError as exc:
        raise _stock_write_error(
            exc,
            unclaimed_lapsed=unclaimed_lapsed,
            unconfirmed_orders=unconfirmed_orders or [],
        ) from exc
    return deductions


def _stock_write_error(
    exc: DBAPIError, *, unclaimed_lapsed: bool, unconfirmed_orders: list[str]
) -> ManualPaymentError:
    """Turn a refused stock write into an admin-facing error.

    Only two causes are worth a fresh try: a lock conflict the database broke
    (deadlock and the like), and a hold from a checkout that lapsed while this
    ran. Anything else would fail the same way again.
    """
    if _sqlstate(exc) in TRANSIENT_SQLSTATES:
        return ManualPaymentError(
            409,
            "stock_update_refused",
            "Another update to these items got in the way, so the payment was not "
            "recorded. Try again.",
            retryable=True,
        )
    below_holds = _is_stock_below_holds(exc)
    if below_holds and unclaimed_lapsed:
        return ManualPaymentError(
            409,
            "stock_update_refused",
            "Stock could not be taken off for this order, so the payment was not "
            "recorded. Check the items' stock and try again.",
            retryable=True,
        )
    if below_holds and unconfirmed_orders:
        orders = ", ".join(unconfirmed_orders)
        return ManualPaymentError(
            409,
            "stock_held_by_unconfirmed_checkout",
            f"A card checkout that Paystack never confirmed is still holding this "
            f"stock (order {orders}). Check that order in the Paystack dashboard "
            f"and settle it before recording this payment.",
        )
    return ManualPaymentError(
        409,
        "stock_update_refused",
        "Stock could not be taken off for this order, so the payment was not "
        "recorded. Check the items' stock and try again.",
    )


async def _unconfirmed_checkout_orders(
    session: AsyncSession,
    *,
    order_id: uuid.UUID,
    subjects: set[tuple[str, uuid.UUID]],
) -> list[str]:
    """Other orders whose unconfirmed card checkout still holds these items.

    The database counts a hold bound to an ``abandoned_unknown`` attempt, or to
    a legacy ``call_started`` one, however old it is, and nothing here can close
    those: only a definite answer from Paystack settles them. A plain read.
    """
    if not subjects:
        return []
    rows = await session.scalars(
        select(Order.order_number)
        .join(StockReservation, StockReservation.order_id == Order.id)
        .join(
            PaymentAttemptReservation,
            PaymentAttemptReservation.reservation_id == StockReservation.id,
        )
        .join(PaymentAttempt, PaymentAttempt.id == PaymentAttemptReservation.attempt_id)
        .where(
            Order.id != order_id,
            StockReservation.state == "active",
            tuple_(
                StockReservation.inventory_subject_kind,
                StockReservation.inventory_subject_id,
            ).in_(sorted(subjects, key=lambda pair: (pair[0], str(pair[1])))),
            or_(
                PaymentAttempt.state == "abandoned_unknown",
                and_(
                    PaymentAttempt.state == "call_started",
                    PaymentAttempt.workflow_cohort.is_distinct_from(DOMESTIC_CHECKOUT_COHORT),
                ),
            ),
        )
        .distinct()
        .order_by(Order.order_number)
        .limit(5)
    )
    return [str(number) for number in rows]


async def manual_stock_to_restore(session: AsyncSession, order_id: uuid.UUID) -> list[dict]:
    """Stock a manual payment took off for this order and nobody has put back yet."""
    restored = await session.scalar(
        select(AuditLog.id)
        .where(
            AuditLog.entity_id == order_id,
            AuditLog.action == MANUAL_STOCK_RESTORED_AUDIT_ACTION,
        )
        .limit(1)
    )
    if restored is not None:
        return []
    recorded = await session.scalar(
        select(AuditLog.new_values)
        .where(
            AuditLog.entity_id == order_id,
            AuditLog.action == MANUAL_PAYMENT_AUDIT_ACTION,
        )
        .order_by(AuditLog.created_at.desc())
        .limit(1)
    )
    return list((recorded or {}).get("stock_deductions") or [])


def record_manual_stock_restored(
    session: AsyncSession, *, order_id: uuid.UUID, deductions: list[dict], actor_id=None
) -> None:
    """Mark the manual payment's deductions as put back, so it happens once."""
    session.add(
        AuditLog(
            user_id=actor_id,
            action=MANUAL_STOCK_RESTORED_AUDIT_ACTION,
            entity_type="order",
            entity_id=order_id,
            new_values={"stock_restored": deductions},
        )
    )


async def record_manual_payment(
    session: AsyncSession,
    *,
    order_id: uuid.UUID,
    admin_id: uuid.UUID,
    method: str,
    amount: object,
    reference: str,
    note: Optional[str] = None,
) -> ManualPaymentResult:
    """Mark an unpaid order PAID from an admin-confirmed outside payment.

    Flushes but does not commit; the caller commits and sends notifications.
    """
    if method not in MANUAL_PAYMENT_METHODS:
        raise ManualPaymentError(400, "invalid_method", "Choose how the customer paid.")
    clean_reference = normalize_reference(reference)
    if not clean_reference:
        raise ManualPaymentError(
            400, "reference_required", "Enter the transfer or receipt reference."
        )
    clean_note = (note or "").strip() or None

    order = await session.scalar(
        select(Order)
        .options(selectinload(Order.items))
        .where(Order.id == order_id)
        .with_for_update()
    )
    if order is None:
        raise ManualPaymentError(404, "order_not_found", "Order not found.")

    payment_status = _status_value(order.payment_status)
    if payment_status == "paid":
        raise ManualPaymentError(409, "already_paid", "This order is already paid.")
    if payment_status == "refunded":
        raise ManualPaymentError(409, "refunded", "This order has been refunded.")
    if _status_value(order.fulfillment_status) == FulfillmentStatus.CANCELLED.value:
        raise ManualPaymentError(409, "cancelled", "This order is cancelled.")

    expected = _to_money(order.total_amount)
    received = _to_money(amount)
    currency = (order.currency or "NGN").upper()
    if received != expected:
        raise ManualPaymentError(
            400,
            "amount_mismatch",
            f"Amount must equal the order total of {currency} {expected:,.2f}.",
        )

    stock_items = [
        item
        for item in order.items
        if item.inventory_policy == "stock_managed"
        and item.inventory_subject_kind
        and item.inventory_subject_id
    ]
    stock_subjects = {
        (item.inventory_subject_kind, item.inventory_subject_id) for item in stock_items
    }
    # Lock order: this order's row, then the coordinator for everything the
    # checkout closes below can touch (this order, the other orders whose
    # lapsed checkouts hold the same items, and every item those checkouts
    # held), and only then any expiry or stock row lock. Nothing outside this
    # claimed set is expired in this transaction.
    scope = await lapsed_attempt_lock_scope(
        session, order_ids=[order.id], subjects=stock_subjects, limit=200
    )
    other_attempts = [pair for pair in scope.attempts if pair[0] != order.id]
    other_order_ids = [order_id for order_id in scope.order_ids if order_id != order.id]
    claimed_other_checkouts = True
    try:
        await _claim_stock_coordinator(
            session,
            order_ids=[order.id, *other_order_ids],
            subjects=stock_subjects | scope.subjects,
        )
    except ValueError:
        # Another checkout held an item that has since left the catalog. Claim
        # just this order and leave the other checkouts for the sweep. A retry
        # would hit the same missing item, so a refused stock write is final.
        other_attempts = []
        claimed_other_checkouts = False
        try:
            await _claim_stock_coordinator(
                session, order_ids=[order.id], subjects=stock_subjects
            )
        except ValueError as exc:
            raise ManualPaymentError(
                409,
                "stock_update_refused",
                "One of this order's items is no longer in the catalog, so its "
                "stock can't be checked. Check the order's items and adjust stock "
                "by hand.",
            ) from exc

    # A checkout the customer abandoned must not block the order for ever.
    await expire_lapsed_payment_attempts(session, order_ids=[order.id])
    open_attempt = await session.scalar(
        select(PaymentAttempt)
        .where(
            PaymentAttempt.order_id == order.id,
            PaymentAttempt.state.in_(OPEN_PROVIDER_ATTEMPT_STATES),
        )
        .order_by(PaymentAttempt.created_at.desc())
        .limit(1)
    )
    if open_attempt is not None:
        raise _open_attempt_error(open_attempt)

    duplicate = await session.scalar(
        select(AuditLog.entity_id)
        .where(
            AuditLog.action == MANUAL_PAYMENT_AUDIT_ACTION,
            func.lower(AuditLog.new_values["reference"].astext)
            == clean_reference.lower(),
        )
        .limit(1)
    )
    if duplicate is not None:
        raise ManualPaymentError(
            409,
            "duplicate_reference",
            "This reference was already used to pay another order.",
        )

    # Other customers' abandoned checkouts on the same items still hold stock
    # in the database's eyes until they are expired; close the lapsed ones
    # found above so the stock write below is not refused. Orders locked
    # elsewhere are left, and so is a checkout that lapsed after the snapshot;
    # if its hold then blocks the stock write, the route tries again.
    await expire_lapsed_attempts(session, other_attempts, skip_locked=True)

    enforced = order.workflow_cohort == ENFORCED_STOCK_COHORT
    to_deduct: list[OrderItem] = []
    stock_items_to_adjust: list[str] = []
    for item in sorted(order.items, key=lambda row: str(row.id)):
        if item.inventory_policy != "stock_managed":
            continue
        available = await _lock_and_available(session, item)
        available += await _own_active_claim(session, order_id=order.id, item=item)
        if available < item.quantity:
            raise _out_of_stock(item, available)
        if not enforced:
            continue  # legacy checkout already took the stock when the order was placed
        if item.inventory_subject_kind in _STOCK_COLUMNS:
            to_deduct.append(item)
        else:
            stock_items_to_adjust.append(_item_label(item))

    unclaimed_lapsed = False
    unconfirmed_orders: list[str] = []
    if to_deduct:
        deduct_subjects = {
            (item.inventory_subject_kind, item.inventory_subject_id)
            for item in to_deduct
        }
        # A checkout on these items can lapse after the scope was read. Its
        # hold still counts in the database until it is expired, and its order
        # can't be claimed now without breaking lock order, so only note it.
        if claimed_other_checkouts:
            remaining = await lapsed_attempt_lock_scope(
                session, subjects=deduct_subjects, limit=2
            )
            unclaimed_lapsed = any(
                order_id != order.id for order_id, _ in remaining.attempts
            )
        unconfirmed_orders = await _unconfirmed_checkout_orders(
            session, order_id=order.id, subjects=deduct_subjects
        )
    deductions = await _deduct_stock(
        session,
        order,
        to_deduct,
        unclaimed_lapsed=unclaimed_lapsed,
        unconfirmed_orders=unconfirmed_orders,
    )
    stock_deducted = [entry["label"] for entry in deductions]

    recorded_at = datetime.now(timezone.utc)
    order.payment_status = PaymentStatus.PAID
    await record_order_promo_redemption(session, order)

    method_label = method.replace("_", " ")
    line = (
        f"[{recorded_at.isoformat()}] Manual payment recorded: {method_label}, "
        f"{currency} {expected:,.2f}, ref {clean_reference}"
        + (f". {clean_note}" if clean_note else "")
        + (f". Stock taken off: {', '.join(stock_deducted)}" if stock_deducted else "")
        + (
            f". Adjust stock by hand: {', '.join(stock_items_to_adjust)}"
            if stock_items_to_adjust
            else ""
        )
    )
    order.admin_notes = f"{order.admin_notes}\n\n{line}" if order.admin_notes else line

    session.add(
        AuditLog(
            user_id=admin_id,
            action=MANUAL_PAYMENT_AUDIT_ACTION,
            entity_type="order",
            entity_id=order.id,
            old_values={"payment_status": payment_status.upper()},
            new_values={
                "payment_status": PaymentStatus.PAID.value,
                "method": method,
                "amount": str(expected),
                "currency": currency,
                "reference": clean_reference,
                "note": clean_note,
                "stock_deducted": stock_deducted,
                "stock_deductions": deductions,
                "stock_not_deducted": stock_items_to_adjust,
            },
        )
    )
    try:
        await session.flush()
    except IntegrityError as exc:
        # Two admins entered the same reference at the same moment; the unique
        # index lets only the first one through.
        if MANUAL_REFERENCE_INDEX in str(exc.orig):
            raise ManualPaymentError(
                409,
                "duplicate_reference",
                "This reference was already used to pay another order.",
            ) from exc
        raise
    return ManualPaymentResult(
        order=order,
        stock_deducted=stock_deducted,
        stock_items_to_adjust=stock_items_to_adjust,
        deductions=deductions,
    )
