"""Admin order management API endpoints"""
from fastapi import APIRouter, Depends, Query, HTTPException, status
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func, and_, or_, desc, exists
from sqlalchemy.orm import selectinload
from typing import Optional, List
from uuid import UUID
from datetime import datetime, date, timedelta, timezone
from decimal import Decimal
import logging
import csv
import io
import math

from app.api.dependencies import get_db, get_current_admin
from app.core.config import Settings, settings
from app.models.user import User
from app.models.order import Order, OrderItem, PaymentStatus, FulfillmentStatus
from app.models.vendor import Vendor
from app.models.address import Address
from app.models.vendor_pickup import VendorPickup, PickupStatus, OrderType
from app.models.product import Product
from app.models.payment import Payment
from app.models.setting import Setting
from app.models.package_custody import HubPackage, CustodyEvent
from app.services.orders.fulfillment_sync import (
    resolve_effective_item_fulfillment_status,
    sync_vendor_items_and_pickups_for_order_status,
)
from app.services.orders.made_to_order_readiness import (
    ReadinessError,
    ensure_admin_pickup_update_allowed,
    get_production_tracking,
    is_made_to_order_item,
    is_picked_up,
    pickups_by_order_item,
    readiness_fields,
    select_item_pickup,
)

logger = logging.getLogger(__name__)
from app.services.order_notification_service import OrderNotificationService
from app.services.websocket_manager import get_connection_manager
from app.schemas.admin_order import (
    OrderListItem,
    OrderDetail,
    OrderStats,
    PaginatedOrders,
    OrderStatusUpdate,
    ManualPaymentRecord,
    ShippingInfoUpdate,
    PickupStatusUpdate,
    BulkStatusUpdate,
    RefundRequest,
    CancelOrderRequest,
    CustomerInfo,
    VendorInfo,
    AddressInfo,
    OrderItemDetail,
    PickupInfo,
    ReadyPackageInfo,
    ShadowQuoteResult,
    DHLBookingRequest,
    DHLBookingResult,
    DHLBookingReconciliationRequest,
    DHLHandoffRequest,
    DHLHandoffResult,
    DHLParcelMeasurementRequest,
    DHLPickupRequest,
    DHLPickupResult,
    DHLTrackingRefreshRequest,
    DHLTrackingRefreshResult,
)
from app.services.admin_shadow_quote import (
    run_admin_shadow_quote,
    ShadowQuoteConflictError,
    ShadowQuoteError,
)
from app.services.dhl.operations import load_dhl_operations
from app.services.dhl.shipments import (
    BookingCommand,
    BookingReconciliationCommand,
    HandoffCommand,
    PickupRequestCommand,
    TrackingRefreshCommand,
    ShipmentPhase4ConflictError,
    ShipmentPhase4Error,
    ShipmentPhase4ReconciliationRequiredError,
    ShipmentPhase4UnavailableError,
    book_outbound_shipment,
    ensure_order_cancellation_allowed,
    ensure_order_manual_dhl_status_write_allowed,
    get_shipment_label,
    reconcile_unknown_booking_outcome,
    record_collection_handoff,
    refresh_tracking,
    request_hub_pickup,
)

router = APIRouter(prefix="/admin/orders", tags=["Admin Orders"])


def get_app_settings() -> Settings:
    return settings


async def _broadcast_order_update(order: Order) -> None:
    try:
        ws_manager = get_connection_manager()
        broadcast_data = {
            "status": order.status.value if hasattr(order, 'status') else None,
            "fulfillment_status": order.fulfillment_status.value,
            "payment_status": order.payment_status.value,
            "delivery_provider": order.delivery_provider,
            "tracking_number": order.tracking_number,
            "estimated_delivery_date": order.estimated_delivery_date.isoformat() if order.estimated_delivery_date else None,
            "delivered_at": order.delivered_at.isoformat() if order.delivered_at else None,
            "cancelled_at": order.cancelled_at.isoformat() if order.cancelled_at else None,
            "updated_at": order.updated_at.isoformat(),
        }
        logger.info(
            "[WebSocket] Broadcasting order update for %s to %s connection(s)",
            order.id,
            ws_manager.get_connection_count(str(order.id)),
        )
        await ws_manager.send_order_update(order_id=str(order.id), data=broadcast_data)
    except Exception:
        logger.exception("[WebSocket] Failed to broadcast update for order %s", order.id)


async def _notify_order_status_change(
    db: AsyncSession,
    *,
    order: Order,
    old_status: FulfillmentStatus | None,
) -> None:
    if old_status is None or old_status == order.fulfillment_status:
        return
    notification_service = OrderNotificationService(db)
    try:
        pickup_details = None
        if order.fulfillment_status == FulfillmentStatus.PICKUP_SCHEDULED:
            pickup_query = select(VendorPickup).where(VendorPickup.order_id == order.id)
            pickup_result = await db.execute(pickup_query)
            pickups = pickup_result.scalars().all()
            if pickups:
                pickup_details = {}
                p = pickups[0]
                if p.scheduled_pickup_date:
                    pickup_details["scheduled_pickup_date"] = p.scheduled_pickup_date
                if p.pickup_window_start and p.pickup_window_end:
                    pickup_details["pickup_window_start"] = p.pickup_window_start
                    pickup_details["pickup_window_end"] = p.pickup_window_end
                if p.courier_name:
                    pickup_details["courier_name"] = p.courier_name
        await notification_service.notify_status_change(
            order=order,
            new_status=order.fulfillment_status,
            pickup_details=pickup_details,
        )
    except Exception:
        logger.exception("Failed to send notifications for order %s", order.id)

    # Shipping partners (DHL, ShipBubble) report delivery through this helper.
    # It only runs on a real status change, so admins get one email per order.
    if order.fulfillment_status == FulfillmentStatus.DELIVERED:
        # Read the id first: a rollback inside the send expires the order, and
        # reloading it here would fail in async code.
        order_id = order.id
        try:
            await notification_service.notify_admins_order_delivered(order)
        except Exception:
            logger.exception("Failed to send admin delivered email for order %s", order_id)


# ============================================================================
# HELPER FUNCTIONS
# ============================================================================

def build_customer_info(customer: User) -> CustomerInfo:
    """Build customer info from user"""
    try:
        # Parse full_name into first_name and last_name
        full_name_parts = (customer.full_name or "").split(" ", 1)
        first_name = full_name_parts[0] if len(full_name_parts) > 0 else None
        last_name = full_name_parts[1] if len(full_name_parts) > 1 else None

        return CustomerInfo(
            id=customer.id,
            first_name=first_name,
            last_name=last_name,
            email=customer.email,
            phone=customer.phone_number,  # User model has phone_number, not phone
        )
    except AttributeError as e:
        # Log detailed error for debugging
        raise ValueError(f"Error building customer info for user {customer.id}: Missing attribute {str(e)}") from e


def build_vendor_info(vendor: Vendor) -> VendorInfo:
    """Build vendor info"""
    try:
        # Get email from vendor.user relationship (if loaded)
        contact_email = None
        if hasattr(vendor, 'user') and vendor.user:
            contact_email = vendor.user.email

        return VendorInfo(
            id=vendor.id,
            business_name=vendor.business_name,
            contact_email=contact_email,
            contact_phone=vendor.business_phone,  # Vendor model has business_phone, not contact_phone
        )
    except AttributeError as e:
        # Log detailed error for debugging
        raise ValueError(f"Error building vendor info for vendor {vendor.id}: Missing attribute {str(e)}") from e


def build_address_info(address: Address) -> AddressInfo:
    """Build address info"""
    try:
        # Combine address_line1 and address_line2 into street_address
        street_address = address.address_line1
        if address.address_line2:
            street_address = f"{address.address_line1}, {address.address_line2}"

        return AddressInfo(
            id=address.id,
            full_name=address.full_name,
            phone=address.phone_number,  # Address model has phone_number, not phone
            street_address=street_address,  # Combine address_line1 and address_line2
            address_line1=address.address_line1,
            address_line2=address.address_line2,
            house_number=address.house_number,
            city=address.city,
            state=address.state,
            country=address.country,
            postal_code=address.postal_code or "",  # Handle nullable postal_code
        )
    except AttributeError as e:
        # Log detailed error for debugging
        raise ValueError(f"Error building address info for address {address.id}: Missing attribute {str(e)}") from e


def resolve_order_currency(order: Order) -> str:
    """Prefer the latest payment currency for admin display, then fall back to the order row."""
    payments = list(getattr(order, "payments", []) or [])
    if payments:
        latest_payment = max(
            payments,
            key=lambda payment: payment.created_at or datetime.min,
        )
        if latest_payment.currency:
            return latest_payment.currency.upper()

    return (getattr(order, "currency", None) or "NGN").upper()


def _normalize_currency(currency: Optional[str]) -> str:
    normalized = (currency or "NGN").upper()
    return normalized if normalized in {"NGN", "USD"} else "NGN"


async def _get_usd_to_ngn_rate(db: AsyncSession) -> Decimal:
    result = await db.execute(
        select(Setting).where(Setting.key == "exchange_rate_usd_to_ngn")
    )
    rate_setting = result.scalar_one_or_none()
    if not rate_setting:
        return Decimal("833")

    try:
        return Decimal(str(rate_setting.value))
    except (ArithmeticError, ValueError, TypeError):
        return Decimal("833")


def _convert_currency(amount: Decimal, from_currency: str, to_currency: str, usd_to_ngn_rate: Decimal) -> Decimal:
    source = _normalize_currency(from_currency)
    target = _normalize_currency(to_currency)

    if source == target:
        return amount
    if source == "USD" and target == "NGN":
        return (amount * usd_to_ngn_rate).quantize(Decimal("0.01"))
    if source == "NGN" and target == "USD":
        return (amount / usd_to_ngn_rate).quantize(Decimal("0.01"))
    return amount


def _should_use_product_currency_for_legacy_item(item: OrderItem, display_currency: str) -> bool:
    product = getattr(item, "product", None)
    if not product or not getattr(product, "currency", None):
        return False

    product_currency = _normalize_currency(product.currency)
    item_currency = _normalize_currency(getattr(item, "currency", None) or display_currency)
    if product_currency == display_currency or item_currency != display_currency:
        return False

    product_base_price = getattr(product, "base_price", None)
    if product_base_price is None:
        return False

    item_unit_price = Decimal(str(item.unit_price or "0"))
    item_subtotal = Decimal(str(item.subtotal or "0"))
    expected_subtotal = (Decimal(str(product_base_price)) * Decimal(item.quantity or 0)).quantize(Decimal("0.01"))

    return (
        item_unit_price.quantize(Decimal("0.01")) == Decimal(str(product_base_price)).quantize(Decimal("0.01"))
        or item_subtotal.quantize(Decimal("0.01")) == expected_subtotal
    )


def _resolve_admin_item_amounts(item: OrderItem, display_currency: str, usd_to_ngn_rate: Decimal) -> tuple[Decimal, Decimal, str]:
    source_currency = _normalize_currency(getattr(item, "currency", None) or display_currency)

    if _should_use_product_currency_for_legacy_item(item, display_currency):
        source_currency = _normalize_currency(item.product.currency)

    unit_price = _convert_currency(
        Decimal(str(item.unit_price or "0")),
        source_currency,
        display_currency,
        usd_to_ngn_rate,
    )
    subtotal = _convert_currency(
        Decimal(str(item.subtotal or "0")),
        source_currency,
        display_currency,
        usd_to_ngn_rate,
    )
    return unit_price, subtotal, display_currency


def _build_pickup_info(pickup: VendorPickup) -> PickupInfo:
    return PickupInfo(
        id=pickup.id,
        order_item_id=pickup.order_item_id,
        vendor_id=pickup.vendor_id,
        status=pickup.status,
        ready_for_pickup_at=pickup.ready_for_pickup_at,
        estimated_production_days=pickup.estimated_production_days,
        scheduled_pickup_date=pickup.scheduled_pickup_date,
        actual_pickup_date=pickup.actual_pickup_date,
        pickup_window_start=pickup.pickup_window_start,
        pickup_window_end=pickup.pickup_window_end,
        logistics_partner=pickup.logistics_partner,
        courier_name=pickup.courier_name,
        rider_id=pickup.rider_id,
        tracking_number=pickup.tracking_number,
        qc_center_arrival_date=pickup.qc_center_arrival_date,
        qc_approved_date=pickup.qc_approved_date,
        qc_rejected_date=pickup.qc_rejected_date,
        qc_notes=pickup.qc_notes,
        vendor_notes=pickup.vendor_notes,
        admin_notes=pickup.admin_notes,
    )


def _build_admin_order_item_detail(
    item: OrderItem,
    display_currency: str,
    usd_to_ngn_rate: Decimal,
    pickup: Optional[VendorPickup] = None,
    order: Optional[Order] = None,
) -> OrderItemDetail:
    unit_price, subtotal, item_currency = _resolve_admin_item_amounts(item, display_currency, usd_to_ngn_rate)
    return OrderItemDetail(
        id=item.id,
        product_id=item.product_id,
        product_title=item.product_title,
        product_image_url=(
            next((img.thumbnail_url or img.image_url for img in item.product.images if img.is_primary), None)
            or (item.product.images[0].thumbnail_url or item.product.images[0].image_url if item.product.images else None)
        ) if hasattr(item, 'product') and item.product else None,
        variant_details=item.variant_details,
        unit_price=unit_price,
        currency=item_currency,
        quantity=item.quantity,
        subtotal=subtotal,
        commission_rate=item.commission_rate,
        commission_amount=item.commission_amount,
        vendor_payout=item.vendor_payout,
        fulfillment_status=resolve_effective_item_fulfillment_status(item, order, pickup),
        vendor=build_vendor_info(item.vendor),
        pickup=_build_pickup_info(pickup) if pickup is not None else None,
        **readiness_fields(item, pickup),
        **get_production_tracking(item, pickup, order=order),
    )


# ============================================================================
# ORDER LISTING & STATISTICS
# ============================================================================

@router.get("/stats", response_model=OrderStats)
async def get_order_statistics(
    admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    """Get order statistics for admin dashboard"""

    # Total orders and revenue (only paid orders count as received orders and revenue)
    total_query = select(
        func.count(Order.id).label("total_orders"),
        func.coalesce(func.sum(Order.total_amount), 0).label("total_revenue"),
    ).where(Order.payment_status == PaymentStatus.PAID)
    total_result = await db.execute(total_query)
    total_row = total_result.one()

    # Orders by fulfillment status (only paid orders count towards active fulfillment stages)
    pending_count = await db.scalar(
        select(func.count(Order.id)).where(
            Order.fulfillment_status == FulfillmentStatus.ORDER_RECEIVED,
            Order.payment_status == PaymentStatus.PAID,
        )
    ) or 0

    processing_count = await db.scalar(
        select(func.count(Order.id)).where(
            Order.fulfillment_status == FulfillmentStatus.PREPARING_FOR_PICKUP,
            Order.payment_status == PaymentStatus.PAID,
        )
    ) or 0

    shipped_count = await db.scalar(
        select(func.count(Order.id)).where(
            Order.fulfillment_status == FulfillmentStatus.IN_TRANSIT,
            Order.payment_status == PaymentStatus.PAID,
        )
    ) or 0

    delivered_count = await db.scalar(
        select(func.count(Order.id)).where(
            Order.fulfillment_status == FulfillmentStatus.DELIVERED,
            Order.payment_status == PaymentStatus.PAID,
        )
    ) or 0

    cancelled_count = await db.scalar(
        select(func.count(Order.id)).where(
            Order.fulfillment_status == FulfillmentStatus.CANCELLED,
            Order.payment_status.in_([PaymentStatus.PAID, PaymentStatus.REFUNDED]),
        )
    ) or 0

    # Orders by payment status
    pending_payment = await db.scalar(
        select(func.count(Order.id)).where(Order.payment_status == PaymentStatus.PENDING)
    ) or 0

    failed_payment = await db.scalar(
        select(func.count(Order.id)).where(Order.payment_status == PaymentStatus.FAILED)
    ) or 0

    # Today's orders (only paid orders count)
    today_start = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    today_stats = await db.execute(
        select(
            func.count(Order.id).label("orders_today"),
            func.coalesce(func.sum(Order.total_amount), 0).label("revenue_today"),
        ).where(
            Order.created_at >= today_start,
            Order.payment_status == PaymentStatus.PAID,
        )
    )
    today_row = today_stats.one()

    # Average order value
    avg_order_value = Decimal("0.00")
    if total_row.total_orders > 0:
        avg_order_value = total_row.total_revenue / total_row.total_orders

    return OrderStats(
        total_orders=total_row.total_orders,
        total_revenue=total_row.total_revenue,
        pending_orders=pending_count,
        processing_orders=processing_count,
        shipped_orders=shipped_count,
        delivered_orders=delivered_count,
        cancelled_orders=cancelled_count,
        pending_payment=pending_payment,
        failed_payment=failed_payment,
        average_order_value=avg_order_value,
        orders_today=today_row.orders_today,
        revenue_today=today_row.revenue_today,
    )


@router.get("", response_model=PaginatedOrders)
async def list_orders(
    page: int = Query(1, ge=1, description="Page number"),
    page_size: int = Query(20, ge=1, le=100, description="Items per page"),
    search: Optional[str] = Query(None, description="Search by order number, customer name, or email"),
    payment_status: Optional[str] = Query("paid", description="Filter by payment status (default: paid)"),
    fulfillment_status: Optional[FulfillmentStatus] = Query(None, description="Filter by fulfillment status"),
    vendor_id: Optional[str] = Query(None, description="Filter by vendor ID"),
    date_from: Optional[date] = Query(None, description="Filter orders from date"),
    date_to: Optional[date] = Query(None, description="Filter orders to date"),
    admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    """List all orders with filters and pagination. Defaults to paid orders."""

    # Build base query
    query = select(Order).options(
        selectinload(Order.customer),
        selectinload(Order.items).selectinload(OrderItem.vendor),
        selectinload(Order.payments),
    )

    # Apply filters
    filters = []

    if search:
        # Search by order number, customer name (full_name), or email
        search_term = f"%{search}%"
        filters.append(
            or_(
                Order.order_number.ilike(search_term),
                Order.customer.has(User.email.ilike(search_term)),
                Order.customer.has(User.full_name.ilike(search_term)),  # User model has full_name
            )
        )

    resolved_payment_status = None
    raw_status = (payment_status if payment_status is not None else "paid").strip().lower()
    if raw_status and raw_status != "all":
        try:
            resolved_payment_status = PaymentStatus(raw_status.upper())
            filters.append(Order.payment_status == resolved_payment_status)
        except ValueError:
            try:
                resolved_payment_status = PaymentStatus(raw_status)
                filters.append(Order.payment_status == resolved_payment_status)
            except ValueError:
                filters.append(Order.payment_status == payment_status)

    if fulfillment_status:
        filters.append(Order.fulfillment_status == fulfillment_status)

    if vendor_id:
        # Filter orders that have items from this vendor
        filters.append(Order.items.any(OrderItem.vendor_id == vendor_id))

    if date_from:
        filters.append(Order.created_at >= datetime.combine(date_from, datetime.min.time()))

    if date_to:
        # Include the entire day
        filters.append(Order.created_at <= datetime.combine(date_to, datetime.max.time()))

    if filters:
        query = query.where(and_(*filters))

    # Get total count
    count_query = select(func.count()).select_from(Order)
    if filters:
        count_query = count_query.where(and_(*filters))
    total = await db.scalar(count_query) or 0

    # Apply sorting and pagination
    query = query.order_by(desc(Order.created_at))
    query = query.offset((page - 1) * page_size).limit(page_size)

    # Execute query
    result = await db.execute(query)
    orders = result.scalars().unique().all()

    # Build response
    orders_data = []
    for order in orders:
        display_currency = resolve_order_currency(order)
        # Count unique vendors and total items
        vendor_ids = set()
        item_count = 0
        for item in order.items:
            vendor_ids.add(item.vendor_id)
            item_count += item.quantity

        orders_data.append(
            OrderListItem(
                id=order.id,
                order_number=order.order_number,
                customer=build_customer_info(order.customer),
                total_amount=order.total_amount,
                currency=display_currency,
                payment_status=order.payment_status,
                fulfillment_status=order.fulfillment_status,
                created_at=order.created_at,
                vendor_count=len(vendor_ids),
                item_count=item_count,
            )
        )

    total_pages = math.ceil(total / page_size) if total > 0 else 0

    return PaginatedOrders(
        orders=orders_data,
        total=total,
        page=page,
        page_size=page_size,
        total_pages=total_pages,
    )


@router.get("/{order_id}", response_model=OrderDetail)
async def get_order_detail(
    order_id: str,
    admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    """Get complete order details"""

    try:
        # Query order with all relationships
        query = select(Order).where(Order.id == order_id).options(
            selectinload(Order.customer),
            selectinload(Order.shipping_address),
            selectinload(Order.billing_address),
            selectinload(Order.items).selectinload(OrderItem.vendor).selectinload(Vendor.user),
            selectinload(Order.items).selectinload(OrderItem.product).selectinload(Product.images),
            selectinload(Order.payments),
            selectinload(Order.pickups),
        )

        result = await db.execute(query)
        order = result.scalar_one_or_none()

        if not order:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Order not found",
            )

        if order.payment_status == PaymentStatus.PAID and not order.delivery_provider:
            try:
                from app.services.shipping.shipbubble_booking import record_shipbubble_selection_on_paid_order
                updated_order = await record_shipbubble_selection_on_paid_order(db, order_id=order.id)
                if updated_order is not None:
                    await db.commit()
                    await db.refresh(order)
            except Exception as sb_exc:
                logger.warning("Failed to record ShipBubble selection in get_order_detail: %s", sb_exc)

        # Build response with detailed error tracking
        display_currency = resolve_order_currency(order)
        usd_to_ngn_rate = await _get_usd_to_ngn_rate(db)
        ready_packages = (
            await db.execute(
                select(HubPackage)
                .where(
                    HubPackage.order_id == order.id,
                    HubPackage.state == "ready",
                    ~exists().where(
                        CustodyEvent.package_id == HubPackage.id,
                        CustodyEvent.package_version == HubPackage.current_version,
                        CustodyEvent.event_type.in_(("released", "tendered", "provider_accepted")),
                    ),
                )
                .order_by(desc(HubPackage.ready_at), desc(HubPackage.created_at))
            )
        ).scalars().all()
        item_pickups = pickups_by_order_item(order.pickups)
        return OrderDetail(
        id=order.id,
        order_number=order.order_number,
        customer=build_customer_info(order.customer),
        shipping_address=build_address_info(order.shipping_address) if order.shipping_address else None,
        billing_address=build_address_info(order.billing_address) if order.billing_address else None,
        currency=display_currency,
        subtotal=order.subtotal,
        shipping_cost=order.shipping_cost,
        tax_amount=order.tax_amount,
        discount_amount=order.discount_amount,
        promo_code=getattr(order, "promo_code", None),
        total_amount=order.total_amount,
        payment_status=order.payment_status,
        fulfillment_status=order.fulfillment_status,
        delivery_provider=order.delivery_provider,
        tracking_number=order.tracking_number,
        estimated_delivery_date=order.estimated_delivery_date,
        delivered_at=order.delivered_at,
        customer_notes=order.customer_notes,
        admin_notes=order.admin_notes,
        created_at=order.created_at,
        updated_at=order.updated_at,
        confirmed_at=order.confirmed_at,
        cancelled_at=order.cancelled_at,
        cancellation_reason=order.cancellation_reason,
        items=[
            _build_admin_order_item_detail(
                item,
                display_currency,
                usd_to_ngn_rate,
                pickup=item_pickups.get(item.id),
                order=order,
            )
            for item in order.items
        ],
        pickups=[_build_pickup_info(pickup) for pickup in order.pickups],
        dhl_operations=await load_dhl_operations(db, order_id=order.id),
        ready_packages=[
            ReadyPackageInfo(
                id=package.id,
                current_version=package.current_version,
                hub_id=package.hub_id,
                ready_at=package.ready_at,
            )
            for package in ready_packages
            if package.ready_at is not None
        ],
    )
    except ValueError as e:
        # Catch our custom ValueError from build_* functions with detailed error info
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Error building order details: {str(e)}",
        )
    except AttributeError as e:
        # Catch any unexpected AttributeErrors
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Model attribute error in order {order_id}: {str(e)}. Please check model mappings.",
        )
    except Exception as e:
        # Catch all other errors
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Unexpected error loading order details: {str(e)}",
        )


# ============================================================================
# ORDER UPDATES
# ============================================================================

_MANUAL_METHOD_LABELS = {
    "bank_transfer": "Bank transfer",
    "card_outside_paystack": "Card (outside Paystack)",
    "cash": "Cash",
    "other": "Manual payment",
}

_UNPAID_ALLOWED_STATUSES = {FulfillmentStatus.ORDER_RECEIVED, FulfillmentStatus.CANCELLED}


def _ensure_status_allowed_for_payment(order: Order, new_status: FulfillmentStatus) -> None:
    """Unpaid orders must not move along the delivery flow.

    Vendors only see paid orders, so advancing an unpaid order hides it from them
    while it looks in progress to staff. Record the payment first.
    """
    payment = str(getattr(order.payment_status, "value", order.payment_status) or "").upper()
    if payment != PaymentStatus.PAID.value and new_status not in _UNPAID_ALLOWED_STATUSES:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"Order {order.order_number} is not paid yet. Record the payment "
                "with Mark as paid before moving it along."
            ),
        )


@router.patch("/{order_id}/status", response_model=OrderDetail)
async def update_order_status(
    order_id: str,
    update_data: OrderStatusUpdate,
    admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    """Update order fulfillment status"""

    query = select(Order).where(Order.id == order_id).with_for_update().options(
        selectinload(Order.customer),
        selectinload(Order.shipping_address),
        selectinload(Order.billing_address),
        selectinload(Order.items).selectinload(OrderItem.vendor),
        selectinload(Order.items).selectinload(OrderItem.product),
        selectinload(Order.payments),
        selectinload(Order.pickups),
    )

    result = await db.execute(query)
    order = result.scalar_one_or_none()

    if not order:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Order not found",
        )

    # Store old status for notification
    old_status = order.fulfillment_status
    new_status = update_data.fulfillment_status

    if new_status != old_status:
        _ensure_status_allowed_for_payment(order, new_status)

    if new_status == FulfillmentStatus.CANCELLED:
        try:
            await ensure_order_cancellation_allowed(db, order_id=order.id)
        except ShipmentPhase4ConflictError as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=str(exc),
            ) from exc
    if new_status in {
        FulfillmentStatus.PICKED_UP,
        FulfillmentStatus.IN_TRANSIT,
        FulfillmentStatus.OUT_FOR_DELIVERY,
        FulfillmentStatus.DELIVERED,
        FulfillmentStatus.DELIVERY_FAILED,
        FulfillmentStatus.RETURNED,
    }:
        try:
            await ensure_order_manual_dhl_status_write_allowed(
                db,
                order_id=order.id,
                new_status=new_status,
            )
        except ShipmentPhase4ConflictError as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=str(exc),
            ) from exc

    parsed_window_start = None
    parsed_window_end = None
    if new_status == FulfillmentStatus.PICKUP_SCHEDULED:
        from dateutil import parser

        if update_data.pickup_window_start:
            parsed_start = parser.isoparse(update_data.pickup_window_start)
            parsed_window_start = (
                parsed_start if parsed_start.tzinfo is not None else parsed_start.replace(tzinfo=timezone.utc)
            )
        if update_data.pickup_window_end:
            parsed_end = parser.isoparse(update_data.pickup_window_end)
            parsed_window_end = (
                parsed_end if parsed_end.tzinfo is not None else parsed_end.replace(tzinfo=timezone.utc)
            )
        if parsed_window_start and parsed_window_end and parsed_window_end <= parsed_window_start:
            await db.rollback()
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Pickup window end must be after the start",
            )

    # Update status
    order.fulfillment_status = new_status

    if update_data.admin_notes:
        if order.admin_notes:
            order.admin_notes += f"\n\n[{datetime.now().isoformat()}] {update_data.admin_notes}"
        else:
            order.admin_notes = f"[{datetime.now().isoformat()}] {update_data.admin_notes}"

    # Preserve original delivered_at if already recorded so payout hold timers do not reset
    if new_status == FulfillmentStatus.DELIVERED:
        if order.delivered_at is None:
            order.delivered_at = datetime.now(timezone.utc)
        logger.info(
            "[Order Status] order=%s status=%s delivered_at=%s",
            order.order_number,
            new_status.value,
            order.delivered_at.isoformat(),
        )

    # Set cancelled_at timestamp if status is CANCELLED
    if new_status == FulfillmentStatus.CANCELLED and not order.cancelled_at:
        order.cancelled_at = datetime.now(timezone.utc)

    await sync_vendor_items_and_pickups_for_order_status(
        db,
        order=order,
        new_status=new_status,
    )

    # Update vendor pickups with pickup window data if provided
    pickups = []
    if new_status == FulfillmentStatus.PICKUP_SCHEDULED:
        # Get all pickups for this order
        pickup_query = select(VendorPickup).where(VendorPickup.order_id == order.id)
        pickup_result = await db.execute(pickup_query)
        pickups = pickup_result.scalars().all()

        # Made-to-order items are scheduled individually once their vendor marks
        # them ready; an order-wide schedule must not stamp unfinished items.
        made_to_order_item_ids = {
            item.id for item in order.items if is_made_to_order_item(item)
        }

        # Update all pickups with the window data
        for pickup in pickups:
            if (
                pickup.order_item_id in made_to_order_item_ids
                and pickup.ready_for_pickup_at is None
            ):
                continue
            if parsed_window_start is not None:
                pickup.pickup_window_start = parsed_window_start
            if parsed_window_end is not None:
                pickup.pickup_window_end = parsed_window_end
            if update_data.courier_name:
                pickup.courier_name = update_data.courier_name
            if update_data.rider_id:
                pickup.rider_id = update_data.rider_id

    if new_status in (
        FulfillmentStatus.PREPARING_FOR_PICKUP,
        FulfillmentStatus.PICKUP_SCHEDULED,
        FulfillmentStatus.PICKED_UP,
    ):
        try:
            from app.services.shipping.shipbubble_booking import book_shipbubble_shipment_if_selected
            await book_shipbubble_shipment_if_selected(db, order_id=order.id)
        except Exception as sb_exc:
            logger.warning("Failed to book ShipBubble pickup on status update for order %s: %s", order.id, sb_exc)

    await db.commit()
    await db.refresh(order)

    # Send notifications if status changed
    if old_status != new_status:
        notification_service = OrderNotificationService(db)
        try:
            pickup_details = None
            if new_status == FulfillmentStatus.PICKUP_SCHEDULED:
                from dateutil import parser
                pickup_details = {}
                if update_data.pickup_window_start:
                    pickup_details["pickup_window_start"] = (
                        parser.isoparse(update_data.pickup_window_start)
                        if isinstance(update_data.pickup_window_start, str)
                        else update_data.pickup_window_start
                    )
                if update_data.pickup_window_end:
                    pickup_details["pickup_window_end"] = (
                        parser.isoparse(update_data.pickup_window_end)
                        if isinstance(update_data.pickup_window_end, str)
                        else update_data.pickup_window_end
                    )
                if update_data.courier_name:
                    pickup_details["courier_name"] = update_data.courier_name
                if pickups:
                    first_sched = next((p.scheduled_pickup_date for p in pickups if p.scheduled_pickup_date), None)
                    if first_sched:
                        pickup_details["scheduled_pickup_date"] = first_sched

            await notification_service.notify_status_change(
                order=order,
                new_status=new_status,
                pickup_details=pickup_details,
            )
        except Exception as e:
            # Log error but don't fail the request
            print(f"Failed to send notifications for order {order.id}: {str(e)}")

        await _broadcast_order_update(order)

    # Return updated order
    return await get_order_detail(str(order.id), admin, db)


@router.post("/{order_id}/mark-paid", response_model=OrderDetail)
async def mark_order_paid(
    order_id: UUID,
    payload: ManualPaymentRecord,
    admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    """Record a payment taken outside Paystack and release the order to vendors.

    Errors: 400 amount/reference problems, 404 unknown order, 409 already paid,
    cancelled, refunded, open Paystack checkout, reused reference or no stock.
    """
    from app.api.v1.payments import (
        send_order_confirmation_after_payment,
        send_vendor_notifications_after_payment,
    )
    from app.services.email_service import email_service
    from app.services.orders.vendor_fulfilment import start_verified_order_fulfilment
    from app.services.payments.manual_payment import (
        MANUAL_PAYMENT_TRIES,
        ManualPaymentError,
        record_manual_payment,
        retry_pause,
    )

    admin_id = admin.id  # a rollback below expires the loaded admin row
    for attempt in range(1, MANUAL_PAYMENT_TRIES + 1):
        try:
            recorded = await record_manual_payment(
                db,
                order_id=order_id,
                admin_id=admin_id,
                method=payload.method,
                amount=payload.amount,
                reference=payload.reference,
                note=payload.note,
            )
            await start_verified_order_fulfilment(db, order_id=order_id)
            await db.commit()
            break
        except ManualPaymentError as exc:
            await db.rollback()
            if exc.retryable and attempt < MANUAL_PAYMENT_TRIES:
                # A lock conflict or a checkout that lapsed while this ran; a
                # fresh try, after a short pause, can get past it.
                logger.info(
                    "[Manual Payment] retrying order=%s after try %d: %s",
                    order_id,
                    attempt,
                    exc.code,
                )
                await retry_pause(attempt)
                continue
            if exc.retryable:
                logger.warning(
                    "[Manual Payment] giving up on order=%s after %d tries: %s",
                    order_id,
                    attempt,
                    exc.code,
                )
            raise HTTPException(
                status_code=exc.status_code,
                detail={"code": exc.code, "message": exc.message},
            ) from exc

    order = recorded.order
    logger.info(
        "[Manual Payment] order=%s admin=%s method=%s stock_deducted=%s stock_to_adjust=%s",
        order.order_number,
        admin_id,
        payload.method,
        recorded.stock_deducted,
        recorded.stock_items_to_adjust,
    )

    # Same follow-up as a verified Paystack payment; failures never undo the payment.
    customer = await db.get(User, order.customer_id)
    if customer is not None and customer.email:
        try:
            await email_service.send_payment_receipt_email(
                email=customer.email,
                name=customer.full_name,
                order_number=order.order_number,
                amount=float(order.total_amount),
                currency=order.currency or "NGN",
                payment_method=_MANUAL_METHOD_LABELS.get(payload.method, "Manual payment"),
                reference=payload.reference,
            )
        except Exception as exc:  # pragma: no cover - email provider failure
            logger.warning("Manual payment receipt email failed for %s: %s", order.order_number, exc)
    await send_order_confirmation_after_payment(db, order.id)
    await send_vendor_notifications_after_payment(db, order.id)
    try:
        from app.services.shipping.shipbubble_booking import (
            record_shipbubble_selection_on_paid_order,
        )

        if await record_shipbubble_selection_on_paid_order(db, order_id=order.id) is not None:
            await db.commit()
    except Exception as sb_exc:
        await db.rollback()
        logger.warning("Failed recording ShipBubble selection after manual payment: %s", sb_exc)

    refreshed = await db.get(Order, order.id)
    if refreshed is not None:
        await _broadcast_order_update(refreshed)
    return await get_order_detail(str(order.id), admin, db)


@router.patch("/{order_id}/shipping", response_model=OrderDetail)
async def update_shipping_info(
    order_id: str,
    update_data: ShippingInfoUpdate,
    admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    """Update shipping information"""

    query = select(Order).where(Order.id == order_id).options(
        selectinload(Order.customer),
        selectinload(Order.shipping_address),
        selectinload(Order.billing_address),
        selectinload(Order.items).selectinload(OrderItem.vendor),
        selectinload(Order.pickups),
    )

    result = await db.execute(query)
    order = result.scalar_one_or_none()

    if not order:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Order not found",
        )

    # Update shipping fields
    if update_data.delivery_provider is not None:
        order.delivery_provider = update_data.delivery_provider

    if update_data.tracking_number is not None:
        order.tracking_number = update_data.tracking_number

    if update_data.estimated_delivery_date is not None:
        order.estimated_delivery_date = update_data.estimated_delivery_date

    if update_data.admin_notes:
        if order.admin_notes:
            order.admin_notes += f"\n\n[{datetime.now().isoformat()}] {update_data.admin_notes}"
        else:
            order.admin_notes = f"[{datetime.now().isoformat()}] {update_data.admin_notes}"

    await db.commit()
    await db.refresh(order)

    # Return updated order
    return await get_order_detail(str(order.id), admin, db)


def _ensure_tz_aware(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


@router.patch("/{order_id}/pickup/{pickup_id}", response_model=OrderDetail)
async def update_pickup_status(
    order_id: str,
    pickup_id: str,
    update_data: PickupStatusUpdate,
    admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    """Update pickup status and details for one vendor item.

    Pickups are per order item, so a ready made-to-order item can be scheduled
    and collected independently of the rest of the customer order.
    """

    try:
        order_uuid = UUID(order_id)
        pickup_uuid = UUID(pickup_id)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Pickup not found for this order",
        )

    # Get pickup
    pickup = await db.get(VendorPickup, pickup_uuid)

    if not pickup or pickup.order_id != order_uuid:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Pickup not found for this order",
        )

    order = await db.get(Order, order_uuid)
    if not order:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Order not found",
        )

    # Serialize with the vendor ready-for-pickup transition (same row lock).
    order_item = await db.scalar(
        select(OrderItem)
        .options(
            selectinload(OrderItem.product),
            selectinload(OrderItem.vendor).selectinload(Vendor.user),
        )
        .where(OrderItem.id == pickup.order_item_id)
        .with_for_update(of=OrderItem)
    )
    await db.refresh(pickup)
    try:
        ensure_admin_pickup_update_allowed(
            made_to_order=bool(order_item and is_made_to_order_item(order_item)),
            pickup=pickup,
            update=update_data,
        )
    except ReadinessError as exc:
        await db.rollback()
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc

    now_utc = datetime.now(timezone.utc)

    # Update status if provided
    if update_data.pickup_status:
        pickup.status = update_data.pickup_status

        # Update timestamps based on status (must be timezone-aware for PostgreSQL TIMESTAMPTZ)
        if update_data.pickup_status == PickupStatus.IN_TRANSIT and not pickup.actual_pickup_date:
            pickup.actual_pickup_date = now_utc
        elif update_data.pickup_status == PickupStatus.DELIVERED_TO_QC and not pickup.qc_center_arrival_date:
            pickup.qc_center_arrival_date = now_utc
        elif update_data.pickup_status == PickupStatus.QC_APPROVED and not pickup.qc_approved_date:
            pickup.qc_approved_date = now_utc
        elif update_data.pickup_status == PickupStatus.QC_REJECTED and not pickup.qc_rejected_date:
            pickup.qc_rejected_date = now_utc
        elif update_data.pickup_status == PickupStatus.COMPLETED and not pickup.completed_at:
            pickup.completed_at = now_utc
        elif update_data.pickup_status == PickupStatus.CANCELLED and not pickup.cancelled_at:
            pickup.cancelled_at = now_utc

    # Update other fields if provided
    is_scheduling = (
        update_data.pickup_window_start is not None
        or update_data.scheduled_pickup_date is not None
    )

    if update_data.scheduled_pickup_date is not None:
        pickup.scheduled_pickup_date = _ensure_tz_aware(update_data.scheduled_pickup_date)

    if update_data.actual_pickup_date is not None:
        pickup.actual_pickup_date = _ensure_tz_aware(update_data.actual_pickup_date)

    if update_data.pickup_window_start is not None:
        pickup.pickup_window_start = _ensure_tz_aware(update_data.pickup_window_start)

    if update_data.pickup_window_end is not None:
        pickup.pickup_window_end = _ensure_tz_aware(update_data.pickup_window_end)

    if update_data.logistics_partner is not None:
        pickup.logistics_partner = update_data.logistics_partner

    if update_data.courier_name is not None:
        pickup.courier_name = update_data.courier_name

    if update_data.rider_id is not None:
        pickup.rider_id = update_data.rider_id

    if update_data.tracking_number is not None:
        pickup.tracking_number = update_data.tracking_number

    if update_data.qc_notes is not None:
        pickup.qc_notes = update_data.qc_notes

    if update_data.admin_notes:
        if pickup.admin_notes:
            pickup.admin_notes += f"\n\n[{now_utc.isoformat()}] {update_data.admin_notes}"
        else:
            pickup.admin_notes = f"[{now_utc.isoformat()}] {update_data.admin_notes}"

    if is_scheduling and not update_data.pickup_status:
        pickup.status = PickupStatus.SCHEDULED
        # Avoid mutating order_items on paid domestic_checkout_v1 orders because
        # trg_order_items_checkout_completion enforces active stock_reservations,
        # whereas paid orders have consumed reservations.
        if (
            order_item
            and order_item.fulfillment_status != FulfillmentStatus.CANCELLED
            and getattr(order, "workflow_cohort", None) != "domestic_checkout_v1"
        ):
            order_item.fulfillment_status = FulfillmentStatus.PICKUP_SCHEDULED

    if update_data.pickup_status in (
        PickupStatus.IN_TRANSIT,
        PickupStatus.DELIVERED_TO_QC,
        PickupStatus.QC_APPROVED,
    ):
        await _book_shipbubble_if_all_items_ready(db, order_id=order.id)

    await db.commit()

    # Send notification email to the vendor that pickup is scheduled for their item
    if is_scheduling and order_item and order_item.vendor:
        try:
            notification_service = OrderNotificationService(db)
            await notification_service.notify_vendor_item_pickup_scheduled(
                order=order,
                vendor=order_item.vendor,
                item=order_item,
                pickup=pickup,
            )
        except Exception as e:
            logger.error(f"Failed to send vendor item pickup notification: {e}")

    # Return updated order
    return await get_order_detail(order_id, admin, db)


async def _book_shipbubble_if_all_items_ready(db: AsyncSession, *, order_id: UUID) -> None:
    """When all items in an order are marked Ready for Pickup at the Hub, book the ShipBubble pickup."""
    try:
        items = (
            await db.scalars(select(OrderItem).where(OrderItem.order_id == order_id))
        ).all()
        if not items:
            return
        pickups = (
            await db.scalars(select(VendorPickup).where(VendorPickup.order_id == order_id))
        ).all()
        by_item = pickups_by_order_item(pickups)
        all_ready = True
        for it in items:
            p = by_item.get(it.id)
            if p is None:
                all_ready = False
                break
            item_ready = (
                p.ready_for_pickup_at is not None
                or is_picked_up(p)
                or p.status in (
                    PickupStatus.DELIVERED_TO_QC,
                    PickupStatus.QC_APPROVED,
                    PickupStatus.SHIPPED_TO_CUSTOMER,
                    PickupStatus.COMPLETED,
                )
            )
            if not item_ready:
                all_ready = False
                break
        if all_ready:
            from app.services.shipping.shipbubble_booking import book_shipbubble_shipment_if_selected
            await book_shipbubble_shipment_if_selected(db, order_id=order_id)
            from app.services.dhl.dhl_tracking_map import is_dhl_order
            from app.services.dhl.hub_preparation import prepare_dhl_hub_package_for_order
            order_row = await db.get(Order, order_id)
            if (
                order_row is not None
                and order_row.payment_status == PaymentStatus.PAID
                and await is_dhl_order(db, order=order_row)
            ):
                await prepare_dhl_hub_package_for_order(db, order_id=order_id)
                await db.commit()
    except Exception as exc:
        logger.warning("Failed checking/booking ShipBubble pickup after item readiness for order %s: %s", order_id, exc)


@router.post("/{order_id}/items/{item_id}/ready-for-pickup", response_model=OrderDetail)
async def admin_mark_item_ready_for_pickup(
    order_id: str,
    item_id: str,
    admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    """Admin marks an order item ready for pickup on behalf of the vendor."""
    try:
        order_uuid = UUID(order_id)
        item_uuid = UUID(item_id)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Order or item not found",
        )

    order = await db.scalar(
        select(Order)
        .options(selectinload(Order.customer))
        .where(Order.id == order_uuid)
    )
    if not order:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Order not found",
        )

    item = await db.scalar(
        select(OrderItem)
        .options(selectinload(OrderItem.product), selectinload(OrderItem.vendor))
        .where(OrderItem.id == item_uuid, OrderItem.order_id == order_uuid)
        .with_for_update(of=OrderItem)
    )
    if not item:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Order item not found",
        )

    is_mto = is_made_to_order_item(item)
    pickups = (
        await db.scalars(
            select(VendorPickup).where(VendorPickup.order_item_id == item.id)
        )
    ).all()
    pickup = select_item_pickup(pickups)
    if pickup is None:
        pickup = VendorPickup(
            vendor_id=item.vendor_id,
            order_id=order.id,
            order_item_id=item.id,
            order_type=OrderType.MADE_TO_ORDER if is_mto else OrderType.RTW,
            scheduled_pickup_date=None,
            pickup_address=item.vendor.business_address if item.vendor else None,
            pickup_contact_phone=item.vendor.business_phone if item.vendor else None,
            status=PickupStatus.SCHEDULED,
        )
        db.add(pickup)

    if pickup.ready_for_pickup_at is None and not is_picked_up(pickup):
        pickup.ready_for_pickup_at = datetime.now(timezone.utc)
        pickup.ready_for_pickup_marked_by = admin.id
        if is_mto and pickup.order_type != OrderType.MADE_TO_ORDER:
            pickup.order_type = OrderType.MADE_TO_ORDER
        elif not is_mto and pickup.order_type != OrderType.RTW:
            pickup.order_type = OrderType.RTW

    await db.flush()
    await _book_shipbubble_if_all_items_ready(db, order_id=order.id)
    await db.commit()
    await db.refresh(pickup)

    return await get_order_detail(order_id, admin, db)


@router.post("/{order_id}/shipbubble/book-pickup", response_model=OrderDetail)
async def admin_book_shipbubble_pickup(
    order_id: str,
    admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    """Mark all items in the order ready for pickup at the Hub and dispatch the ShipBubble courier."""
    try:
        order_uuid = UUID(order_id)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Order not found",
        )

    order = await db.scalar(
        select(Order)
        .options(
            selectinload(Order.customer),
            selectinload(Order.items).selectinload(OrderItem.product),
            selectinload(Order.items).selectinload(OrderItem.vendor),
        )
        .where(Order.id == order_uuid)
        .with_for_update()
    )
    if not order:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Order not found",
        )

    if order.payment_status != PaymentStatus.PAID:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot dispatch ShipBubble pickup until order payment is verified",
        )

    now_utc = datetime.now(timezone.utc)
    for item in order.items:
        is_mto = is_made_to_order_item(item)
        pickups = (
            await db.scalars(
                select(VendorPickup).where(VendorPickup.order_item_id == item.id)
            )
        ).all()
        pickup = select_item_pickup(pickups)
        if pickup is None:
            pickup = VendorPickup(
                vendor_id=item.vendor_id,
                order_id=order.id,
                order_item_id=item.id,
                order_type=OrderType.MADE_TO_ORDER if is_mto else OrderType.RTW,
                scheduled_pickup_date=None,
                pickup_address=item.vendor.business_address if item.vendor else None,
                pickup_contact_phone=item.vendor.business_phone if item.vendor else None,
                status=PickupStatus.SCHEDULED,
            )
            db.add(pickup)
        if pickup.ready_for_pickup_at is None and not is_picked_up(pickup):
            pickup.ready_for_pickup_at = now_utc
            pickup.ready_for_pickup_marked_by = admin.id

    await db.flush()

    from app.services.shipping.shipbubble_booking import book_shipbubble_shipment_if_selected
    shipment = await book_shipbubble_shipment_if_selected(db, order_id=order.id)
    if shipment is None:
        await db.commit()
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Could not book ShipBubble pickup label. Check order admin notes or ShipBubble wallet balance.",
        )

    await db.commit()
    await db.refresh(order)
    await _broadcast_order_update(order)

    return await get_order_detail(order_id, admin, db)


@router.patch("/bulk/status")
async def bulk_update_status(
    update_data: BulkStatusUpdate,
    admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    """Bulk update order statuses"""

    # Get all orders
    query = select(Order).where(Order.id.in_(update_data.order_ids)).with_for_update().options(
        selectinload(Order.customer),
        selectinload(Order.items).selectinload(OrderItem.vendor),
    )
    result = await db.execute(query)
    orders = result.scalars().all()

    if not orders:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No orders found",
        )

    updated_count = 0
    orders_to_notify = []
    for order in orders:
        if order.fulfillment_status != update_data.fulfillment_status:
            _ensure_status_allowed_for_payment(order, update_data.fulfillment_status)
        if update_data.fulfillment_status == FulfillmentStatus.CANCELLED:
            try:
                await ensure_order_cancellation_allowed(db, order_id=order.id)
            except ShipmentPhase4ConflictError as exc:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=str(exc),
                ) from exc
        if update_data.fulfillment_status in {
            FulfillmentStatus.PICKED_UP,
            FulfillmentStatus.IN_TRANSIT,
            FulfillmentStatus.OUT_FOR_DELIVERY,
            FulfillmentStatus.DELIVERED,
            FulfillmentStatus.DELIVERY_FAILED,
            FulfillmentStatus.RETURNED,
        }:
            try:
                await ensure_order_manual_dhl_status_write_allowed(
                    db,
                    order_id=order.id,
                    new_status=update_data.fulfillment_status,
                )
            except ShipmentPhase4ConflictError as exc:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=str(exc),
                ) from exc
        previous_status = order.fulfillment_status
        order.fulfillment_status = update_data.fulfillment_status

        if update_data.admin_notes:
            note = f"[{datetime.now().isoformat()}] Bulk update: {update_data.admin_notes}"
            if order.admin_notes:
                order.admin_notes += f"\n\n{note}"
            else:
                order.admin_notes = note

        # Preserve original delivered_at if already recorded so payout hold timers do not reset
        if update_data.fulfillment_status == FulfillmentStatus.DELIVERED:
            if order.delivered_at is None:
                order.delivered_at = datetime.now(timezone.utc)
            logger.info(
                "[Order Status] order=%s status=%s delivered_at=%s",
                order.order_number,
                update_data.fulfillment_status.value,
                order.delivered_at.isoformat(),
            )

        if update_data.fulfillment_status == FulfillmentStatus.CANCELLED and not order.cancelled_at:
            order.cancelled_at = datetime.now(timezone.utc)

        await sync_vendor_items_and_pickups_for_order_status(
            db,
            order=order,
            new_status=update_data.fulfillment_status,
        )

        if previous_status != update_data.fulfillment_status:
            orders_to_notify.append(order)

        updated_count += 1

    await db.commit()

    notification_service = OrderNotificationService(db)
    for order in orders_to_notify:
        try:
            await notification_service.notify_status_change(
                order=order,
                new_status=update_data.fulfillment_status,
            )
        except Exception as e:
            logger.error(f"Failed to send notification on bulk update for order {order.id}: {e}")

    return {
        "success": True,
        "updated_count": updated_count,
        "message": f"Successfully updated {updated_count} orders",
    }


# ============================================================================
# ORDER ACTIONS
# ============================================================================

@router.post("/{order_id}/shadow-quote", response_model=ShadowQuoteResult)
async def create_shadow_quote(
    order_id: str,
    package_id: str | None = None,
    admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
):
    """Run an admin-only DHL sandbox shadow quote for a ready package."""

    try:
        parsed_order_id = UUID(order_id)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Invalid order id",
        ) from exc

    if package_id is not None:
        try:
            parsed_package_id = UUID(package_id)
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Invalid package id",
            ) from exc
    else:
        parsed_package_id = None

    if not settings.checkout_capability_configured:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Checkout capability fingerprinting is not configured",
        )

    pepper_version = settings.CHECKOUT_CAPABILITY_ACTIVE_PEPPER_VERSION
    if pepper_version is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Checkout capability fingerprint version is not configured",
        )

    identity_key = settings.CHECKOUT_CAPABILITY_ACTIVE_PEPPER.get_secret_value().encode("utf-8")
    identity_key_version = f"checkout-capability-v{pepper_version}"

    try:
        return await run_admin_shadow_quote(
            db=db,
            order_id=parsed_order_id,
            admin=admin,
            settings=settings,
            identity_key=identity_key,
            identity_key_version=identity_key_version,
            ready_package_id=parsed_package_id,
        )
    except ShadowQuoteError as exc:
        detail = str(exc)
        status_code = status.HTTP_400_BAD_REQUEST
        if isinstance(exc, ShadowQuoteConflictError):
            status_code = status.HTTP_409_CONFLICT
        elif detail == "order not found":
            status_code = status.HTTP_404_NOT_FOUND
        raise HTTPException(status_code=status_code, detail=detail) from exc


@router.post("/{order_id}/dhl/bookings", response_model=DHLBookingResult)
async def create_dhl_booking(
    order_id: str,
    payload: DHLBookingRequest,
    admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
):
    try:
        result = await book_outbound_shipment(
            db,
            order_id=UUID(order_id),
            admin=admin,
            settings=settings,
            command=BookingCommand(
                order_id=UUID(order_id),
                intent_id=payload.intent_id,
                package_id=payload.package_id,
                package_version=payload.package_version,
                seal_id=payload.seal_id,
                idempotency_key=payload.idempotency_key,
            ),
        )
        await db.commit()
        order_result = await db.execute(select(Order).where(Order.id == UUID(order_id)))
        order = order_result.scalar_one_or_none()
        if order is not None:
            await _broadcast_order_update(order)
        return result
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Invalid order id") from exc
    except ShipmentPhase4Error as exc:
        detail = str(exc)
        status_code = status.HTTP_400_BAD_REQUEST
        if detail == "order not found":
            status_code = status.HTTP_404_NOT_FOUND
        elif isinstance(exc, ShipmentPhase4UnavailableError):
            status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        elif isinstance(exc, ShipmentPhase4ReconciliationRequiredError):
            status_code = status.HTTP_409_CONFLICT
        elif isinstance(exc, ShipmentPhase4ConflictError):
            status_code = status.HTTP_409_CONFLICT
        raise HTTPException(status_code=status_code, detail=detail) from exc


@router.post("/{order_id}/dhl/bookings/{booking_id}/reconcile", response_model=DHLBookingResult)
async def reconcile_dhl_booking(
    order_id: str,
    booking_id: str,
    payload: DHLBookingReconciliationRequest,
    admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    try:
        result = await reconcile_unknown_booking_outcome(
            db,
            order_id=UUID(order_id),
            admin=admin,
            command=BookingReconciliationCommand(
                booking_id=UUID(booking_id),
                resolution=payload.resolution,
                provider_reference=payload.provider_reference,
                tracking_number=payload.tracking_number,
                label_media_type=payload.label_media_type,
                label_content_base64=payload.label_content_base64,
                provider_absence_evidence_ref=payload.provider_absence_evidence_ref,
                provider_absence_evidence_sha256=payload.provider_absence_evidence_sha256,
            ),
        )
        await db.commit()
        order_result = await db.execute(select(Order).where(Order.id == UUID(order_id)))
        order = order_result.scalar_one_or_none()
        if order is not None:
            await _broadcast_order_update(order)
        return result
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Invalid DHL resource id") from exc
    except ShipmentPhase4Error as exc:
        detail = str(exc)
        status_code = status.HTTP_400_BAD_REQUEST
        if detail == "booking not found for order":
            status_code = status.HTTP_404_NOT_FOUND
        elif isinstance(exc, ShipmentPhase4ConflictError):
            status_code = status.HTTP_409_CONFLICT
        raise HTTPException(status_code=status_code, detail=detail) from exc


@router.get("/{order_id}/dhl/bookings/{booking_id}/label")
async def download_dhl_label(
    order_id: str,
    booking_id: str,
    admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    try:
        label = await get_shipment_label(
            db,
            order_id=UUID(order_id),
            booking_id=UUID(booking_id),
        )
        return StreamingResponse(
            io.BytesIO(label.content),
            media_type=label.media_type,
            headers={
                "Content-Disposition": f'attachment; filename="{label.filename}"',
                "X-Label-SHA256": label.sha256,
            },
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Invalid DHL resource id") from exc
    except ShipmentPhase4Error as exc:
        detail = str(exc)
        status_code = status.HTTP_400_BAD_REQUEST if detail != "booking not found for order" else status.HTTP_404_NOT_FOUND
        raise HTTPException(status_code=status_code, detail=detail) from exc


@router.post("/{order_id}/dhl/bookings/{booking_id}/handoff", response_model=DHLHandoffResult)
async def create_dhl_handoff(
    order_id: str,
    booking_id: str,
    payload: DHLHandoffRequest,
    admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    try:
        parsed_order_id = UUID(order_id)
        old_status = await db.scalar(
            select(Order.fulfillment_status)
            .where(Order.id == parsed_order_id)
            .with_for_update()
        )
        from app.services.dhl.hub_preparation import ensure_hub_prep_ready_for_handoff
        effective_occurred_at = await ensure_hub_prep_ready_for_handoff(
            db,
            order_id=parsed_order_id,
            booking_id=UUID(booking_id),
            actor_id=str(admin.id),
            occurred_at=payload.occurred_at,
        )
        result = await record_collection_handoff(
            db,
            order_id=parsed_order_id,
            admin=admin,
            command=HandoffCommand(
                booking_id=UUID(booking_id),
                occurred_at=effective_occurred_at,
                idempotency_key=payload.idempotency_key,
                counterparty=payload.counterparty,
                evidence_ref=payload.evidence_ref,
                evidence_sha256=payload.evidence_sha256,
            ),
        )
        await db.commit()
        order = (
            await db.execute(
                select(Order)
                .options(
                    selectinload(Order.customer),
                    selectinload(Order.items),
                )
                .where(Order.id == parsed_order_id)
            )
        ).scalar_one_or_none()
        if order is not None:
            await _notify_order_status_change(db, order=order, old_status=old_status)
            await _broadcast_order_update(order)
        return result
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Invalid DHL resource id") from exc
    except ShipmentPhase4Error as exc:
        detail = str(exc)
        status_code = status.HTTP_400_BAD_REQUEST
        if detail == "booking not found for order":
            status_code = status.HTTP_404_NOT_FOUND
        elif isinstance(exc, ShipmentPhase4ConflictError):
            status_code = status.HTTP_409_CONFLICT
        raise HTTPException(status_code=status_code, detail=detail) from exc


@router.post("/{order_id}/dhl/tracking-refresh", response_model=DHLTrackingRefreshResult)
async def refresh_dhl_tracking(
    order_id: str,
    payload: DHLTrackingRefreshRequest,
    admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
):
    try:
        parsed_order_id = UUID(order_id)
        old_status = await db.scalar(
            select(Order.fulfillment_status)
            .where(Order.id == parsed_order_id)
            .with_for_update()
        )
        result = await refresh_tracking(
            db,
            order_id=parsed_order_id,
            settings=settings,
            command=TrackingRefreshCommand(
                booking_id=payload.booking_id,
                idempotency_key=payload.idempotency_key,
            ),
        )
        await db.commit()
        order = (
            await db.execute(
                select(Order)
                .options(
                    selectinload(Order.customer),
                    selectinload(Order.items),
                )
                .where(Order.id == parsed_order_id)
            )
        ).scalar_one_or_none()
        if order is not None:
            await _notify_order_status_change(db, order=order, old_status=old_status)
            await _broadcast_order_update(order)
        return result
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Invalid order id") from exc
    except ShipmentPhase4Error as exc:
        detail = str(exc)
        status_code = status.HTTP_400_BAD_REQUEST
        if detail == "booking not found for order":
            status_code = status.HTTP_404_NOT_FOUND
        elif isinstance(exc, ShipmentPhase4UnavailableError):
            status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        elif isinstance(exc, ShipmentPhase4ConflictError):
            status_code = status.HTTP_409_CONFLICT
        raise HTTPException(status_code=status_code, detail=detail) from exc


@router.post("/{order_id}/cancel")
async def cancel_order(
    order_id: str,
    cancel_data: CancelOrderRequest,
    admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    """Cancel an order"""

    query = select(Order).where(Order.id == order_id).with_for_update().options(
        selectinload(Order.customer),
        selectinload(Order.items).selectinload(OrderItem.vendor),
    )
    result = await db.execute(query)
    order = result.scalar_one_or_none()

    if not order:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Order not found",
        )

    if order.fulfillment_status == FulfillmentStatus.CANCELLED:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Order is already cancelled",
        )

    try:
        await ensure_order_cancellation_allowed(db, order_id=order.id)
    except ShipmentPhase4ConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc

    # Cancel order
    order.fulfillment_status = FulfillmentStatus.CANCELLED
    order.cancelled_at = datetime.now(timezone.utc)
    order.cancellation_reason = cancel_data.cancellation_reason

    # Add admin notes
    note = f"[{datetime.now().isoformat()}] Order cancelled by admin"
    if cancel_data.admin_notes:
        note += f"\nNotes: {cancel_data.admin_notes}"

    if order.admin_notes:
        order.admin_notes += f"\n\n{note}"
    else:
        order.admin_notes = note

    # TODO: Process refund if requested
    # This would integrate with payment gateway

    await db.commit()

    notification_service = OrderNotificationService(db)
    try:
        await notification_service.notify_status_change(
            order=order,
            new_status=FulfillmentStatus.CANCELLED,
        )
    except Exception as e:
        logger.error(f"Failed to send cancellation notification for order {order.id}: {e}")

    return {
        "success": True,
        "message": "Order cancelled successfully",
        "order_id": str(order.id),
        "order_number": order.order_number,
    }


@router.post("/{order_id}/refund")
async def process_refund(
    order_id: str,
    refund_data: RefundRequest,
    admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    """Process order refund"""

    query = select(Order).where(Order.id == order_id)
    result = await db.execute(query)
    order = result.scalar_one_or_none()

    if not order:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Order not found",
        )

    if order.payment_status != PaymentStatus.PAID:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Can only refund paid orders",
        )

    # Calculate refund amount
    refund_amount = refund_data.refund_amount
    if refund_data.refund_type == "full":
        refund_amount = order.total_amount
    elif refund_amount > order.total_amount:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Refund amount cannot exceed order total",
        )

    # Update payment status
    order.payment_status = PaymentStatus.REFUNDED

    # Add admin notes
    note = f"[{datetime.now().isoformat()}] Refund processed: {refund_data.refund_type}"
    note += f"\nAmount: {refund_amount}"
    note += f"\nReason: {refund_data.reason}"
    if refund_data.admin_notes:
        note += f"\nAdmin notes: {refund_data.admin_notes}"

    if order.admin_notes:
        order.admin_notes += f"\n\n{note}"
    else:
        order.admin_notes = note

    # TODO: Process actual refund with payment gateway

    await db.commit()

    return {
        "success": True,
        "message": "Refund processed successfully",
        "order_id": str(order.id),
        "order_number": order.order_number,
        "refund_amount": float(refund_amount),
    }


# ============================================================================
# EXPORT
# ============================================================================

@router.get("/export/csv")
async def export_orders_csv(
    payment_status: Optional[str] = Query("paid", description="Filter by payment status (default: paid)"),
    fulfillment_status: Optional[FulfillmentStatus] = Query(None),
    date_from: Optional[date] = Query(None),
    date_to: Optional[date] = Query(None),
    admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    """Export orders to CSV with payment and fulfillment filters. Defaults to paid orders."""

    # Build query
    query = select(Order).options(
        selectinload(Order.customer),
        selectinload(Order.items),
    )

    # Apply filters
    filters = []
    raw_status = (payment_status if payment_status is not None else "paid").strip().lower()
    if raw_status and raw_status != "all":
        try:
            resolved_payment_status = PaymentStatus(raw_status.upper())
            filters.append(Order.payment_status == resolved_payment_status)
        except ValueError:
            try:
                resolved_payment_status = PaymentStatus(raw_status)
                filters.append(Order.payment_status == resolved_payment_status)
            except ValueError:
                filters.append(Order.payment_status == payment_status)

    if fulfillment_status:
        filters.append(Order.fulfillment_status == fulfillment_status)

    if date_from:
        filters.append(Order.created_at >= datetime.combine(date_from, datetime.min.time()))
    if date_to:
        filters.append(Order.created_at <= datetime.combine(date_to, datetime.max.time()))

    if filters:
        query = query.where(and_(*filters))

    query = query.order_by(desc(Order.created_at))

    # Execute query
    result = await db.execute(query)
    orders = result.scalars().unique().all()

    # Create CSV
    output = io.StringIO()
    writer = csv.writer(output)

    # Write header
    writer.writerow([
        "Order Number",
        "Customer Name",
        "Customer Email",
        "Total Amount",
        "Payment Status",
        "Fulfillment Status",
        "Items Count",
        "Created At",
        "Delivered At",
    ])

    # Write data
    for order in orders:
        customer_name = getattr(order.customer, "full_name", "") or ""
        customer_email = getattr(order.customer, "email", "") or ""
        item_count = sum(item.quantity for item in order.items)

        writer.writerow([
            order.order_number,
            customer_name,
            customer_email,
            float(order.total_amount),
            order.payment_status.value if hasattr(order.payment_status, "value") else str(order.payment_status),
            order.fulfillment_status.value if hasattr(order.fulfillment_status, "value") else str(order.fulfillment_status),
            item_count,
            order.created_at.isoformat() if order.created_at else "",
            order.delivered_at.isoformat() if order.delivered_at else "",
        ])

    # Return CSV file
    output.seek(0)
    return StreamingResponse(
        iter([output.getvalue()]),
        media_type="text/csv",
        headers={
            "Content-Disposition": f"attachment; filename=orders_{raw_status}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
        },
    )


@router.post("/{order_id}/dhl/prepare-package", response_model=OrderDetail)
async def prepare_dhl_package(
    order_id: str,
    admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    """Idempotently prepare Hub package, seal, custody stream, outbound shipment intent, and selected quote for DHL booking."""
    try:
        parsed_order_id = UUID(order_id)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Invalid order id",
        ) from exc

    from app.services.dhl.hub_preparation import prepare_dhl_hub_package_for_order

    try:
        await prepare_dhl_hub_package_for_order(
            db,
            order_id=parsed_order_id,
            actor_id=admin.id,
        )
        await db.commit()
    except ValueError as exc:
        detail = str(exc)
        status_code = (
            status.HTTP_404_NOT_FOUND
            if detail == "order not found"
            else status.HTTP_400_BAD_REQUEST
        )
        raise HTTPException(status_code=status_code, detail=detail) from exc

    return await get_order_detail(order_id=order_id, admin=admin, db=db)


@router.post("/{order_id}/dhl/parcel-measurement", response_model=OrderDetail)
async def record_dhl_parcel_measurement(
    order_id: str,
    payload: DHLParcelMeasurementRequest,
    admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    """Record the hub scale weight and box dimensions of the sealed parcel.

    Measurements are validated against DHL Express single-piece limits and
    normalized (whole centimetres, longest side first). An unbooked package is
    repacked to a new audited version; booked parcels cannot be re-measured.
    """
    try:
        parsed_order_id = UUID(order_id)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Invalid order id"
        ) from exc

    from app.services.dhl.hub_preparation import (
        HubMeasurementConflictError,
        HubParcelMeasurement,
        record_hub_parcel_measurement,
    )
    from app.services.dhl.parcel_limits import ParcelValidationError, normalize_dhl_parcel
    from app.services.shipping.box_presets import find_box_preset

    order = await db.scalar(select(Order).where(Order.id == parsed_order_id).with_for_update())
    if order is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Order not found")
    if order.fulfillment_status == FulfillmentStatus.CANCELLED:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Order is cancelled")
    if order.payment_status != PaymentStatus.PAID:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Parcel can only be measured for paid orders",
        )

    box_code = None
    if payload.box_preset_code:
        preset = await find_box_preset(db, payload.box_preset_code)
        if preset is None or not preset.is_active:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Unknown or inactive shipping box",
            )
        box_code = preset.code
    try:
        parcel = normalize_dhl_parcel(
            payload.weight_kg, payload.length_cm, payload.width_cm, payload.height_cm
        )
    except ParcelValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"message": "Parcel is not accepted by DHL Express", "errors": exc.errors},
        ) from exc

    try:
        await record_hub_parcel_measurement(
            db,
            order_id=parsed_order_id,
            actor_id=admin.id,
            parcel=HubParcelMeasurement(
                weight_kg=parcel.weight_kg,
                length_cm=parcel.length_cm,
                width_cm=parcel.width_cm,
                height_cm=parcel.height_cm,
                box_preset_code=box_code,
            ),
        )
        await db.commit()
    except HubMeasurementConflictError as exc:
        await db.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except ValueError as exc:
        await db.rollback()
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    return await get_order_detail(order_id=order_id, admin=admin, db=db)


@router.post("/{order_id}/dhl/bookings/{booking_id}/pickup", response_model=DHLPickupResult)
async def request_dhl_booking_pickup(
    order_id: str,
    booking_id: str,
    payload: Optional[DHLPickupRequest] = None,
    admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
    app_settings: Settings = Depends(get_app_settings),
):
    """Notify DHL Express for hub collection of a booked shipment (`POST /pickups`)."""
    try:
        parsed_order_id = UUID(order_id)
        parsed_booking_id = UUID(booking_id)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Invalid order or booking id",
        ) from exc

    request_body = payload or DHLPickupRequest()
    try:
        result = await request_hub_pickup(
            db,
            order_id=parsed_order_id,
            admin=admin,
            settings=app_settings,
            command=PickupRequestCommand(
                booking_id=parsed_booking_id,
                planned_pickup_at=request_body.planned_pickup_at,
                close_time=request_body.close_time,
                location=request_body.location,
                special_instruction=request_body.special_instruction,
            ),
        )
        await db.commit()
    except ShipmentPhase4UnavailableError as exc:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except ShipmentPhase4ConflictError as exc:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc
    except ShipmentPhase4Error as exc:
        await db.rollback()
        detail = str(exc)
        status_code = (
            status.HTTP_404_NOT_FOUND
            if "not found" in detail
            else status.HTTP_400_BAD_REQUEST
        )
        raise HTTPException(status_code=status_code, detail=detail) from exc

    order = (
        await db.execute(select(Order).where(Order.id == parsed_order_id))
    ).scalar_one_or_none()
    if order is not None:
        await _broadcast_order_update(order)
    return DHLPickupResult.model_validate(result)
