"""Order management endpoints"""

from app.services.commerce_features import shopping_currency

from typing import Optional, List, Dict, Any
from fastapi import APIRouter, Depends, HTTPException, status, Query, Header
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, update, func
from sqlalchemy.orm import selectinload
from uuid import UUID, uuid4, uuid5
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
import base64
import hashlib
import hmac
import json
import secrets
import logging

from app.core.database import get_db
from app.services.vendor_visibility import customer_visible_vendor_product_filter
from app.models.user import User, UserRole
from app.models.order import (
    CUSTOMER_ORDER_HISTORY_STATUSES,
    FulfillmentStatus,
    Order,
    OrderItem,
    PaymentStatus,
)
from app.models.product import (
    Product,
    ProductVariant,
    ProductStatus,
    Variation,
    SizeStock,
)
from app.models.payment import Payment
from app.models.address import Address
from app.services.shipping.manual_rates import manual_rates_query
from app.services.shipping.provider_settings import (
    require_manual_order_pricing,
    shipping_provider_settings,
)
from app.models.vendor import Vendor
from app.models.fulfillment_cohort import (
    CohortItemAllocation,
    FulfillmentCohort,
    FulfillmentReadinessType,
)
from app.models.setting import Setting
from app.models.stock_payment_persistence import (
    PaymentAttempt,
    StockReservation,
    coordinate_catalog_write,
)
from app.services.dhl.shipments import (
    ShipmentPhase4ConflictError,
    ensure_order_cancellation_allowed,
)
from app.services.dhl.rating import derive_sandbox_cohort_id
from app.schemas.order import (
    CheckoutQuote,
    CheckoutQuoteItem,
    OrderCreate,
    OrderUpdate,
    OrderResponse,
    OrderListResponse,
    OrderCancelRequest,
    OrderReviewRequest,
    OrderReviewResponse,
    OrderSummary,
)
from app.api.dependencies import get_current_active_user, get_optional_user
from app.schemas.product import (
    normalize_color_value,
    unique_variations_by_color,
    unique_variations_by_size,
    applied_sale_type,
    find_size_stock,
    product_effective_base_price,
    resolve_legacy_variant_pricing,
    resolve_variation_pricing,
    SALE_TYPE_CLEARANCE,
)
from app.services.email_service import email_service
from app.services.vendor_notification_service import VendorNotificationService
from app.services.commission import get_vendor_commission_rate
from app.core.config import settings
from app.services.checkout.capabilities import (
    issue_checkout_capability,
    authorize_checkout_actor,
)
from app.services.shipping.capabilities import domestic_shipping_capabilities
from app.services.fulfillment.contracts import resolve_country_code
from app.services.checkout.reservations import release_active_order_reservations
from app.services.promo_code_service import (
    evaluate_promo_code,
    format_promo_money,
)

router = APIRouter(prefix="/orders", tags=["Orders"])
logger = logging.getLogger(__name__)
SUPPORTED_ORDER_CURRENCIES = {"NGN", "USD"}


def _domestic_checkout_is_enforced(
    *, customer_id: UUID, country: str, currency: str, shipping_provider: str = "manual"
) -> bool:
    """Assign only explicitly eligible new orders; absence never implies domestic."""
    country_code = resolve_country_code(country)
    if (
        shipping_provider in ("shipbubble", "combined")
        and settings.shipbubble_configured
        and country_code == "NG"
        and currency in SUPPORTED_ORDER_CURRENCIES
    ):
        return True
    if not settings.DOMESTIC_CHECKOUT_PREREQUISITES_ENABLED:
        return False
    dhl_env_ok = settings.DHL_ENVIRONMENT == "sandbox" or (
        settings.DHL_ENVIRONMENT == "production"
        and bool(getattr(settings, "DHL_LIVE_ENABLED", False))
    )
    if (
        (
            settings.ENVIRONMENT == "production"
            and shipping_provider not in ("dhl", "combined")
            and not bool(getattr(settings, "DHL_LIVE_ENABLED", False))
        )
        or not dhl_env_ok
    ):
        return False
    supported_countries = getattr(
        settings, "dhl_supported_country_codes", frozenset({"NG"})
    )
    if country_code not in supported_countries or currency not in SUPPORTED_ORDER_CURRENCIES:
        return False
    if customer_id in settings.domestic_checkout_cohort_ids:
        return True
    percentage = settings.DOMESTIC_CHECKOUT_COHORT_PERCENTAGE
    if percentage <= 0:
        return False
    bucket = int(hashlib.sha256(customer_id.bytes).hexdigest()[:8], 16) % 100
    return bucket < percentage


def _inventory_snapshot(product: Product, *, stock_source: str, stock_id: UUID) -> dict:
    policy = "made_to_order" if product.made_to_order else "stock_managed"
    subject_kind = None if product.made_to_order else stock_source
    subject_id = None if product.made_to_order else stock_id
    version = f"product:{product.id}:checkout-v1"
    evidence = json.dumps(
        {
            "made_to_order": bool(product.made_to_order),
            "product_id": str(product.id),
            "subject_id": str(subject_id) if subject_id else None,
            "subject_kind": subject_kind,
            "version": version,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    return {
        "inventory_policy": policy,
        "inventory_subject_kind": subject_kind,
        "inventory_subject_id": subject_id,
        "inventory_source_product_id": product.id,
        "inventory_source_catalogue_version": version,
        "inventory_source_evidence_hash": hashlib.sha256(evidence).hexdigest(),
        "inventory_policy_snapshot_at": func.statement_timestamp(),
    }


# Tax rate (VAT 7.5% in Nigeria)
TAX_RATE = Decimal("0.075")


def _as_decimal(value) -> Decimal:
    if isinstance(value, Decimal):
        return value
    if value is None:
        return Decimal("0.00")
    return Decimal(str(value))


def _build_admin_recipients(admin_users: List[User]) -> List[Dict[str, str]]:
    recipients = [
        {"email": user.email, "name": user.full_name or "Admin"}
        for user in admin_users
        if user.email
    ]
    if settings.ADMIN_EMAIL and all(
        recipient["email"] != settings.ADMIN_EMAIL for recipient in recipients
    ):
        recipients.append({"email": settings.ADMIN_EMAIL, "name": "Admin"})
    return recipients


def _normalize_currency(currency: Optional[str]) -> str:
    normalized = (currency or "NGN").upper()
    if normalized not in SUPPORTED_ORDER_CURRENCIES:
        return "NGN"
    return normalized


async def _get_usd_to_ngn_rate(db: AsyncSession) -> Decimal:
    result = await db.execute(
        select(Setting).where(Setting.key == "exchange_rate_usd_to_ngn")
    )
    setting = result.scalar_one_or_none()
    if not setting:
        return Decimal("833")

    try:
        return Decimal(str(setting.value))
    except Exception:
        return Decimal("833")


def _convert_currency(
    amount: Decimal,
    from_currency: str,
    to_currency: str,
    usd_to_ngn_rate: Decimal,
) -> Decimal:
    source = _normalize_currency(from_currency)
    target = _normalize_currency(to_currency)

    if source == target:
        return amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    if source == "USD" and target == "NGN":
        return (amount * usd_to_ngn_rate).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )

    if source == "NGN" and target == "USD":
        return (amount / usd_to_ngn_rate).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )

    return amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _resolve_product_image_url(
    product: Product, variant_details: Optional[Dict[str, str]]
) -> Optional[str]:
    if variant_details and product.variations:
        variation_id = variant_details.get("variation_id")
        if variation_id:
            for variation in product.variations:
                if str(variation.id) == str(variation_id) and variation.images:
                    return variation.images[0]

    if product.images:
        primary = next((image for image in product.images if image.is_primary), None)
        selected = primary or product.images[0]
        return selected.thumbnail_url or selected.image_url

    return None


def _resolve_order_currency(order: Order) -> str:
    if getattr(order, "currency", None):
        return _normalize_currency(order.currency)
    if not getattr(order, "payments", None):
        return "NGN"
    latest_payment = max(
        order.payments, key=lambda payment: payment.created_at or datetime.min
    )
    return latest_payment.currency or "NGN"


PROMO_EXCLUDES_SALE_ITEMS_MESSAGE = (
    "Promo codes can't be used on sale or clearance items"
)


def _with_sale_snapshot(
    details: dict, sale_type: Optional[str], regular_price: Optional[Decimal]
) -> dict:
    """Snapshot the sale applied to an order line into its variant details (SOMA-34).

    The snapshot drives returns eligibility (clearance is final sale) and keeps
    the original price for reporting without changing order math.
    """
    if sale_type:
        details["sale_type"] = sale_type
        if regular_price is not None:
            details["regular_unit_price"] = str(regular_price)
    return details


def resolve_product_unit_price(product: Product) -> dict:
    """Price a product purchased without a variant (SOMA-34 sale gating)."""
    unit_price = product_effective_base_price(product)
    compare_at_price = product.compare_at_price
    sale_type = (
        applied_sale_type(product, unit_price, compare_at_price)
        if compare_at_price is not None
        else None
    )
    details = _with_sale_snapshot({}, sale_type, compare_at_price) if sale_type else None
    return {"unit_price": unit_price, "sale_type": sale_type, "variant_details": details}


def is_final_sale_details(variant_details: Optional[dict]) -> bool:
    """Whether an order line was bought as clearance (final sale, no returns)."""
    return bool(variant_details) and (variant_details or {}).get("sale_type") == SALE_TYPE_CLEARANCE


async def resolve_order_variant(
    db: AsyncSession, product: Product, variant_id: str
) -> dict:
    """Resolve variant data across legacy variants and vendor variations."""
    variant_result = await db.execute(
        select(ProductVariant).where(ProductVariant.id == variant_id)
    )
    variant = variant_result.scalar_one_or_none()

    if variant and variant.product_id == product.id:
        matching_variation = unique_variations_by_color(product.variations or []).get(
            normalize_color_value(variant.color)
        )
        if matching_variation is None:
            matching_variation = unique_variations_by_size(product.variations or []).get(
                normalize_color_value(variant.size)
            )
        unit_price = variant.price
        regular_price = None
        if (
            matching_variation is not None
            and (
                matching_variation.price is not None
                or matching_variation.sale_price is not None
                or matching_variation.inherits_price is True
                or matching_variation.inherits_sale_price is True
            )
        ):
            unit_price, regular_price = resolve_variation_pricing(
                product,
                matching_variation,
                find_size_stock(matching_variation, variant.size),
            )
        elif matching_variation is None:
            # Legacy size row: product compare-at sale plus optional per-size
            # sale price, gated by the sale switch/window (SOMA-34).
            unit_price, legacy_regular = resolve_legacy_variant_pricing(product, variant)
            regular_price = legacy_regular if unit_price < legacy_regular else None
        sale_type = applied_sale_type(product, unit_price, regular_price)
        variant_stock = (
            variant.stock
            if (product.made_to_order or getattr(variant, "is_available", True))
            else 0
        )
        if product.made_to_order:
            variant_stock = max(variant_stock, 999999)
        return {
            "variant_id": variant.id,
            "unit_price": unit_price,
            "stock": variant_stock,
            "sale_type": sale_type,
            "variant_details": _with_sale_snapshot({
                "size": variant.size,
                "color": variant.color,
                "color_hex": variant.color_hex,
                "variation_id": str(matching_variation.id) if matching_variation else None,
            }, sale_type, regular_price),
            "stock_source": "product_variant",
            "stock_id": variant.id,
        }

    size_stock_result = await db.execute(
        select(SizeStock, Variation)
        .join(Variation, SizeStock.variation_id == Variation.id)
        .where(SizeStock.id == variant_id, Variation.product_id == product.id)
    )
    size_stock_row = size_stock_result.first()

    if size_stock_row:
        size_stock, variation = size_stock_row
        if not getattr(variation, "is_active", True):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Selected variation for '{product.title}' is not available",
            )
        unit_price, regular_price = resolve_variation_pricing(product, variation, size_stock)
        sale_type = applied_sale_type(product, unit_price, regular_price)
        available_stock = size_stock.stock
        if product.made_to_order:
            available_stock = max(available_stock, 999999)
        color_variations = unique_variations_by_color(product.variations or [])
        sole_color = (
            next(iter(color_variations.values()))
            if len(color_variations) == 1
            else None
        )
        return {
            "variant_id": None,
            "unit_price": unit_price,
            "stock": available_stock,
            "sale_type": sale_type,
            "variant_details": _with_sale_snapshot({
                "size": getattr(size_stock.size, "value", str(size_stock.size)),
                "color": (
                    sole_color.title
                    if str(getattr(variation, "type", "color")).casefold() == "size" and sole_color is not None
                    else None
                    if str(getattr(variation, "type", "color")).casefold() == "size"
                    else variation.title
                ),
                "color_hex": (
                    sole_color.color_hex
                    if str(getattr(variation, "type", "color")).casefold() == "size" and sole_color is not None
                    else None
                    if str(getattr(variation, "type", "color")).casefold() == "size"
                    else variation.color_hex
                ),
                "size_stock_id": str(size_stock.id),
                "variation_id": str(variation.id),
            }, sale_type, regular_price),
            "stock_source": "size_stock",
            "stock_id": size_stock.id,
        }

    variation_result = await db.execute(
        select(Variation).where(
            Variation.id == variant_id, Variation.product_id == product.id
        )
    )
    variation = variation_result.scalar_one_or_none()

    if variation:
        if not getattr(variation, "is_active", True):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Selected variation for '{product.title}' is not available",
            )
        if product.variants or (variation.is_active and bool(variation.size_stocks)):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Select a purchasable variant or size stock for this product",
            )
        unit_price, regular_price = resolve_variation_pricing(product, variation)
        sale_type = applied_sale_type(product, unit_price, regular_price)
        available_stock = product.total_stock
        if product.made_to_order:
            available_stock = max(available_stock, 999999)
        return {
            "variant_id": None,
            "unit_price": unit_price,
            "stock": available_stock,
            "sale_type": sale_type,
            "variant_details": _with_sale_snapshot({
                "size": variation.title if str(getattr(variation, "type", "color")).casefold() == "size" else None,
                "color": None if str(getattr(variation, "type", "color")).casefold() == "size" else variation.title,
                "color_hex": variation.color_hex,
                "variation_id": str(variation.id),
            }, sale_type, regular_price),
            "stock_source": "product",
            "stock_id": product.id,
        }

    raise HTTPException(
        status_code=status.HTTP_404_NOT_FOUND, detail=f"Variant {variant_id} not found"
    )


def generate_order_number() -> str:
    """Generate a unique order number"""
    timestamp = datetime.now().strftime("%Y%m%d")
    random_part = secrets.token_hex(4).upper()
    return f"SHP-{timestamp}-{random_part}"


async def send_vendor_order_notification(
    vendor_id: str,
    order_id: str,
    order_number: str,
    order_date: datetime,
    items: list,
    total_payout: float,
    scheduled_pickup_date: Optional[datetime] = None,
    fulfillment_status: Optional[Any] = None,
):
    """
    Background task to send vendor order notification email
    """
    from app.core.database import get_db_context
    from app.models.order import Order, PaymentStatus

    async with get_db_context() as db:
        order = await db.get(Order, UUID(str(order_id)) if isinstance(order_id, str) else order_id)
        if order is not None:
            payment_status = getattr(order, "payment_status", None)
            if payment_status != PaymentStatus.PAID and payment_status != "paid":
                logger.warning(
                    "[Order Email] Suppressing background vendor email for order_id=%s order=%s: payment status is %s (not paid)",
                    order_id,
                    order_number,
                    payment_status,
                )
                return

        vendor_notification_service = VendorNotificationService(email_service)
        try:
            await vendor_notification_service.send_order_notification(
                db=db,
                vendor_id=vendor_id,
                order_id=order_id,
                order_number=order_number,
                order_date=order_date,
                items=items,
                total_payout=total_payout,
                scheduled_pickup_date=scheduled_pickup_date,
                fulfillment_status=fulfillment_status or (getattr(order, "fulfillment_status", None) if order else None),
            )
            logger.info(
                "[Order Email] Vendor email queued for vendor_id=%s order=%s items=%s",
                vendor_id,
                order_number,
                len(items),
            )
        except Exception as exc:
            logger.exception(
                "[Order Email] Vendor email failed for vendor_id=%s order=%s: %s",
                vendor_id,
                order_number,
                exc,
            )


async def calculate_order_totals(
    items_data: list, shipping_cost: Decimal, discount_amount: Decimal = Decimal("0.00")
) -> dict:
    """Calculate order totals"""
    subtotal = sum(Decimal(str(item.get("subtotal", 0))) for item in items_data)
    shipping_cost_decimal = _as_decimal(shipping_cost)
    discount_decimal = _as_decimal(discount_amount)
    tax_amount = (subtotal + shipping_cost_decimal) * TAX_RATE
    total_amount = subtotal + shipping_cost_decimal + tax_amount - discount_decimal

    return {
        "subtotal": subtotal,
        "shipping_cost": shipping_cost_decimal,
        "tax_amount": tax_amount,
        "discount_amount": discount_decimal,
        "total_amount": total_amount,
    }


CHECKOUT_QUOTE_TTL_SECONDS = 900


def _quantize_money(value: Any) -> Decimal:
    return _as_decimal(value).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _checkout_quote_secret() -> bytes:
    secret = getattr(settings, "SECRET_KEY", None) or "shopsoma-checkout-quote-secret"
    return str(secret).encode("utf-8")


def _quote_item_key(product_id: Any, variant_id: Any) -> str:
    return f"{str(product_id)}:{str(variant_id) if variant_id else ''}"


def _sign_checkout_quote_payload(payload: Dict[str, Any]) -> str:
    payload_bytes = json.dumps(
        payload, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    payload_b64 = base64.urlsafe_b64encode(payload_bytes).decode("ascii").rstrip("=")
    signature = hmac.new(
        _checkout_quote_secret(),
        payload_b64.encode("ascii"),
        hashlib.sha256,
    ).hexdigest()
    return f"v1.{payload_b64}.{signature}"


def _decode_checkout_quote_token(
    token: str, *, allow_expired: bool = False
) -> Dict[str, Any]:
    if not token or not isinstance(token, str):
        raise ValueError("invalid_quote")
    parts = token.split(".")
    if len(parts) != 3 or parts[0] != "v1":
        raise ValueError("invalid_quote")
    _, payload_b64, signature = parts
    expected_signature = hmac.new(
        _checkout_quote_secret(),
        payload_b64.encode("ascii"),
        hashlib.sha256,
    ).hexdigest()
    if not hmac.compare_digest(signature, expected_signature):
        raise ValueError("invalid_quote")
    padded = payload_b64 + "=" * (-len(payload_b64) % 4)
    try:
        payload = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
    except Exception as exc:
        raise ValueError("invalid_quote") from exc
    if not isinstance(payload, dict):
        raise ValueError("invalid_quote")
    exp_raw = payload.get("exp")
    if not exp_raw:
        raise ValueError("invalid_quote")
    try:
        expires_at = datetime.fromisoformat(str(exp_raw))
    except Exception as exc:
        raise ValueError("invalid_quote") from exc
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    if not allow_expired and datetime.now(timezone.utc) > expires_at:
        raise ValueError("expired_quote")
    return payload


def build_checkout_quote(
    *,
    items: List[Dict[str, Any]],
    currency: str,
    subtotal: Decimal,
    shipping_cost: Decimal,
    tax_amount: Decimal,
    discount_amount: Decimal,
    total_amount: Decimal,
    shipping_rate_id: Optional[str] = None,
    promo_code: Optional[str] = None,
    prior_quote_payload: Optional[Dict[str, Any]] = None,
    now: Optional[datetime] = None,
) -> CheckoutQuote:
    issued_at = now or datetime.now(timezone.utc)
    expires_at = issued_at + timedelta(seconds=CHECKOUT_QUOTE_TTL_SECONDS)

    prior_prices: Dict[str, Decimal] = {}
    if isinstance(prior_quote_payload, dict):
        for prior_item in prior_quote_payload.get("items") or []:
            if isinstance(prior_item, dict) and prior_item.get("unit_price") is not None:
                key = _quote_item_key(
                    prior_item.get("product_id"), prior_item.get("variant_id")
                )
                prior_prices[key] = _quantize_money(prior_item["unit_price"])

    quote_items: List[CheckoutQuoteItem] = []
    has_price_changes = False

    for item in items:
        live_unit_price = _quantize_money(item["unit_price"])
        live_subtotal = _quantize_money(item["subtotal"])
        key = _quote_item_key(item.get("product_id"), item.get("variant_id"))

        prior_unit_price = prior_prices.get(key)
        expected_raw = item.get("expected_unit_price")
        expected_unit_price = (
            _quantize_money(expected_raw) if expected_raw is not None else None
        )

        previous_unit_price: Optional[Decimal] = None
        price_changed = False
        if prior_unit_price is not None and prior_unit_price != live_unit_price:
            previous_unit_price = prior_unit_price
            price_changed = True
        elif expected_unit_price is not None and expected_unit_price != live_unit_price:
            previous_unit_price = expected_unit_price
            price_changed = True

        if price_changed:
            has_price_changes = True

        quote_items.append(
            CheckoutQuoteItem(
                product_id=str(item["product_id"]),
                variant_id=(
                    str(item["variant_id"]) if item.get("variant_id") else None
                ),
                product_title=str(item["product_title"]),
                variant_details=item.get("variant_details"),
                quantity=int(item["quantity"]),
                currency=currency,
                unit_price=live_unit_price,
                subtotal=live_subtotal,
                previous_unit_price=previous_unit_price,
                price_changed=price_changed,
            )
        )

    quantized_subtotal = _quantize_money(subtotal)
    quantized_shipping = _quantize_money(shipping_cost)
    quantized_tax = _quantize_money(tax_amount)
    quantized_discount = _quantize_money(discount_amount)
    quantized_total = _quantize_money(total_amount)

    token_payload = {
        "v": 1,
        "iat": issued_at.isoformat(),
        "exp": expires_at.isoformat(),
        "currency": currency,
        "subtotal": str(quantized_subtotal),
        "shipping_cost": str(quantized_shipping),
        "tax_amount": str(quantized_tax),
        "discount_amount": str(quantized_discount),
        "total_amount": str(quantized_total),
        "shipping_rate_id": str(shipping_rate_id) if shipping_rate_id else None,
        "promo_code": promo_code.upper() if promo_code else None,
        "items": [
            {
                "product_id": qi.product_id,
                "variant_id": qi.variant_id,
                "quantity": qi.quantity,
                "unit_price": str(qi.unit_price),
                "subtotal": str(qi.subtotal),
            }
            for qi in quote_items
        ],
    }
    quote_token = _sign_checkout_quote_payload(token_payload)
    price_change_message = (
        "Item prices have changed since you last reviewed your bag. "
        "Please review and confirm the updated prices before placing your order."
        if has_price_changes
        else None
    )

    return CheckoutQuote(
        quote_token=quote_token,
        issued_at=issued_at,
        expires_at=expires_at,
        ttl_seconds=CHECKOUT_QUOTE_TTL_SECONDS,
        currency=currency,
        subtotal=quantized_subtotal,
        shipping_cost=quantized_shipping,
        tax_amount=quantized_tax,
        discount_amount=quantized_discount,
        total_amount=quantized_total,
        items=quote_items,
        has_price_changes=has_price_changes,
        price_change_message=price_change_message,
    )


def _price_changes_from_quote(quote: CheckoutQuote) -> List[Dict[str, Any]]:
    return [
        {
            "product_id": item.product_id,
            "variant_id": item.variant_id,
            "product_title": item.product_title,
            "previous_unit_price": (
                str(item.previous_unit_price)
                if item.previous_unit_price is not None
                else None
            ),
            "current_unit_price": str(item.unit_price),
            "currency": item.currency,
        }
        for item in quote.items
        if item.price_changed
    ]


@router.post("/review", response_model=OrderReviewResponse)
async def review_order(
    review_data: OrderReviewRequest,
    current_user: Optional[User] = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Review an order before creation - calculates totals, validates items, finds shipping rate

    Returns order summary with:
    - Item details with pricing
    - Shipping options
    - Tax calculation
    - Total amount
    - Applied promotions (if any)

    Works for both authenticated users and guest checkout.
    For guest checkout, provide guest_address instead of shipping_address_id.
    """
    # Validate shipping address
    checkout_currency = await shopping_currency(db, _normalize_currency(review_data.currency))
    usd_to_ngn_rate = await _get_usd_to_ngn_rate(db)
    shipping_address = None
    guest_shipping_state = None
    guest_shipping_country = None

    if review_data.shipping_address_id:
        # Authenticated user with saved address
        if current_user is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Authentication required for a saved shipping address",
            )
        address_query = select(Address).where(
            Address.id == review_data.shipping_address_id,
            Address.user_id == current_user.id,
        )

        address_result = await db.execute(address_query)
        shipping_address = address_result.scalar_one_or_none()

        if not shipping_address:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Shipping address not found",
            )
    elif review_data.guest_address:
        # Guest checkout with inline address
        guest_shipping_state = review_data.guest_address.state
        guest_shipping_country = review_data.guest_address.country
    else:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Either shipping_address_id or guest_address must be provided",
        )

    # Collect and validate items
    items_details = []
    subtotal = Decimal("0.00")
    promo_eligible_subtotal = Decimal("0.00")
    requested_by_subject: dict[tuple[str, UUID], int] = {}

    for item in review_data.items:
        # Get product
        product_query = (
            select(Product)
            .options(
                selectinload(Product.variants),
                selectinload(Product.variations).selectinload(Variation.size_stocks),
                selectinload(Product.vendor),
            )
            .where(
                Product.id == item.product_id,
                customer_visible_vendor_product_filter(),
            )
        )

        product_result = await db.execute(product_query)
        product = product_result.scalar_one_or_none()

        if not product:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Product {item.product_id} not found",
            )

        if product.status != ProductStatus.ACTIVE:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Product '{product.title}' is not available",
            )

        if product.variations and not item.variant_id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"A variation must be selected for '{product.title}'",
            )

        # Get variant if specified
        variant_id_for_response = None
        base_pricing = resolve_product_unit_price(product)
        unit_price = base_pricing["unit_price"]
        line_sale_type = base_pricing["sale_type"]
        stock = product.total_stock
        variant_details = base_pricing["variant_details"]
        stock_source = "product"
        stock_id = product.id

        if item.variant_id:
            resolved_variant = await resolve_order_variant(
                db, product, str(item.variant_id)
            )
            variant_id_for_response = item.variant_id
            unit_price = resolved_variant["unit_price"]
            stock = resolved_variant["stock"]
            variant_details = resolved_variant["variant_details"]
            line_sale_type = resolved_variant.get("sale_type")
            stock_source = resolved_variant["stock_source"]
            stock_id = resolved_variant["stock_id"]

        # Check stock (aggregating duplicate line items for the same inventory subject)
        if not product.made_to_order:
            subject_key = (stock_source, stock_id)
            requested_by_subject[subject_key] = requested_by_subject.get(subject_key, 0) + item.quantity
            if stock < requested_by_subject[subject_key]:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Insufficient stock for '{product.title}'. Available: {stock}",
                )

        source_currency = _normalize_currency(product.currency)
        unit_price_decimal = _convert_currency(
            _as_decimal(unit_price),
            source_currency,
            checkout_currency,
            usd_to_ngn_rate,
        )
        item_subtotal = unit_price_decimal * Decimal(item.quantity)
        subtotal += item_subtotal
        if not line_sale_type:
            # Promo codes never discount sale or clearance lines (SOMA-34).
            promo_eligible_subtotal += item_subtotal

        items_details.append(
            {
                "product_id": str(product.id),
                "product_title": product.title,
                "variant_id": (
                    str(variant_id_for_response) if variant_id_for_response else None
                ),
                "variant_details": variant_details,
                "unit_price": float(unit_price_decimal),
                "currency": checkout_currency,
                "quantity": item.quantity,
                "subtotal": float(item_subtotal),
                "expected_unit_price": item.expected_unit_price,
                "vendor_name": (
                    product.vendor.business_name if product.vendor else "Shopsoma"
                ),
            }
        )

    await require_manual_order_pricing(db)

    # Calculate shipping
    # Use either saved address or guest address for shipping calculation
    shipping_country = (
        shipping_address.country if shipping_address else guest_shipping_country
    )
    shipping_state = (
        shipping_address.state if shipping_address else guest_shipping_state
    )

    shipping_rates = list((await db.scalars(manual_rates_query(shipping_country, shipping_state))).all())
    shipping_rates = [rate for rate in shipping_rates if (
        rate.min_order_value is None or _convert_currency(_as_decimal(rate.min_order_value), "NGN", checkout_currency, usd_to_ngn_rate) <= subtotal
    ) and (
        rate.max_order_value is None or _convert_currency(_as_decimal(rate.max_order_value), "NGN", checkout_currency, usd_to_ngn_rate) >= subtotal
    )]

    if not shipping_rates:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"No shipping available for {shipping_state}, {shipping_country}",
        )

    selected_rate = next((r for r in shipping_rates if r.is_default), shipping_rates[0])
    if review_data.shipping_rate_id:
        if not any(r.id == review_data.shipping_rate_id for r in shipping_rates):
            raise HTTPException(status_code=422, detail="Selected shipping rate is not eligible")
        selected_rate = (
            next(
                (r for r in shipping_rates if r.id == review_data.shipping_rate_id),
                None,
            )
            or selected_rate
        )

    shipping_cost = _convert_currency(
        _as_decimal(selected_rate.base_rate),
        "NGN",
        checkout_currency,
        usd_to_ngn_rate,
    )

    # Calculate discount (if promo code provided)
    discount_amount = Decimal("0.00")
    applied_promo = None
    normalized_promo_code = review_data.promo_code.strip().upper() if review_data.promo_code else None
    if normalized_promo_code:
        if promo_eligible_subtotal <= 0:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=PROMO_EXCLUDES_SALE_ITEMS_MESSAGE,
            )
        promo_eval = await evaluate_promo_code(
            db=db,
            code=normalized_promo_code,
            subtotal=promo_eligible_subtotal,
            currency=checkout_currency,
            usd_to_ngn_rate=usd_to_ngn_rate,
            user_id=current_user.id if current_user else None,
            customer_email=review_data.customer_email,
        )
        if not promo_eval.valid:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=promo_eval.message or "Invalid promo code",
            )
        discount_amount = promo_eval.discount_amount
        normalized_promo_code = promo_eval.code
        applied_promo = {
            "code": promo_eval.code,
            "discount_type": promo_eval.discount_type.value if promo_eval.discount_type else None,
            "discount_value": float(promo_eval.discount_value) if promo_eval.discount_value is not None else None,
            "discount_amount": float(promo_eval.discount_amount),
            "message": format_promo_money(promo_eval.discount_amount, checkout_currency),
        }

    # Calculate totals
    tax_amount = _quantize_money((subtotal + shipping_cost) * TAX_RATE)
    total_amount = _quantize_money(
        subtotal + shipping_cost + tax_amount - discount_amount
    )

    prior_quote_payload = None
    if review_data.quote_token:
        try:
            prior_quote_payload = _decode_checkout_quote_token(
                review_data.quote_token, allow_expired=True
            )
        except ValueError:
            prior_quote_payload = None

    checkout_quote = build_checkout_quote(
        items=items_details,
        currency=checkout_currency,
        subtotal=subtotal,
        shipping_cost=shipping_cost,
        tax_amount=tax_amount,
        discount_amount=discount_amount,
        total_amount=total_amount,
        shipping_rate_id=str(selected_rate.id),
        promo_code=normalized_promo_code,
        prior_quote_payload=prior_quote_payload,
    )

    for detail_item, quote_item in zip(items_details, checkout_quote.items):
        detail_item.pop("expected_unit_price", None)
        detail_item["previous_unit_price"] = (
            float(quote_item.previous_unit_price)
            if quote_item.previous_unit_price is not None
            else None
        )
        detail_item["price_changed"] = quote_item.price_changed

    summary = OrderSummary(
        currency=checkout_currency,
        subtotal=subtotal,
        shipping_cost=shipping_cost,
        tax_amount=tax_amount,
        discount_amount=discount_amount,
        total_amount=total_amount,
        items_count=sum(item.quantity for item in review_data.items),
        estimated_delivery_days=selected_rate.max_delivery_days,
    )

    return OrderReviewResponse(
        summary=summary,
        items=items_details,
        shipping_rate={
            "id": str(selected_rate.id),
            "name": selected_rate.name,
            "description": selected_rate.description,
            "cost": float(shipping_cost),
            "min_days": selected_rate.min_delivery_days,
            "max_days": selected_rate.max_delivery_days,
        },
        applied_promo=applied_promo,
        checkout_quote=checkout_quote,
    )


@router.post("", response_model=OrderResponse, status_code=status.HTTP_201_CREATED)
async def create_order(
    order_data: OrderCreate,
    current_user: Optional[User] = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Create a new order

    - **items**: List of order items (product_id, variant_id, quantity)
    - **shipping_address_id**: Shipping address ID
    - **billing_address_id**: Billing address ID (defaults to shipping)
    - **customer_notes**: Optional notes from customer
    - **promo_code**: Optional promo code

    The order is created with PENDING payment and fulfillment status.
    Works for both authenticated users and guest checkout.
    For guest checkout, provide guest_address and customer_email.
    """
    checkout_currency = await shopping_currency(db, _normalize_currency(order_data.currency))
    usd_to_ngn_rate = await _get_usd_to_ngn_rate(db)

    # Handle shipping address - either from ID or create from guest data
    shipping_address = None
    shipping_address_id = None
    billing_address_id = None
    customer_id_for_order = None
    guest_user = None
    guest_addr = None
    created_new_guest_user = False

    if order_data.shipping_address_id:
        # Authenticated user with saved address
        if current_user is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Authentication required for a saved shipping address",
            )
        shipping_addr_query = select(Address).where(
            Address.id == order_data.shipping_address_id,
            Address.user_id == current_user.id,
        )

        shipping_result = await db.execute(shipping_addr_query)
        shipping_address = shipping_result.scalar_one_or_none()

        if not shipping_address:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Shipping address not found",
            )

        shipping_address_id = shipping_address.id
        billing_address_id = (
            order_data.billing_address_id or order_data.shipping_address_id
        )
        customer_id_for_order = current_user.id

    elif order_data.guest_address:
        if not order_data.customer_email:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Customer email required for guest checkout",
            )

        user_result = await db.execute(
            select(User)
            .where(User.email == order_data.customer_email)
            .with_for_update()
        )
        guest_user = user_result.scalar_one_or_none()

        if guest_user:
            reusable_passwordless_guest = (
                guest_user.role == UserRole.CUSTOMER
                and guest_user.is_guest_created is True
                and guest_user.hashed_password is None
                and guest_user.is_active is True
            )
            if not reusable_passwordless_guest:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="An account already uses this email; log in to continue",
                )
        else:
            guest_user = User(
                id=uuid4(),
                email=order_data.customer_email,
                full_name=order_data.guest_address.full_name,
                hashed_password=None,
                is_active=True,
                role=UserRole.CUSTOMER,
                is_guest_created=True,
            )
            created_new_guest_user = True

        guest_addr = Address(
            id=uuid4(),
            user_id=guest_user.id,
            **order_data.guest_address.model_dump(),
        )

        shipping_address = guest_addr
        shipping_address_id = guest_addr.id
        billing_address_id = guest_addr.id
        customer_id_for_order = guest_user.id

    else:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Either shipping_address_id or guest_address must be provided",
        )

    effective_shipping_settings = await shipping_provider_settings(db)
    enforced_checkout = _domestic_checkout_is_enforced(
        customer_id=customer_id_for_order,
        country=shipping_address.country,
        currency=checkout_currency,
        shipping_provider=effective_shipping_settings.provider,
    )
    if (
        enforced_checkout
        and current_user is None
        and not settings.checkout_capability_configured
    ):
        raise HTTPException(status_code=503, detail="guest checkout is not available")

    # Process and validate items
    order_items = []
    quote_items_input = []
    order_item_media = {}
    stock_updates = []
    requested_by_subject: dict[tuple[str, UUID], int] = {}
    subtotal = Decimal("0.00")
    promo_eligible_subtotal = Decimal("0.00")

    for item_data in order_data.items:
        # Get product with vendor
        product_query = (
            select(Product)
            .options(
                selectinload(Product.vendor),
                selectinload(Product.images),
                selectinload(Product.variants),
                selectinload(Product.variations).selectinload(Variation.size_stocks),
            )
            .where(
                Product.id == item_data.product_id,
                customer_visible_vendor_product_filter(),
            )
        )

        product_result = await db.execute(product_query)
        product = product_result.scalar_one_or_none()

        if not product or product.status != ProductStatus.ACTIVE:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Product {item_data.product_id} not available",
            )

        if product.variations and not item_data.variant_id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"A variation must be selected for '{product.title}'",
            )

        # Get variant if specified
        order_variant_id = None
        base_pricing = resolve_product_unit_price(product)
        unit_price = base_pricing["unit_price"]
        line_sale_type = base_pricing["sale_type"]
        stock = product.total_stock
        variant_details = base_pricing["variant_details"]
        stock_source = "product"
        stock_id = product.id

        if item_data.variant_id:
            resolved_variant = await resolve_order_variant(
                db, product, str(item_data.variant_id)
            )
            order_variant_id = resolved_variant["variant_id"]
            unit_price = resolved_variant["unit_price"]
            stock = resolved_variant["stock"]
            variant_details = resolved_variant["variant_details"]
            line_sale_type = resolved_variant.get("sale_type")
            stock_source = resolved_variant["stock_source"]
            stock_id = resolved_variant["stock_id"]

        # Check stock (aggregating duplicate line items for the same inventory subject)
        if not product.made_to_order:
            subject_key = (stock_source, stock_id)
            requested_by_subject[subject_key] = requested_by_subject.get(subject_key, 0) + item_data.quantity
            if stock < requested_by_subject[subject_key]:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Insufficient stock for '{product.title}'",
                )

        source_currency = _normalize_currency(product.currency)
        unit_price_decimal = _convert_currency(
            _as_decimal(unit_price),
            source_currency,
            checkout_currency,
            usd_to_ngn_rate,
        )
        item_subtotal = unit_price_decimal * Decimal(item_data.quantity)
        subtotal += item_subtotal
        if not line_sale_type:
            # Promo codes never discount sale or clearance lines (SOMA-34).
            promo_eligible_subtotal += item_subtotal

        # Snapshot vendor commission percentage at order creation so historical payouts stay stable.
        commission_rate = get_vendor_commission_rate(product.vendor)
        commission_fraction = commission_rate / Decimal("100")
        commission_amount = (item_subtotal * commission_fraction).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
        vendor_payout = (item_subtotal - commission_amount).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )

        order_item_values = {
            "product_id": product.id,
            "variant_id": order_variant_id,
            "vendor_id": product.vendor_id,
            "product_title": product.title,
            "variant_details": variant_details,
            "unit_price": unit_price_decimal,
            "currency": checkout_currency,
            "quantity": item_data.quantity,
            "subtotal": item_subtotal,
            "commission_rate": commission_rate,
            "commission_amount": commission_amount,
            "vendor_payout": vendor_payout,
        }
        if enforced_checkout:
            order_item_values.update(
                _inventory_snapshot(
                    product, stock_source=stock_source, stock_id=stock_id
                )
            )
        order_items.append(order_item_values)
        quote_items_input.append(
            {
                "product_id": str(product.id),
                "variant_id": (
                    str(item_data.variant_id) if item_data.variant_id else None
                ),
                "product_title": product.title,
                "variant_details": variant_details,
                "quantity": item_data.quantity,
                "currency": checkout_currency,
                "unit_price": unit_price_decimal,
                "subtotal": item_subtotal,
                "expected_unit_price": item_data.expected_unit_price,
            }
        )
        order_item_media[product.id] = _resolve_product_image_url(
            product, variant_details
        )

        if not product.made_to_order:
            stock_updates.append(
                {"source": stock_source, "id": stock_id, "quantity": item_data.quantity}
            )

    if not enforced_checkout:
        await require_manual_order_pricing(db)

    # Get shipping rate
    shipping_rates = list((await db.scalars(manual_rates_query(shipping_address.country, shipping_address.state))).all())
    shipping_rates = [rate for rate in shipping_rates if (
        rate.min_order_value is None or _convert_currency(_as_decimal(rate.min_order_value), "NGN", checkout_currency, usd_to_ngn_rate) <= subtotal
    ) and (
        rate.max_order_value is None or _convert_currency(_as_decimal(rate.max_order_value), "NGN", checkout_currency, usd_to_ngn_rate) >= subtotal
    )]

    if enforced_checkout and not effective_shipping_settings.readiness[effective_shipping_settings.provider]:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"{effective_shipping_settings.provider} is not available for secure checkout",
        )
    if not shipping_rates and not (
        enforced_checkout
        and (
            (effective_shipping_settings.provider == "dhl" and domestic_shipping_capabilities(settings).checkout_enabled)
            or (effective_shipping_settings.provider in ("shipbubble", "combined") and effective_shipping_settings.readiness[effective_shipping_settings.provider])
        )
    ):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No shipping available for this location",
        )

    if enforced_checkout:
        # Estimate options are created only after the order exists; no rate is
        # selected or priced into an enforced order at creation time.
        selected_rate = None
        shipping_cost = Decimal("0.00")
    else:
        selected_rate = next(
            (r for r in shipping_rates if r.is_default), shipping_rates[0]
        )
        if order_data.shipping_rate_id:
            if not any(r.id == order_data.shipping_rate_id for r in shipping_rates):
                raise HTTPException(status_code=422, detail="Selected shipping rate is not eligible")
            selected_rate = (
                next(
                    (r for r in shipping_rates if r.id == order_data.shipping_rate_id),
                    None,
                )
                or selected_rate
            )

        shipping_cost = _convert_currency(
            _as_decimal(selected_rate.base_rate),
            "NGN",
            checkout_currency,
            usd_to_ngn_rate,
        )

    # Calculate discount
    discount_amount = Decimal("0.00")
    applied_promo_id = None
    applied_promo_code = order_data.promo_code.strip().upper() if order_data.promo_code else None
    if applied_promo_code:
        if promo_eligible_subtotal <= 0:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=PROMO_EXCLUDES_SALE_ITEMS_MESSAGE,
            )
        promo_eval = await evaluate_promo_code(
            db=db,
            code=applied_promo_code,
            subtotal=promo_eligible_subtotal,
            currency=checkout_currency,
            usd_to_ngn_rate=usd_to_ngn_rate,
            user_id=current_user.id if current_user else None,
            customer_email=order_data.customer_email,
        )
        if not promo_eval.valid:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=promo_eval.message or "Invalid promo code",
            )
        discount_amount = promo_eval.discount_amount
        applied_promo_id = promo_eval.promo.id if promo_eval.promo else None
        applied_promo_code = promo_eval.code

    # Calculate totals
    tax_amount = _quantize_money((subtotal + shipping_cost) * TAX_RATE)
    total_amount = _quantize_money(
        subtotal + shipping_cost + tax_amount - discount_amount
    )

    quote_validation_required = bool(
        order_data.checkout_quote_token
        or order_data.require_quote
        or any(item.expected_unit_price is not None for item in order_data.items)
    )
    if quote_validation_required:
        prior_quote_payload = None
        if order_data.checkout_quote_token:
            try:
                prior_quote_payload = _decode_checkout_quote_token(
                    order_data.checkout_quote_token, allow_expired=True
                )
            except ValueError:
                prior_quote_payload = None

        live_quote = build_checkout_quote(
            items=quote_items_input,
            currency=checkout_currency,
            subtotal=subtotal,
            shipping_cost=shipping_cost,
            tax_amount=tax_amount,
            discount_amount=discount_amount,
            total_amount=total_amount,
            shipping_rate_id=str(selected_rate.id) if selected_rate else None,
            promo_code=applied_promo_code,
            prior_quote_payload=prior_quote_payload,
        )

        if live_quote.has_price_changes:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "code": "checkout_price_changed",
                    "message": live_quote.price_change_message,
                    "price_changes": _price_changes_from_quote(live_quote),
                    "checkout_quote": live_quote.model_dump(mode="json"),
                },
            )

        if order_data.require_quote and not order_data.checkout_quote_token:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "code": "checkout_quote_required",
                    "message": "A current checkout quote is required before placing your order. Please review and confirm the current prices.",
                    "price_changes": [],
                    "checkout_quote": live_quote.model_dump(mode="json"),
                },
            )

        if order_data.checkout_quote_token:
            try:
                verified_quote_payload = _decode_checkout_quote_token(
                    order_data.checkout_quote_token, allow_expired=False
                )
            except ValueError as exc:
                err_code = (
                    "checkout_quote_expired"
                    if str(exc) == "expired_quote"
                    else "checkout_quote_invalid"
                )
                err_msg = (
                    "Your checkout quote has expired. Please review and confirm the current prices before placing your order."
                    if err_code == "checkout_quote_expired"
                    else "Your checkout quote is invalid. Please review and confirm the current prices before placing your order."
                )
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail={
                        "code": err_code,
                        "message": err_msg,
                        "price_changes": _price_changes_from_quote(live_quote),
                        "checkout_quote": live_quote.model_dump(mode="json"),
                    },
                )

            quoted_items = verified_quote_payload.get("items") or []
            live_comparable_items = [
                {
                    "product_id": qi.product_id,
                    "variant_id": qi.variant_id,
                    "quantity": qi.quantity,
                    "unit_price": str(qi.unit_price),
                    "subtotal": str(qi.subtotal),
                }
                for qi in live_quote.items
            ]
            quote_matches_order = (
                verified_quote_payload.get("currency") == checkout_currency
                and quoted_items == live_comparable_items
                and _quantize_money(verified_quote_payload.get("subtotal"))
                == live_quote.subtotal
                and (
                    enforced_checkout
                    or _quantize_money(verified_quote_payload.get("total_amount"))
                    == live_quote.total_amount
                )
            )
            if not quote_matches_order:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail={
                        "code": "checkout_quote_mismatch",
                        "message": "Your checkout quote no longer matches your current bag or order totals. Please review and confirm the updated summary before placing your order.",
                        "price_changes": _price_changes_from_quote(live_quote),
                        "checkout_quote": live_quote.model_dump(mode="json"),
                    },
                )

    # Use the customer_id we determined earlier
    if not customer_id_for_order:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Unable to determine customer for order",
        )

    if order_data.guest_address:
        if created_new_guest_user and guest_user is not None:
            db.add(guest_user)
            await db.flush()
        if guest_addr is not None:
            db.add(guest_addr)
            await db.flush()

    # Create order
    new_order = Order(
        order_number=generate_order_number(),
        customer_id=customer_id_for_order,
        workflow_cohort=(
            "domestic_checkout_v1" if enforced_checkout else "legacy_pre_bridge"
        ),
        workflow_policy_version=(
            "domestic_checkout_v1" if enforced_checkout else "legacy_pre_bridge_v1"
        ),
        checkout_access_mode=(
            "authenticated" if current_user is not None else "guest_capability"
        ),
        shipping_address_id=shipping_address_id,
        billing_address_id=billing_address_id,
        currency=checkout_currency,
        subtotal=subtotal,
        shipping_cost=shipping_cost,
        tax_amount=tax_amount,
        discount_amount=discount_amount,
        promo_code_id=applied_promo_id,
        promo_code=applied_promo_code,
        total_amount=total_amount,
        customer_notes=order_data.customer_notes,
        payment_status=PaymentStatus.PENDING,
        fulfillment_status=FulfillmentStatus.ORDER_RECEIVED,
    )

    db.add(new_order)
    await db.flush()  # Get order ID

    # Create order items
    created_order_items = []
    for item_dict in order_items:
        order_item = OrderItem(order_id=new_order.id, **item_dict)
        db.add(order_item)
        created_order_items.append(order_item)

    await db.flush()  # Get order item IDs

    is_live_dhl_prod = settings.DHL_ENVIRONMENT == "production" and bool(
        getattr(settings, "DHL_LIVE_ENABLED", False)
    )
    if enforced_checkout and (settings.dhl_domestic_sandbox_cohort_ids or is_live_dhl_prod):
        configured_cohort_ids = settings.dhl_domestic_sandbox_cohort_ids
        products = (
            await db.execute(
                select(Product).where(Product.id.in_([item.product_id for item in created_order_items]))
            )
        ).scalars().all()
        products_by_id = {product.id: product for product in products}
        cohorts_by_key = {}
        cohort_namespace = (
            tuple(configured_cohort_ids)[0]
            if configured_cohort_ids
            else UUID("30f204c5-ac27-4719-89fc-cc9208f19032")
        )
        cohort_ordinals = {}
        for order_item in created_order_items:
            product = products_by_id[order_item.product_id]
            readiness_type = (
                FulfillmentReadinessType.MADE_TO_ORDER
                if product.made_to_order
                else FulfillmentReadinessType.READY_TO_WEAR
            )
            cohort_key = (order_item.vendor_id, readiness_type)
            cohort = cohorts_by_key.get(cohort_key)
            if cohort is None:
                cohort_ordinals[cohort_key] = len(cohort_ordinals)
                cohort_id = derive_sandbox_cohort_id(
                    cohort_namespace,
                    new_order.id,
                    cohort_ordinals[cohort_key],
                )
                cohort = FulfillmentCohort(
                    id=cohort_id,
                    order_id=new_order.id,
                    vendor_id=order_item.vendor_id,
                    readiness_type=readiness_type,
                    ready_from=datetime.now(timezone.utc),
                    ready_through=datetime.now(timezone.utc) + timedelta(days=30),
                )
                db.add(cohort)
                await db.flush()
                cohorts_by_key[cohort_key] = cohort
            db.add(
                CohortItemAllocation(
                    cohort_id=cohort.id,
                    order_item_id=order_item.id,
                    order_id=new_order.id,
                    vendor_id=order_item.vendor_id,
                    allocated_quantity=order_item.quantity,
                )
            )
        await db.flush()

    if enforced_checkout:
        # Checkout estimates resolve only fulfillment-owned ready packages.
        # Package creation, QC, sealing, and readiness remain in the custody
        # state machine and are not created as a checkout side effect.
        checkout_capability = None
        if current_user is None:
            checkout_capability = await issue_checkout_capability(db, order=new_order)
        await db.commit()
        order_query = (
            select(Order)
            .options(
                selectinload(Order.items),
                selectinload(Order.shipping_address),
                selectinload(Order.billing_address),
                selectinload(Order.customer),
            )
            .where(Order.id == new_order.id)
        )
        response_order = (await db.execute(order_query)).scalar_one()
        if checkout_capability:
            # Response-only attribute: never written to any persistence field.
            response_order.checkout_capability = checkout_capability
        return response_order

    # Create vendor pickups and notifications for each order item
    from app.models import VendorPickup, VendorNotification, Vendor
    from app.models.vendor_pickup import OrderType, PickupStatus
    vendor_cache = {}
    vendor_notifications = {}

    for order_item in created_order_items:
        # Get vendor info
        vendor = vendor_cache.get(order_item.vendor_id)
        if vendor is None:
            vendor_result = await db.execute(
                select(Vendor)
                .options(selectinload(Vendor.user))
                .where(Vendor.id == order_item.vendor_id)
            )
            vendor = vendor_result.scalar_one_or_none()
            vendor_cache[order_item.vendor_id] = vendor

        if not vendor:
            logger.warning(
                "[Order Email] Vendor not found for order=%s vendor_id=%s item=%s",
                new_order.order_number,
                order_item.vendor_id,
                order_item.id,
            )
            continue

        if vendor:
            # Determine order type (default to RTW)
            order_type = OrderType.RTW
            estimated_days = None

            # Pickup remains unscheduled until admin explicitly schedules it
            scheduled_date = None

            # Create vendor pickup
            pickup = VendorPickup(
                vendor_id=vendor.id,
                order_id=new_order.id,
                order_item_id=order_item.id,
                order_type=order_type,
                estimated_production_days=estimated_days,
                scheduled_pickup_date=None,
                pickup_address=vendor.business_address,
                pickup_contact_name=vendor.user.full_name if vendor.user else None,
                pickup_contact_phone=vendor.business_phone,
                status=PickupStatus.SCHEDULED,
            )
            db.add(pickup)

            vendor_entry = vendor_notifications.setdefault(
                vendor.id,
                {
                    "items": [],
                    "total_payout": Decimal("0.00"),
                    "scheduled_date": None,
                },
            )
            vendor_entry["items"].append(
                {
                    "product_title": order_item.product_title,
                    "quantity": order_item.quantity,
                    "vendor_payout": float(order_item.vendor_payout),
                    "currency": order_item.currency,
                    "variant_details": order_item.variant_details,
                    "image_url": order_item_media.get(order_item.product_id),
                }
            )
            vendor_entry["total_payout"] += order_item.vendor_payout

            logger.info(
                "[Order Email] Prepared vendor item vendor_id=%s order=%s product=%s qty=%s",
                vendor.id,
                new_order.order_number,
                order_item.product_title,
                order_item.quantity,
            )

    if not vendor_notifications:
        logger.warning(
            "[Order Email] No vendor notifications built for order=%s items=%s",
            new_order.order_number,
            len(created_order_items),
        )

    for vendor_id, vendor_entry in vendor_notifications.items():
        scheduled_date = vendor_entry["scheduled_date"]
        items = vendor_entry["items"]
        total_payout = float(vendor_entry["total_payout"])

        notification = VendorNotification(
            vendor_id=vendor_id,
            notification_type="order_placed",
            title=f"New Order #{new_order.order_number}",
            message=f"You have received a new order with {len(items)} item(s).",
            order_id=new_order.id,
            data={
                "order_number": new_order.order_number,
                "items": items,
                "total_payout": total_payout,
                "currency": new_order.currency,
            },
        )
        db.add(notification)

        logger.info(
            "[Order Email] Prepared vendor notification vendor_id=%s order=%s items=%s",
            vendor_id,
            new_order.order_number,
            len(items),
        )

    # Core DML bypasses Session.before_flush, so enroll the full order/catalog
    # subject union before the first stock statement.
    await coordinate_catalog_write(
        db,
        order_ids=[new_order.id],
        product_ids=[
            entry["id"] for entry in stock_updates if entry["source"] == "product"
        ],
        product_variant_ids=[
            entry["id"]
            for entry in stock_updates
            if entry["source"] == "product_variant"
        ],
        size_stock_ids=[
            entry["id"] for entry in stock_updates if entry["source"] == "size_stock"
        ],
    )

    # Update stock
    for update_entry in stock_updates:
        if update_entry["source"] == "product_variant":
            await db.execute(
                update(ProductVariant)
                .where(ProductVariant.id == update_entry["id"])
                .values(stock=ProductVariant.stock - update_entry["quantity"])
            )
        elif update_entry["source"] == "size_stock":
            await db.execute(
                update(SizeStock)
                .where(SizeStock.id == update_entry["id"])
                .values(stock=SizeStock.stock - update_entry["quantity"])
            )
        else:
            await db.execute(
                update(Product)
                .where(Product.id == update_entry["id"])
                .values(total_stock=Product.total_stock - update_entry["quantity"])
            )

    await db.commit()

    # Only dispatch vendor notification emails if order is already confirmed paid
    if new_order.payment_status == PaymentStatus.PAID or str(getattr(new_order, "payment_status", "")).lower() == "paid":
        vendor_notification_service = VendorNotificationService(email_service)
        for vendor_id, vendor_entry in vendor_notifications.items():
            scheduled_date = vendor_entry["scheduled_date"]
            items = vendor_entry["items"]
            total_payout = float(vendor_entry["total_payout"])

            try:
                await vendor_notification_service.send_order_notification(
                    db=db,
                    vendor_id=str(vendor_id),
                    order_id=str(new_order.id),
                    order_number=new_order.order_number,
                    order_date=new_order.created_at or datetime.utcnow(),
                    items=items,
                    total_payout=total_payout,
                    scheduled_pickup_date=scheduled_date,
                    currency=new_order.currency or "NGN",
                    fulfillment_status=new_order.fulfillment_status,
                )
                logger.info(
                    "[Order Email] Vendor email sent vendor_id=%s order=%s items=%s",
                    vendor_id,
                    new_order.order_number,
                    len(items),
                )
            except Exception as exc:
                logger.exception(
                    "[Order Email] Vendor email failed vendor_id=%s order=%s: %s",
                    vendor_id,
                    new_order.order_number,
                    exc,
                )
    else:
        logger.info(
            "[Order Email] Suppressing vendor email dispatch during order creation for order=%s: payment status is %s (pending payment)",
            new_order.order_number,
            new_order.payment_status,
        )

    # Load order with all relationships
    order_query = (
        select(Order)
        .options(
            selectinload(Order.items).selectinload(OrderItem.product),
            selectinload(Order.shipping_address),
            selectinload(Order.billing_address),
            selectinload(Order.customer),
        )
        .where(Order.id == new_order.id)
    )

    result = await db.execute(order_query)
    loaded_order = result.scalar_one()

    # Send order confirmation email
    try:
        # Prepare items for email
        email_items = []
        for item in loaded_order.items:
            mto = False
            mto_timeline = None
            if item.product:
                mto = bool(item.product.made_to_order)
                mto_timeline = item.product.made_to_order_timeline
            elif item.inventory_policy == "made_to_order":
                mto = True

            email_items.append(
                {
                    "product_name": item.product_title,
                    "quantity": item.quantity,
                    "price": float(item.unit_price),
                    "currency": item.currency,
                    "subtotal": float(item.subtotal),
                    "size": (
                        item.variant_details.get("size")
                        if item.variant_details
                        else None
                    ),
                    "color": (
                        item.variant_details.get("color")
                        if item.variant_details
                        else None
                    ),
                    "made_to_order": mto,
                    "made_to_order_timeline": mto_timeline,
                    "inventory_policy": item.inventory_policy,
                }
            )

        # Prepare shipping address for email
        shipping_addr_dict = {
            "full_name": loaded_order.shipping_address.full_name,
            "address_line_1": loaded_order.shipping_address.address_line1,
            "address_line_2": loaded_order.shipping_address.address_line2,
            "house_number": loaded_order.shipping_address.house_number,
            "city": loaded_order.shipping_address.city,
            "state": loaded_order.shipping_address.state,
            "postal_code": loaded_order.shipping_address.postal_code,
            "country": loaded_order.shipping_address.country,
            "phone_number": loaded_order.shipping_address.phone_number,
        }

        # Only send order confirmation email to customer if payment is already confirmed.
        # Customers must not receive a premature "payment incomplete" email during checkout.
        if loaded_order.payment_status == PaymentStatus.PAID:
            await email_service.send_order_confirmation_email(
                email=loaded_order.customer.email,
                name=loaded_order.customer.full_name,
                order_number=loaded_order.order_number,
                order_date=loaded_order.created_at,
                items=email_items,
                subtotal=float(loaded_order.subtotal),
                shipping=float(loaded_order.shipping_cost),
                tax=float(loaded_order.tax_amount),
                total=float(loaded_order.total_amount),
                shipping_address=shipping_addr_dict,
                payment_status=loaded_order.payment_status.value,
                estimated_delivery_date=loaded_order.estimated_delivery_date,
            )

        # Send admin notification email to all admins
        admin_result = await db.execute(
            select(User).where(User.role == UserRole.ADMIN, User.is_active == True)
        )
        admin_users = [user for user in admin_result.scalars().all() if user.email]
        admin_recipients = _build_admin_recipients(admin_users)

        admin_sent = await email_service.send_admin_order_notification(
            order_number=loaded_order.order_number,
            customer_name=loaded_order.customer.full_name,
            customer_email=loaded_order.customer.email,
            order_date=loaded_order.created_at,
            items=email_items,
            subtotal=float(loaded_order.subtotal),
            shipping=float(loaded_order.shipping_cost),
            tax=float(loaded_order.tax_amount),
            total=float(loaded_order.total_amount),
            payment_status=loaded_order.payment_status.value,
            shipping_address=shipping_addr_dict,
            recipients=admin_recipients or None,
        )
        logger.info(
            "[Order Email] Admin email sent=%s recipients=%s order=%s",
            admin_sent,
            [recipient.get("email") for recipient in admin_recipients],
            loaded_order.order_number,
        )
    except Exception as e:
        # Log error but don't fail order creation if email fails
        print(
            f"Failed to send order confirmation email for order {loaded_order.order_number}: {e}"
        )

    return loaded_order


@router.get("", response_model=OrderListResponse)
async def list_orders(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    status: PaymentStatus = Query(None),
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Get orders for the authenticated user.

    Without ``status`` this is the customer's order history, which shows
    paid orders only (refunded orders stay visible because they were paid).
    Unpaid orders are still reachable by direct link, e.g. from the payment
    reminder email. Pass ``status`` to list one payment status explicitly.
    """
    query = select(Order).where(Order.customer_id == current_user.id)

    if status:
        query = query.where(Order.payment_status == status)
    else:
        query = query.where(Order.payment_status.in_(CUSTOMER_ORDER_HISTORY_STATUSES))

    # Get total count
    count_query = select(func.count()).select_from(query.subquery())
    total_result = await db.execute(count_query)
    total = total_result.scalar()

    # Get paginated results
    query = (
        query.order_by(Order.created_at.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    query = query.options(selectinload(Order.items), selectinload(Order.payments))

    result = await db.execute(query)
    orders = result.scalars().all()

    for order in orders:
        order.currency = _resolve_order_currency(order)

    return OrderListResponse(orders=orders, total=total, page=page, page_size=page_size)


async def _authorize_order_read(db, *, order, current_user, capability):
    """Keep legacy passwordless guest reads; use canonical checkout auth otherwise."""
    if current_user and current_user.role == UserRole.ADMIN:
        return
    if order.workflow_cohort not in {
        "legacy_pre_bridge",
        "legacy_ambiguous_quarantined",
    }:
        await authorize_checkout_actor(
            db,
            order=order,
            current_user=current_user,
            token=capability,
            allow_expired_order_read=True,
        )
        return
    if current_user:
        if order.customer_id == current_user.id:
            return
    else:
        owner = await db.get(User, order.customer_id)
        if (
            owner is not None
            and owner.is_guest_created
            and owner.hashed_password is None
            and owner.is_active
        ):
            return
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="Not authorized to view this order",
    )


@router.get("/{order_id}", response_model=OrderResponse)
async def get_order(
    order_id: UUID,
    capability: Optional[str] = Header(None, alias="X-ShopSoma-Checkout-Capability"),
    current_user: Optional[User] = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Get a specific order by ID

    Works for both authenticated users and guest checkout.
    Legacy passwordless guests retain access; modern guests need their capability.
    """
    from app.models.product import ProductImage

    query = (
        select(Order)
        .options(
            selectinload(Order.items)
            .selectinload(OrderItem.product)
            .selectinload(Product.images),
            selectinload(Order.shipping_address),
            selectinload(Order.billing_address),
            selectinload(Order.payments),
        )
        .where(Order.id == order_id)
        .with_for_update()
    )

    result = await db.execute(query)
    order = result.scalar_one_or_none()

    if not order:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Order not found"
        )

    # Lock the order before the canonical owner/capability rows used by checkout auth.
    await _authorize_order_read(
        db, order=order, current_user=current_user, capability=capability
    )

    # The plaintext capability is returned only by order creation, never by reads.
    order.checkout_capability = None

    # Add product image URLs to order items
    for item in order.items:
        if item.product and item.product.images:
            # Get the primary image or first image
            primary_image = next(
                (img for img in item.product.images if img.is_primary), None
            )
            if not primary_image and item.product.images:
                primary_image = item.product.images[0]
            item.product_image_url = primary_image.image_url if primary_image else None
        else:
            item.product_image_url = None

    order.currency = _resolve_order_currency(order)

    return order


@router.get("/{order_ref}/tracking")
async def get_order_tracking(
    order_ref: str,
    capability: Optional[str] = Header(None, alias="X-ShopSoma-Checkout-Capability"),
    current_user: Optional[User] = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Get order tracking information by internal UUID or customer-facing order number.

    Returns tracking details including order status, history, and amount.
    Works for both authenticated users and guest checkout.
    """
    try:
        order_uuid = UUID(order_ref)
    except ValueError:
        order_uuid = None

    order_filter = (
        Order.id == order_uuid
        if order_uuid
        else Order.order_number == order_ref.upper()
    )
    query = select(Order).where(order_filter).with_for_update()
    result = await db.execute(query)
    order = result.scalar_one_or_none()

    if not order:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Order not found"
        )

    # Customer-facing order numbers are discoverable identifiers. Legacy
    # passwordless guests may retain UUID-link access, but must not resolve an
    # order number anonymously; modern guests must still present a capability
    # for the canonical authorization path below.
    if (
        order_uuid is None
        and current_user is None
        and order.workflow_cohort
        in {"legacy_pre_bridge", "legacy_ambiguous_quarantined"}
    ):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Order not found",
        )

    # Lock the order before the canonical owner/capability rows used by checkout auth.
    await _authorize_order_read(
        db, order=order, current_user=current_user, capability=capability
    )

    # Prefer the persisted carrier tracking number when available; otherwise fall back
    # to the legacy synthetic public identifier.
    tracking_id = order.tracking_number or f"GB{order.order_number.replace('-', '')[-8:]}"

    # Map fulfillment status to tracking status (new 7-status system)
    # Matches frontend OrderStatus type in orderService.ts
    status_map = {
        FulfillmentStatus.ORDER_RECEIVED: "order_placed",
        FulfillmentStatus.PREPARING_FOR_PICKUP: "order_placed",
        FulfillmentStatus.PICKUP_SCHEDULED: "order_placed",
        FulfillmentStatus.PICKED_UP: "picked_up",
        FulfillmentStatus.IN_TRANSIT: "in_transit",
        FulfillmentStatus.OUT_FOR_DELIVERY: "out_for_delivery",
        FulfillmentStatus.DELIVERED: "delivered",
        FulfillmentStatus.DELIVERY_FAILED: "delivery_failed",
        FulfillmentStatus.RETURNED: "returned",
        FulfillmentStatus.CANCELLED: "cancelled",
    }

    current_status = status_map.get(order.fulfillment_status, "order_placed")

    # Build history based on order status (new 7-status system)
    history = []

    # Order placed
    if order.created_at:
        history.append(
            {
                "status": "order_placed",
                "description": "Order confirmed by Shopsoma",
                "occurred_at": order.created_at.isoformat(),
            }
        )

    # In Transit
    if order.fulfillment_status == FulfillmentStatus.IN_TRANSIT:
        history.append(
            {
                "status": "in_transit",
                "description": "Order is in transit to you",
                "occurred_at": order.updated_at.isoformat(),
            }
        )

    if order.fulfillment_status == FulfillmentStatus.PICKED_UP:
        history.append(
            {
                "status": "picked_up",
                "description": "Order has been collected by the courier",
                "occurred_at": order.updated_at.isoformat(),
            }
        )

    # Out for Delivery
    if order.fulfillment_status == FulfillmentStatus.OUT_FOR_DELIVERY:
        history.append(
            {
                "status": "out_for_delivery",
                "description": "Out for delivery to your address",
                "occurred_at": order.updated_at.isoformat(),
            }
        )

    # Delivered
    if order.fulfillment_status == FulfillmentStatus.DELIVERED and order.delivered_at:
        history.append(
            {
                "status": "delivered",
                "description": "Package delivered successfully",
                "occurred_at": order.delivered_at.isoformat(),
            }
        )

    # Terminal states
    if order.fulfillment_status == FulfillmentStatus.DELIVERY_FAILED:
        history.append(
            {
                "status": "delivery_failed",
                "description": "Delivery attempt failed",
                "occurred_at": order.updated_at.isoformat(),
            }
        )

    if order.fulfillment_status == FulfillmentStatus.RETURNED:
        history.append(
            {
                "status": "returned",
                "description": "Order has been returned",
                "occurred_at": order.updated_at.isoformat(),
            }
        )

    if order.fulfillment_status == FulfillmentStatus.CANCELLED:
        history.append(
            {
                "status": "cancelled",
                "description": "Order has been cancelled",
                "occurred_at": (
                    order.cancelled_at.isoformat()
                    if order.cancelled_at
                    else order.updated_at.isoformat()
                ),
            }
        )

    currency_result = await db.execute(
        select(Payment.currency)
        .where(Payment.order_id == order.id)
        .order_by(Payment.created_at.desc())
        .limit(1)
    )
    currency = currency_result.scalar_one_or_none() or "NGN"

    payment_status_str = (
        order.payment_status.value
        if hasattr(order.payment_status, "value")
        else str(order.payment_status)
    ).lower()

    from app.services.shipping.shipbubble_tracking import (
        build_shipbubble_tracking_payload,
    )
    shipbubble_tracking = await build_shipbubble_tracking_payload(
        db, order=order, current_status=current_status
    )
    if shipbubble_tracking and shipbubble_tracking.get("is_booked"):
        await db.commit()
        await db.refresh(order)
    if shipbubble_tracking is None:
        from app.services.dhl.dhl_tracking_map import build_dhl_live_tracking_payload

        shipbubble_tracking = await build_dhl_live_tracking_payload(
            db, order=order, current_status=current_status
        )
    if order.tracking_number:
        tracking_id = order.tracking_number

    return {
        "order_id": str(order.id),
        "order_number": order.order_number,
        "tracking_id": tracking_id,
        "tracking_number": order.tracking_number,
        "delivery_provider": order.delivery_provider,
        "amount": float(order.total_amount),
        "currency": currency,
        "updated_at": order.updated_at.isoformat(),
        "current_status": current_status,
        "payment_status": payment_status_str,
        "cancellation_reason": order.cancellation_reason,
        "cancelled_at": order.cancelled_at.isoformat() if order.cancelled_at else None,
        "history": history,
        "shipbubble_tracking": shipbubble_tracking,
    }


@router.post("/{order_ref}/tracking/sync")
async def sync_order_tracking(
    order_ref: str,
    capability: Optional[str] = Header(None, alias="X-ShopSoma-Checkout-Capability"),
    current_user: Optional[User] = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db),
):
    """Sync live shipment tracking status from DHL or ShipBubble API."""
    try:
        order_uuid = UUID(order_ref)
    except ValueError:
        order_uuid = None

    order_filter = (
        Order.id == order_uuid
        if order_uuid
        else Order.order_number == order_ref.upper()
    )
    order = (
        await db.execute(select(Order).where(order_filter).with_for_update())
    ).scalar_one_or_none()
    if not order:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Order not found")

    await _authorize_order_read(
        db, order=order, current_user=current_user, capability=capability
    )

    from app.services.dhl.dhl_tracking_map import (
        is_dhl_order,
        sync_dhl_shipment_status,
    )
    if await is_dhl_order(db, order=order):
        await sync_dhl_shipment_status(db, order=order)
    else:
        from app.services.shipping.shipbubble_tracking import sync_shipbubble_shipment_status
        await sync_shipbubble_shipment_status(db, order=order)

    return await get_order_tracking(
        order_ref=str(order.id),
        capability=capability,
        current_user=current_user,
        db=db,
    )


@router.post("/{order_ref}/tracking/simulate")
async def simulate_order_tracking_step(
    order_ref: str,
    payload: dict,
    capability: Optional[str] = Header(None, alias="X-ShopSoma-Checkout-Capability"),
    current_user: Optional[User] = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db),
):
    """Simulate a DHL or ShipBubble courier status transition in Sandbox mode for live map testing."""
    try:
        order_uuid = UUID(order_ref)
    except ValueError:
        order_uuid = None

    order_filter = (
        Order.id == order_uuid
        if order_uuid
        else Order.order_number == order_ref.upper()
    )
    order = (
        await db.execute(select(Order).where(order_filter).with_for_update())
    ).scalar_one_or_none()
    if not order:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Order not found")

    await _authorize_order_read(
        db, order=order, current_user=current_user, capability=capability
    )

    from app.services.dhl.dhl_tracking_map import (
        is_dhl_order,
        simulate_dhl_tracking_step,
    )
    if await is_dhl_order(db, order=order):
        if (getattr(settings, "DHL_ENVIRONMENT", "sandbox") or "sandbox").lower() != "sandbox":
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Tracking simulation is only available in DHL Sandbox mode",
            )
        target_status = str(payload.get("status") or "").lower().strip()
        try:
            await simulate_dhl_tracking_step(
                db,
                order=order,
                target_status=target_status,
                actor_id=current_user.id if current_user else None,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return await get_order_tracking(
            order_ref=str(order.id),
            capability=capability,
            current_user=current_user,
            db=db,
        )

    if not (
        settings.SHIPBUBBLE_API_KEY
        and settings.SHIPBUBBLE_API_KEY.strip().startswith("sb_sandbox_")
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Tracking simulation is only available in ShipBubble Sandbox mode",
        )

    target_status = str(payload.get("status") or "").lower().strip()
    step_map = {
        "order_placed": (FulfillmentStatus.PREPARING_FOR_PICKUP, "pending"),
        "picked_up": (FulfillmentStatus.PICKED_UP, "picked_up"),
        "in_transit": (FulfillmentStatus.IN_TRANSIT, "in_transit"),
        "out_for_delivery": (FulfillmentStatus.OUT_FOR_DELIVERY, "out_for_delivery"),
        "delivered": (FulfillmentStatus.DELIVERED, "completed"),
    }
    if target_status not in step_map:
        raise HTTPException(status_code=422, detail="Invalid simulation status")

    old_status = order.fulfillment_status
    fulfillment_enum, sb_status = step_map[target_status]
    order.fulfillment_status = fulfillment_enum
    if fulfillment_enum == FulfillmentStatus.DELIVERED and order.delivered_at is None:
        order.delivered_at = datetime.now(timezone.utc)

    from app.models.shipbubble_shipment import ShipbubbleShipment
    from app.services.shipbubble_service import get_shipbubble_service

    shipment = await db.scalar(
        select(ShipbubbleShipment).where(ShipbubbleShipment.order_id == order.id)
    )
    if shipment:
        shipment.status = sb_status
        shipment.updated_at = datetime.now(timezone.utc)
        if (shipment.tracking_code or shipment.shipbubble_order_id) and not order.tracking_number:
            order.tracking_number = shipment.tracking_code or shipment.shipbubble_order_id
        db.add(shipment)
        if shipment.shipbubble_order_id:
            try:
                svc = get_shipbubble_service()
                await svc.simulate_webhook(shipment.shipbubble_order_id, sb_status)
            except Exception as exc:
                logger.info("[ShipBubble] Sandbox webhook simulation call note: %s", exc)

    db.add(order)
    await db.commit()
    await db.refresh(order)

    if old_status != order.fulfillment_status:
        try:
            from app.api.v1.admin_orders import (
                _broadcast_order_update,
                _notify_order_status_change,
            )

            await _notify_order_status_change(db, order=order, old_status=old_status)
            await _broadcast_order_update(order)
        except Exception as notify_exc:
            logger.warning("[ShipBubble Simulator] Notification note for %s: %s", order.id, notify_exc)

    return await get_order_tracking(
        order_ref=str(order.id),
        capability=capability,
        current_user=current_user,
        db=db,
    )



@router.post("/{order_id}/cancel", response_model=OrderResponse)
async def cancel_order(
    order_id: UUID,
    cancel_data: OrderCancelRequest,
    capability: Optional[str] = Header(None, alias="X-ShopSoma-Checkout-Capability"),
    current_user: Optional[User] = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Cancel an order (only if not yet shipped)
    """
    query = (
        select(Order)
        .options(selectinload(Order.items))
        .where(Order.id == order_id)
        .with_for_update()
    )
    result = await db.execute(query)
    order = result.scalar_one_or_none()

    if not order:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Order not found"
        )

    # Domestic orders use the canonical owner/capability path. This matters
    # after a guest order is claimed: customer_id remains the original guest,
    # while OrderCurrentOwner records the authenticated claimant.
    if order.workflow_cohort == "domestic_checkout_v1":
        await authorize_checkout_actor(
            db,
            order=order,
            current_user=current_user,
            token=capability,
        )
    elif current_user:
        if order.customer_id != current_user.id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Not authorized to cancel this order",
            )
    else:
        owner = await db.get(User, order.customer_id)
        if not (
            owner is not None
            and owner.is_guest_created
            and owner.hashed_password is None
            and owner.is_active
        ):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Not authorized to cancel this order",
            )

    # Check if order can be cancelled
    if order.fulfillment_status in [
        FulfillmentStatus.PICKED_UP,
        FulfillmentStatus.IN_TRANSIT,
        FulfillmentStatus.OUT_FOR_DELIVERY,
        FulfillmentStatus.DELIVERED,
    ]:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot cancel order that has been shipped or delivered",
        )

    if order.workflow_cohort == "domestic_checkout_v1":
        unresolved_attempt = await db.scalar(
            select(PaymentAttempt)
            .where(
                PaymentAttempt.order_id == order.id,
                PaymentAttempt.state.in_({"call_started", "abandoned_unknown"}),
            )
            .with_for_update()
        )
        if unresolved_attempt is not None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Cannot cancel order while payment outcome is unresolved",
            )

    if order.fulfillment_status == FulfillmentStatus.CANCELLED:
        # Cancellation is intentionally idempotent so a lost response or a
        # client retry converges on the committed terminal state, but the
        # unresolved-payment fence above remains authoritative.
        return order

    try:
        await ensure_order_cancellation_allowed(db, order_id=order.id)
    except ShipmentPhase4ConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc

    # Cancel order
    order.fulfillment_status = FulfillmentStatus.CANCELLED
    order.cancelled_at = datetime.now()
    order.cancellation_reason = cancel_data.cancellation_reason

    unpaid_enforced_checkout = (
        order.workflow_cohort == "domestic_checkout_v1"
        and order.payment_status != PaymentStatus.PAID
    )
    if unpaid_enforced_checkout:
        await release_active_order_reservations(db, order=order)
        await db.commit()
        refreshed_result = await db.execute(query)
        return refreshed_result.scalar_one()

    size_stock_ids = [
        UUID(str(item.variant_details["size_stock_id"]))
        for item in order.items
        if not item.variant_id
        and item.variant_details
        and item.variant_details.get("size_stock_id")
    ]
    consumed_reservations = []
    manually_deducted_items = []
    paid_domestic_checkout = (
        order.workflow_cohort == "domestic_checkout_v1"
        and order.payment_status == PaymentStatus.PAID
    )
    if paid_domestic_checkout:
        consumed_reservations = (
            await db.scalars(
                select(StockReservation).where(
                    StockReservation.order_id == order.id,
                    StockReservation.state == "consumed",
                )
            )
        ).all()
        if not consumed_reservations:
            # Paid by an admin-recorded manual payment: stock was taken off
            # directly (recorded in the audit log), not by consuming reservations.
            from app.services.payments.manual_payment import (
                manual_stock_to_restore,
                record_manual_stock_restored,
            )

            manually_deducted_items = await manual_stock_to_restore(db, order.id)
            if not manually_deducted_items:
                await db.commit()
                refreshed_result = await db.execute(query)
                return refreshed_result.scalar_one()
    extant_size_stock_ids = await coordinate_catalog_write(
        db,
        order_ids=[order.id],
        product_ids=[item.product_id for item in order.items if not item.variant_id],
        product_variant_ids=[
            item.variant_id for item in order.items if item.variant_id
        ],
        size_stock_ids=size_stock_ids,
        allow_missing_size_stock_ids=True,
    )

    # Restore only stock-managed inventory that was actually consumed.
    if consumed_reservations:
        for reservation in consumed_reservations:
            if reservation.inventory_subject_kind == "size_stock" and reservation.size_stock_id:
                size_stock_id = UUID(str(reservation.size_stock_id))
                if size_stock_id in extant_size_stock_ids:
                    await db.execute(
                        update(SizeStock)
                        .where(SizeStock.id == reservation.size_stock_id)
                        .values(stock=SizeStock.stock + reservation.quantity)
                    )
                continue
            if (
                reservation.inventory_subject_kind == "product_variant"
                and reservation.variant_id
            ):
                await db.execute(
                    update(ProductVariant)
                    .where(ProductVariant.id == reservation.variant_id)
                    .values(stock=ProductVariant.stock + reservation.quantity)
                )
                continue
            if reservation.inventory_subject_kind == "product" and reservation.product_id:
                await db.execute(
                    update(Product)
                    .where(Product.id == reservation.product_id)
                    .values(total_stock=Product.total_stock + reservation.quantity)
                )
    elif manually_deducted_items:
        for deduction in manually_deducted_items:
            subject_kind = deduction.get("subject_kind")
            subject_id = UUID(str(deduction["subject_id"]))
            quantity = int(deduction["quantity"])
            if subject_kind == "size_stock":
                if subject_id in extant_size_stock_ids:
                    await db.execute(
                        update(SizeStock)
                        .where(SizeStock.id == subject_id)
                        .values(stock=SizeStock.stock + quantity)
                    )
            elif subject_kind == "product_variant":
                await db.execute(
                    update(ProductVariant)
                    .where(ProductVariant.id == subject_id)
                    .values(stock=ProductVariant.stock + quantity)
                )
            elif subject_kind == "product":
                await db.execute(
                    update(Product)
                    .where(Product.id == subject_id)
                    .values(total_stock=Product.total_stock + quantity)
                )
        record_manual_stock_restored(
            db,
            order_id=order.id,
            deductions=manually_deducted_items,
            actor_id=current_user.id if current_user else None,
        )
    else:
        for item in order.items:
            if item.inventory_policy == "made_to_order":
                continue
            if item.variant_id:
                await db.execute(
                    update(ProductVariant)
                    .where(ProductVariant.id == item.variant_id)
                    .values(stock=ProductVariant.stock + item.quantity)
                )
                continue

            size_stock_id = None
            if item.variant_details:
                size_stock_id = item.variant_details.get("size_stock_id")

            if size_stock_id and UUID(str(size_stock_id)) in extant_size_stock_ids:
                await db.execute(
                    update(SizeStock)
                    .where(SizeStock.id == size_stock_id)
                    .values(stock=SizeStock.stock + item.quantity)
                )
            elif size_stock_id:
                # Product variation replacement intentionally preserves the historical
                # SizeStock UUID as audit evidence. Do not transfer its cancelled units
                # into a newly created inventory identity.
                continue
            else:
                await db.execute(
                    update(Product)
                    .where(Product.id == item.product_id)
                    .values(total_stock=Product.total_stock + item.quantity)
                )

    await db.commit()
    refreshed_result = await db.execute(query)
    return refreshed_result.scalar_one()
