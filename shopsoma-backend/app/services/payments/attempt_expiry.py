"""Close Paystack/Stripe checkouts that customers opened and walked away from.

A payment attempt reaches ``call_started`` when the customer is sent to the
provider. If they never pay, no webhook ever arrives, so the attempt used to
stay ``call_started`` for ever. The database inventory guard counts every
reservation linked to a ``call_started`` attempt as live, so each abandoned
checkout kept holding its stock indefinitely. That blocked stock writes for
the item (manual payments, and stock taken off for a later verified payment)
and blocked "Mark as paid" on the abandoned order itself.

This module expires those attempts once the database allows it:

- ``pending`` after its payment window (``expires_at``);
- ``call_started`` after its authorization deadline (window plus grace).

It is the same rule the payment bridge already applies lazily before a retry.
A provider success that arrives after expiry is still handled by the bridge's
late-payment exception path, so no money is lost by expiring the attempt.
Reservations linked to an expired attempt are expired with them.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterable

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import AsyncSessionLocal
from app.models.order import Order
from app.models.stock_payment_persistence import (
    PaymentAttempt,
    PaymentAttemptReservation,
    StockReservation,
)

logger = logging.getLogger(__name__)

LAPSED_ATTEMPT_RESERVATION_REASON = "authorization_deadline_elapsed"


def _lapsed_condition(now):
    return or_(
        and_(PaymentAttempt.state == "pending", PaymentAttempt.expires_at <= now),
        and_(
            PaymentAttempt.state == "call_started",
            PaymentAttempt.authorization_deadline_at <= now,
        ),
    )


async def _lapsed_attempt_ids(
    session: AsyncSession,
    *,
    order_ids: Iterable[uuid.UUID] | None,
    subjects: Iterable[tuple[str, uuid.UUID]] | None,
    limit: int,
) -> list[tuple[uuid.UUID, uuid.UUID]]:
    now = func.clock_timestamp()
    statement = select(PaymentAttempt.order_id, PaymentAttempt.id).where(
        _lapsed_condition(now)
    )
    if order_ids is not None:
        order_ids = list(order_ids)
        if not order_ids:
            return []
        statement = statement.where(PaymentAttempt.order_id.in_(order_ids))
    if subjects is not None:
        subjects = list(subjects)
        if not subjects:
            return []
        holds_subject = (
            select(PaymentAttemptReservation.attempt_id)
            .join(
                StockReservation,
                StockReservation.id == PaymentAttemptReservation.reservation_id,
            )
            .where(
                PaymentAttemptReservation.attempt_id == PaymentAttempt.id,
                StockReservation.state == "active",
                or_(
                    *(
                        and_(
                            StockReservation.inventory_subject_kind == kind,
                            StockReservation.inventory_subject_id == subject_id,
                        )
                        for kind, subject_id in subjects
                    )
                ),
            )
            .exists()
        )
        statement = statement.where(holds_subject)
    rows = await session.execute(
        statement.order_by(PaymentAttempt.order_id, PaymentAttempt.id).limit(limit)
    )
    return [(row.order_id, row.id) for row in rows]


async def _expire_one(
    session: AsyncSession,
    *,
    order_id: uuid.UUID,
    attempt_id: uuid.UUID,
    skip_locked: bool,
) -> bool:
    """Expire one lapsed attempt and its reservations. Returns True if it changed."""
    # Same lock order as the payment bridge: order, then attempt, then reservations.
    order_lock = select(Order.id).where(Order.id == order_id)
    order_lock = (
        order_lock.with_for_update(skip_locked=True)
        if skip_locked
        else order_lock.with_for_update()
    )
    if await session.scalar(order_lock) is None:
        return False  # another transaction is working on this order; leave it
    now = func.clock_timestamp()
    attempt = await session.scalar(
        select(PaymentAttempt)
        .where(PaymentAttempt.id == attempt_id, _lapsed_condition(now))
        .with_for_update()
    )
    if attempt is None:
        return False  # resolved meanwhile (paid, failed, or already expired)

    previous_state = attempt.state
    # The database trigger stamps terminal_at and clears the lease.
    attempt.state = "expired"
    attempt.row_version += 1
    await session.flush()

    reservations = list(
        await session.scalars(
            select(StockReservation)
            .join(
                PaymentAttemptReservation,
                PaymentAttemptReservation.reservation_id == StockReservation.id,
            )
            .where(
                PaymentAttemptReservation.attempt_id == attempt_id,
                StockReservation.state == "active",
                StockReservation.expires_at <= now,
            )
            .order_by(StockReservation.id)
            .with_for_update()
        )
    )
    for reservation in reservations:
        reservation.state = "expired"
        reservation.terminal_reason = LAPSED_ATTEMPT_RESERVATION_REASON
        reservation.row_version += 1
    await session.flush()
    logger.info(
        "Expired lapsed payment attempt %s (%s) on order %s; released %d stock hold(s)",
        attempt_id,
        previous_state,
        order_id,
        len(reservations),
    )
    return True


async def expire_lapsed_payment_attempts(
    session: AsyncSession,
    *,
    order_ids: Iterable[uuid.UUID] | None = None,
    subjects: Iterable[tuple[str, uuid.UUID]] | None = None,
    limit: int = 50,
    skip_locked: bool = False,
) -> int:
    """Expire lapsed attempts in the caller's transaction. Flushes, never commits.

    ``order_ids`` limits it to those orders; ``subjects`` to attempts holding
    stock on those (inventory_subject_kind, inventory_subject_id) pairs.
    ``skip_locked`` leaves orders another transaction has locked untouched,
    which callers acting on a different order should use.
    """
    expired = 0
    for order_id, attempt_id in await _lapsed_attempt_ids(
        session, order_ids=order_ids, subjects=subjects, limit=limit
    ):
        if await _expire_one(
            session, order_id=order_id, attempt_id=attempt_id, skip_locked=skip_locked
        ):
            expired += 1
    return expired


async def expire_lapsed_payment_attempts_once(
    *, session_factory=AsyncSessionLocal, limit: int = 100
) -> dict[str, int]:
    """One scheduled sweep: each attempt in its own short transaction."""
    counts = {"expired": 0, "skipped": 0, "failed": 0}
    async with session_factory() as session:
        candidates = await _lapsed_attempt_ids(
            session, order_ids=None, subjects=None, limit=limit
        )
        await session.rollback()
    for order_id, attempt_id in candidates:
        async with session_factory() as session:
            try:
                changed = await _expire_one(
                    session, order_id=order_id, attempt_id=attempt_id, skip_locked=True
                )
                await session.commit()
            except Exception:  # one bad row must not stop the sweep
                await session.rollback()
                logger.exception("Could not expire payment attempt %s", attempt_id)
                counts["failed"] += 1
                continue
        counts["expired" if changed else "skipped"] += 1
    return counts


__all__ = [
    "LAPSED_ATTEMPT_RESERVATION_REASON",
    "expire_lapsed_payment_attempts",
    "expire_lapsed_payment_attempts_once",
]
