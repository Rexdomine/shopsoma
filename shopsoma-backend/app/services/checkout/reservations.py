"""Atomic checkout reservation coverage from frozen order-item truth."""

from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP
import json
import re
import uuid


from fastapi import HTTPException
from sqlalchemy import func, or_, select, text, tuple_
from sqlalchemy.orm import selectinload

from app.models.checkout_shipping_estimate import (
    CheckoutShippingEstimate,
    CheckoutShippingEstimateOption,
    CheckoutShippingEstimateSelection,
    OrderInventoryCoverage,
)
from app.models.order import FulfillmentStatus, Order, PaymentStatus
from app.models.product import Product, ProductVariant, SizeStock
from app.models.stock_payment_persistence import (
    PaymentAttempt,
    PaymentAttemptReservation,
    StockReservation,
)
from app.services.checkout.hold_settings import get_checkout_hold_settings
from app.services.checkout.estimates import (
    _estimate_request_fingerprint,
    _planned_ship_date,
    dhl_subject_snapshot,
    order_snapshot,
    _prepayment_parcel_snapshot,
    reload_checkout_order,
)

_CENT = Decimal("0.01")


def _conflict(code: str, message: str, **extra) -> HTTPException:
    """Build a 409 conflict with a stable machine-readable code alongside message."""
    return HTTPException(status_code=409, detail={"code": code, "message": message, **extra})
_EFFECTIVE_CLAIM_SQL = text(
    """
    SELECT COALESCE(sum(sr.quantity),0)
    FROM stock_reservations sr
    WHERE sr.inventory_subject_kind=:kind AND sr.inventory_subject_id=:subject_id
      AND sr.state='active'
      AND (
        sr.expires_at > clock_timestamp()
        OR EXISTS (
          SELECT 1 FROM payment_attempt_reservations par
          JOIN payment_attempts pa ON pa.id=par.attempt_id
          WHERE par.reservation_id=sr.id
            AND (
              (
                pa.state IN ('call_started','abandoned_unknown')
                AND pa.authorization_deadline_at>=clock_timestamp()
              )
              OR (pa.state='verified' AND pa.authorization_deadline_at>=clock_timestamp())
            )
        )
      )
    """
)


def _coordinator_keys(
    order: Order, reservations: list[tuple[object, uuid.UUID]], existing_ids
):
    keys = {("order", order.id)}
    for item, reservation_id in reservations:
        keys.add(("reservation", reservation_id))
        keys.add(("product", item.inventory_source_product_id))
        if item.inventory_subject_kind == "product_variant":
            keys.add(("product_variant", item.inventory_subject_id))
        elif item.inventory_subject_kind == "size_stock":
            keys.add(("size_stock", item.inventory_subject_id))
            variation_id = (item.variant_details or {}).get("variation_id")
            if variation_id:
                keys.add(("variation", uuid.UUID(str(variation_id))))
    keys.update(("reservation", value) for value in existing_ids)
    return [
        {"subject_kind": kind, "subject_id": str(subject_id)}
        for kind, subject_id in keys
    ]


async def _lock_and_available(db, item) -> int:
    if item.inventory_subject_kind == "product":
        physical = await db.scalar(
            select(Product.total_stock)
            .where(Product.id == item.inventory_subject_id)
            .with_for_update()
        )
    elif item.inventory_subject_kind == "product_variant":
        physical = await db.scalar(
            select(ProductVariant.stock)
            .where(ProductVariant.id == item.inventory_subject_id)
            .with_for_update()
        )
    else:
        physical = await db.scalar(
            select(SizeStock.stock)
            .where(SizeStock.id == item.inventory_subject_id)
            .with_for_update()
        )
    if physical is None:
        product_id = getattr(item, "inventory_source_product_id", None) or getattr(
            item, "product_id", None
        )
        raise _conflict(
            "inventory_subject_unavailable",
            "inventory subject unavailable",
            product_id=str(product_id) if product_id is not None else None,
            subject_kind=item.inventory_subject_kind,
            subject_id=str(item.inventory_subject_id),
        )
    claimed = await db.scalar(
        _EFFECTIVE_CLAIM_SQL,
        {"kind": item.inventory_subject_kind, "subject_id": item.inventory_subject_id},
    )
    return int(physical) - int(claimed or 0)


async def release_active_order_reservations(
    db, *, order: Order, terminal_reason: str = "checkout_cancelled"
) -> None:
    """Release an enforced checkout's logical stock claims without restoring stock."""
    reservation_ids = list(
        await db.scalars(
            select(StockReservation.id)
            .where(
                StockReservation.order_id == order.id,
                StockReservation.state == "active",
            )
            .order_by(StockReservation.id)
        )
    )
    if not reservation_ids:
        return

    items_by_id = {item.id: item for item in order.items}
    reservations = list(
        await db.scalars(
            select(StockReservation)
            .where(StockReservation.id.in_(reservation_ids))
            .order_by(StockReservation.id)
        )
    )
    reservation_pairs = [
        (items_by_id[reservation.order_item_id], reservation.id)
        for reservation in reservations
    ]
    await db.execute(
        text("SELECT coordinate_stock_payment_write(CAST(:keys AS jsonb))"),
        {"keys": json.dumps(_coordinator_keys(order, reservation_pairs, []))},
    )
    locked_reservations = list(
        await db.scalars(
            select(StockReservation)
            .where(StockReservation.id.in_(reservation_ids))
            .order_by(StockReservation.id)
            .with_for_update()
        )
    )
    for reservation in locked_reservations:
        if reservation.state == "active":
            reservation.state = "released"
            reservation.terminal_reason = terminal_reason
            reservation.row_version += 1
    await db.flush()


_ACTIVE_OR_SETTLED_ATTEMPT_STATES = (
    "pending",
    "call_started",
    "abandoned_unknown",
    "verified",
)


async def get_blocking_reserved_quantities(
    db,
    subjects: set[tuple[str, uuid.UUID]],
) -> dict[tuple[str, uuid.UUID], int]:
    """Return active non-reclaimable reservation totals keyed by (subject_kind, subject_id)."""
    if not subjects or not hasattr(db, "execute"):
        return {}

    subject_list = list(subjects)
    has_active_attempt = (
        select(PaymentAttempt.id)
        .where(
            PaymentAttempt.order_id == StockReservation.order_id,
            PaymentAttempt.state.in_(_ACTIVE_OR_SETTLED_ATTEMPT_STATES),
        )
        .exists()
    )
    has_authorized_attempt = (
        select(PaymentAttemptReservation.attempt_id)
        .join(
            PaymentAttempt,
            PaymentAttempt.id == PaymentAttemptReservation.attempt_id,
        )
        .where(
            PaymentAttemptReservation.reservation_id == StockReservation.id,
            PaymentAttempt.state.in_(("call_started", "abandoned_unknown", "verified")),
            PaymentAttempt.authorization_deadline_at >= text("clock_timestamp()"),
        )
        .exists()
    )
    stmt = (
        select(
            StockReservation.inventory_subject_kind,
            StockReservation.inventory_subject_id,
            func.coalesce(func.sum(StockReservation.quantity), 0),
        )
        .join(Order, Order.id == StockReservation.order_id)
        .where(
            tuple_(
                StockReservation.inventory_subject_kind,
                StockReservation.inventory_subject_id,
            ).in_(subject_list),
            StockReservation.state == "active",
            or_(
                StockReservation.expires_at > text("clock_timestamp()"),
                has_authorized_attempt,
            ),
            or_(
                StockReservation.workflow_cohort != "domestic_checkout_v1",
                Order.payment_status == PaymentStatus.PAID,
                has_active_attempt,
            ),
        )
        .group_by(
            StockReservation.inventory_subject_kind,
            StockReservation.inventory_subject_id,
        )
    )
    rows = (await db.execute(stmt)).all()
    return {(kind, subject_id): int(qty or 0) for kind, subject_id, qty in rows}


async def reclaim_unattempted_reservations_for_subject(
    db, item, *, current_order_id: uuid.UUID
) -> int:
    """Release active pre-payment reservations from abandoned checkouts that never started a payment attempt."""
    if not hasattr(db, "execute"):
        return 0
    candidate_order_ids = (
        (
            await db.execute(
                select(Order.id)
                .join(StockReservation, StockReservation.order_id == Order.id)
                .where(
                    StockReservation.inventory_subject_kind
                    == item.inventory_subject_kind,
                    StockReservation.inventory_subject_id == item.inventory_subject_id,
                    StockReservation.state == "active",
                    StockReservation.workflow_cohort == "domestic_checkout_v1",
                    StockReservation.order_id != current_order_id,
                    Order.payment_status != PaymentStatus.PAID,
                    ~select(PaymentAttempt.id)
                    .where(
                        PaymentAttempt.order_id == Order.id,
                        PaymentAttempt.state.in_(_ACTIVE_OR_SETTLED_ATTEMPT_STATES),
                    )
                    .exists(),
                )
                .group_by(Order.id, Order.created_at)
                .order_by(Order.created_at.asc(), Order.id.asc())
            )
        )
        .scalars()
        .all()
    )

    reclaimed = 0
    for abandoned_order_id in candidate_order_ids:
        abandoned_order = (
            await db.execute(
                select(Order)
                .options(selectinload(Order.items))
                .where(Order.id == abandoned_order_id)
                .with_for_update()
            )
        ).scalar_one_or_none()
        if (
            abandoned_order is None
            or abandoned_order.payment_status == PaymentStatus.PAID
        ):
            continue
        has_attempt = (
            await db.execute(
                select(PaymentAttempt.id)
                .where(
                    PaymentAttempt.order_id == abandoned_order.id,
                    PaymentAttempt.state.in_(_ACTIVE_OR_SETTLED_ATTEMPT_STATES),
                )
                .limit(1)
            )
        ).scalar_one_or_none()
        if has_attempt is not None:
            continue
        await release_active_order_reservations(db, order=abandoned_order)
        if abandoned_order.fulfillment_status != FulfillmentStatus.CANCELLED:
            database_now = await db.scalar(select(text("clock_timestamp()")))
            abandoned_order.fulfillment_status = FulfillmentStatus.CANCELLED
            abandoned_order.cancelled_at = database_now
            abandoned_order.cancellation_reason = (
                "Superseded by a newer checkout before payment initialization"
            )
            await db.flush()
        reclaimed += 1
        if await _lock_and_available(db, item) >= item.quantity:
            break
    return reclaimed


async def select_estimate_option(
    db,
    *,
    order: Order,
    estimate_id,
    option_id,
    actor_type: str,
    actor_id: str,
    idempotency_key: str,
):
    existing = (
        await db.execute(
            select(CheckoutShippingEstimateSelection).where(
                CheckoutShippingEstimateSelection.customer_id == order.customer_id,
                CheckoutShippingEstimateSelection.source_command
                == "select_checkout_estimate",
                CheckoutShippingEstimateSelection.idempotency_key == idempotency_key,
            )
        )
    ).scalar_one_or_none()
    if existing:
        if existing.estimate_id != estimate_id or existing.option_id != option_id:
            raise HTTPException(status_code=409, detail="idempotency conflict")
        return existing
    if order.checkout_prerequisites_completed_at is not None:
        raise HTTPException(
            status_code=409, detail="checkout prerequisites already completed"
        )
    if order.fulfillment_status == FulfillmentStatus.CANCELLED:
        raise HTTPException(
            status_code=409, detail="cancelled order cannot select checkout estimate"
        )

    estimate = await db.get(CheckoutShippingEstimate, estimate_id)
    option = await db.get(CheckoutShippingEstimateOption, option_id)
    destination_hash, snapshot_hash = order_snapshot(order)
    subject_snapshot_hash = (
        await dhl_subject_snapshot(
            db, order, planned_ship_date=_planned_ship_date(), for_update=True
        )
        if estimate and estimate.source_kind == "sandbox_normalized"
        else None
    )
    parcel_snapshot_hash = (
        await _prepayment_parcel_snapshot(db, order)
        if estimate and estimate.source_kind == "sandbox_normalized"
        else None
    )
    if (
        not estimate
        or not option
        or estimate.order_id != order.id
        or option.estimate_id != estimate.id
        or estimate.destination_snapshot_hash != destination_hash
        or estimate.order_snapshot_hash != snapshot_hash
        or (
            estimate.source_kind == "sandbox_normalized"
            and estimate.request_fingerprint
            != _estimate_request_fingerprint(
                order.id, snapshot_hash, parcel_snapshot_hash, subject_snapshot_hash
            )
        )
    ):
        raise _conflict("stale_estimate", "stale checkout estimate")

    stock_items = [
        item for item in order.items if item.inventory_policy == "stock_managed"
    ]
    reservation_pairs = [(item, uuid.uuid4()) for item in stock_items]
    subjects = {
        (item.inventory_subject_kind, item.inventory_subject_id) for item in stock_items
    }
    existing_claim_ids = (
        (
            await db.execute(
                select(StockReservation.id).where(
                    StockReservation.state == "active",
                    tuple_(
                        StockReservation.inventory_subject_kind,
                        StockReservation.inventory_subject_id,
                    ).in_(subjects),
                )
            )
        )
        .scalars()
        .all()
        if subjects
        else []
    )
    await db.execute(
        text("SELECT coordinate_stock_payment_write(CAST(:keys AS jsonb))"),
        {
            "keys": json.dumps(
                _coordinator_keys(order, reservation_pairs, existing_claim_ids)
            )
        },
    )

    required = {}
    subject_examples = {}
    for item in stock_items:
        key = (item.inventory_subject_kind, item.inventory_subject_id)
        required[key] = required.get(key, 0) + item.quantity
        subject_examples.setdefault(key, item)
    for key, required_quantity in required.items():
        if await _lock_and_available(db, subject_examples[key]) < required_quantity:
            await reclaim_unattempted_reservations_for_subject(
                db,
                subject_examples[key],
                current_order_id=order.id,
            )
            available = await _lock_and_available(db, subject_examples[key])
            if available < required_quantity:
                product_id = getattr(
                    subject_examples[key], "inventory_source_product_id", None
                ) or getattr(subject_examples[key], "product_id", None)
                raise _conflict(
                    "insufficient_stock",
                    "insufficient stock",
                    product_id=str(product_id) if product_id is not None else None,
                    subject_kind=key[0],
                    subject_id=str(key[1]),
                    requested_quantity=required_quantity,
                    available_stock=max(0, available),
                )

    # Coordinator and inventory locks can wait. Re-read immutable quote truth
    # under lock and sample the database clock only after the final lock.
    estimate = (
        await db.execute(
            select(CheckoutShippingEstimate)
            .where(CheckoutShippingEstimate.id == estimate_id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    option = (
        await db.execute(
            select(CheckoutShippingEstimateOption)
            .where(CheckoutShippingEstimateOption.id == option_id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    # Every potentially waiting lock is now held. Discard ORM relationship
    # cache state, reload authoritative rows, and validate the locked snapshot.
    order = await reload_checkout_order(db, order)
    destination_hash, snapshot_hash = order_snapshot(order)
    database_now = await db.scalar(select(text("clock_timestamp()")))
    if order.payment_status == PaymentStatus.PAID:
        raise HTTPException(status_code=409, detail="paid order cannot select checkout estimate")
    if order.fulfillment_status == FulfillmentStatus.CANCELLED:
        raise HTTPException(status_code=409, detail="cancelled order cannot select checkout estimate")
    if (
        not estimate
        or not option
        or estimate.order_id != order.id
        or option.estimate_id != estimate.id
    ):
        raise _conflict("expired_estimate", "expired checkout estimate")
    if (
        estimate.destination_snapshot_hash != destination_hash
        or estimate.order_snapshot_hash != snapshot_hash
    ):
        raise _conflict("stale_estimate", "stale checkout estimate")
    if estimate.source_kind == "sandbox_normalized":
        parcel_snapshot_hash = await _prepayment_parcel_snapshot(
            db, order, for_update=True
        )
        if estimate.request_fingerprint != _estimate_request_fingerprint(
            order.id,
            snapshot_hash,
            parcel_snapshot_hash,
            # The hub is part of the provider subject and must remain locked
            # through the final fingerprint check.
            await dhl_subject_snapshot(db, order, for_update=True),
        ):
            raise _conflict("stale_estimate", "stale checkout estimate")
    if estimate.expires_at <= database_now:
        raise _conflict("expired_estimate", "expired checkout estimate")

    selection = CheckoutShippingEstimateSelection(
        estimate_id=estimate.id,
        option_id=option.id,
        order_id=order.id,
        customer_id=order.customer_id,
        selected_by_actor_type=actor_type,
        selected_by_actor_id=actor_id,
        shipping_amount=option.amount,
        currency=option.currency,
        source_command="select_checkout_estimate",
        idempotency_key=idempotency_key,
        selected_at=database_now,
    )
    db.add(selection)
    await db.flush()

    shipping = Decimal(option.amount).quantize(_CENT, rounding=ROUND_HALF_UP)
    tax = ((Decimal(order.subtotal) + shipping) * Decimal("0.075")).quantize(
        _CENT, rounding=ROUND_HALF_UP
    )
    total = (
        Decimal(order.subtotal) + shipping + tax - Decimal(order.discount_amount)
    ).quantize(_CENT, rounding=ROUND_HALF_UP)
    order.shipping_cost = shipping
    order.tax_amount = tax
    order.total_amount = total
    order.checkout_estimate_selection_id = selection.id
    order.checkout_prerequisites_completed_at = database_now
    opt_meta = getattr(option, "provider_metadata", None) or {}
    opt_provider = opt_meta.get("provider") if isinstance(opt_meta, dict) else None
    if opt_provider == "dhl" or (not opt_provider and getattr(estimate, "source_kind", None) == "sandbox_normalized"):
        order.delivery_provider = "dhl"
        eta_raw = opt_meta.get("estimated_delivery_date") if isinstance(opt_meta, dict) else None
        if isinstance(eta_raw, str) and eta_raw:
            try:
                order.estimated_delivery_date = date.fromisoformat(eta_raw)
            except ValueError:
                pass
        elif getattr(option, "max_delivery_days", None):
            order.estimated_delivery_date = (
                database_now.date() + timedelta(days=int(option.max_delivery_days))
            )
    elif opt_provider == "shipbubble" or (not opt_provider and getattr(estimate, "source_kind", None) == "shipbubble_live"):
        order.delivery_provider = "shipbubble"
        eta_raw = opt_meta.get("delivery_eta") if isinstance(opt_meta, dict) else None
        if isinstance(eta_raw, str) and eta_raw:
            match = re.search(r"(\d+)", eta_raw)
            if match:
                days = int(match.group(1))
                order.estimated_delivery_date = database_now.date() + timedelta(days=days)
    elif opt_provider == "manual" or getattr(option, "source_rate_id", None) is not None or getattr(estimate, "source_kind", None) == "static_domestic_rate":
        order.delivery_provider = "manual"
        if getattr(option, "max_delivery_days", None):
            order.estimated_delivery_date = (
                database_now.date() + timedelta(days=int(option.max_delivery_days))
            )
    # M2 freezes payment truth as soon as a reservation exists. Persist totals
    # first; deferred completion validation requires full coverage at commit.
    await db.flush()


    hold_settings = await get_checkout_hold_settings(db)
    reservation_ttl_seconds = hold_settings.reservation_ttl_minutes * 60
    expiry = database_now + timedelta(seconds=reservation_ttl_seconds)
    creation_txid = await db.scalar(select(text("txid_current()")))
    for item, reservation_id in reservation_pairs:
        reservation = StockReservation(
            id=reservation_id,
            order_id=order.id,
            order_item_id=item.id,
            customer_id=order.customer_id,
            workflow_cohort=order.workflow_cohort,
            checkout_estimate_selection_id=selection.id,
            inventory_subject_kind=item.inventory_subject_kind,
            inventory_subject_id=item.inventory_subject_id,
            product_id=item.inventory_source_product_id,
            variant_id=(
                item.inventory_subject_id
                if item.inventory_subject_kind == "product_variant"
                else None
            ),
            size_stock_id=(
                item.inventory_subject_id
                if item.inventory_subject_kind == "size_stock"
                else None
            ),
            quantity=item.quantity,
            unit_price=Decimal(item.unit_price).quantize(_CENT, rounding=ROUND_HALF_UP),
            line_amount=Decimal(item.subtotal).quantize(_CENT, rounding=ROUND_HALF_UP),
            currency=item.currency,
            ttl_seconds=reservation_ttl_seconds,
            expires_at=expiry,
            state="active",
            source_command="select_checkout_estimate",
            idempotency_key=f"{idempotency_key}:{item.id}",
            creation_txid=creation_txid,
        )
        db.add(reservation)
        await db.flush()
        db.add(
            OrderInventoryCoverage(
                order_item_id=item.id,
                order_id=order.id,
                checkout_estimate_selection_id=selection.id,
                inventory_policy=item.inventory_policy,
                reservation_id=reservation.id,
            )
        )
    for item in order.items:
        if item.inventory_policy == "made_to_order":
            db.add(
                OrderInventoryCoverage(
                    order_item_id=item.id,
                    order_id=order.id,
                    checkout_estimate_selection_id=selection.id,
                    inventory_policy=item.inventory_policy,
                    reservation_id=None,
                )
            )

    await db.flush()
    return selection


# Imported late in the module-level expression above to keep SQLAlchemy tuple
# construction adjacent to the only query that needs it.
from sqlalchemy import tuple_  # noqa: E402
