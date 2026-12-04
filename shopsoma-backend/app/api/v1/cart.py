from fastapi import APIRouter, Depends, HTTPException, Header
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, delete
from sqlalchemy.orm import selectinload
from typing import Optional
from datetime import datetime
import uuid

from app.core.database import get_db
from app.models.cart import CartItem, Coupon
from app.models.product import Product, ProductStatus, Variation
from app.schemas.cart import (
    CartItemCreate,
    CartItemUpdate,
    CartItemResponse,
    CartResponse,
    CartSummary,
    CartValidateItemResult,
    CartValidateRequest,
    CartValidateResponse,
    ApplyCouponRequest,
    ApplyCouponResponse,
)
from app.schemas.product import (
    is_color_variation_type,
    ProductResponse,
    ProductVariantResponse,
    normalize_color_value,
    unique_variations_by_color,
    unique_variations_by_size,
    applied_sale_type,
    find_size_stock,
    product_effective_base_price,
    product_sale_is_active,
    resolve_variation_pricing,
)
from app.api.dependencies import get_optional_user
from app.models.user import User
from app.services.checkout.reservations import get_blocking_reserved_quantities
from app.services.vendor_visibility import customer_visible_vendor_product_filter

router = APIRouter(prefix="/cart", tags=["cart"])

# Pricing configuration
TAX_RATE = 0.075  # 7.5% VAT
SHIPPING_FEE = 2000  # ₦2,000
FREE_SHIPPING_THRESHOLD = 50000  # ₦50,000

CART_ITEM_LOAD_OPTIONS = [
    selectinload(CartItem.product).selectinload(Product.images),
    selectinload(CartItem.product).selectinload(Product.variants),
    selectinload(CartItem.product).selectinload(Product.variations).selectinload(Variation.size_stocks),
    selectinload(CartItem.product).selectinload(Product.vendor),
    selectinload(CartItem.product).selectinload(Product.category),
    selectinload(CartItem.product).selectinload(Product.collection),
]


def resolve_variant_response(
    product: Optional[Product],
    variant_id: Optional[str],
) -> Optional[ProductVariantResponse]:
    """Return a ProductVariantResponse from either variants or variations.

    Vendors create products using variations/size_stocks instead of legacy variants.
    This helper normalizes both shapes so cart responses always have a populated
    variant when a valid ID is provided.
    """
    if not product or not variant_id:
        return None

    # First, look for a legacy variant match
    for variant in product.variants or []:
        if str(variant.id) == str(variant_id):
            response = ProductVariantResponse.model_validate(variant)
            if getattr(product, "made_to_order", False):
                response.is_available = True
            else:
                response.is_available = bool(response.is_available) and int(response.stock or 0) > 0
            variation = unique_variations_by_color(product.variations or []).get(
                normalize_color_value(variant.color)
            )
            if variation is None:
                variation = unique_variations_by_size(product.variations or []).get(
                    normalize_color_value(variant.size)
                )
            if variation is not None and (
                variation.price is not None
                or variation.sale_price is not None
                or variation.inherits_price is True
                or variation.inherits_sale_price is True
            ):
                response.price, regular_price = resolve_variation_pricing(
                    product, variation, find_size_stock(variation, variant.size)
                )
                response.compare_at_price = (
                    regular_price if response.price < regular_price else None
                )
            elif (
                variation is None
                and getattr(product, "compare_at_price", None) is not None
                and response.price < product.compare_at_price
            ):
                if product_sale_is_active(product):
                    response.compare_at_price = product.compare_at_price
                else:
                    # Sale switched off or outside its window (SOMA-34).
                    response.price = product.compare_at_price
                    response.compare_at_price = None
            response.sale_type = applied_sale_type(
                product, response.price, response.compare_at_price
            )
            return response

    # Fallback to vendor variations/size stocks
    for variation in product.variations or []:
        base_price, regular_price = resolve_variation_pricing(product, variation)
        variation_compare_at = regular_price if base_price < regular_price else None

        if str(variation.id) == str(variant_id):
            if product.variants or (variation.is_active and bool(variation.size_stocks)):
                return None
            bare_stock = int(getattr(product, "total_stock", 0) or 0)
            return ProductVariantResponse.model_validate({
                "id": variation.id,
                "product_id": product.id,
                "size": variation.title if str(getattr(variation, "type", "color")).casefold() == "size" else None,
                "color": None if str(getattr(variation, "type", "color")).casefold() == "size" else variation.title,
                "color_hex": variation.color_hex,
                "price": base_price,
                "compare_at_price": variation_compare_at,
                "sale_type": applied_sale_type(product, base_price, regular_price),
                "stock": bare_stock,
                "sku": None,
                "is_available": bool(variation.is_active)
                and (bool(getattr(product, "made_to_order", False)) or bare_stock > 0),
                "created_at": variation.created_at,
                "updated_at": variation.updated_at,
            })

        for size_stock in variation.size_stocks or []:
            if str(size_stock.id) == str(variant_id):
                size_color_variations = [
                    candidate
                    for candidate in product.variations or []
                    if is_color_variation_type(getattr(candidate, "type", "color")) and candidate.is_active
                ]
                size_color = (
                    size_color_variations[0].title
                    if not is_color_variation_type(getattr(variation, "type", "color")) and len(size_color_variations) == 1
                    else None if not is_color_variation_type(getattr(variation, "type", "color")) else variation.title
                )
                size_color_hex = (
                    size_color_variations[0].color_hex
                    if not is_color_variation_type(getattr(variation, "type", "color"))
                    and len(size_color_variations) == 1
                    else None
                    if not is_color_variation_type(getattr(variation, "type", "color"))
                    else variation.color_hex
                )
                size_price, size_regular = resolve_variation_pricing(
                    product, variation, size_stock
                )
                return ProductVariantResponse.model_validate({
                    "id": size_stock.id,
                    "product_id": product.id,
                    "size": getattr(size_stock.size, "value", str(size_stock.size)),
                    "color": size_color,
                    "color_hex": size_color_hex,
                    "price": size_price,
                    "compare_at_price": size_regular if size_price < size_regular else None,
                    "sale_type": applied_sale_type(product, size_price, size_regular),
                    "stock": size_stock.stock,
                    "sku": None,
                    "is_available": bool(variation.is_active)
                    and (bool(getattr(product, "made_to_order", False)) or size_stock.stock > 0),
                    "created_at": variation.created_at,
                    "updated_at": variation.updated_at,
                })

    return None


def _resolve_stock_subject(
    product: Optional[Product],
    variant_id: Optional[str],
) -> tuple[Optional[str], Optional[uuid.UUID]]:
    """Return the underlying (inventory_subject_kind, inventory_subject_id) for a cart item."""
    if not product:
        return None, None

    variant_id_str = str(variant_id or "")
    if not variant_id_str or variant_id_str.startswith("default-"):
        return "product", cast_uuid(getattr(product, "id", None))

    for variant in getattr(product, "variants", None) or []:
        if str(variant.id) == variant_id_str:
            return "product_variant", cast_uuid(variant.id)

    for variation in getattr(product, "variations", None) or []:
        if str(variation.id) == variant_id_str:
            return "product", cast_uuid(getattr(product, "id", None))
        for size_stock in getattr(variation, "size_stocks", None) or []:
            if str(size_stock.id) == variant_id_str:
                return "size_stock", cast_uuid(size_stock.id)

    return None, None


def resolve_cart_purchase_option(
    product: Optional[Product],
    variant_id: Optional[str],
) -> Optional[dict]:
    """Resolve the purchasable stock/price source for a cart item."""
    if not product:
        return None

    variant_id_str = str(variant_id or "")
    if variant_id_str.startswith("default-"):
        if product.variants or product.variations:
            return None
        return {
            "normalized_variant_id": None,
            "price": float(product_effective_base_price(product)),
            "stock": int(product.total_stock or 0),
            "is_available": True if product.made_to_order else int(product.total_stock or 0) > 0,
            "stock_source": "product",
            "stock_id": cast_uuid(getattr(product, "id", None)),
        }

    if not variant_id:
        if product.variants or product.variations:
            return None
        return {
            "normalized_variant_id": None,
            "price": float(product_effective_base_price(product)),
            "stock": int(product.total_stock or 0),
            "is_available": True if product.made_to_order else int(product.total_stock or 0) > 0,
            "stock_source": "product",
            "stock_id": cast_uuid(getattr(product, "id", None)),
        }

    variant_response = resolve_variant_response(product, variant_id)
    if not variant_response:
        return None

    stock_source, stock_id = _resolve_stock_subject(product, variant_id)
    return {
        "normalized_variant_id": variant_id,
        "price": float(getattr(variant_response, "price", product.base_price)),
        "stock": int(getattr(variant_response, "stock", 0) or 0),
        "is_available": bool(getattr(variant_response, "is_available", False)),
        "stock_source": stock_source,
        "stock_id": stock_id,
    }


def cast_uuid(value: Optional[str]) -> Optional[uuid.UUID]:
    if not value:
        return None
    try:
        return uuid.UUID(str(value))
    except (ValueError, TypeError):
        return None


def resolve_cart_item_price(cart_item: CartItem) -> float:
    """Return the current purchasable price, falling back to the stored price."""
    product = cart_item.product
    purchase_option = resolve_cart_purchase_option(
        product,
        str(cart_item.variant_id) if cart_item.variant_id else None,
    )
    if purchase_option:
        return float(purchase_option["price"])
    return float(cart_item.price)


def reprice_cart_item(cart_item: CartItem) -> bool:
    """Refresh a persisted cart row when its product price has changed."""
    current_price = resolve_cart_item_price(cart_item)
    if float(cart_item.price) == current_price:
        return False
    cart_item.price = current_price
    return True


def calculate_cart_subtotal(items: list[CartItem]) -> float:
    """Calculate the subtotal from each item's current purchasable price."""
    return sum(resolve_cart_item_price(item) * item.quantity for item in items)


def serialize_cart_item(
    cart_item: CartItem,
    *,
    available_stock: Optional[int] = None,
    is_in_stock: bool = True,
    stock_issue: Optional[str] = None,
) -> CartItemResponse:
    product = cart_item.product
    variant_id = str(cart_item.variant_id) if cart_item.variant_id else None
    variant_response = resolve_variant_response(product, variant_id) if variant_id else None
    if variant_response is not None and available_stock is not None:
        variant_response.stock = available_stock
        variant_response.is_available = is_in_stock
    product_response = ProductResponse.model_validate(product) if product else None
    price = resolve_cart_item_price(cart_item)

    return CartItemResponse(
        id=str(cart_item.id),
        product_id=str(cart_item.product_id),
        variant_id=variant_id,
        quantity=cart_item.quantity,
        user_id=str(cart_item.user_id) if cart_item.user_id else None,
        session_id=cart_item.session_id,
        price=price,
        subtotal=price * cart_item.quantity,
        created_at=cart_item.created_at,
        updated_at=cart_item.updated_at,
        product=product_response,
        variant=variant_response,
        available_stock=available_stock,
        is_in_stock=is_in_stock,
        stock_issue=stock_issue,
    )


def calculate_cart_summary(items: list[CartItem], discount: float = 0) -> CartSummary:
    """Calculate cart summary with tax and shipping"""
    subtotal = calculate_cart_subtotal(items)

    # Calculate shipping
    shipping = 0 if subtotal >= FREE_SHIPPING_THRESHOLD else SHIPPING_FEE

    # Calculate tax on (subtotal - discount)
    taxable_amount = max(0, subtotal - discount)
    tax = round(taxable_amount * TAX_RATE, 2)

    # Calculate total
    total = round(subtotal + shipping + tax - discount, 2)

    # Count items
    item_count = sum(item.quantity for item in items)

    return CartSummary(
        subtotal=subtotal,
        shipping=shipping,
        tax=tax,
        discount=discount,
        total=total,
        item_count=item_count
    )


async def get_user_or_session_id(
    current_user: Optional[User],
    session_id: Optional[str] = Header(None, alias="X-Session-ID")
) -> tuple[Optional[str], Optional[str]]:
    """Get user_id or session_id for cart identification"""
    user_id = str(current_user.id) if current_user else None

    print(f"[Cart API] get_user_or_session_id: user_id={user_id}, received session_id={session_id}")

    if not user_id and not session_id:
        # Generate new session ID for guest users
        session_id = str(uuid.uuid4())
        print(f"[Cart API] get_user_or_session_id: WARNING - No session_id provided, generated new one: {session_id}")

    return user_id, session_id


async def fetch_cart_item_with_relations(
    db: AsyncSession,
    item_id: str,
) -> Optional[CartItem]:
    item_uuid = cast_uuid(item_id)
    if not item_uuid:
        return None
    query = select(CartItem).options(*CART_ITEM_LOAD_OPTIONS).where(CartItem.id == item_uuid)
    result = await db.execute(query)
    return result.scalar_one_or_none()


async def _evaluate_cart_items_stock(
    db: AsyncSession,
    entries: list[tuple[str, Optional[str], int, Optional[Product]]],
) -> list[CartValidateItemResult]:
    """Validate effective available stock (including active non-reclaimable reservations) for cart items."""
    resolved: list[tuple[str, Optional[str], int, Optional[Product], Optional[dict]]] = []
    subjects: set[tuple[str, uuid.UUID]] = set()
    requested_by_subject: dict[tuple[str, uuid.UUID], int] = {}

    for raw_product_id, raw_variant_id, quantity, product in entries:
        purchase_option = (
            resolve_cart_purchase_option(product, raw_variant_id)
            if product is not None
            else None
        )
        if (
            product is not None
            and purchase_option is not None
            and not getattr(product, "made_to_order", False)
            and purchase_option.get("stock_source")
            and purchase_option.get("stock_id") is not None
        ):
            key = (purchase_option["stock_source"], purchase_option["stock_id"])
            subjects.add(key)
            requested_by_subject[key] = requested_by_subject.get(key, 0) + quantity
        resolved.append((raw_product_id, raw_variant_id, quantity, product, purchase_option))

    blocking_by_subject = await get_blocking_reserved_quantities(db, subjects)

    results: list[CartValidateItemResult] = []
    for raw_product_id, raw_variant_id, quantity, product, purchase_option in resolved:
        product_title = getattr(product, "title", None) if product is not None else None
        if (
            product is None
            or getattr(product, "status", None) != ProductStatus.ACTIVE
            or purchase_option is None
        ):
            results.append(
                CartValidateItemResult(
                    product_id=raw_product_id,
                    variant_id=raw_variant_id,
                    product_title=product_title,
                    requested_quantity=quantity,
                    available_stock=0,
                    is_in_stock=False,
                    made_to_order=False,
                    status="unavailable",
                    message=(
                        f"{product_title} is no longer available."
                        if product_title
                        else "This item is no longer available."
                    ),
                )
            )
            continue

        made_to_order = bool(getattr(product, "made_to_order", False))
        if made_to_order:
            is_available = bool(purchase_option["is_available"])
            results.append(
                CartValidateItemResult(
                    product_id=raw_product_id,
                    variant_id=raw_variant_id,
                    product_title=product_title,
                    requested_quantity=quantity,
                    available_stock=max(int(purchase_option["stock"]), quantity) if is_available else 0,
                    is_in_stock=is_available,
                    made_to_order=True,
                    status="ok" if is_available else "unavailable",
                    message=None if is_available else f"{product_title} is no longer available.",
                )
            )
            continue

        stock_source = purchase_option.get("stock_source")
        stock_id = purchase_option.get("stock_id")
        blocking = (
            blocking_by_subject.get((stock_source, stock_id), 0)
            if stock_source and stock_id is not None
            else 0
        )
        effective_stock = max(0, int(purchase_option["stock"]) - blocking)
        total_requested = (
            requested_by_subject.get((stock_source, stock_id), quantity)
            if stock_source and stock_id is not None
            else quantity
        )

        if not purchase_option["is_available"] or effective_stock <= 0:
            results.append(
                CartValidateItemResult(
                    product_id=raw_product_id,
                    variant_id=raw_variant_id,
                    product_title=product_title,
                    requested_quantity=quantity,
                    available_stock=0,
                    is_in_stock=False,
                    made_to_order=False,
                    status="out_of_stock",
                    message=f"{product_title} is out of stock.",
                )
            )
        elif total_requested > effective_stock:
            results.append(
                CartValidateItemResult(
                    product_id=raw_product_id,
                    variant_id=raw_variant_id,
                    product_title=product_title,
                    requested_quantity=quantity,
                    available_stock=effective_stock,
                    is_in_stock=False,
                    made_to_order=False,
                    status="insufficient_stock",
                    message=f"Only {effective_stock} of {product_title} available.",
                )
            )
        else:
            results.append(
                CartValidateItemResult(
                    product_id=raw_product_id,
                    variant_id=raw_variant_id,
                    product_title=product_title,
                    requested_quantity=quantity,
                    available_stock=effective_stock,
                    is_in_stock=True,
                    made_to_order=False,
                    status="ok",
                    message=None,
                )
            )

    return results


@router.post("/validate", response_model=CartValidateResponse)
async def validate_cart_items(
    payload: CartValidateRequest,
    db: AsyncSession = Depends(get_db),
):
    """Validate current stock availability for cart items before checkout."""
    if not payload.items:
        return CartValidateResponse(is_valid=True, items=[], errors=[])

    product_uuids = [
        parsed
        for parsed in (cast_uuid(item.product_id) for item in payload.items)
        if parsed is not None
    ]
    products_by_id: dict[str, Product] = {}
    if product_uuids:
        products_result = await db.execute(
            select(Product)
            .options(
                selectinload(Product.variants),
                selectinload(Product.variations).selectinload(Variation.size_stocks),
                selectinload(Product.vendor),
            )
            .where(
                Product.id.in_(product_uuids),
                customer_visible_vendor_product_filter(),
            )
        )
        for product in products_result.scalars().all():
            products_by_id[str(product.id)] = product

    entries = [
        (
            item.product_id,
            item.variant_id,
            item.quantity,
            products_by_id.get(item.product_id),
        )
        for item in payload.items
    ]
    results = await _evaluate_cart_items_stock(db, entries)
    errors = [res.message for res in results if not res.is_in_stock and res.message]
    return CartValidateResponse(
        is_valid=all(res.is_in_stock for res in results),
        items=results,
        errors=errors,
    )


@router.get("", response_model=CartResponse)
async def get_cart(
    current_user: Optional[User] = Depends(get_optional_user),
    session_id: Optional[str] = Header(None, alias="X-Session-ID"),
    db: AsyncSession = Depends(get_db)
):
    """Get user's cart"""
    user_id, sess_id = await get_user_or_session_id(current_user, session_id)
    user_uuid = cast_uuid(user_id)

    # Query cart items
    query = select(CartItem).options(*CART_ITEM_LOAD_OPTIONS).where(
        CartItem.product.has(customer_visible_vendor_product_filter())
    )
    if user_uuid:
        query = query.where(CartItem.user_id == user_uuid)
    else:
        query = query.where(CartItem.session_id == sess_id)

    result = await db.execute(query)
    items = result.scalars().all()
    print(f"[Cart API] get_cart user={user_uuid} session={sess_id} items={len(items)}")

    changed = False
    for item in items:
        changed = reprice_cart_item(item) or changed
    if changed:
        await db.commit()

    stock_checks = await _evaluate_cart_items_stock(
        db,
        [
            (
                str(item.product_id),
                str(item.variant_id) if item.variant_id else None,
                item.quantity,
                item.product,
            )
            for item in items
        ],
    )
    summary = calculate_cart_summary(items)

    return CartResponse(
        items=[
            serialize_cart_item(
                item,
                available_stock=stock_check.available_stock,
                is_in_stock=stock_check.is_in_stock,
                stock_issue=stock_check.message,
            )
            for item, stock_check in zip(items, stock_checks)
        ],
        summary=summary,
        last_updated=datetime.utcnow()
    )


async def _assert_purchasable_stock(
    db: AsyncSession,
    product: Product,
    purchase_option: dict,
    requested_quantity: int,
) -> int:
    """Validate effective stock (physical minus active non-reclaimable reservations) for a cart mutation."""
    if product.made_to_order:
        return int(purchase_option["stock"])
    stock_source = purchase_option.get("stock_source")
    stock_id = purchase_option.get("stock_id")
    subjects = {(stock_source, stock_id)} if stock_source and stock_id is not None else set()
    blocking = (await get_blocking_reserved_quantities(db, subjects)).get((stock_source, stock_id), 0)
    effective_stock = max(0, int(purchase_option["stock"]) - blocking)
    if not purchase_option["is_available"] or effective_stock <= 0:
        raise HTTPException(status_code=400, detail="Product is out of stock")
    if requested_quantity > effective_stock:
        raise HTTPException(
            status_code=400,
            detail=f"Insufficient stock. Available: {effective_stock}",
        )
    return effective_stock


@router.post("/items", response_model=CartItemResponse)
async def add_to_cart(
    item_data: CartItemCreate,
    current_user: Optional[User] = Depends(get_optional_user),
    session_id: Optional[str] = Header(None, alias="X-Session-ID"),
    db: AsyncSession = Depends(get_db)
):
    """Add item to cart"""
    try:
        user_id, sess_id = await get_user_or_session_id(current_user, session_id)
        user_uuid = cast_uuid(user_id)
        print(f"[Cart API] add_to_cart: Using user_id={user_uuid}, session_id={sess_id}")

        # Verify product exists
        product_result = await db.execute(
            select(Product)
            .options(
                selectinload(Product.variants),
                selectinload(Product.variations).selectinload(Variation.size_stocks),
            )
            .where(
                Product.id == item_data.product_id,
                customer_visible_vendor_product_filter(),
            )
        )
        product = product_result.scalar_one_or_none()

        if not product:
            raise HTTPException(status_code=404, detail="Product not found")

        purchase_option = resolve_cart_purchase_option(product, item_data.variant_id)
        print(
            f"[Cart API] add_to_cart: variant_id={item_data.variant_id}, product.variants count={len(product.variants) if product.variants else 0}, "
            f"variations count={len(product.variations) if product.variations else 0}"
        )

        if not purchase_option:
            raise HTTPException(status_code=404, detail="Product variant not found")

        item_data.variant_id = purchase_option["normalized_variant_id"]
        price = purchase_option["price"]

        # Check if item already exists (by product_id + variant_id + user/session)
        existing_query = select(CartItem).where(
            CartItem.product_id == item_data.product_id,
            CartItem.variant_id == item_data.variant_id
        )

        if user_uuid:
            existing_query = existing_query.where(CartItem.user_id == user_uuid)
        else:
            existing_query = existing_query.where(CartItem.session_id == sess_id)

        result = await db.execute(existing_query)
        existing_item = result.scalar_one_or_none()

        requested_quantity = item_data.quantity + (existing_item.quantity if existing_item else 0)
        effective_stock = await _assert_purchasable_stock(db, product, purchase_option, requested_quantity)

        if existing_item:
            # Update quantity
            existing_item.quantity = requested_quantity
            existing_item.price = price
            existing_item.updated_at = datetime.utcnow()
            await db.commit()
            refreshed_item = await fetch_cart_item_with_relations(db, str(existing_item.id))
            print(f"[Cart API] add_to_cart existing id={existing_item.id} qty={existing_item.quantity} user={user_uuid}")
            return serialize_cart_item(refreshed_item or existing_item, available_stock=effective_stock)

        # Create new cart item with auto-generated UUID
        cart_item = CartItem(
            user_id=user_uuid,
            session_id=sess_id if not user_uuid else None,
            product_id=item_data.product_id,
            variant_id=item_data.variant_id,
            quantity=item_data.quantity,
            price=price
        )

        db.add(cart_item)
        await db.commit()
        await db.refresh(cart_item)

        cart_with_relations = await fetch_cart_item_with_relations(db, str(cart_item.id))
        print(f"[Cart API] add_to_cart created id={cart_item.id} qty={cart_item.quantity} user={user_uuid} session={cart_item.session_id}")

        return serialize_cart_item(cart_with_relations or cart_item, available_stock=effective_stock)

    except HTTPException:
        raise
    except Exception as e:
        print(f"[Cart API] add_to_cart error: {str(e)}")
        import traceback
        traceback.print_exc()
        raise HTTPException(
            status_code=500,
            detail={
                "success": False,
                "code": "CART_DB_ERROR",
                "message": "We could not update your cart. Please refresh and try again."
            }
        )


@router.patch("/items/{item_id}", response_model=CartItemResponse)
async def update_cart_item(
    item_id: str,
    update_data: CartItemUpdate,
    current_user: Optional[User] = Depends(get_optional_user),
    session_id: Optional[str] = Header(None, alias="X-Session-ID"),
    db: AsyncSession = Depends(get_db)
):
    """Update cart item quantity"""
    try:
        user_id, sess_id = await get_user_or_session_id(current_user, session_id)
        user_uuid = cast_uuid(user_id)
        item_uuid = cast_uuid(item_id)

        if not item_uuid:
            raise HTTPException(status_code=400, detail="Invalid cart item ID")

        # Find cart item
        query = select(CartItem).options(*CART_ITEM_LOAD_OPTIONS).where(CartItem.id == item_uuid)
        if user_uuid:
            query = query.where(CartItem.user_id == user_uuid)
        else:
            query = query.where(CartItem.session_id == sess_id)

        result = await db.execute(query)
        cart_item = result.scalar_one_or_none()

        if not cart_item:
            raise HTTPException(status_code=404, detail="Cart item not found")

        sellable_product = await db.scalar(
            select(Product.id).where(
                Product.id == cart_item.product_id,
                customer_visible_vendor_product_filter(),
            )
        )
        if not sellable_product:
            raise HTTPException(status_code=404, detail="Product not found")

        purchase_option = resolve_cart_purchase_option(
            cart_item.product,
            str(cart_item.variant_id) if cart_item.variant_id else None,
        )
        if not purchase_option:
            raise HTTPException(status_code=404, detail="Product variant not found")

        effective_stock = await _assert_purchasable_stock(
            db, cart_item.product, purchase_option, update_data.quantity
        )

        cart_item.quantity = update_data.quantity
        cart_item.price = purchase_option["price"]
        cart_item.updated_at = datetime.utcnow()

        await db.commit()

        updated_item = await fetch_cart_item_with_relations(db, str(cart_item.id))
        print(f"[Cart API] update_cart_item id={cart_item.id} qty={cart_item.quantity} user={user_uuid}")

        return serialize_cart_item(updated_item or cart_item, available_stock=effective_stock)

    except HTTPException:
        raise
    except Exception as e:
        print(f"[Cart API] update_cart_item error: {str(e)}")
        raise HTTPException(
            status_code=500,
            detail={
                "success": False,
                "code": "CART_UPDATE_ERROR",
                "message": "We could not update your cart. Please refresh and try again."
            }
        )


@router.delete("/items/{item_id}")
async def remove_from_cart(
    item_id: str,
    current_user: Optional[User] = Depends(get_optional_user),
    session_id: Optional[str] = Header(None, alias="X-Session-ID"),
    db: AsyncSession = Depends(get_db)
):
    """Remove item from cart"""
    try:
        user_id, sess_id = await get_user_or_session_id(current_user, session_id)
        user_uuid = cast_uuid(user_id)
        item_uuid = cast_uuid(item_id)
        composite_product_id: Optional[uuid.UUID] = None
        composite_variant_id: Optional[uuid.UUID] = None

        if not item_uuid:
            if "_" not in item_id:
                raise HTTPException(status_code=400, detail="Invalid cart item ID")

            product_part, variant_part = item_id.split("_", 1)
            composite_product_id = cast_uuid(product_part)
            if not composite_product_id:
                raise HTTPException(status_code=400, detail="Invalid cart item ID")

            if variant_part.startswith("default-"):
                composite_variant_id = None
            else:
                composite_variant_id = cast_uuid(variant_part)
                if not composite_variant_id:
                    raise HTTPException(status_code=400, detail="Invalid cart item ID")

        # Delete cart item
        if item_uuid:
            query = delete(CartItem).where(CartItem.id == item_uuid)
        else:
            query = delete(CartItem).where(CartItem.product_id == composite_product_id)
            if composite_variant_id is None:
                query = query.where(CartItem.variant_id.is_(None))
            else:
                query = query.where(CartItem.variant_id == composite_variant_id)

        if user_uuid:
            query = query.where(CartItem.user_id == user_uuid)
        else:
            query = query.where(CartItem.session_id == sess_id)

        result = await db.execute(query)
        await db.commit()

        if result.rowcount == 0:
            raise HTTPException(status_code=404, detail="Cart item not found")

        return {"status": "success", "message": "Item removed from cart"}

    except HTTPException:
        raise
    except Exception as e:
        print(f"[Cart API] remove_from_cart error: {str(e)}")
        raise HTTPException(
            status_code=500,
            detail={
                "success": False,
                "code": "CART_DELETE_ERROR",
                "message": "We could not remove the item from your cart. Please refresh and try again."
            }
        )


@router.delete("")
async def clear_cart(
    current_user: Optional[User] = Depends(get_optional_user),
    session_id: Optional[str] = Header(None, alias="X-Session-ID"),
    db: AsyncSession = Depends(get_db)
):
    """Clear all items from cart"""
    user_id, sess_id = await get_user_or_session_id(current_user, session_id)
    user_uuid = cast_uuid(user_id)

    query = delete(CartItem)
    if user_uuid:
        query = query.where(CartItem.user_id == user_uuid)
    else:
        query = query.where(CartItem.session_id == sess_id)

    await db.execute(query)
    await db.commit()

    return {"status": "success", "message": "Cart cleared"}


@router.post("/merge-guest-cart", response_model=CartResponse)
async def merge_guest_cart(
    current_user: Optional[User] = Depends(get_optional_user),
    session_id: Optional[str] = Header(None, alias="X-Session-ID"),
    db: AsyncSession = Depends(get_db)
):
    """
    Merge guest cart into authenticated user cart.
    Called after login to transfer guest session cart items to the user.
    """
    if not current_user:
        raise HTTPException(status_code=401, detail="Authentication required")

    user_uuid = cast_uuid(str(current_user.id))
    print(f"[Cart API] merge_guest_cart: user_id={user_uuid}, session_id={session_id}")

    if not session_id:
        # No guest session to merge, just return user's cart
        print("[Cart API] merge_guest_cart: No session_id provided, returning user cart")
        return await get_cart(current_user, session_id, db)

    # Fetch guest cart items (by session_id, user_id must be NULL)
    guest_query = select(CartItem).options(*CART_ITEM_LOAD_OPTIONS).where(
        CartItem.session_id == session_id,
        CartItem.user_id.is_(None)
    )
    guest_result = await db.execute(guest_query)
    guest_items = guest_result.scalars().all()

    print(f"[Cart API] merge_guest_cart: Found {len(guest_items)} guest items for session {session_id}")

    if not guest_items:
        # No guest cart to merge, return user's existing cart
        print("[Cart API] merge_guest_cart: No guest items found, fetching user's existing cart")
        user_cart = await get_cart(current_user, session_id, db)
        print(f"[Cart API] merge_guest_cart: Returning user cart with {len(user_cart.items)} items")
        return user_cart

    # Fetch user's existing cart items
    user_query = select(CartItem).where(CartItem.user_id == user_uuid)
    user_result = await db.execute(user_query)
    user_items = user_result.scalars().all()

    # Create a map of user's cart: (product_id, variant_id) -> CartItem
    user_cart_map = {
        (str(item.product_id), str(item.variant_id)): item
        for item in user_items
    }

    # Process each guest cart item
    merged_count = 0
    transferred_count = 0
    guest_item_ids_to_delete = []

    for guest_item in guest_items:
        product_variant_key = (str(guest_item.product_id), str(guest_item.variant_id))

        if product_variant_key in user_cart_map:
            # User already has this item - merge quantities into existing user item
            user_item = user_cart_map[product_variant_key]
            user_item.quantity += guest_item.quantity
            user_item.updated_at = datetime.utcnow()
            merged_count += 1
            # Mark guest item for deletion since we merged its quantity into existing item
            guest_item_ids_to_delete.append(guest_item.id)
            print(f"[Cart API] merge_guest_cart: Merged {guest_item.quantity} into existing item {user_item.id}, new qty={user_item.quantity}")
        else:
            # User doesn't have this item - transfer ownership to user
            guest_item.user_id = user_uuid
            guest_item.session_id = None
            guest_item.updated_at = datetime.utcnow()
            transferred_count += 1
            print(f"[Cart API] merge_guest_cart: Transferred guest item {guest_item.id} to user")

    # Delete only the guest items that were merged (not the ones transferred)
    if guest_item_ids_to_delete:
        await db.execute(
            delete(CartItem).where(CartItem.id.in_(guest_item_ids_to_delete))
        )

    await db.commit()

    print(f"[Cart API] merge_guest_cart: Merged {merged_count} items, transferred {transferred_count} items")

    # Verify the transfer worked
    verify_query = select(CartItem).where(CartItem.user_id == user_uuid)
    verify_result = await db.execute(verify_query)
    final_user_items = verify_result.scalars().all()
    print(f"[Cart API] merge_guest_cart: After commit, user cart has {len(final_user_items)} items")

    # Return the updated user cart
    return await get_cart(current_user, session_id, db)


@router.post("/apply-coupon", response_model=ApplyCouponResponse)
async def apply_coupon(
    coupon_data: ApplyCouponRequest,
    current_user: Optional[User] = Depends(get_optional_user),
    session_id: Optional[str] = Header(None, alias="X-Session-ID"),
    db: AsyncSession = Depends(get_db)
):
    """Apply coupon code to cart"""
    # Get cart
    user_id, sess_id = await get_user_or_session_id(current_user, session_id)
    user_uuid = cast_uuid(user_id)

    query = (
        select(CartItem)
        .join(CartItem.product)
        .options(*CART_ITEM_LOAD_OPTIONS)
        .where(customer_visible_vendor_product_filter())
    )
    if user_uuid:
        query = query.where(CartItem.user_id == user_uuid)
    else:
        query = query.where(CartItem.session_id == sess_id)

    result = await db.execute(query)
    items = result.scalars().all()

    if not items:
        raise HTTPException(status_code=400, detail="Cart is empty")

    # Find coupon
    coupon_result = await db.execute(
        select(Coupon).where(
            Coupon.code == coupon_data.code.upper(),
            Coupon.is_active == 1
        )
    )
    coupon = coupon_result.scalar_one_or_none()

    if not coupon:
        return ApplyCouponResponse(
            is_valid=False,
            discount_amount=0,
            discount_type="fixed",
            message="Invalid coupon code"
        )

    # Check validity dates
    now = datetime.utcnow()
    if now < coupon.valid_from or now > coupon.valid_until:
        return ApplyCouponResponse(
            is_valid=False,
            discount_amount=0,
            discount_type=coupon.discount_type,
            message="Coupon has expired"
        )

    # Check usage limit
    if coupon.usage_limit and coupon.used_count >= coupon.usage_limit:
        return ApplyCouponResponse(
            is_valid=False,
            discount_amount=0,
            discount_type=coupon.discount_type,
            message="Coupon usage limit reached"
        )

    # Calculate subtotal
    subtotal = calculate_cart_subtotal(items)

    # Check minimum purchase
    if coupon.min_purchase and subtotal < coupon.min_purchase:
        return ApplyCouponResponse(
            is_valid=False,
            discount_amount=0,
            discount_type=coupon.discount_type,
            message=f"Minimum purchase of ₦{coupon.min_purchase:,.0f} required"
        )

    # Calculate discount
    discount_amount = 0
    if coupon.discount_type == "percentage":
        discount_amount = subtotal * (coupon.discount_value / 100)
        if coupon.max_discount:
            discount_amount = min(discount_amount, coupon.max_discount)
    else:
        discount_amount = coupon.discount_value

    discount_amount = round(discount_amount, 2)

    # Calculate new cart summary
    summary = calculate_cart_summary(items, discount_amount)

    return ApplyCouponResponse(
        is_valid=True,
        discount_amount=discount_amount,
        discount_type=coupon.discount_type,
        message=f"Coupon applied: {coupon.discount_type == 'percentage' and f'{coupon.discount_value}% off' or f'₦{coupon.discount_value:,.0f} off'}",
        cart=CartResponse(
            items=[serialize_cart_item(item) for item in items],
            summary=summary,
            last_updated=datetime.utcnow()
        )
    )
