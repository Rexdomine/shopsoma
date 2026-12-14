"""Lapsed checkout cleanup for older (legacy) checkouts.

The legacy payment-attempt validator allows pending -> expired once the
payment window has passed, but has no call_started -> expired transition.
The cleanup must expire what it may and leave the rest alone, rather than
failing on the same row every five minutes or making Mark as paid error out.
"""

from contextlib import asynccontextmanager
import importlib.util
from pathlib import Path
import uuid

import pytest
from sqlalchemy import text


def _load(filename: str, module_name: str):
    spec = importlib.util.spec_from_file_location(
        module_name, Path(__file__).with_name(filename)
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


persistence = _load("test_stock_payment_persistence.py", "expiry_cohort_persistence")
manual = _load("test_admin_manual_payment.py", "expiry_cohort_manual")


async def _legacy_checkout(db_session, vendor_user, customer_user, *, started: bool):
    """A legacy (pre-bridge) attempt with one linked hold, opened two days ago."""
    from app.models.stock_payment_persistence import PaymentAttemptReservation

    graph, intent, quote, option, selection, sku = await persistence._checkout_subject(
        db_session, vendor_user, customer_user
    )
    customer_id = customer_user["user"].id
    reservation = persistence._reservation(
        graph, intent, quote, option, selection, customer_id, sku
    )
    db_session.add(reservation)
    await db_session.flush()
    attempt = persistence._payment_attempt(
        graph, intent, quote, option, selection, customer_id
    )
    db_session.add(attempt)
    await db_session.flush()
    db_session.add(
        PaymentAttemptReservation(attempt_id=attempt.id, reservation_id=reservation.id)
    )
    await db_session.flush()
    await db_session.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))
    await db_session.execute(text("SET CONSTRAINTS ALL DEFERRED"))
    if started:
        await db_session.execute(
            text(
                "UPDATE payment_attempts SET state='call_started', "
                "lease_token=:token, row_version=2 WHERE id=:id"
            ),
            {"token": uuid.uuid4(), "id": attempt.id},
        )
    await db_session.commit()
    order_id = graph["order"].id
    await manual._age_checkout(db_session, order_id)
    assert attempt.workflow_cohort is None  # legacy cohort
    return order_id, attempt.id, reservation.id


async def _attempt_state(db_session, attempt_id):
    return await db_session.scalar(
        text("SELECT state FROM payment_attempts WHERE id=:id"), {"id": attempt_id}
    )


async def _reservation_state(db_session, reservation_id):
    return await db_session.scalar(
        text("SELECT state FROM stock_reservations WHERE id=:id"),
        {"id": reservation_id},
    )


def _same_session(db_session):
    @asynccontextmanager
    async def factory():
        yield db_session

    return factory


@pytest.mark.asyncio
async def test_sweep_leaves_a_started_legacy_checkout_alone(
    db_session, vendor_user, customer_user
):
    from app.services.payments.attempt_expiry import (
        expire_lapsed_payment_attempts,
        expire_lapsed_payment_attempts_once,
    )

    order_id, attempt_id, reservation_id = await _legacy_checkout(
        db_session, vendor_user, customer_user, started=True
    )

    counts = await expire_lapsed_payment_attempts_once(
        session_factory=_same_session(db_session)
    )
    assert counts == {"expired": 0, "released": 0, "skipped": 0, "failed": 0}
    # Mark as paid's order-level call must not raise either.
    assert await expire_lapsed_payment_attempts(db_session, order_ids=[order_id]) == 0
    await db_session.rollback()

    assert await _attempt_state(db_session, attempt_id) == "call_started"
    assert await _reservation_state(db_session, reservation_id) == "active"


@pytest.mark.asyncio
async def test_sweep_expires_a_pending_legacy_checkout(
    db_session, vendor_user, customer_user
):
    from app.services.payments.attempt_expiry import expire_lapsed_payment_attempts_once

    _, attempt_id, reservation_id = await _legacy_checkout(
        db_session, vendor_user, customer_user, started=False
    )

    counts = await expire_lapsed_payment_attempts_once(
        session_factory=_same_session(db_session)
    )

    assert counts["expired"] == 1 and counts["failed"] == 0
    assert await _attempt_state(db_session, attempt_id) == "expired"
    assert await _reservation_state(db_session, reservation_id) == "expired"


def test_mark_paid_explains_a_started_legacy_checkout():
    from types import SimpleNamespace

    from app.services.payments.manual_payment import _open_attempt_error

    error = _open_attempt_error(
        SimpleNamespace(
            state="call_started",
            workflow_cohort=None,
            expires_at=None,
            authorization_deadline_at=None,
        )
    )

    assert error.status_code == 409
    assert error.code == "payment_unconfirmed"
    assert "Paystack dashboard" in error.message
    assert "try again after" not in error.message
