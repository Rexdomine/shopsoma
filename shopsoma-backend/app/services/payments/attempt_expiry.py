"""Close Paystack/Stripe checkouts that customers opened and walked away from.

A payment attempt reaches ``call_started`` when the customer is sent to the
provider. If they never pay, no webhook ever arrives, so the attempt used to
stay ``call_started`` for ever. The database inventory guard counts every
reservation linked to a ``call_started`` attempt as live, so each abandoned
checkout kept holding its stock indefinitely. That blocked stock writes for
the item (manual payments, and stock taken off for a later verified payment)
and blocked "Mark as paid" on the abandoned order itself.

This module expires those attempts once the database allows it:

- ``pending`` after its payment window (``expires_at``), in any cohort;
- ``call_started`` after its authorization deadline (window plus grace), for
  domestic_checkout_v1 attempts only. The legacy validator has no
  call_started -> expired transition, so legacy attempts in that state are left
  to the legacy reconciliation path instead of failing on every sweep.

It is the same rule the payment bridge already applies lazily before a retry.
A provider success that arrives after expiry is still handled by the bridge's
late-payment exception path, so no money is lost by expiring the attempt.
Reservations linked to an expired attempt are expired with them. A
reservation can outlive its attempt (hold times shortened between checkout and
payment); the sweep expires those once their own deadline passes, so a later
payment retry can replace them.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterable
from typing import NamedTuple

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import AsyncSessionLocal
from app.models.order import Order
from app.models.product import SizeStock
from app.models.stock_payment_persistence import (
    PaymentAttempt,
    PaymentAttemptReservation,
    StockReservation,
)

logger = logging.getLogger(__name__)

LAPSED_ATTEMPT_RESERVATION_REASON = "authorization_deadline_elapsed"
DOMESTIC_CHECKOUT_COHORT = "domestic_checkout_v1"


def _lapsed_condition(now):
    return or_(
        and_(PaymentAttempt.state == "pending", PaymentAttempt.expires_at <= now),
        and_(
            PaymentAttempt.state == "call_started",
            PaymentAttempt.workflow_cohort == DOMESTIC_CHECKOUT_COHORT,
            PaymentAttempt.authorization_deadline_at <= now,
        ),
    )


def _leftover_reservation_condition(now):
    """An active hold past its own deadline whose linked attempts are all expired.

    A hold whose size-stock row was deleted is left out: the database can no
    longer work out its locks, so writing it would fail on every sweep. It no
    longer counts against any stock, so leaving it active is harmless.
    """

    def linked_attempts():
        return (
            select(PaymentAttemptReservation.attempt_id)
            .join(PaymentAttempt, PaymentAttempt.id == PaymentAttemptReservation.attempt_id)
            .where(PaymentAttemptReservation.reservation_id == StockReservation.id)
        )

    return and_(
        StockReservation.state == "active",
        StockReservation.expires_at <= now,
        linked_attempts().where(PaymentAttempt.state == "expired").exists(),
        ~linked_attempts().where(PaymentAttempt.state != "expired").exists(),
        or_(
            StockReservation.size_stock_id.is_(None),
            select(SizeStock.id)
            .where(SizeStock.id == StockReservation.size_stock_id)
            .exists(),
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


class LapsedAttemptLockScope(NamedTuple):
    """What expiring a set of lapsed attempts will lock, read before locking it.

    ``attempts`` are the (order_id, attempt_id) pairs to expire. ``order_ids``
    and ``subjects`` are every order and stock subject the coordinator hook
    claims when those attempts and their reservations are written, so a caller
    can claim them all up front in canonical order.
    """

    attempts: list[tuple[uuid.UUID, uuid.UUID]]
    order_ids: list[uuid.UUID]
    subjects: set[tuple[str, uuid.UUID]]


_RESERVATION_SUBJECT_COLUMNS = (
    ("product", StockReservation.product_id),
    ("product_variant", StockReservation.variant_id),
    ("size_stock", StockReservation.size_stock_id),
)


async def lapsed_attempt_lock_scope(
    session: AsyncSession,
    *,
    order_ids: Iterable[uuid.UUID] = (),
    subjects: Iterable[tuple[str, uuid.UUID]] = (),
    limit: int = 50,
) -> LapsedAttemptLockScope:
    """Lapsed attempts on these orders or holding stock on these subjects.

    Returns them with everything expiring them would lock. The hook expands an
    attempt into every reservation linked to it, so a checkout that held another
    item as well claims that item too. Those links are fixed when the attempt
    is created, so this snapshot stays complete for the attempts it names.
    """
    found = [
        *await _lapsed_attempt_ids(
            session, order_ids=order_ids, subjects=None, limit=limit
        ),
        *await _lapsed_attempt_ids(
            session, order_ids=None, subjects=subjects, limit=limit
        ),
    ]
    attempts = list(dict.fromkeys(found))
    order_ids = list(dict.fromkeys(order_id for order_id, _ in attempts))
    held: set[tuple[str, uuid.UUID]] = set()
    if attempts:
        rows = await session.execute(
            select(*(column for _, column in _RESERVATION_SUBJECT_COLUMNS))
            .join(
                PaymentAttemptReservation,
                PaymentAttemptReservation.reservation_id == StockReservation.id,
            )
            .where(
                PaymentAttemptReservation.attempt_id.in_(
                    [attempt_id for _, attempt_id in attempts]
                )
            )
        )
        for row in rows:
            for (kind, _), subject_id in zip(_RESERVATION_SUBJECT_COLUMNS, row):
                if subject_id is not None:
                    held.add((kind, subject_id))
    return LapsedAttemptLockScope(attempts=attempts, order_ids=order_ids, subjects=held)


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


async def _leftover_reservation_ids(
    session: AsyncSession, *, limit: int
) -> list[tuple[uuid.UUID, uuid.UUID]]:
    rows = await session.execute(
        select(StockReservation.order_id, StockReservation.id)
        .where(_leftover_reservation_condition(func.clock_timestamp()))
        .order_by(StockReservation.order_id, StockReservation.id)
        .limit(limit)
    )
    return [(row.order_id, row.id) for row in rows]


async def _expire_leftover_reservation(
    session: AsyncSession, *, order_id: uuid.UUID, reservation_id: uuid.UUID
) -> bool:
    """Expire one hold that outlived its expired attempt. True if it changed."""
    if (
        await session.scalar(
            select(Order.id)
            .where(Order.id == order_id)
            .with_for_update(skip_locked=True)
        )
        is None
    ):
        return False  # another transaction is working on this order; leave it
    reservation = await session.scalar(
        select(StockReservation)
        .where(
            StockReservation.id == reservation_id,
            _leftover_reservation_condition(func.clock_timestamp()),
        )
        .with_for_update()
    )
    if reservation is None:
        return False  # replaced, consumed or released meanwhile
    reservation.state = "expired"
    reservation.terminal_reason = LAPSED_ATTEMPT_RESERVATION_REASON
    reservation.row_version += 1
    await session.flush()
    logger.info(
        "Expired stock hold %s on order %s that outlived its expired checkout",
        reservation_id,
        order_id,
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


async def expire_lapsed_attempts(
    session: AsyncSession,
    attempts: Iterable[tuple[uuid.UUID, uuid.UUID]],
    *,
    skip_locked: bool = False,
) -> int:
    """Expire exactly these (order_id, attempt_id) pairs if they are still lapsed.

    Use it with :func:`lapsed_attempt_lock_scope` after claiming that scope, so
    nothing outside the claimed set is locked. Flushes, never commits.
    """
    expired = 0
    for order_id, attempt_id in attempts:
        if await _expire_one(
            session, order_id=order_id, attempt_id=attempt_id, skip_locked=skip_locked
        ):
            expired += 1
    return expired


async def expire_lapsed_payment_attempts_once(
    *, session_factory=AsyncSessionLocal, limit: int = 100
) -> dict[str, int]:
    """One scheduled sweep: each attempt or hold in its own short transaction.

    ``expired`` counts attempts closed; ``released`` counts holds that had
    outlived an already expired attempt and were expired on their own.
    """
    counts = {"expired": 0, "released": 0, "skipped": 0, "failed": 0}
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

    async with session_factory() as session:
        leftovers = await _leftover_reservation_ids(session, limit=limit)
        await session.rollback()
    for order_id, reservation_id in leftovers:
        async with session_factory() as session:
            try:
                changed = await _expire_leftover_reservation(
                    session, order_id=order_id, reservation_id=reservation_id
                )
                await session.commit()
            except Exception:  # one bad row must not stop the sweep
                await session.rollback()
                logger.exception("Could not expire stock hold %s", reservation_id)
                counts["failed"] += 1
                continue
        counts["released" if changed else "skipped"] += 1
    return counts


__all__ = [
    "DOMESTIC_CHECKOUT_COHORT",
    "LAPSED_ATTEMPT_RESERVATION_REASON",
    "LapsedAttemptLockScope",
    "expire_lapsed_attempts",
    "expire_lapsed_payment_attempts",
    "expire_lapsed_payment_attempts_once",
    "lapsed_attempt_lock_scope",
]
