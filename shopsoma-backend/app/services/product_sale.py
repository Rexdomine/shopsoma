"""Product sale settings (SOMA-34).

Vendors and admins manage a product's sale switch, sale type (sale or
clearance), optional schedule, and per-size sale prices here.

Sale-only changes deliberately do NOT return the product to moderation
(option A agreed with the client): the product stays visible and the change is
live immediately. Every change is written to the audit log so admins can review
it. Regular prices, titles, images and other content still go through the
existing moderated product edit endpoints.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any, Dict, List, Optional
from uuid import UUID

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.audit_log import AuditLog
from app.models.product import Product, Variation
from app.models.stock_payment_persistence import coordinate_catalog_write
from app.schemas.product import (
    _as_utc,
    product_sale_is_active,
    product_sale_type,
    resolve_legacy_variant_pricing,
    resolve_variation_pricing,
    variation_regular_price,
)
from app.schemas.product_sale import (
    LegacySizeSettings,
    ProductSaleChange,
    ProductSaleSettingsResponse,
    ProductSaleUpdate,
    SaleSizeSettings,
    SaleVariationSettings,
)

SALE_AUDIT_ACTION = "product_sale_updated"


def _money(value: Optional[Decimal]) -> Optional[str]:
    return None if value is None else str(Decimal(value).quantize(Decimal("0.01")))


def _iso(value: Optional[datetime]) -> Optional[str]:
    return None if value is None else _as_utc(value).isoformat()


def _size_label(size_stock: Any) -> str:
    raw = getattr(size_stock, "size", None)
    return str(getattr(raw, "value", raw))


async def load_product_for_sale(db: AsyncSession, product_id: UUID) -> Product:
    result = await db.execute(
        select(Product)
        .options(
            selectinload(Product.variations).selectinload(Variation.size_stocks),
            selectinload(Product.variants),
        )
        .where(Product.id == product_id)
    )
    product = result.scalar_one_or_none()
    if product is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found")
    return product


def build_sale_settings(
    product: Product, recent_changes: Optional[List[ProductSaleChange]] = None
) -> ProductSaleSettingsResponse:
    variations: List[SaleVariationSettings] = []
    for variation in sorted(product.variations or [], key=lambda v: (v.created_at or datetime.min, str(v.id))):
        regular_price = variation_regular_price(
            variation, product.base_price, product.compare_at_price
        )
        colour_price, _ = resolve_variation_pricing(product, variation, sale_active=True)
        sizes = []
        for size_stock in variation.size_stocks or []:
            effective_price, _ = resolve_variation_pricing(
                product, variation, size_stock, sale_active=True
            )
            sizes.append(
                SaleSizeSettings(
                    size_stock_id=size_stock.id,
                    size=_size_label(size_stock),
                    stock=size_stock.stock,
                    sale_price=size_stock.sale_price,
                    effective_price=effective_price,
                )
            )
        variations.append(
            SaleVariationSettings(
                id=variation.id,
                title=variation.title,
                type=variation.type,
                color_hex=variation.color_hex,
                is_active=bool(variation.is_active),
                regular_price=regular_price,
                colour_sale_price=colour_price if colour_price < regular_price else None,
                sizes=sizes,
            )
        )

    legacy_sizes: List[LegacySizeSettings] = []
    if not product.variations:
        for variant in sorted(product.variants or [], key=_legacy_sort_key):
            effective_price, regular_price = resolve_legacy_variant_pricing(
                product, variant, sale_active=True
            )
            legacy_sizes.append(
                LegacySizeSettings(
                    variant_id=variant.id,
                    size=variant.size,
                    color=variant.color,
                    stock=variant.stock,
                    regular_price=regular_price,
                    sale_price=variant.sale_price,
                    effective_price=effective_price,
                )
            )

    return ProductSaleSettingsResponse(
        product_id=product.id,
        currency=product.currency,
        product_type=getattr(product.product_type, "value", str(product.product_type)),
        base_price=product.base_price,
        compare_at_price=product.compare_at_price,
        sale_enabled=bool(product.sale_enabled),
        sale_type=product_sale_type(product),
        sale_starts_at=product.sale_starts_at,
        sale_ends_at=product.sale_ends_at,
        sale_active=product_sale_is_active(product),
        variations=variations,
        legacy_sizes=legacy_sizes,
        recent_changes=recent_changes or [],
    )


def _legacy_sort_key(variant: Any):
    size = (variant.size or "").strip()
    order = ["XXS", "XS", "S", "M", "L", "XL", "XXL", "XXXL"]
    if size.isdigit():
        rank = (0, int(size))
    elif size.upper() in order:
        rank = (1, order.index(size.upper()))
    else:
        rank = (2, size.casefold())
    return ((variant.color or "").casefold(), rank)


def _snapshot(product: Product, size_ids: List[UUID], variant_ids: List[UUID]) -> Dict[str, Any]:
    # Only sizes that carry a sale price are recorded, so the history reads
    # "1 size price" when one size is on sale.
    sizes = {
        str(size_stock.id): _money(size_stock.sale_price)
        for variation in product.variations or []
        for size_stock in variation.size_stocks or []
        if size_stock.id in size_ids and size_stock.sale_price is not None
    }
    sizes.update(
        {
            str(variant.id): _money(variant.sale_price)
            for variant in product.variants or []
            if variant.id in variant_ids and variant.sale_price is not None
        }
    )
    return {
        "sale_enabled": bool(product.sale_enabled),
        "sale_type": product_sale_type(product),
        "sale_starts_at": _iso(product.sale_starts_at),
        "sale_ends_at": _iso(product.sale_ends_at),
        "size_sale_prices": sizes,
    }


async def update_product_sale(
    db: AsyncSession,
    product: Product,
    payload: ProductSaleUpdate,
    *,
    actor_user_id: Optional[UUID],
    actor_role: str,
) -> ProductSaleSettingsResponse:
    """Apply sale settings without changing moderation status."""
    size_index = {
        size_stock.id: (variation, size_stock)
        for variation in product.variations or []
        for size_stock in variation.size_stocks or []
    }
    requested_ids = [item.size_stock_id for item in payload.size_prices]
    if len(set(requested_ids)) != len(requested_ids):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Each size can only be listed once",
        )
    unknown = [str(size_id) for size_id in requested_ids if size_id not in size_index]
    if unknown:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="One or more sizes do not belong to this product",
        )

    for item in payload.size_prices:
        if item.sale_price is None:
            continue
        variation, size_stock = size_index[item.size_stock_id]
        regular_price = variation_regular_price(
            variation, product.base_price, product.compare_at_price
        )
        if item.sale_price >= regular_price:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=(
                    f"Sale price for {variation.title} / {_size_label(size_stock)} must be "
                    f"less than the regular price ({_money(regular_price)})"
                ),
            )

    # Sizes of single products (legacy variant rows).
    variant_index = {variant.id: variant for variant in product.variants or []}
    requested_variant_ids = [item.variant_id for item in payload.variant_prices]
    if requested_variant_ids and product.variations:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="This product's sizes are managed per colour; use the colour size prices instead",
        )
    if len(set(requested_variant_ids)) != len(requested_variant_ids):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Each size can only be listed once",
        )
    if any(variant_id not in variant_index for variant_id in requested_variant_ids):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="One or more sizes do not belong to this product",
        )
    for item in payload.variant_prices:
        if item.sale_price is None:
            continue
        variant = variant_index[item.variant_id]
        _, regular_price = resolve_legacy_variant_pricing(product, variant, sale_active=True)
        if item.sale_price >= regular_price:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=(
                    f"Sale price for size {variant.size or '—'} must be "
                    f"less than the regular price ({_money(regular_price)})"
                ),
            )

    await coordinate_catalog_write(
        db,
        product_ids=[product.id],
        size_stock_ids=requested_ids,
        product_variant_ids=requested_variant_ids,
    )

    before = _snapshot(product, requested_ids, requested_variant_ids)

    product.sale_enabled = payload.sale_enabled
    product.sale_type = payload.sale_type
    product.sale_starts_at = payload.sale_starts_at
    product.sale_ends_at = payload.sale_ends_at
    for item in payload.size_prices:
        _, size_stock = size_index[item.size_stock_id]
        size_stock.sale_price = item.sale_price
    for item in payload.variant_prices:
        variant_index[item.variant_id].sale_price = item.sale_price

    after = _snapshot(product, requested_ids, requested_variant_ids)
    if before != after:
        db.add(
            AuditLog(
                user_id=actor_user_id,
                action=SALE_AUDIT_ACTION,
                entity_type="product",
                entity_id=product.id,
                old_values=before,
                new_values={**after, "actor_role": actor_role},
            )
        )

    await db.commit()
    product = await load_product_for_sale(db, product.id)
    return build_sale_settings(product)


async def recent_sale_changes(
    db: AsyncSession, product_id: UUID, limit: int = 20
) -> List[ProductSaleChange]:
    result = await db.execute(
        select(AuditLog)
        .where(
            AuditLog.entity_type == "product",
            AuditLog.entity_id == product_id,
            AuditLog.action == SALE_AUDIT_ACTION,
        )
        .order_by(AuditLog.created_at.desc())
        .limit(limit)
    )
    changes = []
    for entry in result.scalars().all():
        new_values = dict(entry.new_values or {})
        actor_role = new_values.pop("actor_role", None)
        changes.append(
            ProductSaleChange(
                id=entry.id,
                changed_at=entry.created_at,
                changed_by_user_id=entry.user_id,
                actor_role=actor_role,
                old_values=entry.old_values or {},
                new_values=new_values,
            )
        )
    return changes


def active_sale_filter(now: datetime):
    """SQL filter for products with a live sale (storefront Sale section).

    Mirrors ``product_sale_is_active`` and the storefront price resolution in
    ``resolve_variation_pricing``: a product is listed only when something it
    sells is actually discounted, i.e.
      * a product without active variations whose compare-at price is above
        its base price, or
      * an active variation whose effective sale price (explicit or inherited)
        is below its regular price, or
      * an active variation with a size sale price below the variation's
        regular price.
    A product-level compare-at price that every variation overrides with its
    own price is therefore NOT a sale.
    """
    from sqlalchemy import and_, case, func, or_

    from app.models.product import ProductVariant, SizeStock

    # Variation regular price (``variation_regular_price``).
    regular_price = case(
        (
            or_(
                Variation.inherits_price.is_(True),
                and_(Variation.inherits_price.is_(None), Variation.price.is_(None)),
            ),
            func.coalesce(Product.compare_at_price, Product.base_price),
        ),
        else_=func.coalesce(Variation.price, Product.base_price),
    )
    # Variation sale price (``variation_sale_price``); NULL means no sale.
    colour_sale_price = case(
        (
            Variation.inherits_sale_price.is_(True),
            case(
                (Product.compare_at_price.isnot(None), Product.base_price),
                else_=None,
            ),
        ),
        (Variation.sale_price.isnot(None), Variation.sale_price),
        (
            and_(Variation.inherits_sale_price.is_(None), Variation.price.is_(None)),
            Product.base_price,
        ),
        else_=None,
    )
    active_variation = Variation.is_active.is_(True)

    return and_(
        Product.sale_enabled.is_(True),
        or_(Product.sale_starts_at.is_(None), Product.sale_starts_at <= now),
        or_(Product.sale_ends_at.is_(None), Product.sale_ends_at > now),
        or_(
            and_(
                ~Product.variations.any(active_variation),
                Product.compare_at_price.isnot(None),
                Product.compare_at_price > Product.base_price,
            ),
            Product.variations.any(
                and_(
                    active_variation,
                    colour_sale_price > 0,
                    colour_sale_price < regular_price,
                )
            ),
            Product.variations.any(
                and_(
                    active_variation,
                    Variation.size_stocks.any(
                        and_(
                            SizeStock.sale_price > 0,
                            SizeStock.sale_price < regular_price,
                        )
                    ),
                )
            ),
            # Size of a single product (legacy variant row) with its own sale
            # price below its regular price (``resolve_legacy_variant_pricing``).
            and_(
                ~Product.variations.any(active_variation),
                Product.variants.any(
                    and_(
                        ProductVariant.sale_price > 0,
                        ProductVariant.sale_price
                        < func.greatest(
                            ProductVariant.price,
                            func.coalesce(Product.compare_at_price, ProductVariant.price),
                        ),
                    )
                ),
            ),
        ),
    )
