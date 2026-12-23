"""
Admin API endpoints for database initialization and management
"""
from typing import Any, Optional, List
from uuid import UUID
from fastapi import APIRouter, HTTPException, Depends, Query, status, UploadFile, File
from fastapi.encoders import jsonable_encoder
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func, or_, delete, update, and_
from sqlalchemy.orm import selectinload, aliased
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from urllib.parse import quote
import asyncio
import os
import uuid
import unicodedata
import re
import logging
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from app.core.database import get_db
from app.core.config import settings
from app.api.dependencies import get_current_admin, require_http_seed_enabled
from app.models.audit_log import AuditLog
from app.models.product import (
    ModerationStatus,
    Product,
    ProductImage,
    ProductStatus,
    ProductType,
    ProductVariant,
    SizeEnum,
    SizeStock,
    Variation,
)
from app.models.stock_payment_persistence import coordinate_catalog_write
from app.models.payment import Payment
from app.models.setting import Setting
from app.models.user import User, UserRole
from app.models.vendor import Vendor, KYCStatus
from app.models.vendor_application import VendorApplication
from app.models.category import Category
from app.schemas.auth import UserResponse, UserUpdate
from app.schemas.common import PaginatedResponse
from app.schemas.product import (
    ProductApprovalRequest,
    ProductRejectionRequest,
    ProductFeatureUpdate,
    ProductImageCreate,
    ProductImageUpdate,
    ProductImageResponse,
    ProductVariantCreate,
    ProductVariantResponse,
    ProductVariantUpdate,
    VariationResponse,
    VariationUpdate,
    VariationCreate,
    VariationPayload,
    resolve_product_total_stock,
    validate_variation_inventory_shape,
)
from app.services.variation_persistence import (
    sync_product_variations,
    update_single_variation,
    delete_single_variation,
    create_single_variation,
)
from app.api.v1.products import (
    PRODUCT_RELATIONSHIPS,
    _sync_direct_variant_price_to_inherited_variation,
    _sync_inherited_variation_prices,
    _sync_single_product_variant_inventory,
)
from app.services.product_moderation import transition_product_moderation, mark_product_content_pending
from app.services.vendor_activation_service import (
    activation_eligibility, activation_is_eligible, lock_activation_identity,
)
from app.services.test_account_classification import (
    classify_existing_staging_accounts,
    tag_staging_account,
)
from app.services.shop_edits import SHOP_EDIT_NAMES, SHOP_EDIT_SLUGS, normalize_shop_edit_names
from app.services.image_service import image_service
from app.services.product_image_storage import (
    clear_featured_storefront_references,
    clear_variation_image_references,
    lock_storage_keys,
    lock_and_validate_storage_keys,
    validate_image_upload,
    record_storage_cleanup,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/admin", tags=["admin"])


class AdminProductVariantResponse(BaseModel):
    """Output-only variant shape tolerant of historical repair records."""

    id: UUID
    product_id: UUID
    size: Optional[str] = None
    color: Optional[str] = None
    color_hex: Optional[str] = None
    price: Decimal = Field(..., decimal_places=2)
    stock: int
    sku: Optional[str] = None
    is_available: bool = True
    compare_at_price: Optional[Decimal] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None

    model_config = ConfigDict(from_attributes=True)

    @model_validator(mode="after")
    def normalize_money_precision(self):
        self.price = self.price.quantize(Decimal("0.01"))
        if self.compare_at_price is not None:
            self.compare_at_price = self.compare_at_price.quantize(Decimal("0.01"))
        return self


class AdminSizeStockResponse(BaseModel):
    """Output-only size stock shape tolerant of importer repair records."""

    id: UUID
    variation_id: UUID
    size: Any
    stock: int
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class AdminVariationResponse(BaseModel):
    """Output-only variation shape tolerant of historical importer values."""

    id: UUID
    product_id: UUID
    title: str
    type: str = "color"
    color_hex: Optional[str] = None
    price: Optional[Decimal] = None
    sale_price: Optional[Decimal] = None
    inherits_price: Optional[bool] = None
    inherits_sale_price: Optional[bool] = None
    images: Any = None
    is_active: bool = True
    created_at: datetime
    updated_at: datetime
    size_stocks: List[AdminSizeStockResponse] = []

    model_config = ConfigDict(from_attributes=True)


class AdminProductResponse(BaseModel):
    """Output-only product shape tolerant of historical admin-repair rows.

    Unlike the storefront response, this schema intentionally does not inherit
    ProductBase/ProductResponse validation. Admins must be able to open and
    repair rows written before current product constraints existed.
    """

    id: UUID
    vendor_id: UUID
    title: str
    description: Optional[str] = None
    category_id: Optional[UUID] = None
    collection_id: Optional[UUID] = None
    sku: Optional[str] = None
    base_price: Decimal
    compare_at_price: Optional[Decimal] = None
    currency: str
    total_stock: int
    status: str
    is_featured: bool
    product_type: str
    made_to_order: bool
    made_to_order_timeline: Optional[str] = None
    care_instructions: Optional[str] = None
    fabric_composition: Optional[str] = None
    weight_kg: Optional[Decimal] = None
    length_cm: Optional[Decimal] = None
    width_cm: Optional[Decimal] = None
    height_cm: Optional[Decimal] = None
    meta_title: Optional[str] = None
    meta_description: Optional[str] = None
    size_guide: Any = None
    vendor_name: Optional[str] = None
    category_name: Optional[str] = None
    category_parent_name: Optional[str] = None
    categories: List[str] = []
    collection_name: Optional[str] = None
    moderation_status: str
    moderation_notes: Optional[str] = None
    views_count: int
    orders_count: int
    created_at: datetime
    updated_at: datetime
    variants: List[AdminProductVariantResponse] = []
    variations: List[AdminVariationResponse] = []
    images: List[ProductImageResponse] = []

    model_config = ConfigDict(from_attributes=True)

    @model_validator(mode="after")
    def derive_generic_variant_compare_at_price(self):
        self.base_price = self.base_price.quantize(Decimal("0.01"))
        if self.compare_at_price is not None:
            self.compare_at_price = self.compare_at_price.quantize(Decimal("0.01"))

        # If product has variations but no variants, synthesize variants for admin view
        if not self.variants and self.variations:
            existing_sizes = set()
            for variation in self.variations:
                if not variation.is_active or not variation.size_stocks:
                    continue
                var_price = variation.price if variation.price is not None else self.base_price
                for ss in variation.size_stocks:
                    size_str = ss.size.value if hasattr(ss.size, "value") else str(ss.size)
                    if size_str in existing_sizes:
                        continue
                    existing_sizes.add(size_str)
                    self.variants.append(
                        AdminProductVariantResponse(
                            id=ss.id,
                            product_id=self.id,
                            size=size_str,
                            color=variation.title if variation.type == "color" else None,
                            color_hex=variation.color_hex,
                            price=var_price,
                            stock=ss.stock,
                            sku=None,
                            is_available=bool(variation.is_active)
                            and (bool(getattr(self, "made_to_order", False)) or ss.stock > 0),
                            compare_at_price=(
                                self.compare_at_price
                                if self.compare_at_price is not None and var_price < self.compare_at_price
                                else None
                            ),
                            created_at=ss.created_at,
                            updated_at=ss.updated_at,
                        )
                    )

        self.total_stock = resolve_product_total_stock(self)

        if self.compare_at_price is None:
            return self
        for variant in self.variants:
            if variant.size is None and variant.color is None and variant.compare_at_price is None:
                variant.compare_at_price = self.compare_at_price
        return self


class AdminProductUpdate(BaseModel):
    """Explicit allow-list for the admin product edit form."""
    model_config = ConfigDict(extra="forbid")

    title: Optional[str] = Field(None, min_length=3, max_length=255)
    description: Optional[str] = Field(None, max_length=5000)
    category_id: Optional[UUID] = None
    base_price: Optional[Decimal] = Field(None, gt=0, le=Decimal("999999.99"), decimal_places=2)
    compare_at_price: Optional[Decimal] = Field(None, gt=0, le=Decimal("999999.99"), decimal_places=2)
    total_stock: Optional[int] = Field(None, ge=0)
    status: Optional[ProductStatus] = None
    shop_edits: Optional[List[str]] = None
    variations: Optional[List[VariationPayload]] = None

    @model_validator(mode="after")
    def reject_null_required_fields(self):
        for field in ("title", "base_price", "total_stock", "status"):
            if field in self.model_fields_set and getattr(self, field) is None:
                raise ValueError(f"{field} cannot be null")
        return self


class ShopEditsUpdate(BaseModel):
    """Admin-only replacement set for independent Shop Edits tags."""
    shop_edits: List[str] = Field(default_factory=list)


class FeaturedStorefrontUpdate(BaseModel):
    is_featured_storefront: bool


class VendorBrandNameUpdate(BaseModel):
    """Admin correction of a vendor's public brand (business) name."""
    business_name: str = Field(..., max_length=255)

    @model_validator(mode="after")
    def _normalize_business_name(self):
        name = " ".join(self.business_name.split())
        if len(name) < 2:
            raise ValueError("Brand name must be at least 2 characters")
        self.business_name = name
        return self


class TestAccountClassificationRequest(BaseModel):
    apply: bool = False


class BulkUserStatusUpdate(BaseModel):
    user_ids: List[UUID]
    is_active: bool


def _featured_storefront_eligibility_error(vendor: Vendor, user: User) -> Optional[str]:
    if not vendor.approved:
        return "Only approved vendors can be featured"
    if not user.is_active:
        return "Inactive vendor accounts cannot be featured"
    if vendor.is_onboarding:
        return "Vendors must complete onboarding before they can be featured"
    if not vendor.store_active or vendor.store_deleted_at is not None:
        return "Only active vendor stores can be featured"
    if not (vendor.featured_storefront_image_url or "").strip():
        return "A vendor featured storefront image is required"
    return None


def _resolve_admin_order_currency(order, payments=None) -> str:
    payment_rows = list(payments or [])
    if payment_rows:
        latest_payment = max(
            payment_rows,
            key=lambda payment: payment.created_at or datetime.min,
        )
        if latest_payment.currency:
            return latest_payment.currency.upper()

    return (getattr(order, "currency", None) or "NGN").upper()


def _normalize_admin_currency(currency: Optional[str]) -> str:
    normalized = (currency or "NGN").upper()
    return normalized if normalized in {"NGN", "USD"} else "NGN"


async def _get_admin_usd_to_ngn_rate(db: AsyncSession) -> Decimal:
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


def _convert_admin_currency(amount: Decimal, from_currency: str, to_currency: str, usd_to_ngn_rate: Decimal) -> Decimal:
    source = _normalize_admin_currency(from_currency)
    target = _normalize_admin_currency(to_currency)

    if source == target:
        return amount
    if source == "USD" and target == "NGN":
        return (amount * usd_to_ngn_rate).quantize(Decimal("0.01"))
    if source == "NGN" and target == "USD":
        return (amount / usd_to_ngn_rate).quantize(Decimal("0.01"))
    return amount


def _should_use_product_currency_for_legacy_admin_item(item, display_currency: str) -> bool:
    product = getattr(item, "product", None)
    if not product or not getattr(product, "currency", None):
        return False

    product_currency = _normalize_admin_currency(product.currency)
    item_currency = _normalize_admin_currency(getattr(item, "currency", None) or display_currency)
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


@router.post(
    "/seed-database",
    dependencies=[Depends(require_http_seed_enabled), Depends(get_current_admin)],
)
async def seed_database(db: AsyncSession = Depends(get_db)):
    """
    Initialize the database with demo products and data
    This endpoint runs all seeding scripts in sequence
    """
    try:
        # Import the seeding functions
        import sys
        sys.path.append('/opt/render/project/src/shopsoma-backend')

        from seed_products import seed_data as seed_base_products
        from activate_products import main as activate_products_main
        from update_products_with_variations import main as update_variations_main

        results = {
            "status": "success",
            "steps": []
        }

        # Step 1: Seed base products
        try:
            await seed_base_products()
            results["steps"].append({
                "step": "seed_products",
                "status": "success",
                "message": "Base products and vendors created"
            })
        except Exception as e:
            results["steps"].append({
                "step": "seed_products",
                "status": "error",
                "message": str(e)
            })

        # Step 2: Activate products with images
        try:
            await activate_products_main()
            results["steps"].append({
                "step": "activate_products",
                "status": "success",
                "message": "Products activated with images"
            })
        except Exception as e:
            results["steps"].append({
                "step": "activate_products",
                "status": "error",
                "message": str(e)
            })

        # Step 3: Add product variations
        try:
            await update_variations_main()
            results["steps"].append({
                "step": "update_variations",
                "status": "success",
                "message": "Product variations and size guides added"
            })
        except Exception as e:
            results["steps"].append({
                "step": "update_variations",
                "status": "error",
                "message": str(e)
            })

        # Get final counts
        product_count = await db.execute(select(func.count(Product.id)))
        variant_count = await db.execute(select(func.count(ProductVariant.id)))

        results["summary"] = {
            "total_products": product_count.scalar(),
            "total_variants": variant_count.scalar()
        }

        return results

    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Seeding failed: {str(e)}")


@router.get("/database-status", dependencies=[Depends(get_current_admin)])
async def database_status(db: AsyncSession = Depends(get_db)):
    """
    Check the current state of the database
    """
    try:
        # Count products
        product_result = await db.execute(select(func.count(Product.id)))
        product_count = product_result.scalar()

        # Count active products
        active_result = await db.execute(
            select(func.count(Product.id)).where(Product.status == ProductStatus.ACTIVE)
        )
        active_count = active_result.scalar()

        # Count variants
        variant_result = await db.execute(select(func.count(ProductVariant.id)))
        variant_count = variant_result.scalar()

        # Count images
        image_result = await db.execute(select(func.count(ProductImage.id)))
        image_count = image_result.scalar()

        # Count users/vendors
        user_result = await db.execute(select(func.count(User.id)))
        user_count = user_result.scalar()

        vendor_result = await db.execute(
            select(func.count(User.id)).where(User.role == "vendor")
        )
        vendor_count = vendor_result.scalar()

        return {
            "status": "healthy",
            "database": {
                "products": {
                    "total": product_count,
                    "active": active_count
                },
                "variants": variant_count,
                "images": image_count,
                "users": {
                    "total": user_count,
                    "vendors": vendor_count
                }
            },
            "needs_seeding": product_count == 0
        }

    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Database check failed: {str(e)}")


@router.delete("/reset-products")
async def reset_products(
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    """Delete all products and reconcile their known image storage safely."""
    try:
        products = list((await db.scalars(select(Product))).all())
        product_ids = [product.id for product in products]
        variant_ids = list(
            (
                await db.scalars(
                    select(ProductVariant.id).where(ProductVariant.product_id.in_(product_ids))
                )
            ).all()
        ) if product_ids else []
        variation_ids = list(
            (
                await db.scalars(
                    select(Variation.id).where(Variation.product_id.in_(product_ids))
                )
            ).all()
        ) if product_ids else []
        size_stock_ids = list(
            (
                await db.scalars(
                    select(SizeStock.id).where(SizeStock.variation_id.in_(variation_ids))
                )
            ).all()
        ) if variation_ids else []
        await coordinate_catalog_write(
            db,
            product_ids=product_ids,
            variation_ids=variation_ids,
            product_variant_ids=variant_ids,
            size_stock_ids=size_stock_ids,
        )

        image_rows = list((await db.scalars(
            select(ProductImage).where(ProductImage.product_id.in_(product_ids))
        )).all())
        storage_keys = list(dict.fromkeys(
            key for image in image_rows for key in (image.storage_keys or []) if key
        ))
        cleanup_record = None
        if storage_keys:
            await lock_storage_keys(db, storage_keys)
            await clear_featured_storefront_references(db, storage_keys)
            cleanup_record = await record_storage_cleanup(
                db, storage_keys, reason="admin_reset_products", commit=False
            )

        await db.execute(delete(ProductImage).where(ProductImage.product_id.in_(product_ids)))
        await db.execute(delete(ProductVariant).where(ProductVariant.product_id.in_(product_ids)))
        await db.execute(delete(Product).where(Product.id.in_(product_ids))) if product_ids else None
        await db.commit()

        failed_keys = []
        if storage_keys:
            try:
                cleanup = await image_service.delete_images(storage_keys)
                failed_keys = cleanup.get("failed_keys", storage_keys) if isinstance(cleanup, dict) else storage_keys
            except Exception:
                logger.exception("Admin reset product image storage cleanup failed")
                failed_keys = storage_keys
        if not failed_keys and cleanup_record is not None:
            cleanup_record.resolved_at = datetime.now(timezone.utc)
            try:
                await db.commit()
            except Exception:
                await db.rollback()
                logger.exception("Admin reset cleanup resolution bookkeeping failed")

        return {
            "status": "success",
            "message": "All products, variants, and images deleted",
        }
    except Exception as e:
        await db.rollback()
        raise HTTPException(status_code=500, detail=f"Reset failed: {str(e)}")


# ===========================
# User Management Endpoints
# ===========================

# Response schemas for user management
class AdminUserResponse(UserResponse):
    """Admin-only user response including test-account audit metadata."""
    test_account_tagged_at: Optional[datetime] = None
    test_account_tagged_by: Optional[UUID] = None
    test_account_tag_reason: Optional[str] = None


class UserListItem(AdminUserResponse):
    """User list item with additional fields"""
    created_at: Optional[str] = None
    last_login: Optional[str] = None


class UserListResponse(PaginatedResponse):
    """Paginated user list response"""
    items: List[UserListItem]


@router.post("/test-accounts/classify")
async def classify_test_accounts(
    request: TestAccountClassificationRequest,
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    """Preview or classify all current staging customer/vendor accounts."""
    try:
        return await classify_existing_staging_accounts(
            db,
            actor_id=current_admin.id,
            apply=request.apply,
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/users/{user_id}/test-account")
async def mark_user_as_test_account(
    user_id: UUID,
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    """Idempotently mark one staging customer/vendor as a test account."""
    try:
        return await tag_staging_account(db, account_id=user_id, actor_id=current_admin.id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.get("/users", response_model=UserListResponse)
async def list_users(
    page: int = Query(1, ge=1, description="Page number"),
    page_size: int = Query(20, ge=1, le=100, description="Items per page"),
    search: Optional[str] = Query(None, description="Search by name or email"),
    role: Optional[UserRole] = Query(None, description="Filter by role"),
    is_active: Optional[bool] = Query(None, description="Filter by active status"),
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """
    List all users with pagination and filtering

    Requires admin role
    """
    # Build query
    query = select(User)

    # Apply filters
    filters = []

    if search:
        search_term = f"%{search}%"
        filters.append(
            or_(
                User.full_name.ilike(search_term),
                User.email.ilike(search_term)
            )
        )

    if role is not None:
        filters.append(User.role == role)

    if is_active is not None:
        filters.append(User.is_active == is_active)

    if filters:
        query = query.where(*filters)

    # Get total count
    count_query = select(func.count()).select_from(User)
    if filters:
        count_query = count_query.where(*filters)

    result = await db.execute(count_query)
    total = result.scalar()

    # Apply pagination
    query = query.order_by(User.created_at.desc())
    query = query.offset((page - 1) * page_size).limit(page_size)

    result = await db.execute(query)
    users = result.scalars().all()

    # Calculate pagination info
    total_pages = (total + page_size - 1) // page_size

    return {
        "items": [
            {
                "id": str(user.id),
                "email": user.email,
                "full_name": user.full_name,
                "phone_number": user.phone_number,
                "role": user.role.value,
                "is_active": user.is_active,
                "email_verified": user.email_verified,
                "is_test_account": user.is_test_account,
                "created_at": user.created_at.isoformat() if user.created_at else None,
                "last_login": None,  # User model doesn't have last_login field yet
            }
            for user in users
        ],
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": total_pages,
    }


@router.get("/users/{user_id}", response_model=AdminUserResponse)
async def get_user(
    user_id: UUID,
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """
    Get detailed user information

    Requires admin role
    """
    result = await db.execute(
        select(User).where(User.id == user_id)
    )
    user = result.scalar_one_or_none()

    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    return user


@router.put("/users/{user_id}", response_model=AdminUserResponse)
async def update_user(
    user_id: UUID,
    user_data: UserUpdate,
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """
    Update user information

    Requires admin role
    """
    # Get user
    result = await db.execute(
        select(User).where(User.id == user_id)
    )
    user = result.scalar_one_or_none()

    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    # Check if email is already taken
    if user_data.email and user_data.email != user.email:
        result = await db.execute(
            select(User).where(User.email == user_data.email)
        )
        if result.scalar_one_or_none():
            raise HTTPException(
                status_code=400,
                detail="Email already in use"
            )

    # Update fields
    if user_data.full_name is not None:
        user.full_name = user_data.full_name

    if user_data.email is not None:
        user.email = user_data.email

    if user_data.phone_number is not None:
        user.phone_number = user_data.phone_number

    await db.commit()
    await db.refresh(user)

    return user


@router.put("/users/status/bulk")
async def bulk_update_user_status(
    payload: BulkUserStatusUpdate,
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    """Apply one reversible account-status transition to a preflighted batch."""
    if not payload.user_ids:
        raise HTTPException(status_code=422, detail="At least one user ID is required")
    if len(set(payload.user_ids)) != len(payload.user_ids):
        raise HTTPException(status_code=422, detail="Duplicate user IDs are not allowed")
    if current_admin.id in payload.user_ids:
        raise HTTPException(status_code=400, detail="Cannot change your own status")

    users = (await db.execute(
        select(User).where(User.id.in_(payload.user_ids)).order_by(User.id)
        .execution_options(populate_existing=True).with_for_update()
    )).scalars().all()
    users_by_id = {user.id: user for user in users}
    missing_ids = [str(user_id) for user_id in payload.user_ids if user_id not in users_by_id]
    if missing_ids:
        raise HTTPException(
            status_code=404,
            detail={"message": "One or more users were not found", "missing_user_ids": missing_ids},
        )

    results = []
    for user_id in payload.user_ids:
        user = users_by_id[user_id]
        previous_is_active = user.is_active
        unchanged = previous_is_active == payload.is_active
        if unchanged and payload.is_active:
            results.append({"user_id": str(user.id), "status": "unchanged", "is_active": user.is_active})
            continue

        # Explicit deactivation also revokes never-activated invitees whose
        # boolean was already false. Preserve response counts, record the intent.
        user.is_active = payload.is_active
        db.add(
            AuditLog(
                user_id=current_admin.id,
                action="user_activated" if payload.is_active else "user_deactivated",
                entity_type="user",
                entity_id=user.id,
                old_values={"is_active": previous_is_active},
                new_values={"is_active": payload.is_active},
            )
        )
        results.append({"user_id": str(user.id), "status": "unchanged" if unchanged else "updated", "is_active": user.is_active})

    await db.commit()
    return {
        "requested_count": len(payload.user_ids),
        "updated_count": sum(result["status"] == "updated" for result in results),
        "results": results,
    }


@router.put("/users/{user_id}/status")
async def toggle_user_status(
    user_id: UUID,
    is_active: bool = Query(..., description="New active status"),
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """
    Activate or deactivate a user account

    Requires admin role
    """
    # Even deactivating an already-inactive invitee writes a deny audit.
    # Lock explicitly: an unchanged boolean alone produces no locking UPDATE.
    result = await db.execute(
        select(User).where(User.id == user_id)
        .execution_options(populate_existing=True).with_for_update()
    )
    user = result.scalar_one_or_none()

    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    # Prevent admin from deactivating themselves
    if user.id == current_admin.id:
        raise HTTPException(
            status_code=400,
            detail="Cannot change your own status"
        )

    previous_is_active = user.is_active
    user.is_active = is_active
    db.add(
        AuditLog(
            user_id=current_admin.id,
            action="user_activated" if is_active else "user_deactivated",
            entity_type="user",
            entity_id=user.id,
            old_values={"is_active": previous_is_active},
            new_values={"is_active": is_active},
        )
    )

    await db.commit()
    await db.refresh(user)

    return {
        "message": f"User {'activated' if is_active else 'deactivated'} successfully",
        "user_id": str(user.id),
        "is_active": user.is_active
    }


@router.delete("/users/{user_id}")
async def delete_user(
    user_id: UUID,
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """
    Delete a user account

    WARNING: This is a hard delete and cannot be undone.
    For production, consider using soft delete (is_active=False) instead.

    Requires admin role
    """
    # Get user
    result = await db.execute(
        select(User).where(User.id == user_id)
    )
    user = result.scalar_one_or_none()

    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    # Prevent admin from deleting themselves
    if user.id == current_admin.id:
        raise HTTPException(
            status_code=400,
            detail="Cannot delete your own account"
        )

    # Manually delete related data in proper order to avoid foreign key constraint violations
    # Order matters: payments -> orders -> vendor applications -> user
    from app.models.order import Order
    from app.models.payment import Payment
    from app.models.returns import Return
    from app.models.vendor_application import VendorApplication
    from app.models.vendor_pickup import VendorPickup

    # First, get all orders for this user
    orders_result = await db.execute(
        select(Order.id).where(Order.customer_id == user_id)
    )
    order_ids = [row[0] for row in orders_result.fetchall()]

    # Delete vendor pickups tied to these orders (FKs are RESTRICT)
    if order_ids:
        await db.execute(
            delete(VendorPickup).where(VendorPickup.order_id.in_(order_ids))
        )

    # Delete returns tied to these orders (FKs are RESTRICT)
    if order_ids:
        await db.execute(
            delete(Return).where(Return.order_id.in_(order_ids))
        )

    # Delete returns tied to this customer (FKs are RESTRICT)
    await db.execute(
        delete(Return).where(Return.customer_id == user_id)
    )

    # Delete payments for these orders
    if order_ids:
        await db.execute(
            delete(Payment).where(Payment.order_id.in_(order_ids))
        )

    # Delete orders
    await db.execute(
        delete(Order).where(Order.customer_id == user_id)
    )

    # Delete vendor application if this was a vendor (matched by email)
    await db.execute(
        delete(VendorApplication).where(VendorApplication.email == user.email)
    )

    # Delete user (cascade will handle addresses, cart_items, reviews, vendor, etc.)
    await db.delete(user)
    await db.commit()

    return {
        "message": "User deleted successfully",
        "user_id": str(user_id)
    }


@router.post("/users/{user_id}/reset-password")
async def reset_user_password(
    user_id: UUID,
    request: dict,
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """
    Reset a user's password (admin only)

    Request body:
    {
        "new_password": "newpassword123"
    }
    """
    # Get user
    result = await db.execute(
        select(User).where(User.id == user_id)
    )
    user = result.scalar_one_or_none()

    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    # Prevent admin from resetting their own password this way
    if user.id == current_admin.id:
        raise HTTPException(
            status_code=400,
            detail="Cannot reset your own password. Use the change password feature instead."
        )

    # Validate new password
    new_password = request.get("new_password", "").strip()
    if not new_password:
        raise HTTPException(
            status_code=400,
            detail="New password is required"
        )

    if len(new_password) < 8:
        raise HTTPException(
            status_code=400,
            detail="Password must be at least 8 characters long"
        )

    # Update password
    from app.core.security import get_password_hash
    user.hashed_password = get_password_hash(new_password)
    await db.commit()

    return {
        "message": "Password reset successfully",
        "user_id": str(user_id),
        "email": user.email
    }


@router.get("/stats")
async def get_admin_stats(
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """
    Get admin dashboard statistics

    Requires admin role
    """
    # Total users
    total_users_result = await db.execute(
        select(func.count()).select_from(User)
    )
    total_users = total_users_result.scalar()

    # Active users
    active_users_result = await db.execute(
        select(func.count()).select_from(User).where(User.is_active == True)
    )
    active_users = active_users_result.scalar()

    # Users by role
    role_counts = {}
    for role in UserRole:
        result = await db.execute(
            select(func.count()).select_from(User).where(User.role == role)
        )
        role_counts[role.value] = result.scalar()

    # Verified emails
    verified_emails_result = await db.execute(
        select(func.count()).select_from(User).where(User.email_verified == True)
    )
    verified_emails = verified_emails_result.scalar()

    return {
        "total_users": total_users,
        "active_users": active_users,
        "inactive_users": total_users - active_users,
        "verified_emails": verified_emails,
        "role_breakdown": role_counts,
    }

# ==================== VENDOR MANAGEMENT ENDPOINTS ====================

@router.get("/vendors")
async def list_vendors(
    page: int = Query(1, ge=1, description="Page number"),
    page_size: int = Query(20, ge=1, le=100, description="Items per page"),
    search: Optional[str] = Query(None, description="Search by business name or email"),
    approved: Optional[bool] = Query(None, description="Filter by approval status"),
    kyc_status: Optional[KYCStatus] = Query(None, description="Filter by KYC status"),
    is_active: Optional[bool] = Query(None, description="Filter by account active status"),
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """
    List all vendors with pagination and filtering
    
    Requires admin role
    """
    # Build query with join to User
    eligibility = activation_eligibility()
    query = select(Vendor, User, eligibility.label("activation_resend_eligible")).join(User, Vendor.user_id == User.id)
    
    # Apply filters
    filters = []
    
    if search:
        search_term = f"%{search}%"
        filters.append(
            or_(
                Vendor.business_name.ilike(search_term),
                User.email.ilike(search_term),
                User.full_name.ilike(search_term)
            )
        )
    
    if approved is not None:
        filters.append(Vendor.approved == approved)
    
    if kyc_status is not None:
        filters.append(Vendor.kyc_status == kyc_status)
    
    if is_active is not None:
        filters.append(User.is_active == is_active)
    
    if filters:
        query = query.where(*filters)
    
    # Get total count
    count_query = select(func.count()).select_from(Vendor).join(User, Vendor.user_id == User.id)
    if filters:
        count_query = count_query.where(*filters)
    
    result = await db.execute(count_query)
    total = result.scalar()
    
    # Apply pagination
    query = query.order_by(Vendor.created_at.desc())
    query = query.offset((page - 1) * page_size).limit(page_size)
    
    result = await db.execute(query)
    vendors_with_users = result.all()
    
    # Calculate pagination info
    total_pages = (total + page_size - 1) // page_size
    
    return {
        "items": [
            {
                "id": str(vendor.id),
                "user_id": str(vendor.user_id),
                "business_name": vendor.business_name,
                "business_description": vendor.business_description,
                "business_address": vendor.business_address,
                "business_phone": vendor.business_phone,
                "email": user.email,
                "full_name": user.full_name,
                "role": user.role.value,
                "approved": vendor.approved,
                "is_featured_storefront": vendor.is_featured_storefront,
                "featured_storefront_image_url": vendor.featured_storefront_image_url,
                "approved_at": vendor.approved_at.isoformat() if vendor.approved_at else None,
                "kyc_status": vendor.kyc_status.value if vendor.kyc_status else None,
                "kyc_submitted_at": vendor.kyc_submitted_at.isoformat() if vendor.kyc_submitted_at else None,
                "commission_rate": float(vendor.commission_rate) if vendor.commission_rate else 0.0,
                "is_active": user.is_active,
                "is_test_account": user.is_test_account,
                "is_onboarding": vendor.is_onboarding,
                "brand_info_completed": vendor.brand_info_completed,
                "payout_info_completed": vendor.payout_info_completed,
                "total_products": vendor.total_products or 0,
                "total_orders": vendor.total_orders or 0,
                "total_revenue": float(vendor.total_revenue) if vendor.total_revenue else 0.0,
                "created_at": vendor.created_at.isoformat() if vendor.created_at else None,
                "store_active": vendor.store_active,
                "store_paused_at": vendor.store_paused_at.isoformat() if vendor.store_paused_at else None,
                "store_deleted_at": vendor.store_deleted_at.isoformat() if vendor.store_deleted_at else None,
                "activation_resend_eligible": activation_resend_eligible,
            }
            for vendor, user, activation_resend_eligible in vendors_with_users
        ],
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": total_pages,
    }


@router.put("/vendors/{vendor_id}/featured-storefront")
async def update_vendor_featured_storefront(
    vendor_id: UUID,
    payload: FeaturedStorefrontUpdate,
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    """Admin-only feature nomination; public eligibility is rechecked at read time."""
    result = await db.execute(
        select(Vendor, User)
        .join(User, Vendor.user_id == User.id)
        .where(Vendor.id == vendor_id)
    )
    vendor_with_user = result.first()
    if not vendor_with_user:
        raise HTTPException(status_code=404, detail="Vendor not found")

    vendor, vendor_user = vendor_with_user
    if payload.is_featured_storefront:
        detail = _featured_storefront_eligibility_error(vendor, vendor_user)
        if detail:
            raise HTTPException(status_code=409, detail=detail)

    vendor.is_featured_storefront = payload.is_featured_storefront
    await db.commit()
    await db.refresh(vendor)
    return {
        "vendor_id": str(vendor.id),
        "is_featured_storefront": vendor.is_featured_storefront,
        "updated_by": str(current_admin.id),
    }


async def _get_vendor_or_404(db: AsyncSession, vendor_id: UUID) -> Vendor:
    vendor = await db.scalar(select(Vendor).where(Vendor.id == vendor_id))
    if not vendor:
        raise HTTPException(status_code=404, detail="Vendor not found")
    return vendor


@router.put("/vendors/{vendor_id}/brand-name")
async def update_vendor_brand_name(
    vendor_id: UUID,
    payload: VendorBrandNameUpdate,
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    """Rename a vendor's public brand. Product pages and the designer
    directory read the name live from the vendor record, so it applies everywhere."""
    vendor = await _get_vendor_or_404(db, vendor_id)
    previous_name = vendor.business_name
    if payload.business_name != previous_name:
        vendor.business_name = payload.business_name
        db.add(
            AuditLog(
                user_id=current_admin.id,
                action="vendor_brand_name_updated",
                entity_type="vendor",
                entity_id=vendor.id,
                old_values={"business_name": previous_name},
                new_values={"business_name": payload.business_name},
            )
        )
        await db.commit()
        await db.refresh(vendor)
    return {
        "vendor_id": str(vendor.id),
        "business_name": vendor.business_name,
        "updated_by": str(current_admin.id),
    }


@router.post("/vendors/{vendor_id}/storefront-image")
async def upload_vendor_storefront_image(
    vendor_id: UUID,
    file: UploadFile = File(...),
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    """Replace the designer storefront banner (featured storefront image).
    Stored in the vendor's own featured-storefront folder, as the vendor flow does."""
    vendor = await _get_vendor_or_404(db, vendor_id)
    uploaded = await image_service.upload_image(
        file,
        folder=f"vendors/{vendor.user_id}/featured-storefront",
        generate_variants=False,
    )
    previous_url = vendor.featured_storefront_image_url
    vendor.featured_storefront_image_url = uploaded["original"]
    db.add(
        AuditLog(
            user_id=current_admin.id,
            action="vendor_storefront_image_updated",
            entity_type="vendor",
            entity_id=vendor.id,
            old_values={"featured_storefront_image_url": previous_url},
            new_values={"featured_storefront_image_url": uploaded["original"]},
        )
    )
    try:
        await db.commit()
    except Exception:
        await db.rollback()
        storage_keys = list(uploaded.get("_storage_keys") or [])
        if storage_keys:
            try:
                await image_service.delete_images(storage_keys)
            except Exception:
                logger.exception("Failed to clean up storefront image after a failed save")
        raise
    await db.refresh(vendor)
    return {
        "vendor_id": str(vendor.id),
        "featured_storefront_image_url": vendor.featured_storefront_image_url,
        "updated_by": str(current_admin.id),
    }


@router.delete("/vendors/{vendor_id}/storefront-image")
async def remove_vendor_storefront_image(
    vendor_id: UUID,
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    """Clear the storefront banner override; the storefront falls back to the
    vendor's banner asset, first published product image, then logo."""
    vendor = await _get_vendor_or_404(db, vendor_id)
    if vendor.is_featured_storefront:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Remove this vendor from the featured storefront rotation before removing its image",
        )
    previous_url = vendor.featured_storefront_image_url
    if previous_url:
        vendor.featured_storefront_image_url = None
        db.add(
            AuditLog(
                user_id=current_admin.id,
                action="vendor_storefront_image_removed",
                entity_type="vendor",
                entity_id=vendor.id,
                old_values={"featured_storefront_image_url": previous_url},
                new_values={"featured_storefront_image_url": None},
            )
        )
        await db.commit()
    return {
        "vendor_id": str(vendor.id),
        "featured_storefront_image_url": None,
        "updated_by": str(current_admin.id),
    }


@router.get("/vendors/{vendor_id}")
async def get_vendor_details(
    vendor_id: UUID,
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """
    Get detailed vendor information including user account and metrics
    
    Requires admin role
    """
    # Get vendor with user
    result = await db.execute(
        select(Vendor, User).join(User, Vendor.user_id == User.id).where(Vendor.id == vendor_id)
    )
    vendor_with_user = result.first()
    
    if not vendor_with_user:
        raise HTTPException(status_code=404, detail="Vendor not found")
    
    vendor, user = vendor_with_user
    
    # Get product count
    product_count_result = await db.execute(
        select(func.count()).select_from(Product).where(Product.vendor_id == vendor_id)
    )
    product_count = product_count_result.scalar()
    
    return {
        "id": str(vendor.id),
        "user_id": str(vendor.user_id),
        "user": {
            "email": user.email,
            "full_name": user.full_name,
            "phone_number": user.phone_number,
            "is_active": user.is_active,
            "email_verified": user.email_verified,
            "created_at": user.created_at.isoformat() if user.created_at else None,
        },
        "business_name": vendor.business_name,
        "business_description": vendor.business_description,
        "business_address": vendor.business_address,
        "business_phone": vendor.business_phone,
        "approved": vendor.approved,
        "is_featured_storefront": vendor.is_featured_storefront,
        "featured_storefront_image_url": vendor.featured_storefront_image_url,
        "approved_at": vendor.approved_at.isoformat() if vendor.approved_at else None,
        "approved_by": str(vendor.approved_by) if vendor.approved_by else None,
        "kyc_status": vendor.kyc_status.value if vendor.kyc_status else None,
        "kyc_document_type": vendor.kyc_document_type,
        "kyc_document_url": vendor.kyc_document_url,
        "kyc_submitted_at": vendor.kyc_submitted_at.isoformat() if vendor.kyc_submitted_at else None,
        "kyc_reviewed_at": vendor.kyc_reviewed_at.isoformat() if vendor.kyc_reviewed_at else None,
        "bank_name": vendor.bank_name,
        "bank_account_number": vendor.bank_account_number,
        "bank_account_name": vendor.bank_account_name,
        "commission_rate": float(vendor.commission_rate) if vendor.commission_rate else 0.0,
        "is_onboarding": vendor.is_onboarding,
        "brand_info_completed": vendor.brand_info_completed,
        "payout_info_completed": vendor.payout_info_completed,
        "onboarding_completed_at": vendor.onboarding_completed_at.isoformat() if vendor.onboarding_completed_at else None,
        "total_products": product_count,
        "total_orders": vendor.total_orders or 0,
        "total_revenue": float(vendor.total_revenue) if vendor.total_revenue else 0.0,
        "created_at": vendor.created_at.isoformat() if vendor.created_at else None,
        "updated_at": vendor.updated_at.isoformat() if vendor.updated_at else None,
        "activation_resend_eligible": await db.scalar(select(activation_eligibility()).where(Vendor.id == vendor_id).select_from(Vendor).join(User, Vendor.user_id == User.id)),
    }


@router.put("/vendors/{vendor_id}/commission")
async def update_vendor_commission(
    vendor_id: UUID,
    commission_rate: float = Query(..., ge=0, le=100, description="Commission rate percentage (0-100)"),
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """
    Update vendor commission rate
    
    Requires admin role
    """
    result = await db.execute(
        select(Vendor).where(Vendor.id == vendor_id)
    )
    vendor = result.scalar_one_or_none()
    
    if not vendor:
        raise HTTPException(status_code=404, detail="Vendor not found")
    
    vendor.commission_rate = commission_rate
    
    await db.commit()
    await db.refresh(vendor)
    
    return {
        "message": "Commission rate updated successfully",
        "vendor_id": str(vendor.id),
        "commission_rate": float(vendor.commission_rate)
    }


@router.put("/vendors/{vendor_id}/approve")
async def approve_vendor(
    vendor_id: UUID,
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """
    Approve a vendor account
    
    Requires admin role
    """
    from app.services.email_service import email_service

    # Get vendor with user
    result = await db.execute(
        select(Vendor, User).join(User, Vendor.user_id == User.id).where(Vendor.id == vendor_id)
    )
    vendor_with_user = result.first()

    if not vendor_with_user:
        raise HTTPException(status_code=404, detail="Vendor not found")

    vendor, user = vendor_with_user

    # Check if already approved
    if vendor.approved:
        raise HTTPException(status_code=400, detail="Vendor is already approved")

    # Update vendor status
    vendor.approved = True
    vendor.approved_at = func.now()
    await db.commit()

    # Send approval email
    try:
        await email_service.send_vendor_approved_email(
            email=user.email,
            vendor_name=user.full_name or vendor.business_name,
            business_name=vendor.business_name
        )
    except Exception as e:
        # Log error but don't fail approval
        print(f"Error sending approval email: {e}")

    return {
        "message": "Vendor approved successfully",
        "vendor_id": str(vendor_id)
    }


@router.put("/vendors/{vendor_id}/kyc/approve")
async def approve_vendor_kyc(
    vendor_id: UUID,
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """
    Approve vendor KYC
    
    Requires admin role
    """
    from app.services.email_service import email_service

    # Get vendor
    result = await db.execute(
        select(Vendor, User).join(User, Vendor.user_id == User.id).where(Vendor.id == vendor_id)
    )
    vendor_with_user = result.first()

    if not vendor_with_user:
        raise HTTPException(status_code=404, detail="Vendor not found")

    vendor, user = vendor_with_user

    # Update KYC status
    vendor.kyc_status = KYCStatus.APPROVED
    vendor.kyc_reviewed_at = func.now()
    vendor.kyc_reviewer_id = current_admin.id
    await db.commit()

    # Send KYC approval email
    try:
        await email_service.send_vendor_kyc_approved_email(
            email=user.email,
            vendor_name=user.full_name or vendor.business_name,
            business_name=vendor.business_name
        )
    except Exception as e:
        print(f"Error sending KYC approval email: {e}")

    return {
        "message": "Vendor KYC approved successfully",
        "vendor_id": str(vendor_id),
        "kyc_status": vendor.kyc_status.value,
        "kyc_reviewed_at": vendor.kyc_reviewed_at.isoformat(),
    }


@router.put("/vendors/{vendor_id}/kyc/reject")
async def reject_vendor_kyc(
    vendor_id: UUID,
    reason: str = Query(..., description="Reason for rejection"),
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """
    Reject vendor KYC
    
    Requires admin role
    """
    from app.services.email_service import email_service

    # Get vendor
    result = await db.execute(
        select(Vendor, User).join(User, Vendor.user_id == User.id).where(Vendor.id == vendor_id)
    )
    vendor_with_user = result.first()

    if not vendor_with_user:
        raise HTTPException(status_code=404, detail="Vendor not found")

    vendor, user = vendor_with_user

    # Update KYC status
    vendor.kyc_status = KYCStatus.REJECTED
    vendor.kyc_reviewed_at = func.now()
    vendor.kyc_reviewer_id = current_admin.id
    await db.commit()

    # Send KYC rejection email
    try:
        await email_service.send_vendor_kyc_rejected_email(
            email=user.email,
            vendor_name=user.full_name or vendor.business_name,
            business_name=vendor.business_name,
            reason=reason
        )
    except Exception as e:
        print(f"Error sending KYC rejection email: {e}")

    return {
        "message": "Vendor KYC rejected successfully",
        "vendor_id": str(vendor_id),
        "kyc_status": vendor.kyc_status.value,
        "kyc_reviewed_at": vendor.kyc_reviewed_at.isoformat(),
        "reason": reason
    }


# ==================== VENDOR APPLICATION MANAGEMENT ====================

@router.get("/vendor-applications")
async def list_vendor_applications(
    page: int = Query(1, ge=1, description="Page number"),
    page_size: int = Query(20, ge=1, le=100, description="Items per page"),
    status: str = Query("pending_review", description="Filter by status"),
    search: Optional[str] = Query(None, description="Search by name or email"),
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """
    List all vendor applications with pagination and filtering
    
    Requires admin role
    """
    # Build query
    query = select(VendorApplication)
    
    # Apply filters
    filters = [VendorApplication.status == status]
    
    if search:
        search_term = f"%{search}%"
        filters.append(
            or_(
                VendorApplication.first_name.ilike(search_term),
                VendorApplication.last_name.ilike(search_term),
                VendorApplication.email.ilike(search_term),
                VendorApplication.business_name.ilike(search_term)
            )
        )
    
    query = query.where(*filters)
    
    # Get total count
    count_query = select(func.count()).select_from(VendorApplication).where(*filters)
    result = await db.execute(count_query)
    total = result.scalar()
    
    # Apply pagination
    query = query.order_by(VendorApplication.created_at.desc())
    query = query.offset((page - 1) * page_size).limit(page_size)
    
    result = await db.execute(query)
    applications = result.scalars().all()

    vendor_by_id = {}
    if applications:
        vendor_ids = [app.vendor_id for app in applications if app.vendor_id]
        if vendor_ids:
            vendor_result = await db.execute(
                select(Vendor, User, activation_eligibility())
                .join(User, Vendor.user_id == User.id)
                .where(Vendor.id.in_(vendor_ids))
            )
            vendor_by_id = {
                str(vendor.id): (vendor, user, eligible)
                for vendor, user, eligible in vendor_result.all()
            }
    
    # Calculate pagination info
    total_pages = (total + page_size - 1) // page_size
    
    return {
        "items": [
            {
                "id": str(app.id),
                "first_name": app.first_name,
                "last_name": app.last_name,
                "email": app.email,
                "phone_country_code": app.phone_country_code,
                "phone_number": app.phone_number,
                "business_name": app.business_name,
                "business_location": app.business_location,
                "product_categories": app.product_categories,
                "local_production_level": app.local_production_level,
                "years_in_business": app.years_in_business,
                "brand_story": app.brand_story,
                "website_link": app.website_link,
                "social_media_handles": app.social_media_handles,
                "status": app.status,
                "activation_resend_eligible": bool(
                    app.status == "approved" and app.vendor_id
                    and str(app.vendor_id) in vendor_by_id
                    and vendor_by_id[str(app.vendor_id)][2]
                ),
                "admin_notes": app.admin_notes,
                "vendor_id": str(app.vendor_id) if app.vendor_id else None,
                "created_at": app.created_at.isoformat() if app.created_at else None,
                "reviewed_at": app.reviewed_at.isoformat() if app.reviewed_at else None,
                "vendor_user_id": (
                    str(vendor_by_id[str(app.vendor_id)][1].id)
                    if app.vendor_id and str(app.vendor_id) in vendor_by_id
                    else None
                ),
                "vendor_user_is_active": (
                    vendor_by_id[str(app.vendor_id)][1].is_active
                    if app.vendor_id and str(app.vendor_id) in vendor_by_id
                    else None
                ),
                "vendor_is_onboarding": (
                    vendor_by_id[str(app.vendor_id)][0].is_onboarding
                    if app.vendor_id and str(app.vendor_id) in vendor_by_id
                    else None
                ),
                "vendor_brand_info_completed": (
                    vendor_by_id[str(app.vendor_id)][0].brand_info_completed
                    if app.vendor_id and str(app.vendor_id) in vendor_by_id
                    else None
                ),
                "vendor_payout_info_completed": (
                    vendor_by_id[str(app.vendor_id)][0].payout_info_completed
                    if app.vendor_id and str(app.vendor_id) in vendor_by_id
                    else None
                ),
            }
            for app in applications
        ],
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": total_pages,
    }


@router.get("/vendor-applications/{application_id}")
async def get_vendor_application(
    application_id: UUID,
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """
    Get detailed vendor application information
    
    Requires admin role
    """
    result = await db.execute(
        select(VendorApplication).where(VendorApplication.id == application_id)
    )
    application = result.scalar_one_or_none()
    
    if not application:
        raise HTTPException(status_code=404, detail="Application not found")
    
    vendor_user = None
    vendor = None
    resend_eligible = False
    if application.vendor_id:
        vendor_result = await db.execute(
            select(Vendor, User, activation_eligibility())
            .join(User, Vendor.user_id == User.id)
            .where(Vendor.id == application.vendor_id)
        )
        vendor_row = vendor_result.first()
        if vendor_row:
            vendor, vendor_user, resend_eligible = vendor_row

    return {
        "id": str(application.id),
        "first_name": application.first_name,
        "last_name": application.last_name,
        "email": application.email,
        "phone_country_code": application.phone_country_code,
        "phone_number": application.phone_number,
        "business_name": application.business_name,
        "business_location": application.business_location,
        "is_business_registered": application.is_business_registered,
        "product_categories": application.product_categories,
        "local_production_level": application.local_production_level,
        "years_in_business": application.years_in_business,
        "brand_story": application.brand_story,
        "website_link": application.website_link,
        "social_media_handles": application.social_media_handles,
        "status": application.status,
        "activation_resend_eligible": bool(application.status == "approved" and resend_eligible),
        "admin_notes": application.admin_notes,
        "reviewed_by": str(application.reviewed_by) if application.reviewed_by else None,
        "reviewed_at": application.reviewed_at.isoformat() if application.reviewed_at else None,
        "vendor_id": str(application.vendor_id) if application.vendor_id else None,
        "vendor_user_id": str(vendor_user.id) if vendor_user else None,
        "vendor_user_is_active": vendor_user.is_active if vendor_user else None,
        "vendor_is_onboarding": vendor.is_onboarding if vendor else None,
        "vendor_brand_info_completed": vendor.brand_info_completed if vendor else None,
        "vendor_payout_info_completed": vendor.payout_info_completed if vendor else None,
        "created_at": application.created_at.isoformat() if application.created_at else None,
        "updated_at": application.updated_at.isoformat() if application.updated_at else None,
    }


@router.put("/vendor-applications/{application_id}/notes")
async def update_application_notes(
    application_id: UUID,
    admin_notes: str = Query(..., description="Admin notes for the application"),
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """
    Update admin notes for a vendor application

    Requires admin role
    """
    result = await db.execute(
        select(VendorApplication).where(VendorApplication.id == application_id)
    )
    application = result.scalar_one_or_none()

    if not application:
        raise HTTPException(status_code=404, detail="Application not found")

    application.admin_notes = admin_notes

    await db.commit()
    await db.refresh(application)

    return {
        "message": "Notes updated successfully",
        "application_id": str(application.id),
        "admin_notes": application.admin_notes
    }


async def _resend_vendor_activation_safely(vendor_id: UUID, admin: User, db: AsyncSession, application_id: UUID | None = None):
    row = await lock_activation_identity(db, vendor_id=vendor_id)
    if not row:
        raise HTTPException(status_code=404, detail="Vendor not found")
    vendor, user = row
    eligibility = await activation_is_eligible(db, vendor_id)
    if not eligibility:
        raise HTTPException(status_code=409, detail="Vendor is not eligible for activation email resend")
    if application_id is not None:
        linked = await db.scalar(select(VendorApplication.id).where(
            VendorApplication.id == application_id,
            VendorApplication.vendor_id == vendor.id,
            VendorApplication.status == "approved",
        ))
        if linked is None:
            raise HTTPException(status_code=409, detail="Vendor is not linked to this approved application")

    email, name, vendor_uuid, actor_id = user.email, user.full_name or "there", vendor.id, admin.id
    db_now = await db.scalar(select(func.clock_timestamp()))
    recent = await db.scalar(select(AuditLog.id).where(
        AuditLog.action == "vendor_activation_email_resend_attempt",
        AuditLog.entity_type == "vendor", AuditLog.entity_id == vendor_uuid,
        AuditLog.created_at >= db_now - timedelta(minutes=10)).limit(1))
    if recent is not None:
        raise HTTPException(status_code=429, detail="Activation email was recently requested. Please try again in 10 minutes.")

    attempt = AuditLog(user_id=actor_id, action="vendor_activation_email_resend_attempt",
                       entity_type="vendor", entity_id=vendor_uuid, created_at=db_now,
                       new_values={"email": email, "delivery": "pending"})
    db.add(attempt)
    await db.flush()
    attempt_id = attempt.id
    await db.commit()
    # The durable attempt released the original locks. Reacquire them and
    # snapshot current identity before IO; retain them through the result commit.
    row = await lock_activation_identity(db, vendor_id=vendor_uuid)
    if not row or not await activation_is_eligible(db, vendor_uuid):
        db.add(AuditLog(user_id=actor_id, action="vendor_activation_email_resend_result",
                        entity_type="vendor", entity_id=vendor_uuid,
                        new_values={"attempt_id": str(attempt_id), "email": email,
                                    "delivery": "skipped_ineligible"}))
        await db.commit()
        raise HTTPException(status_code=409, detail="Vendor is not eligible for activation email resend")
    vendor, user = row
    email, name = user.email, user.full_name or "there"

    try:
        from app.services.email_service import email_service
        accepted = await email_service.send_vendor_activation_invitation_email(
            email, name, f"{(settings.FRONTEND_BASE_URL or 'http://localhost:5173').rstrip('/')}/vendor/otp?email={quote(email, safe='')}"
        )
    except Exception as exc:
        accepted, provider_error = None, type(exc).__name__
    else:
        provider_error = None
    db.add(AuditLog(user_id=actor_id, action="vendor_activation_email_resend_result",
                    entity_type="vendor", entity_id=vendor_uuid,
                    new_values={"attempt_id": str(attempt_id), "email": email,
                                "delivery": "provider_accepted" if accepted is True else "unknown",
                                **({"error": provider_error} if provider_error else {})}))
    await db.commit()
    if accepted is True:
        return {"message": "Activation email accepted by provider", "email": email, "account_already_setup": False}
    raise HTTPException(status_code=503, detail="Unable to confirm activation email provider acceptance. Please try again.")


@router.post("/vendors/{vendor_id}/resend-activation")
async def resend_vendor_activation_for_vendor(vendor_id: UUID, current_admin: User = Depends(get_current_admin), db: AsyncSession = Depends(get_db)):
    return await _resend_vendor_activation_safely(vendor_id, current_admin, db)


@router.post("/vendor-applications/{application_id}/resend-activation")
async def resend_vendor_activation(
    application_id: UUID,
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """
    Resend vendor activation email for approved applications

    Requires admin role
    """
    application_result = await db.execute(
        select(VendorApplication).where(VendorApplication.id == application_id)
    )
    application = application_result.scalar_one_or_none()

    if not application:
        raise HTTPException(status_code=404, detail="Application not found")

    if application.status != "approved":
        raise HTTPException(status_code=400, detail="Activation can only be resent for approved applications")

    if not application.vendor_id:
        raise HTTPException(status_code=400, detail="Approved application is missing vendor record")

    vendor_result = await db.execute(
        select(Vendor, User)
        .join(User, Vendor.user_id == User.id)
        .where(Vendor.id == application.vendor_id)
    )
    vendor_row = vendor_result.first()

    if not vendor_row:
        raise HTTPException(status_code=404, detail="Vendor record not found for this application")

    vendor, vendor_user = vendor_row

    return await _resend_vendor_activation_safely(vendor.id, current_admin, db, application_id=application.id)


@router.post("/vendors/{vendor_id}/restore")
async def restore_vendor_store(
    vendor_id: UUID,
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """
    Restore a deleted vendor store

    This endpoint allows admins to restore a vendor store that has been soft-deleted.
    The store will be reactivated and the deletion timestamp will be cleared.
    An email notification will be sent to the vendor.

    Requires admin role
    """
    from datetime import datetime
    from app.services.email_service import email_service
    import logging

    logger = logging.getLogger(__name__)

    # Get vendor with user information
    result = await db.execute(
        select(Vendor, User).join(User, Vendor.user_id == User.id).where(Vendor.id == vendor_id)
    )
    vendor_with_user = result.first()

    if not vendor_with_user:
        raise HTTPException(status_code=404, detail="Vendor not found")

    vendor, user = vendor_with_user

    # Check if store is actually deleted
    if not vendor.store_deleted_at:
        raise HTTPException(
            status_code=400,
            detail="Store is not deleted. Only deleted stores can be restored."
        )

    # Restore the store
    vendor.store_deleted_at = None
    vendor.store_active = True
    vendor.store_paused_at = None  # Clear paused status as well

    await db.commit()
    await db.refresh(vendor)

    # Send email notification to vendor
    try:
        await email_service.send_vendor_store_restored_email(
            email=user.email,
            vendor_name=user.full_name or "Vendor",
            business_name=vendor.business_name
        )
        logger.info(f"Store restoration email sent to {user.email}")
    except Exception as e:
        # Log error but don't fail the restore operation
        logger.error(f"Failed to send restoration email to {user.email}: {e}")

    return {
        "message": "Vendor store restored successfully",
        "vendor_id": str(vendor.id),
        "business_name": vendor.business_name,
        "store_active": vendor.store_active,
        "store_deleted_at": None,
        "restored_at": datetime.utcnow().isoformat(),
        "restored_by": str(current_admin.id),
        "email_sent": True  # Always return True since we don't want to expose email delivery status
    }


# ==================== PRODUCT MANAGEMENT ENDPOINTS ====================

@router.get("/products")
async def list_all_products(
    page: int = Query(1, ge=1, description="Page number"),
    page_size: int = Query(20, ge=1, le=100, description="Items per page"),
    search: Optional[str] = Query(None, description="Search by product title or SKU"),
    status: Optional[ProductStatus] = Query(None, description="Filter by product status"),
    moderation_status: Optional[ModerationStatus] = Query(None, description="Filter by moderation status"),
    vendor_id: Optional[UUID] = Query(None, description="Filter by vendor ID"),
    category_id: Optional[UUID] = Query(None, description="Filter by category ID"),
    collection_id: Optional[UUID] = Query(None, description="Filter by collection ID"),
    is_featured: Optional[bool] = Query(None, description="Filter by featured status"),
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """
    List all products with pagination and filtering

    Requires admin role
    """
    # Build query with vendor join and category relationships
    query = (
        select(Product, Vendor)
        .join(Vendor, Product.vendor_id == Vendor.id)
        .options(
            selectinload(Product.category)
            .selectinload(Category.parent)
            .selectinload(Category.parent),
            selectinload(Product.shop_edit_categories),
            selectinload(Product.variations).selectinload(Variation.size_stocks),
            selectinload(Product.variants),
        )
    )

    # Apply filters
    filters = []

    if search:
        search_terms = [t.strip() for t in search.split() if t.strip()]
        if search_terms:
            term_filters = []
            for term in search_terms:
                term_filter = or_(
                    Product.title.ilike(f"%{term}%"),
                    Product.sku.ilike(f"%{term}%"),
                    Product.vendor.has(Vendor.business_name.ilike(f"%{term}%")),
                )
                term_filters.append(term_filter)
            filters.append(and_(*term_filters))

    if status is not None:
        filters.append(Product.status == status)

    if moderation_status is not None:
        filters.append(Product.moderation_status == moderation_status)

    if vendor_id is not None:
        filters.append(Product.vendor_id == vendor_id)

    if category_id is not None:
        descendants = select(Category.id).where(Category.id == category_id).cte(
            "admin_category_descendants", recursive=True
        )
        descendant_category = aliased(Category)
        descendants = descendants.union_all(
            select(descendant_category.id).where(
                descendant_category.parent_id == descendants.c.id
            )
        )
        filters.append(
            or_(
                Product.category_id.in_(select(descendants.c.id)),
                Product.shop_edit_categories.any(
                    Category.id.in_(select(descendants.c.id))
                ),
            )
        )

    if collection_id is not None:
        filters.append(Product.collection_id == collection_id)

    if is_featured is not None:
        filters.append(Product.is_featured == is_featured)

    if filters:
        query = query.where(*filters)

    # Get total count
    count_query = select(func.count()).select_from(Product).join(Vendor, Product.vendor_id == Vendor.id)
    if filters:
        count_query = count_query.where(*filters)

    result = await db.execute(count_query)
    total = result.scalar()

    # Apply pagination
    query = query.order_by(Product.created_at.desc())
    query = query.offset((page - 1) * page_size).limit(page_size)

    result = await db.execute(query)
    products_with_vendors = result.all()

    # Calculate pagination info
    total_pages = (total + page_size - 1) // page_size

    return {
        "items": [
            {
                "id": str(product.id),
                "title": product.title,
                "description": product.description,
                "sku": product.sku,
                "category_id": str(product.category_id) if product.category_id else None,
                "category_name": product.category_name,
                "category_parent_name": product.category_parent_name,
                "categories": product.categories,
                "base_price": float(product.base_price),
                "compare_at_price": float(product.compare_at_price) if product.compare_at_price else None,
                "currency": product.currency,
                "total_stock": resolve_product_total_stock(product),
                "product_type": product.product_type.value if hasattr(product.product_type, "value") else str(product.product_type),
                "variations": [
                    {
                        "id": str(v.id),
                        "is_active": v.is_active,
                        "size_stocks": [
                            {
                                "id": str(ss.id),
                                "size": ss.size.value if hasattr(ss.size, "value") else str(ss.size),
                                "stock": ss.stock,
                            }
                            for ss in (v.size_stocks or [])
                        ],
                    }
                    for v in (product.variations or [])
                ],
                "made_to_order": product.made_to_order,
                "made_to_order_timeline": product.made_to_order_timeline,
                "status": product.status.value,
                "is_featured": product.is_featured,
                "moderation_status": product.moderation_status.value,
                "moderated_at": product.moderated_at.isoformat() if product.moderated_at else None,
                "moderation_notes": product.moderation_notes,
                "views_count": product.views_count,
                "orders_count": product.orders_count,
                "vendor": {
                    "id": str(vendor.id),
                    "business_name": vendor.business_name,
                },
                "created_at": product.created_at.isoformat() if product.created_at else None,
                "updated_at": product.updated_at.isoformat() if product.updated_at else None,
            }
            for product, vendor in products_with_vendors
        ],
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": total_pages,
    }


@router.put("/products/{product_id}/feature")
async def update_product_featured(
    product_id: UUID,
    request: ProductFeatureUpdate,
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """
    Toggle featured status for an approved product

    Requires admin role
    """
    _ = current_admin

    result = await db.execute(select(Product).where(Product.id == product_id))
    product = result.scalar_one_or_none()

    if not product:
        raise HTTPException(status_code=404, detail="Product not found")

    if product.moderation_status != ModerationStatus.APPROVED:
        raise HTTPException(status_code=400, detail="Only approved products can be featured")

    product.is_featured = request.is_featured
    await db.commit()
    await db.refresh(product)

    return {
        "message": "Featured status updated",
        "product_id": str(product.id),
        "is_featured": product.is_featured,
    }


async def _moderation_subject(db: AsyncSession, product_id: UUID):
    result = await db.execute(
        select(Product, Vendor, User)
        .join(Vendor, Product.vendor_id == Vendor.id)
        .join(User, Vendor.user_id == User.id)
        .where(Product.id == product_id)
    )
    return result.first()


@router.put("/products/{product_id}/approve")
async def approve_product(
    product_id: UUID,
    request: ProductApprovalRequest,
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    """Atomically approve a pending product, then notify its vendor."""
    from app.services.email_service import email_service
    import logging

    subject = await _moderation_subject(db, product_id)
    if not subject:
        raise HTTPException(status_code=404, detail="Product not found")
    product, vendor, user = subject
    transitioned = await transition_product_moderation(
        db=db,
        product_id=product_id,
        admin_id=current_admin.id,
        target_status=ModerationStatus.APPROVED,
        moderation_notes=request.notes,
        expected_updated_at=request.expected_updated_at,
    )

    logger = logging.getLogger(__name__)
    try:
        await email_service.send_product_approved_email(
            email=user.email,
            vendor_name=user.full_name or vendor.business_name,
            product_title=transitioned["title"],
            product_id=str(product_id),
            notes=request.notes,
        )
        logger.info("Product approval email sent to %s for product %s", user.email, product_id)
    except Exception as exc:
        logger.error("Failed to send approval email to %s: %s", user.email, exc)

    return {
        "message": "Product approved successfully",
        "product_id": str(product_id),
        "title": transitioned["title"],
        "moderation_status": transitioned["moderation_status"].value,
        "status": transitioned["status"].value,
        "moderated_at": transitioned["moderated_at"].isoformat(),
        "moderated_by": str(transitioned["moderated_by"]),
        "email_sent": True,
    }


@router.put("/products/{product_id}/reject")
async def reject_product(
    product_id: UUID,
    request: ProductRejectionRequest,
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    """Atomically reject a pending product, then notify its vendor."""
    from app.services.email_service import email_service
    import logging

    subject = await _moderation_subject(db, product_id)
    if not subject:
        raise HTTPException(status_code=404, detail="Product not found")
    product, vendor, user = subject
    moderation_notes = f"REJECTION REASON: {request.reason}"
    if request.notes:
        moderation_notes += f"\n\nADMIN NOTES: {request.notes}"
    transitioned = await transition_product_moderation(
        db=db,
        product_id=product_id,
        admin_id=current_admin.id,
        target_status=ModerationStatus.REJECTED,
        moderation_notes=moderation_notes,
        expected_updated_at=request.expected_updated_at,
    )

    logger = logging.getLogger(__name__)
    try:
        await email_service.send_product_rejected_email(
            email=user.email,
            vendor_name=user.full_name or vendor.business_name,
            product_title=transitioned["title"],
            product_id=str(product_id),
            reason=request.reason,
            notes=request.notes,
        )
        logger.info("Product rejection email sent to %s for product %s", user.email, product_id)
    except Exception as exc:
        logger.error("Failed to send rejection email to %s: %s", user.email, exc)

    return {
        "message": "Product rejected successfully",
        "product_id": str(product_id),
        "title": transitioned["title"],
        "moderation_status": transitioned["moderation_status"].value,
        "status": transitioned["status"].value,
        "moderated_at": transitioned["moderated_at"].isoformat(),
        "moderated_by": str(transitioned["moderated_by"]),
        "rejection_reason": request.reason,
        "email_sent": True,
    }


@router.delete("/products/{product_id}")
async def delete_product(
    product_id: UUID,
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """
    Delete a product permanently from the marketplace

    This endpoint permanently removes a product and all its associated data
    (variants, images, etc.) from the database.

    Requires admin role
    """
    import logging

    logger = logging.getLogger(__name__)

    # Get product
    result = await db.execute(
        select(Product).where(Product.id == product_id)
    )
    product = result.scalar_one_or_none()

    if not product:
        raise HTTPException(status_code=404, detail="Product not found")

    product_title = product.title

    variant_ids = list(
        (
            await db.execute(
                select(ProductVariant.id).where(ProductVariant.product_id == product_id)
            )
        ).scalars()
    )
    variation_ids = list(
        (
            await db.execute(
                select(Variation.id).where(Variation.product_id == product_id)
            )
        ).scalars()
    )
    size_stock_ids = (
        list(
            (
                await db.execute(
                    select(SizeStock.id).where(SizeStock.variation_id.in_(variation_ids))
                )
            ).scalars()
        )
        if variation_ids
        else []
    )
    await coordinate_catalog_write(
        db,
        product_ids=[product_id],
        variation_ids=variation_ids,
        product_variant_ids=variant_ids,
        size_stock_ids=size_stock_ids,
    )

    try:
        # Delete associated product images
        image_rows = list((await db.scalars(
            select(ProductImage).where(ProductImage.product_id == product_id)
        )).all())
        storage_keys = [key for image in image_rows for key in (image.storage_keys or [])]
        cleanup_record = None
        if storage_keys:
            await lock_storage_keys(db, storage_keys)
            await clear_featured_storefront_references(db, storage_keys)
            cleanup_record = await record_storage_cleanup(
                db, storage_keys, reason="product_delete", product_id=product_id,
                commit=False
            )
        await db.execute(
            delete(ProductImage).where(ProductImage.product_id == product_id)
        )

        # Delete associated product variants
        await db.execute(
            delete(ProductVariant).where(ProductVariant.product_id == product_id)
        )

        # Delete the product itself
        await db.delete(product)
        await db.commit()

        try:
            if storage_keys:
                cleanup = await image_service.delete_images(storage_keys)
                failed_keys = cleanup.get("failed_keys", []) if isinstance(cleanup, dict) else storage_keys
            else:
                failed_keys = []
        except Exception:
            logger.exception("Product image storage cleanup failed after product deletion")
            failed_keys = storage_keys
        if not failed_keys and cleanup_record is not None:
            cleanup_record.resolved_at = datetime.now(timezone.utc)
            try:
                await db.commit()
            except Exception:
                await db.rollback()
                logger.exception(
                    "Product cleanup resolution bookkeeping failed after storage deletion",
                    extra={"product_id": str(product_id), "storage_keys": storage_keys},
                )

        logger.info(f"Admin {current_admin.id} deleted product {product_id} ({product_title})")

        return {
            "message": "Product deleted successfully",
            "product_id": str(product_id),
            "title": product_title
        }
    except Exception as e:
        await db.rollback()
        logger.error(f"Failed to delete product {product_id}: {e}")
        raise HTTPException(
            status_code=500,
            detail=f"Failed to delete product: {str(e)}"
        )


@router.get("/products/{product_id}/shop-edits")
async def get_product_shop_edits(product_id: UUID, current_admin: User = Depends(get_current_admin), db: AsyncSession = Depends(get_db)):
    product = await db.get(Product, product_id)
    if not product:
        raise HTTPException(status_code=404, detail="Product not found")
    await db.refresh(product, ["shop_edit_categories"])
    assigned_slugs = {category.slug for category in product.shop_edit_categories}
    return {"shop_edits": [name for name in SHOP_EDIT_NAMES if SHOP_EDIT_SLUGS[name] in assigned_slugs]}


@router.put("/products/{product_id}/shop-edits")
async def update_product_shop_edits(product_id: UUID, payload: ShopEditsUpdate, current_admin: User = Depends(get_current_admin), db: AsyncSession = Depends(get_db)):
    try:
        names = normalize_shop_edit_names(payload.shop_edits)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    product = await db.get(Product, product_id)
    if not product:
        raise HTTPException(status_code=404, detail="Product not found")
    await db.refresh(product, ["shop_edit_categories"])
    result = await db.execute(select(Category).where(Category.slug.in_([SHOP_EDIT_SLUGS[name] for name in names])))
    categories = {category.slug: category for category in result.scalars().all()}
    if len(categories) != len(names):
        raise HTTPException(status_code=422, detail="Shop Edits categories are not configured")
    product.shop_edit_categories = [categories[SHOP_EDIT_SLUGS[name]] for name in names]
    await db.commit()
    return {"product_id": str(product_id), "shop_edits": names}


@router.post("/products/{product_id}/images", response_model=ProductImageResponse, status_code=status.HTTP_201_CREATED)
async def create_admin_product_image(
    product_id: UUID,
    image_data: ProductImageCreate,
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    await coordinate_catalog_write(db, product_ids=[product_id])
    if image_data.storage_keys:
        raise HTTPException(status_code=422, detail="storage_keys are server-managed; use the upload endpoint")
    product = await db.scalar(select(Product).where(Product.id == product_id))
    if not product:
        raise HTTPException(status_code=404, detail="Product not found")
    images = list((await db.scalars(select(ProductImage).where(ProductImage.product_id == product_id).order_by(ProductImage.display_order, ProductImage.created_at, ProductImage.id))).all())
    if len(images) >= 10:
        raise HTTPException(status_code=409, detail="Products can have at most 10 images")
    try:
        await validate_image_upload(db, image_data.image_url, image_data.thumbnail_url, None)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    values = image_data.model_dump()
    if not images:
        values["display_order"] = 0
        values["is_primary"] = True
    elif values.get("is_primary"):
        for image in images:
            image.is_primary = False
        for index, image in enumerate(images, start=1):
            image.display_order = index
        values["display_order"] = 0
    else:
        values["display_order"] = len(images)
    image = ProductImage(product_id=product_id, **values)
    db.add(image)
    if images and not values.get("is_primary"):
        primary = next((item for item in images if item.is_primary), images[0])
        for item in images:
            item.is_primary = item is primary
    await mark_product_content_pending(db=db, product_id=product_id)
    await db.commit()
    await db.refresh(image)
    return image


@router.post("/products/{product_id}/images/upload", response_model=ProductImageResponse, status_code=status.HTTP_201_CREATED)
async def upload_admin_product_image(
    product_id: UUID,
    file: UploadFile = File(...),
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    await coordinate_catalog_write(db, product_ids=[product_id])
    product = await db.scalar(select(Product).where(Product.id == product_id))
    if not product:
        raise HTTPException(status_code=404, detail="Product not found")
    vendor_user_id = await db.scalar(
        select(Vendor.user_id).where(Vendor.id == product.vendor_id)
    )
    if vendor_user_id is None:
        raise HTTPException(status_code=409, detail="Product vendor is not configured")
    images = list((await db.scalars(select(ProductImage).where(ProductImage.product_id == product_id))).all())
    if len(images) >= 10:
        raise HTTPException(status_code=409, detail="Products can have at most 10 images")

    uploaded = None
    ownership_conflict = False

    async def cleanup_uploaded_storage() -> None:
        if not uploaded:
            return
        storage_keys = uploaded.get("_storage_keys")
        if storage_keys is None:
            # Backward compatibility for older/mocked upload results only.
            storage_keys = [uploaded["s3_key"]] if uploaded.get("s3_key") else []
            storage_keys.extend(
                value for key, value in uploaded.items()
                if key.endswith("_s3_key") and value not in storage_keys
            )
        try:
            cleanup = await image_service.delete_images(storage_keys)
            if isinstance(cleanup, dict) and cleanup.get("failed_keys"):
                await record_storage_cleanup(
                    db, cleanup["failed_keys"], reason="upload_compensation", product_id=product_id
                )
        except Exception:
            logger.exception("Failed to clean up uploaded product image objects")
            # A storage exception may occur after only part of the cleanup
            # completed. Preserve the complete attempted set for retry rather
            # than losing the keys when the image row was never committed.
            await record_storage_cleanup(
                db, storage_keys, reason="upload_compensation", product_id=product_id
            )

    try:
        uploaded = await image_service.upload_image(
            file,
            folder=f"vendors/{vendor_user_id}/products",
            generate_variants=True,
        )
        storage_keys = list(uploaded.get("_storage_keys") or [])
        try:
            await lock_and_validate_storage_keys(db, storage_keys)
        except ValueError as exc:
            ownership_conflict = True
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
        image = ProductImage(
            product_id=product_id,
            image_url=uploaded["original"],
            thumbnail_url=uploaded.get("thumbnail"),
            display_order=len(images),
            is_primary=not images,
            storage_keys=list(uploaded.get("_storage_keys") or []),
        )
        db.add(image)
        await mark_product_content_pending(db=db, product_id=product_id)
        # Complete all ORM work needed to build the response before commit. If
        # this fails, the row is still rollback-able and storage can be safely
        # compensated.
        await db.flush()
        await db.refresh(image)
    except HTTPException as exc:
        await db.rollback()
        failed_keys = list(getattr(exc, "storage_keys", []) or [])
        if failed_keys:
            await record_storage_cleanup(
                db, failed_keys, reason="upload_partial_failure", product_id=product_id
            )
        if not ownership_conflict:
            await cleanup_uploaded_storage()
        raise
    except Exception as exc:
        await db.rollback()
        await cleanup_uploaded_storage()
        raise HTTPException(status_code=500, detail="Failed to persist uploaded product image") from exc

    image_id = image.id

    # A commit exception is ambiguous: after rollback, probe the authoritative
    # row before deciding whether these upload objects need reconciliation.
    try:
        await db.commit()
    except Exception as exc:
        await db.rollback()
        persisted_image_id = await db.scalar(
            select(ProductImage.id).where(ProductImage.id == image_id)
        )
        if persisted_image_id is None:
            # Start a fresh transaction and take the same per-key locks used by
            # every association path. If another request claimed the key after
            # this failed commit, it is now authoritative and must be preserved.
            try:
                await lock_and_validate_storage_keys(db, storage_keys)
            except ValueError:
                logger.warning(
                    "Product image upload storage was claimed after commit failure; preserving objects",
                    extra={"product_id": str(product_id), "image_id": str(image_id)},
                )
            else:
                await record_storage_cleanup(
                    db,
                    storage_keys,
                    reason="upload_commit_reconciliation",
                    product_id=product_id,
                    image_id=image_id,
                )
        logger.exception(
            "Product image upload commit failed; ownership reconciled",
            extra={
                "product_id": str(product_id),
                "image_id": str(image_id),
                "storage_keys": storage_keys,
                "persisted_image": persisted_image_id is not None,
            },
        )
        raise HTTPException(status_code=500, detail="Failed to persist uploaded product image") from exc

    return image


@router.patch("/products/{product_id}/images/{image_id}", response_model=ProductImageResponse)
async def update_admin_product_image(
    product_id: UUID,
    image_id: UUID,
    image_data: ProductImageUpdate,
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    await coordinate_catalog_write(db, product_ids=[product_id])
    product = await db.scalar(select(Product).where(Product.id == product_id))
    if not product:
        raise HTTPException(status_code=404, detail="Product not found")
    images = list((await db.scalars(select(ProductImage).where(ProductImage.product_id == product_id).order_by(ProductImage.display_order, ProductImage.created_at, ProductImage.id))).all())
    image = next((item for item in images if item.id == image_id), None)
    if not image:
        raise HTTPException(status_code=404, detail="Image not found")
    changes = image_data.model_dump(exclude_unset=True)
    if any(name in changes and changes[name] != getattr(image, name)
           for name in ("image_url", "thumbnail_url")):
        raise HTTPException(status_code=422, detail="Image URLs are immutable; use the upload endpoint")
    new_order = changes.pop("display_order", None)
    make_primary = changes.pop("is_primary", None)
    order_target = image
    for key, value in changes.items():
        setattr(image, key, value)
    if make_primary is True:
        for item in images:
            item.is_primary = item.id == image_id
        if new_order is None:
            new_order = 0
    elif make_primary is False and image.is_primary:
        replacement = next((item for item in images if item.id != image_id), None)
        if replacement:
            image.is_primary = False
            replacement.is_primary = True
            order_target = replacement
            new_order = 0
    if new_order is not None:
        ordered = [item for item in images if item.id != order_target.id]
        if order_target.is_primary:
            new_order = 0
        elif any(item.is_primary for item in images):
            new_order = max(1, new_order)
        ordered.insert(min(new_order, len(ordered)), order_target)
        for index, item in enumerate(ordered):
            item.display_order = index
        images = ordered
    if images:
        primary = image if image.is_primary else next((item for item in images if item.is_primary), images[0])
        for item in images:
            item.is_primary = item is primary
    await mark_product_content_pending(db=db, product_id=product_id)
    await db.commit()
    await db.refresh(image)
    return image


@router.delete("/products/{product_id}/images/{image_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_admin_product_image(
    product_id: UUID,
    image_id: UUID,
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    await coordinate_catalog_write(db, product_ids=[product_id])
    product = await db.scalar(select(Product).where(Product.id == product_id))
    if not product:
        raise HTTPException(status_code=404, detail="Product not found")
    images = list((await db.scalars(select(ProductImage).where(ProductImage.product_id == product_id).order_by(ProductImage.display_order, ProductImage.created_at, ProductImage.id))).all())
    image = next((item for item in images if item.id == image_id), None)
    if not image:
        raise HTTPException(status_code=404, detail="Image not found")
    remaining = [item for item in images if item.id != image_id]
    await db.delete(image)
    if remaining:
        primary = next((item for item in remaining if item.is_primary), remaining[0])
        for item in remaining:
            item.is_primary = item is primary
        for index, item in enumerate(remaining):
            item.display_order = index
    await mark_product_content_pending(db=db, product_id=product_id)
    storage_keys = list(image.storage_keys or [])
    cleanup_record = None
    if storage_keys:
        await lock_storage_keys(db, storage_keys)
        await clear_featured_storefront_references(db, storage_keys)
        cleanup_record = await record_storage_cleanup(
            db, storage_keys, reason="image_delete", product_id=product_id,
            image_id=image_id, commit=False
        )
    await clear_variation_image_references(db, product_id, storage_keys, image.image_url)
    await db.commit()
    try:
        if storage_keys:
            cleanup = await image_service.delete_images(storage_keys)
            failed_keys = cleanup.get("failed_keys", []) if isinstance(cleanup, dict) else storage_keys
        else:
            failed_keys = []
    except Exception:
        logger.exception(
            "Product image storage cleanup failed after durable row deletion",
            extra={"product_id": str(product_id), "image_id": str(image_id), "storage_keys": storage_keys},
        )
        failed_keys = storage_keys
    if not failed_keys and cleanup_record is not None:
        cleanup_record.resolved_at = datetime.now(timezone.utc)
        try:
            await db.commit()
        except Exception:
            # Storage deletion is already complete and the deletion transaction
            # is durable. Leave the cleanup row retryable if this bookkeeping
            # update cannot be confirmed; reporting a 500 would lie to callers.
            await db.rollback()
            logger.exception(
                "Product image cleanup resolution bookkeeping failed after storage deletion",
                extra={"product_id": str(product_id), "image_id": str(image_id), "storage_keys": storage_keys},
            )


@router.get("/products/{product_id}", response_model=AdminProductResponse)
async def get_product(
    product_id: UUID,
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """
    Get detailed product information

    Requires admin role
    """
    result = await db.execute(
        select(Product).options(*PRODUCT_RELATIONSHIPS).where(Product.id == product_id)
    )
    product = result.scalar_one_or_none()

    if not product:
        raise HTTPException(status_code=404, detail="Product not found")

    return product


@router.put("/products/{product_id}")
async def update_product(
    product_id: UUID,
    product_data: AdminProductUpdate,
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """
    Update a product

    Requires admin role
    """
    # Get product and the legacy single-product variant relationships needed for stock sync.
    result = await db.execute(
        select(Product)
        .options(
            selectinload(Product.variants),
            selectinload(Product.variations).selectinload(Variation.size_stocks),
            selectinload(Product.images),
            selectinload(Product.shop_edit_categories),
        )
        .where(Product.id == product_id)
    )
    product = result.scalar_one_or_none()

    if not product:
        raise HTTPException(status_code=404, detail="Product not found")

    changes = product_data.model_dump(exclude_unset=True)
    shop_edits = changes.pop("shop_edits", None)
    variations_data = changes.pop("variations", None)

    # Validate the complete replacement before changing product fields so a
    # failed request leaves both the product and curation untouched.
    shop_edit_categories = None
    if shop_edits is not None:
        try:
            names = normalize_shop_edit_names(shop_edits)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        category_result = await db.execute(
            select(Category).where(Category.slug.in_([SHOP_EDIT_SLUGS[name] for name in names]))
        )
        categories_by_slug = {category.slug: category for category in category_result.scalars().all()}
        if len(categories_by_slug) != len(names):
            raise HTTPException(status_code=422, detail="Shop Edits categories are not configured")
        shop_edit_categories = [categories_by_slug[SHOP_EDIT_SLUGS[name]] for name in names]
    old_base_price = product.base_price
    old_compare_at_price = product.compare_at_price
    merged_base = changes.get("base_price", product.base_price)
    merged_compare = changes.get("compare_at_price", product.compare_at_price)
    if merged_compare is not None and merged_compare < merged_base:
        raise HTTPException(status_code=422, detail="compare_at_price must be greater than or equal to base_price")

    if "category_id" in changes and changes["category_id"] is not None:
        if await db.get(Category, changes["category_id"]) is None:
            raise HTTPException(status_code=422, detail="Category not found")

    for field, value in changes.items():
        setattr(product, field, value)

    if shop_edit_categories is not None:
        product.shop_edit_categories = shop_edit_categories

    if variations_data is not None:
        await sync_product_variations(
            db,
            product,
            variations_data,
            inherited_price_update=("base_price" in changes or "compare_at_price" in changes),
            is_admin=True,
        )

    if "base_price" in changes or "compare_at_price" in changes:
        _sync_inherited_variation_prices(
            product.variations,
            product.variants,
            old_base_price=old_base_price,
            old_compare_at_price=old_compare_at_price,
            new_base_price=product.base_price,
            new_compare_at_price=product.compare_at_price,
        )

    if (product.product_type == ProductType.VARIABLE or getattr(product.product_type, "value", None) == "variable") and not product.made_to_order and product.variations:
        product.total_stock = sum(
            (s.stock or 0) for v in product.variations for s in getattr(v, "size_stocks", [])
        )
    elif "total_stock" in changes:
        _sync_single_product_variant_inventory(product)

    await db.commit()
    await db.refresh(product)

    return {
        "message": "Product updated successfully",
        "product_id": str(product.id)
    }


@router.get("/products/{product_id}/variations", response_model=List[VariationResponse])
async def get_admin_product_variations(
    product_id: UUID,
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """Get all variations for a product (admin only)"""
    result = await db.execute(
        select(Product).options(*PRODUCT_RELATIONSHIPS).where(Product.id == product_id)
    )
    product = result.scalar_one_or_none()
    if not product:
        raise HTTPException(status_code=404, detail="Product not found")
    return product.variations


@router.post("/products/{product_id}/variations", response_model=VariationResponse, status_code=status.HTTP_201_CREATED)
async def create_admin_product_variation(
    product_id: UUID,
    variation_data: VariationCreate,
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """
    Create a new variation on a product (admin only).
    Untouched variations and the product gallery remain unchanged.
    Preserves moderation status.
    """
    result = await db.execute(
        select(Product).options(*PRODUCT_RELATIONSHIPS).where(Product.id == product_id)
    )
    product = result.scalar_one_or_none()
    if not product:
        raise HTTPException(status_code=404, detail="Product not found")

    new_variation = await create_single_variation(
        db=db,
        product=product,
        variation_data=variation_data,
        is_admin=True,
    )
    return new_variation


@router.put("/products/{product_id}/variations/{variation_id}", response_model=VariationResponse)
async def update_admin_product_variation(
    product_id: UUID,
    variation_id: UUID,
    variation_data: VariationUpdate,
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """
    Update a single variation for a product (admin only).
    Untouched variations and the product gallery remain unchanged.
    """
    result = await db.execute(
        select(Product).options(*PRODUCT_RELATIONSHIPS).where(Product.id == product_id)
    )
    product = result.scalar_one_or_none()
    if not product:
        raise HTTPException(status_code=404, detail="Product not found")

    updated_variation = await update_single_variation(
        db=db,
        product=product,
        variation_id=variation_id,
        variation_data=variation_data,
        is_admin=True,
    )
    return updated_variation


@router.delete("/products/{product_id}/variations/{variation_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_admin_product_variation(
    product_id: UUID,
    variation_id: UUID,
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """Delete a single variation from a product (admin only)"""
    result = await db.execute(
        select(Product).options(*PRODUCT_RELATIONSHIPS).where(Product.id == product_id)
    )
    product = result.scalar_one_or_none()
    if not product:
        raise HTTPException(status_code=404, detail="Product not found")

    await delete_single_variation(
        db=db,
        product=product,
        variation_id=variation_id,
        is_admin=True,
    )

    return {"message": "Product updated successfully", "product_id": str(product.id)}


@router.get("/products/{product_id}/variants")
async def get_product_variants(
    product_id: UUID,
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """
    Get all variants for a product

    Requires admin role
    """
    product_result = await db.execute(
        select(Product)
        .options(
            selectinload(Product.variants),
            selectinload(Product.variations).selectinload(Variation.size_stocks),
        )
        .where(Product.id == product_id)
    )
    product = product_result.scalar_one_or_none()
    if not product:
        raise HTTPException(status_code=404, detail="Product not found")

    v_res = await db.execute(
        select(ProductVariant).where(ProductVariant.product_id == product_id)
    )
    product_variants = v_res.scalars().all()

    variant_list = [
        {
            "id": str(variant.id),
            "sku": variant.sku,
            "size": variant.size,
            "color": variant.color,
            "color_hex": variant.color_hex,
            "price": float(variant.price),
            "stock": variant.stock,
            "is_available": variant.is_available,
            "is_active": variant.is_available,
            "inherits_price": bool(variant.inherits_price),
        }
        for variant in product_variants
    ]

    existing_sizes = {v["size"] for v in variant_list if v["size"] is not None}
    if product.variations:
        for variation in product.variations:
            if not variation.is_active:
                continue
            for ss in variation.size_stocks:
                size_str = ss.size.value if hasattr(ss.size, "value") else str(ss.size)
                if size_str in existing_sizes:
                    continue
                var_price = float(variation.price if variation.price is not None else product.base_price)
                variant_list.append({
                    "id": str(ss.id),
                    "sku": None,
                    "size": size_str,
                    "color": variation.title if variation.type == "color" else None,
                    "color_hex": variation.color_hex,
                    "price": var_price,
                    "stock": ss.stock,
                    "is_available": bool(variation.is_active)
                    and (bool(getattr(product, "made_to_order", False)) or ss.stock > 0),
                    "is_active": bool(variation.is_active)
                    and (bool(getattr(product, "made_to_order", False)) or ss.stock > 0),
                    "inherits_price": bool(variation.inherits_price),
                })
                existing_sizes.add(size_str)

    return {
        "product_id": str(product_id),
        "variants": variant_list,
    }


@router.post("/products/{product_id}/variants", status_code=status.HTTP_201_CREATED)
async def create_product_variant(
    product_id: UUID,
    variant_data: dict,
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """
    Create a new variant for a product

    Requires admin role
    """
    try:
        create_data = ProductVariantCreate.model_validate(variant_data).model_dump(
            exclude_unset=True
        )
    except ValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=jsonable_encoder(exc.errors()),
        ) from exc

    result = await db.execute(
        select(Product)
        .options(
            selectinload(Product.variants),
            selectinload(Product.variations).selectinload(Variation.size_stocks),
        )
        .where(Product.id == product_id)
    )
    product = result.scalar_one_or_none()
    if not product:
        raise HTTPException(status_code=404, detail="Product not found")

    size_label = create_data.get("size")
    if not size_label:
        size_label = "One/Size"

    v_sizes_res = await db.execute(
        select(ProductVariant.size).where(
            ProductVariant.product_id == product_id,
            ProductVariant.size.isnot(None),
        )
    )
    existing_sizes = {s.strip().casefold() for s in v_sizes_res.scalars().all()}
    for var in product.variations:
        for ss in var.size_stocks:
            s_val = ss.size.value if hasattr(ss.size, "value") else str(ss.size)
            existing_sizes.add(s_val.strip().casefold())

    if size_label.strip().casefold() in existing_sizes:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Size option '{size_label}' already exists for this product",
        )

    price = create_data.get("price")
    if price is None:
        price = product.base_price

    explicit_inherits_price = create_data.get("inherits_price")
    if explicit_inherits_price is True:
        if "price" in create_data and create_data["price"] != product.base_price:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Main storefront size price must match the product sales price ({product.base_price})",
            )
        price = product.base_price
        inherits_price = True
        for existing_variant in product.variants:
            if existing_variant.size is not None:
                existing_variant.inherits_price = False
    elif explicit_inherits_price is False:
        inherits_price = False
    else:
        inherits_price = price == product.base_price

    stock = 0 if product.made_to_order else create_data.get("stock", 0)
    is_available = True if product.made_to_order else create_data.get("is_available", stock > 0)

    variant = ProductVariant(
        product_id=product_id,
        size=size_label,
        color=create_data.get("color"),
        color_hex=create_data.get("color_hex"),
        price=price,
        stock=stock,
        sku=create_data.get("sku"),
        is_available=is_available,
        inherits_price=inherits_price,
        inherits_stock=False,
    )
    db.add(variant)
    await db.commit()
    await db.refresh(variant)

    return {
        "message": "Variant created successfully",
        "variant_id": str(variant.id),
        "variant": {
            "id": str(variant.id),
            "sku": variant.sku,
            "size": variant.size,
            "color": variant.color,
            "color_hex": variant.color_hex,
            "price": float(variant.price),
            "stock": variant.stock,
            "is_available": variant.is_available,
            "is_active": variant.is_available,
            "inherits_price": bool(variant.inherits_price),
        },
    }


@router.put("/products/{product_id}/variants/{variant_id}")
async def update_product_variant(
    product_id: UUID,
    variant_id: UUID,
    variant_data: dict,
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """
    Update a product variant

    Requires admin role
    """
    try:
        update_data = ProductVariantUpdate.model_validate(variant_data).model_dump(
            exclude_unset=True
        )
    except ValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=jsonable_encoder(exc.errors()),
        ) from exc

    # 1. Direct edits on ProductVariant
    result = await db.execute(
        select(ProductVariant).where(
            ProductVariant.id == variant_id,
            ProductVariant.product_id == product_id,
        )
    )
    variant = result.scalar_one_or_none()

    if variant:
        if update_data.get("inherits_price") is True:
            product_res = await db.execute(
                select(Product)
                .options(selectinload(Product.variants))
                .where(Product.id == product_id)
            )
            product = product_res.scalar_one_or_none()
            if not product:
                raise HTTPException(status_code=404, detail="Product not found")
            if "price" in update_data and update_data["price"] != product.base_price:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Main storefront size price must match the product sales price ({product.base_price})",
                )
            update_data["price"] = product.base_price
            update_data["inherits_price"] = True
            for existing_variant in product.variants:
                if existing_variant.id != variant.id and existing_variant.size is not None:
                    existing_variant.inherits_price = False
        elif "price" in update_data:
            variant.inherits_price = False
            variation_result = await db.execute(
                select(Variation).where(Variation.product_id == product_id)
            )
            variations = variation_result.scalars().all()
            _sync_direct_variant_price_to_inherited_variation(
                variations,
                price=update_data["price"],
                size=update_data.get("size", variant.size),
                color=update_data.get("color", variant.color),
            )
        if "stock" in update_data or "is_available" in update_data:
            variant.inherits_stock = False

        for field, value in update_data.items():
            if hasattr(variant, field):
                setattr(variant, field, value)

        await db.commit()
        await db.refresh(variant)

        return {
            "message": "Variant updated successfully",
            "variant_id": str(variant.id),
        }

    # 2. Check SizeStock
    ss_result = await db.execute(
        select(SizeStock)
        .join(Variation, SizeStock.variation_id == Variation.id)
        .options(selectinload(SizeStock.variation))
        .where(
            SizeStock.id == variant_id,
            Variation.product_id == product_id,
        )
    )
    size_stock = ss_result.scalar_one_or_none()

    if not size_stock:
        raise HTTPException(status_code=404, detail="Variant not found")

    if "stock" in update_data:
        size_stock.stock = update_data["stock"]

    if "price" in update_data and size_stock.variation:
        size_stock.variation.price = update_data["price"]
        size_stock.variation.inherits_price = False

    if "is_available" in update_data and size_stock.variation:
        if not update_data["is_available"] and size_stock.stock > 0:
            size_stock.stock = 0

    if "size" in update_data and update_data["size"]:
        new_size_val = update_data["size"]
        if new_size_val in SizeEnum._value2member_map_:
            size_stock.size = SizeEnum(new_size_val)
        else:
            prod_result = await db.execute(select(Product).where(Product.id == product_id))
            prod = prod_result.scalar_one_or_none()
            base_p = prod.base_price if prod else Decimal("0.00")
            current_price = update_data.get("price") or (
                size_stock.variation.price
                if size_stock.variation and size_stock.variation.price is not None
                else base_p
            )
            current_stock = update_data.get("stock", size_stock.stock)
            is_avail = update_data.get("is_available", current_stock > 0)
            new_v = ProductVariant(
                id=variant_id,
                product_id=product_id,
                size=new_size_val,
                color=size_stock.variation.title if size_stock.variation and size_stock.variation.type == "color" else None,
                price=current_price,
                stock=current_stock,
                is_available=is_avail,
            )
            await db.delete(size_stock)
            db.add(new_v)
            await db.commit()
            return {
                "message": "Variant updated successfully",
                "variant_id": str(new_v.id),
            }

    await db.commit()
    return {
        "message": "Variant updated successfully",
        "variant_id": str(size_stock.id),
    }


@router.delete("/products/{product_id}/variants/{variant_id}")
async def delete_product_variant(
    product_id: UUID,
    variant_id: UUID,
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """
    Delete a product variant

    Requires admin role
    """
    result = await db.execute(
        select(ProductVariant).where(
            ProductVariant.id == variant_id,
            ProductVariant.product_id == product_id,
        )
    )
    variant = result.scalar_one_or_none()

    if variant:
        await db.delete(variant)
        await db.commit()
        return {
            "message": "Variant deleted successfully",
            "variant_id": str(variant.id)
        }

    # SizeStock fallback
    ss_result = await db.execute(
        select(SizeStock)
        .join(Variation, SizeStock.variation_id == Variation.id)
        .options(selectinload(SizeStock.variation).selectinload(Variation.size_stocks))
        .where(
            SizeStock.id == variant_id,
            Variation.product_id == product_id,
        )
    )
    size_stock = ss_result.scalar_one_or_none()
    if not size_stock:
        raise HTTPException(status_code=404, detail="Variant not found")

    variation = size_stock.variation
    await db.delete(size_stock)
    if variation and variation.type.casefold() == "size" and len(variation.size_stocks) <= 1:
        await db.delete(variation)

    await db.commit()
    return {
        "message": "Variant deleted successfully",
        "variant_id": str(size_stock.id)
    }


# ==================== CATEGORIES AND COLLECTIONS MANAGEMENT ====================

def _slugify_category_name(name: str) -> str:
    cleaned = unicodedata.normalize('NFKD', name).encode('ascii', 'ignore').decode('ascii')
    slug = re.sub(r'[^\w\s-]', '', cleaned.lower()).strip()
    return re.sub(r'[-\s]+', '-', slug)


async def _get_unique_category_slug(db: AsyncSession, base_slug: str, exclude_id: Optional[UUID] = None) -> str:
    slug = base_slug
    counter = 1
    while True:
        query = select(Category.id).where(Category.slug == slug)
        if exclude_id:
            query = query.where(Category.id != exclude_id)
        result = await db.execute(query)
        if not result.scalar_one_or_none():
            return slug
        slug = f"{base_slug}-{counter}"
        counter += 1


@router.get("/categories")
async def list_categories(
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """
    List all categories with hierarchical metadata.
    Requires admin role.
    """
    result = await db.execute(
        select(Category).order_by(Category.parent_id.nulls_first(), Category.display_order, Category.name)
    )
    categories = result.scalars().all()

    # Build lookup map for parent names and hierarchy levels
    cat_map = {c.id: c for c in categories}

    formatted = []
    for category in categories:
        parent_name = None
        level = "primary"
        if category.parent_id and category.parent_id in cat_map:
            parent = cat_map[category.parent_id]
            parent_name = parent.name
            if parent.parent_id and parent.parent_id in cat_map:
                level = "child"
            else:
                level = "subcategory"
        elif category.parent_id:
            level = "subcategory"

        # Count direct subcategories
        direct_children_count = sum(1 for c in categories if c.parent_id == category.id)

        formatted.append({
            "id": str(category.id),
            "name": category.name,
            "description": category.description,
            "slug": category.slug,
            "display_order": category.display_order,
            "is_active": category.is_active,
            "parent_id": str(category.parent_id) if category.parent_id else None,
            "parent_category_id": str(category.parent_id) if category.parent_id else None,
            "parent_name": parent_name,
            "level": level,
            "children_count": direct_children_count,
            "created_at": category.created_at.isoformat() if category.created_at else None,
            "updated_at": category.updated_at.isoformat() if category.updated_at else None,
        })

    return {
        "categories": formatted
    }


@router.post("/categories")
async def create_category(
    category_data: dict,
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """
    Create a new category (Primary category, Subcategory, or Child category).
    - If parent_id is omitted / None -> Primary category (Level 1)
    - If parent_id has no parent -> Subcategory (Level 2)
    - If parent_id is a Subcategory -> Child category (Level 3)

    Requires admin role.
    """
    raw_name = category_data.get("name")
    if not raw_name or not str(raw_name).strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Category name is required"
        )
    name = str(raw_name).strip()

    raw_parent_id = category_data.get("parent_id") or category_data.get("parent_category_id")
    parent_uuid = None
    level = "primary"
    parent_name = None

    if raw_parent_id:
        try:
            parent_uuid = UUID(str(raw_parent_id))
        except (ValueError, TypeError):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid parent category ID"
            )

        parent = await db.get(Category, parent_uuid)
        if not parent:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Parent category not found"
            )
        parent_name = parent.name

        # Check hierarchy depth
        if parent.parent_id is None:
            level = "subcategory"
        else:
            grandparent = await db.get(Category, parent.parent_id)
            if grandparent and grandparent.parent_id is not None:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Categories only support up to 3 levels: Primary -> Subcategory -> Child Category"
                )
            level = "child"

    # Slug handling
    user_slug = category_data.get("slug")
    if user_slug and str(user_slug).strip():
        base_slug = _slugify_category_name(str(user_slug).strip())
    else:
        base_slug = _slugify_category_name(name)

    if not base_slug:
        base_slug = f"cat-{uuid.uuid4().hex[:8]}"

    final_slug = await _get_unique_category_slug(db, base_slug)

    display_order = category_data.get("display_order", 0)
    try:
        display_order = int(display_order)
    except (ValueError, TypeError):
        display_order = 0

    is_active = category_data.get("is_active", True)
    if isinstance(is_active, str):
        is_active = is_active.lower() not in ("false", "0", "no")

    category = Category(
        id=uuid.uuid4(),
        name=name,
        slug=final_slug,
        description=category_data.get("description"),
        parent_id=parent_uuid,
        display_order=display_order,
        is_active=bool(is_active)
    )

    db.add(category)
    await db.commit()
    await db.refresh(category)

    return {
        "message": f"{level.capitalize()} category created successfully",
        "category": {
            "id": str(category.id),
            "name": category.name,
            "description": category.description,
            "slug": category.slug,
            "display_order": category.display_order,
            "is_active": category.is_active,
            "parent_id": str(category.parent_id) if category.parent_id else None,
            "parent_category_id": str(category.parent_id) if category.parent_id else None,
            "parent_name": parent_name,
            "level": level,
            "created_at": category.created_at.isoformat() if category.created_at else None,
            "updated_at": category.updated_at.isoformat() if category.updated_at else None,
        }
    }


@router.put("/categories/{category_id}")
async def update_category(
    category_id: UUID,
    category_data: dict,
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """
    Update an existing category.
    Requires admin role.
    """
    category = await db.get(Category, category_id)
    if not category:
        raise HTTPException(status_code=404, detail="Category not found")

    if "name" in category_data:
        raw_name = category_data["name"]
        if not raw_name or not str(raw_name).strip():
            raise HTTPException(status_code=400, detail="Category name cannot be empty")
        category.name = str(raw_name).strip()

    if "slug" in category_data and category_data["slug"]:
        slug_input = _slugify_category_name(str(category_data["slug"]).strip())
        if slug_input != category.slug:
            category.slug = await _get_unique_category_slug(db, slug_input, exclude_id=category.id)

    if "description" in category_data:
        category.description = category_data["description"]

    if "display_order" in category_data:
        try:
            category.display_order = int(category_data["display_order"])
        except (ValueError, TypeError):
            pass

    if "is_active" in category_data:
        is_active = category_data["is_active"]
        if isinstance(is_active, str):
            category.is_active = is_active.lower() not in ("false", "0", "no")
        else:
            category.is_active = bool(is_active)

    if "parent_id" in category_data or "parent_category_id" in category_data:
        raw_parent = category_data.get("parent_id") if "parent_id" in category_data else category_data.get("parent_category_id")
        if raw_parent:
            try:
                new_parent_id = UUID(str(raw_parent))
            except (ValueError, TypeError):
                raise HTTPException(status_code=400, detail="Invalid parent ID")
            if new_parent_id == category.id:
                raise HTTPException(status_code=400, detail="A category cannot be its own parent")
            parent = await db.get(Category, new_parent_id)
            if not parent:
                raise HTTPException(status_code=404, detail="Parent category not found")
            category.parent_id = new_parent_id
        else:
            category.parent_id = None

    await db.commit()
    await db.refresh(category)

    parent_name = None
    level = "primary"
    if category.parent_id:
        parent = await db.get(Category, category.parent_id)
        if parent:
            parent_name = parent.name
            if parent.parent_id:
                level = "child"
            else:
                level = "subcategory"

    return {
        "message": "Category updated successfully",
        "category": {
            "id": str(category.id),
            "name": category.name,
            "description": category.description,
            "slug": category.slug,
            "display_order": category.display_order,
            "is_active": category.is_active,
            "parent_id": str(category.parent_id) if category.parent_id else None,
            "parent_category_id": str(category.parent_id) if category.parent_id else None,
            "parent_name": parent_name,
            "level": level,
            "created_at": category.created_at.isoformat() if category.created_at else None,
            "updated_at": category.updated_at.isoformat() if category.updated_at else None,
        }
    }


@router.delete("/categories/{category_id}")
async def delete_category(
    category_id: UUID,
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """
    Delete a category.
    Requires admin role.
    """
    category = await db.get(Category, category_id)
    if not category:
        raise HTTPException(status_code=404, detail="Category not found")

    # Check products assigned to this category or its descendants
    descendants = select(Category.id).where(Category.id == category_id).cte(
        "del_category_descendants", recursive=True
    )
    descendant_category = aliased(Category)
    descendants = descendants.union_all(
        select(descendant_category.id).where(
            descendant_category.parent_id == descendants.c.id
        )
    )

    product_count_result = await db.execute(
        select(func.count(Product.id)).where(Product.category_id.in_(select(descendants.c.id)))
    )
    product_count = product_count_result.scalar() or 0

    if product_count > 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Cannot delete category '{category.name}' because {product_count} product(s) are assigned to it or its subcategories. Please reassign the products first."
        )

    cat_name = category.name
    await db.delete(category)
    await db.commit()

    return {
        "message": f"Category '{cat_name}' deleted successfully",
        "category_id": str(category_id)
    }


@router.get("/collections")
async def list_collections(
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """
    List all collections

    Requires admin role
    """
    from app.models.collection import Collection

    result = await db.execute(select(Collection).order_by(Collection.name))
    collections = result.scalars().all()

    return {
        "collections": [
            {
                "id": str(collection.id),
                "name": collection.name,
                "title": collection.name,
                "description": collection.description,
                "slug": collection.slug,
                "image_url": collection.banner_image_url,
                "vendor_id": str(collection.vendor_id) if collection.vendor_id else None,
                "is_active": collection.is_active,
            }
            for collection in collections
        ]
    }


@router.post("/collections")
async def create_collection(
    collection_data: dict,
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """
    Create a new collection

    Requires admin role
    """
    from app.models.product import ProductCollection

    collection = ProductCollection(
        title=collection_data.get("title"),
        description=collection_data.get("description"),
        slug=collection_data.get("slug"),
        image_url=collection_data.get("image_url"),
        display_order=collection_data.get("display_order", 0),
        is_featured=collection_data.get("is_featured", False),
        is_active=collection_data.get("is_active", True)
    )

    db.add(collection)
    await db.commit()
    await db.refresh(collection)

    return {
        "message": "Collection created successfully",
        "collection": {
            "id": str(collection.id),
            "title": collection.title,
            "description": collection.description,
            "slug": collection.slug,
            "image_url": collection.image_url,
            "display_order": collection.display_order,
            "is_featured": collection.is_featured,
            "is_active": collection.is_active,
        }
    }


@router.put("/collections/{collection_id}")
async def update_collection(
    collection_id: UUID,
    collection_data: dict,
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """
    Update a collection

    Requires admin role
    """
    from app.models.product import ProductCollection

    result = await db.execute(select(ProductCollection).where(ProductCollection.id == collection_id))
    collection = result.scalar_one_or_none()

    if not collection:
        raise HTTPException(status_code=404, detail="Collection not found")

    # Update fields
    for field, value in collection_data.items():
        if hasattr(collection, field):
            setattr(collection, field, value)

    await db.commit()
    await db.refresh(collection)

    return {
        "message": "Collection updated successfully",
        "collection": {
            "id": str(collection.id),
            "title": collection.title,
            "description": collection.description,
            "slug": collection.slug,
            "image_url": collection.image_url,
            "display_order": collection.display_order,
            "is_featured": collection.is_featured,
            "is_active": collection.is_active,
        }
    }


@router.delete("/collections/{collection_id}")
async def delete_collection(
    collection_id: UUID,
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """
    Delete a collection

    Requires admin role
    """
    from app.models.product import ProductCollection

    result = await db.execute(select(ProductCollection).where(ProductCollection.id == collection_id))
    collection = result.scalar_one_or_none()

    if not collection:
        raise HTTPException(status_code=404, detail="Collection not found")

    await db.delete(collection)
    await db.commit()

    return {
        "message": "Collection deleted successfully",
        "collection_id": str(collection.id)
    }


@router.get("/collections/{collection_id}")
async def get_collection(
    collection_id: UUID,
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """
    Get detailed collection information

    Requires admin role
    """
    from app.models.product import ProductCollection

    result = await db.execute(select(ProductCollection).where(ProductCollection.id == collection_id))
    collection = result.scalar_one_or_none()

    if not collection:
        raise HTTPException(status_code=404, detail="Collection not found")

    return {
        "id": str(collection.id),
        "title": collection.title,
        "description": collection.description,
        "slug": collection.slug,
        "image_url": collection.image_url,
        "display_order": collection.display_order,
        "is_featured": collection.is_featured,
        "is_active": collection.is_active,
        "created_at": collection.created_at.isoformat() if collection.created_at else None,
        "updated_at": collection.updated_at.isoformat() if collection.updated_at else None,
    }


@router.get("/collections/{collection_id}/products")
async def get_collection_products(
    collection_id: UUID,
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """
    Get products in a collection

    Requires admin role
    """
    from app.models.product import ProductCollection

    # Get collection with products
    result = await db.execute(
        select(ProductCollection)
        .options(
            selectinload(ProductCollection.products)
            .selectinload(Product.variations)
            .selectinload(Variation.size_stocks),
            selectinload(ProductCollection.products).selectinload(Product.variants),
        )
        .where(ProductCollection.id == collection_id)
    )
    collection = result.scalar_one_or_none()

    if not collection:
        raise HTTPException(status_code=404, detail="Collection not found")

    return {
        "collection_id": str(collection.id),
        "collection_title": collection.title,
        "products": [
            {
                "id": str(product.id),
                "title": product.title,
                "description": product.description,
                "sku": product.sku,
                "base_price": float(product.base_price),
                "compare_at_price": float(product.compare_at_price) if product.compare_at_price else None,
                "total_stock": resolve_product_total_stock(product),
                "status": product.status.value,
                "is_featured": product.is_featured,
                "moderation_status": product.moderation_status.value,
                "created_at": product.created_at.isoformat() if product.created_at else None,
                "updated_at": product.updated_at.isoformat() if product.updated_at else None,
            }
            for product in collection.products
        ]
    }


# ==================== SITE SETTINGS MANAGEMENT ====================

@router.get("/settings")
async def get_settings(
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """
    Get system settings

    Requires admin role
    """
    from app.models.settings import Settings

    result = await db.execute(select(Settings))
    settings = result.scalar_one_or_none()

    if not settings:
        raise HTTPException(status_code=404, detail="Settings not found")

    return {
        "id": str(settings.id),
        "site_name": settings.site_name,
        "site_description": settings.site_description,
        "site_logo_url": settings.site_logo_url,
        "site_favicon_url": settings.site_favicon_url,
        "support_email": settings.support_email,
        "support_phone": settings.support_phone,
        "social_media_links": settings.social_media_links,
        "commission_rate": float(settings.commission_rate) if settings.commission_rate else 0.0,
        "payout_frequency": settings.payout_frequency,
        "payout_hold_days": settings.payout_hold_days,
        "maintenance_mode": settings.maintenance_mode,
        "maintenance_message": settings.maintenance_message,
        "maintenance_start": settings.maintenance_start.isoformat() if settings.maintenance_start else None,
        "maintenance_end": settings.maintenance_end.isoformat() if settings.maintenance_end else None,
        "created_at": settings.created_at.isoformat() if settings.created_at else None,
        "updated_at": settings.updated_at.isoformat() if settings.updated_at else None,
    }


@router.put("/settings")
async def update_settings(
    settings_data: dict,
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """
    Update system settings

    Requires admin role
    """
    from app.models.settings import Settings

    result = await db.execute(select(Settings))
    settings = result.scalar_one_or_none()

    if not settings:
        raise HTTPException(status_code=404, detail="Settings not found")

    # Update fields
    for field, value in settings_data.items():
        if hasattr(settings, field):
            setattr(settings, field, value)

    await db.commit()
    await db.refresh(settings)

    return {
        "message": "Settings updated successfully",
        "settings_id": str(settings.id)
    }


@router.get("/settings/featured-products")
async def get_featured_products(
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """
    Get featured products

    Requires admin role
    """
    result = await db.execute(
        select(Product)
        .options(
            selectinload(Product.variations).selectinload(Variation.size_stocks),
            selectinload(Product.variants),
        )
        .where(Product.is_featured == True)
    )
    featured_products = result.scalars().all()

    return {
        "products": [
            {
                "id": str(product.id),
                "title": product.title,
                "description": product.description,
                "sku": product.sku,
                "base_price": float(product.base_price),
                "compare_at_price": float(product.compare_at_price) if product.compare_at_price else None,
                "total_stock": resolve_product_total_stock(product),
                "status": product.status.value,
                "is_featured": product.is_featured,
                "moderation_status": product.moderation_status.value,
            }
            for product in featured_products
        ]
    }


@router.put("/settings/featured-products")
async def update_featured_products(
    product_ids: List[UUID],
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """
    Update featured products

    Requires admin role
    """
    current_featured_ids = list(
        (
            await db.execute(select(Product.id).where(Product.is_featured.is_(True)))
        ).scalars()
    )
    await coordinate_catalog_write(
        db,
        product_ids=set(current_featured_ids).union(product_ids),
    )

    # Clear existing featured status
    await db.execute(
        update(Product)
        .where(Product.is_featured == True)
        .values(is_featured=False)
    )

    # Set new featured products
    await db.execute(
        update(Product)
        .where(Product.id.in_(product_ids))
        .values(is_featured=True)
    )

    await db.commit()

    return {
        "message": "Featured products updated",
        "count": len(product_ids)
    }


# ==================== ORDERS MANAGEMENT ====================

@router.get("/orders")
async def list_orders(
    page: int = Query(1, ge=1, description="Page number"),
    page_size: int = Query(20, ge=1, le=100, description="Items per page"),
    search: Optional[str] = Query(None, description="Search by order number or customer name"),
    status: Optional[str] = Query(None, description="Filter by status"),
    payment_status: Optional[str] = Query("paid", description="Filter by payment status (default: paid)"),
    fulfillment_status: Optional[str] = Query(None, description="Filter by fulfillment status"),
    vendor_id: Optional[UUID] = Query(None, description="Filter by vendor ID"),
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """
    List all orders with pagination and filtering

    Requires admin role
    """
    from app.models.order import Order, PaymentStatus, FulfillmentStatus

    # Build query
    query = (
        select(Order, User)
        .join(User, Order.customer_id == User.id)
        .options(selectinload(Order.items), selectinload(Order.payments))
    )

    # Apply filters
    filters = []

    if search:
        search_term = f"%{search}%"
        filters.append(
            or_(
                Order.order_number.ilike(search_term),
                User.full_name.ilike(search_term),
                User.email.ilike(search_term)
            )
        )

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

    if status is not None:
        filters.append(Order.fulfillment_status == status)

    if fulfillment_status is not None:
        filters.append(Order.fulfillment_status == fulfillment_status)

    if vendor_id is not None:
        filters.append(Order.vendor_id == vendor_id)

    if filters:
        query = query.where(*filters)

    # Get total count
    count_query = select(func.count()).select_from(Order).join(User, Order.customer_id == User.id)
    if filters:
        count_query = count_query.where(*filters)

    result = await db.execute(count_query)
    total = result.scalar()

    # Apply pagination
    query = query.order_by(Order.created_at.desc())
    query = query.offset((page - 1) * page_size).limit(page_size)

    result = await db.execute(query)
    orders_with_users = result.all()

    # Calculate pagination info
    total_pages = (total + page_size - 1) // page_size

    orders_data = []
    for order, user in orders_with_users:
        display_currency = _resolve_admin_order_currency(order, order.payments)
        vendor_ids = {item.vendor_id for item in order.items}
        item_count = sum(item.quantity for item in order.items)

        orders_data.append(
            {
                "id": str(order.id),
                "order_number": order.order_number,
                "customer": {
                    "id": str(user.id),
                    "full_name": user.full_name,
                    "email": user.email,
                },
                "total_amount": float(order.total_amount),
                "currency": display_currency,
                "payment_status": order.payment_status,
                "fulfillment_status": order.fulfillment_status,
                "created_at": order.created_at.isoformat() if order.created_at else None,
                "vendor_count": len(vendor_ids),
                "item_count": item_count,
            }
        )

    return {
        "orders": orders_data,
        "items": orders_data,
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": total_pages,
    }


@router.get("/orders/stats")
async def get_order_statistics(
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    """
    Get order statistics for admin dashboard

    Requires admin role
    """
    from app.models.order import Order, PaymentStatus, FulfillmentStatus

    total_query = select(
        func.count(Order.id).label("total_orders"),
        func.coalesce(func.sum(Order.total_amount), 0).label("total_revenue"),
    ).where(Order.payment_status == PaymentStatus.PAID)
    total_result = await db.execute(total_query)
    total_row = total_result.one()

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

    pending_payment = await db.scalar(
        select(func.count(Order.id)).where(Order.payment_status == PaymentStatus.PENDING)
    ) or 0

    failed_payment = await db.scalar(
        select(func.count(Order.id)).where(Order.payment_status == PaymentStatus.FAILED)
    ) or 0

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

    average_order_value = Decimal("0.00")
    if total_row.total_orders > 0:
        average_order_value = total_row.total_revenue / total_row.total_orders

    return {
        "total_orders": total_row.total_orders,
        "total_revenue": float(total_row.total_revenue),
        "pending_orders": pending_count,
        "processing_orders": processing_count,
        "shipped_orders": shipped_count,
        "delivered_orders": delivered_count,
        "cancelled_orders": cancelled_count,
        "pending_payment": pending_payment,
        "failed_payment": failed_payment,
        "average_order_value": float(average_order_value),
        "orders_today": today_row.orders_today,
        "revenue_today": float(today_row.revenue_today),
    }


@router.get("/orders/{order_id}")
async def get_order(
    order_id: UUID,
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """
    Get detailed order information

    Requires admin role
    """
    from app.models.order import Order, OrderItem
    from app.models.product import Product

    # Get order
    result = await db.execute(
        select(Order, User)
        .join(User, Order.customer_id == User.id)
        .where(Order.id == order_id)
        .options(selectinload(Order.payments))
    )
    order_with_user = result.first()

    if not order_with_user:
        raise HTTPException(status_code=404, detail="Order not found")

    order, user = order_with_user
    display_currency = _resolve_admin_order_currency(order, order.payments)
    usd_to_ngn_rate = await _get_admin_usd_to_ngn_rate(db)

    # Get order items
    items_result = await db.execute(
        select(OrderItem)
        .where(OrderItem.order_id == order_id)
        .options(
            selectinload(OrderItem.vendor),
            selectinload(OrderItem.product).selectinload(Product.images),
        )
    )
    items = items_result.scalars().all()

    return {
        "id": str(order.id),
        "order_number": order.order_number,
        "customer": {
            "id": str(user.id),
            "full_name": user.full_name,
            "email": user.email,
        },
        "currency": display_currency,
        "total_amount": float(order.total_amount),
        "payment_status": order.payment_status,
        "fulfillment_status": order.fulfillment_status,
        "created_at": order.created_at.isoformat() if order.created_at else None,
        "items": [
            {
                **(
                    lambda source_currency: {
                        "unit_price": float(
                            _convert_admin_currency(
                                Decimal(str(item.unit_price or "0")),
                                source_currency,
                                display_currency,
                                usd_to_ngn_rate,
                            )
                        ),
                        "subtotal": float(
                            _convert_admin_currency(
                                Decimal(str(item.subtotal or "0")),
                                source_currency,
                                display_currency,
                                usd_to_ngn_rate,
                            )
                        ),
                    }
                )(
                    _normalize_admin_currency(item.product.currency)
                    if _should_use_product_currency_for_legacy_admin_item(item, display_currency)
                    else _normalize_admin_currency(getattr(item, "currency", None) or display_currency)
                ),
                "id": str(item.id),
                "product_title": item.product_title,
                "quantity": item.quantity,
                "currency": display_currency,
                "fulfillment_status": item.fulfillment_status,
                "product_image_url": (
                    (
                        (next((img for img in item.product.images if img.is_primary), None) or item.product.images[0])
                        .image_url
                    )
                    if item.product and item.product.images
                    else None
                ),
                "vendor": {
                    "id": str(item.vendor.id),
                    "business_name": item.vendor.business_name,
                }
            }
            for item in items
        ]
    }


@router.put("/orders/{order_id}/status")
async def update_order_status(
    order_id: UUID,
    status: str = Query(..., description="New fulfillment status"),
    notes: Optional[str] = Query(None, description="Admin notes"),
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """
    Update order status

    Requires admin role
    """
    from app.models.order import Order, FulfillmentStatus
    from app.services.dhl.shipments import (
        ShipmentPhase4ConflictError,
        ensure_order_cancellation_allowed,
        ensure_order_manual_dhl_status_write_allowed,
    )
    from app.services.email_service import email_service
    import logging

    logger = logging.getLogger(__name__)

    # Get order
    result = await db.execute(
        select(Order, User)
        .join(User, Order.customer_id == User.id)
        .where(Order.id == order_id)
        .with_for_update()
    )
    order_with_user = result.first()

    if not order_with_user:
        raise HTTPException(status_code=404, detail="Order not found")

    order, user = order_with_user

    if status == FulfillmentStatus.CANCELLED.value:
        try:
            await ensure_order_cancellation_allowed(db, order_id=order.id)
        except ShipmentPhase4ConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
    if status in {
        FulfillmentStatus.PICKED_UP.value,
        FulfillmentStatus.IN_TRANSIT.value,
        FulfillmentStatus.OUT_FOR_DELIVERY.value,
        FulfillmentStatus.DELIVERED.value,
        FulfillmentStatus.DELIVERY_FAILED.value,
        FulfillmentStatus.RETURNED.value,
    }:
        try:
            await ensure_order_manual_dhl_status_write_allowed(
                db,
                order_id=order.id,
                new_status=FulfillmentStatus(status),
            )
        except ShipmentPhase4ConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    # Update status
    order.fulfillment_status = status
    order.admin_notes = notes
    await db.commit()

    # Send email notification only for customer-relevant milestones
    if status in {
        FulfillmentStatus.OUT_FOR_DELIVERY.value,
        FulfillmentStatus.DELIVERED.value,
        FulfillmentStatus.DELIVERY_FAILED.value,
        FulfillmentStatus.RETURNED.value,
        FulfillmentStatus.CANCELLED.value,
    }:
        try:
            await email_service.send_order_status_update_email(
                email=user.email,
                customer_name=user.full_name,
                order_number=order.order_number,
                status=status,
                tracking_number=order.tracking_number,
                notes=notes,
            )
        except Exception as e:
            logger.error(f"Error sending order status update email: {e}")

    return {
        "message": "Order status updated",
        "order_id": str(order.id),
        "status": status
    }


@router.post("/orders/{order_id}/cancel")
async def cancel_order(
    order_id: UUID,
    reason: str = Query(..., description="Reason for cancellation"),
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """
    Cancel an order

    Requires admin role
    """
    from app.models.order import Order
    from app.services.dhl.shipments import (
        ShipmentPhase4ConflictError,
        ensure_order_cancellation_allowed,
    )
    from app.services.email_service import email_service
    import logging

    logger = logging.getLogger(__name__)

    # Get order
    result = await db.execute(
        select(Order, User)
        .join(User, Order.customer_id == User.id)
        .where(Order.id == order_id)
        .with_for_update()
    )
    order_with_user = result.first()

    if not order_with_user:
        raise HTTPException(status_code=404, detail="Order not found")

    order, user = order_with_user

    try:
        await ensure_order_cancellation_allowed(db, order_id=order.id)
    except ShipmentPhase4ConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    # Update status
    order.fulfillment_status = "cancelled"
    order.cancellation_reason = reason
    await db.commit()

    # Send cancellation email
    try:
        await email_service.send_order_cancellation_email(
            email=user.email,
            customer_name=user.full_name,
            order_number=order.order_number,
            reason=reason
        )
    except Exception as e:
        logger.error(f"Error sending cancellation email: {e}")

    return {
        "message": "Order cancelled",
        "order_id": str(order.id),
        "reason": reason
    }


@router.put("/orders/{order_id}/notes")
async def update_order_notes(
    order_id: UUID,
    notes: str = Query(..., description="Admin notes"),
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """
    Update order notes

    Requires admin role
    """
    from app.models.order import Order

    result = await db.execute(select(Order).where(Order.id == order_id))
    order = result.scalar_one_or_none()

    if not order:
        raise HTTPException(status_code=404, detail="Order not found")

    order.admin_notes = notes
    await db.commit()

    return {
        "message": "Order notes updated",
        "order_id": str(order_id),
        "notes": notes
    }


@router.get("/orders/{order_id}/items")
async def get_order_items(
    order_id: UUID,
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """
    Get order items

    Requires admin role
    """
    from app.models.order import OrderItem

    result = await db.execute(select(OrderItem).where(OrderItem.order_id == order_id))
    items = result.scalars().all()

    return {
        "order_id": str(order_id),
        "items": [
            {
                "id": str(item.id),
                "product_title": item.product_title,
                "quantity": item.quantity,
                "unit_price": float(item.unit_price),
                "subtotal": float(item.subtotal),
                "fulfillment_status": item.fulfillment_status,
                "vendor": {
                    "id": str(item.vendor.id),
                    "business_name": item.vendor.business_name,
                }
            }
            for item in items
        ]
    }


@router.get("/orders/{order_id}/payments")
async def get_order_payments(
    order_id: UUID,
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """
    Get order payments

    Requires admin role
    """
    from app.models.payment import Payment

    result = await db.execute(select(Payment).where(Payment.order_id == order_id))
    payments = result.scalars().all()

    return {
        "order_id": str(order_id),
        "payments": [
            {
                "id": str(payment.id),
                "amount": float(payment.amount),
                "gateway": payment.payment_gateway.value,
                "status": payment.status.value,
                "created_at": payment.created_at.isoformat() if payment.created_at else None,
            }
            for payment in payments
        ]
    }


@router.get("/orders/{order_id}/returns")
async def get_order_returns(
    order_id: UUID,
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """
    Get order returns

    Requires admin role
    """
    from app.models.returns import Return

    result = await db.execute(select(Return).where(Return.order_id == order_id))
    returns = result.scalars().all()

    return {
        "order_id": str(order_id),
        "returns": [
            {
                "id": str(ret.id),
                "return_number": ret.return_number,
                "reason": ret.reason,
                "status": ret.status.value,
                "created_at": ret.created_at.isoformat() if ret.created_at else None,
            }
            for ret in returns
        ]
    }


@router.get("/orders/{order_id}/pickups")
async def get_order_pickups(
    order_id: UUID,
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """
    Get order pickups

    Requires admin role
    """
    from app.models.vendor_pickup import VendorPickup

    result = await db.execute(select(VendorPickup).where(VendorPickup.order_id == order_id))
    pickups = result.scalars().all()

    return {
        "order_id": str(order_id),
        "pickups": [
            {
                "id": str(pickup.id),
                "status": pickup.status.value,
                "pickup_date": pickup.scheduled_pickup_date.isoformat() if pickup.scheduled_pickup_date else None,
                "courier": pickup.courier_name,
                "tracking_number": pickup.tracking_number,
                "created_at": pickup.created_at.isoformat() if pickup.created_at else None,
            }
            for pickup in pickups
        ]
    }


# ==================== PAYOUT MANAGEMENT ====================

@router.get("/payouts")
async def list_payouts(
    page: int = Query(1, ge=1, description="Page number"),
    page_size: int = Query(20, ge=1, le=100, description="Items per page"),
    status: Optional[str] = Query(None, description="Filter by status"),
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """
    List all payouts with pagination and filtering

    Requires admin role
    """
    from app.models.payment import Payout

    query = select(Payout, Vendor, User).join(Vendor, Payout.vendor_id == Vendor.id).join(User, Vendor.user_id == User.id)

    # Apply filters
    filters = []

    if status:
        filters.append(Payout.status == status)

    if filters:
        query = query.where(*filters)

    # Get total count
    count_query = select(func.count()).select_from(Payout)
    if filters:
        count_query = count_query.where(*filters)

    result = await db.execute(count_query)
    total = result.scalar()

    # Apply pagination
    query = query.order_by(Payout.created_at.desc())
    query = query.offset((page - 1) * page_size).limit(page_size)

    result = await db.execute(query)
    payouts_with_vendors = result.all()

    # Calculate pagination info
    total_pages = (total + page_size - 1) // page_size

    return {
        "items": [
            {
                "id": str(payout.id),
                "vendor": {
                    "id": str(vendor.id),
                    "business_name": vendor.business_name,
                    "email": user.email,
                },
                "period_start": payout.payout_period_start.isoformat(),
                "period_end": payout.payout_period_end.isoformat(),
                "total_sales": float(payout.total_sales),
                "commission": float(payout.commission_amount),
                "payout_amount": float(payout.payout_amount),
                "status": payout.status.value,
                "created_at": payout.created_at.isoformat(),
            }
            for payout, vendor, user in payouts_with_vendors
        ],
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": total_pages,
    }


@router.get("/payouts/{payout_id}")
async def get_payout(
    payout_id: UUID,
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """
    Get detailed payout information

    Requires admin role
    """
    from app.models.payment import Payout

    result = await db.execute(
        select(Payout, Vendor, User)
        .join(Vendor, Payout.vendor_id == Vendor.id)
        .join(User, Vendor.user_id == User.id)
        .where(Payout.id == payout_id)
    )
    payout_with_vendor = result.first()

    if not payout_with_vendor:
        raise HTTPException(status_code=404, detail="Payout not found")

    payout, vendor, user = payout_with_vendor

    return {
        "id": str(payout.id),
        "vendor": {
            "id": str(vendor.id),
            "business_name": vendor.business_name,
            "email": user.email,
        },
        "period_start": payout.payout_period_start.isoformat(),
        "period_end": payout.payout_period_end.isoformat(),
        "total_sales": float(payout.total_sales),
        "commission": float(payout.commission_amount),
        "payout_amount": float(payout.payout_amount),
        "status": payout.status.value,
        "processed_at": payout.processed_at.isoformat() if payout.processed_at else None,
        "processed_by": str(payout.processed_by) if payout.processed_by else None,
        "payment_reference": payout.payment_reference,
        "notes": payout.notes,
        "created_at": payout.created_at.isoformat(),
    }


@router.put("/payouts/{payout_id}/process")
async def process_payout(
    payout_id: UUID,
    status: str = Query(..., description="New payout status"),
    payment_reference: Optional[str] = Query(None, description="Payment reference"),
    notes: Optional[str] = Query(None, description="Admin notes"),
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """
    Process a payout

    Requires admin role
    """
    from app.models.payment import Payout
    from app.services.email_service import email_service
    import logging

    logger = logging.getLogger(__name__)

    # Get payout
    result = await db.execute(select(Payout).where(Payout.id == payout_id))
    payout = result.scalar_one_or_none()

    if not payout:
        raise HTTPException(status_code=404, detail="Payout not found")

    # Update payout status
    payout.status = status
    payout.processed_at = func.now()
    payout.processed_by = current_admin.id
    payout.payment_reference = payment_reference
    payout.notes = notes
    await db.commit()

    # Send email notification
    try:
        if status == "completed":
            await email_service.send_vendor_payout_processed_email(
                email=payout.vendor.user.email,
                vendor_name=payout.vendor.user.full_name or payout.vendor.business_name,
                business_name=payout.vendor.business_name,
                payout_amount=float(payout.payout_amount),
                payout_period=f"{payout.payout_period_start} to {payout.payout_period_end}",
                payment_reference=payment_reference
            )
        elif status == "failed":
            await email_service.send_vendor_payout_failed_email(
                email=payout.vendor.user.email,
                vendor_name=payout.vendor.user.full_name or payout.vendor.business_name,
                business_name=payout.vendor.business_name,
                payout_amount=float(payout.payout_amount),
                payout_period=f"{payout.payout_period_start} to {payout.payout_period_end}",
                failure_reason=notes or "Processing failed"
            )
    except Exception as e:
        # Log error but don't fail operation
        logger.error(f"Failed to send payout email: {e}")

    return {
        "message": "Payout processed",
        "payout_id": str(payout.id),
        "status": status,
        "processed_at": payout.processed_at.isoformat(),
        "processed_by": str(current_admin.id),
    }


@router.post("/payouts/{payout_id}/mark-paid")
async def mark_payout_paid(
    payout_id: UUID,
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """
    Mark payout as paid

    Requires admin role
    """
    from app.models.payment import Payout
    from app.services.email_service import email_service
    import logging

    logger = logging.getLogger(__name__)

    # Get payout
    result = await db.execute(select(Payout).where(Payout.id == payout_id))
    payout = result.scalar_one_or_none()

    if not payout:
        raise HTTPException(status_code=404, detail="Payout not found")

    # Update payout status
    payout.status = "completed"
    payout.processed_at = func.now()
    payout.processed_by = current_admin.id
    await db.commit()

    # Send email notification
    try:
        await email_service.send_vendor_payout_processed_email(
            email=payout.vendor.user.email,
            vendor_name=payout.vendor.user.full_name or payout.vendor.business_name,
            business_name=payout.vendor.business_name,
            payout_amount=float(payout.payout_amount),
            payout_period=f"{payout.payout_period_start} to {payout.payout_period_end}",
            payment_reference=payout.payment_reference
        )
    except Exception as e:
        logger.error(f"Failed to send payout processed email: {e}")

    return {
        "message": "Payout marked as paid",
        "payout_id": str(payout.id),
        "status": payout.status,
        "processed_at": payout.processed_at.isoformat(),
        "processed_by": str(current_admin.id),
    }


@router.get("/payouts/{payout_id}/items")
async def get_payout_items(
    payout_id: UUID,
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """
    Get payout items

    Requires admin role
    """
    from app.models.payment import PayoutItem

    result = await db.execute(select(PayoutItem).where(PayoutItem.payout_id == payout_id))
    items = result.scalars().all()

    return {
        "payout_id": str(payout_id),
        "items": [
            {
                "id": str(item.id),
                "order_id": str(item.order_id),
                "order_number": item.order.order_number,
                "product_title": item.order_item.product_title,
                "quantity": item.order_item.quantity,
                "item_amount": float(item.item_amount),
                "commission_rate": float(item.commission_rate),
                "commission_amount": float(item.commission_amount),
                "payout_amount": float(item.payout_amount),
            }
            for item in items
        ]
    }


@router.get("/payouts/{payout_id}/history")
async def get_payout_history(
    payout_id: UUID,
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """
    Get payout history

    Requires admin role
    """
    from app.models.payment import PayoutHistory

    result = await db.execute(select(PayoutHistory).where(PayoutHistory.payout_id == payout_id))
    history = result.scalars().all()

    return {
        "payout_id": str(payout_id),
        "history": [
            {
                "id": str(entry.id),
                "status": entry.status,
                "notes": entry.notes,
                "created_at": entry.created_at.isoformat() if entry.created_at else None,
                "changed_by": str(entry.changed_by) if entry.changed_by else None,
            }
            for entry in history
        ]
    }


# ==================== ADMIN USER MANAGEMENT ====================

@router.get("/admins")
async def list_admins(
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """
    List all admin users

    Requires admin role
    """
    result = await db.execute(select(User).where(User.role == UserRole.ADMIN))
    admins = result.scalars().all()

    return {
        "admins": [
            {
                "id": str(admin.id),
                "email": admin.email,
                "full_name": admin.full_name,
                "created_at": admin.created_at.isoformat() if admin.created_at else None,
                "is_active": admin.is_active,
            }
            for admin in admins
        ]
    }


@router.post("/admins")
async def create_admin(
    admin_data: dict,
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """
    Create a new admin user

    Requires admin role
    """
    from app.core.security import get_password_hash

    # Only super admin can create admin users
    # TODO: Implement super admin role

    # Check if email already exists
    result = await db.execute(select(User).where(User.email == admin_data.get("email")))
    if result.scalar_one_or_none():
        raise HTTPException(status_code=400, detail="Email already exists")

    # Create new admin user
    admin = User(
        email=admin_data.get("email"),
        hashed_password=get_password_hash(admin_data.get("password")),
        full_name=admin_data.get("full_name"),
        role=UserRole.ADMIN,
        is_active=True,
        email_verified=True
    )

    db.add(admin)
    await db.commit()

    return {
        "message": "Admin user created successfully",
        "admin_id": str(admin.id)
    }


@router.delete("/admins/{admin_id}")
async def delete_admin(
    admin_id: UUID,
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """
    Delete an admin user

    Requires admin role
    """
    # Prevent self-deletion
    if admin_id == current_admin.id:
        raise HTTPException(status_code=400, detail="Cannot delete your own account")

    # Get admin
    result = await db.execute(select(User).where(User.id == admin_id))
    admin = result.scalar_one_or_none()

    if not admin:
        raise HTTPException(status_code=404, detail="Admin not found")

    # Delete admin
    await db.delete(admin)
    await db.commit()

    return {
        "message": "Admin deleted successfully",
        "admin_id": str(admin_id)
    }


# ==================== EXPORT ENDPOINTS ====================

@router.get("/export/users")
async def export_users(
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """
    Export all users as CSV

    Requires admin role
    """
    import csv
    from io import StringIO

    # Get all users
    result = await db.execute(select(User))
    users = result.scalars().all()

    # Create CSV
    output = StringIO()
    writer = csv.writer(output)
    writer.writerow(["ID", "Name", "Email", "Role", "Active", "Verified", "Created At"])

    for user in users:
        writer.writerow([
            user.id,
            user.full_name,
            user.email,
            user.role.value,
            user.is_active,
            user.email_verified,
            user.created_at
        ])

    # Return as CSV file
    from fastapi.responses import Response
    return Response(
        content=output.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=users.csv"}
    )


@router.get("/export/orders")
async def export_orders(
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """
    Export all orders as CSV

    Requires admin role
    """
    import csv
    from io import StringIO
    from app.models.order import Order

    # Get all orders
    result = await db.execute(select(Order))
    orders = result.scalars().all()

    # Create CSV
    output = StringIO()
    writer = csv.writer(output)
    writer.writerow(["Order ID", "Order Number", "Customer", "Email", "Total", "Status", "Created At"])

    for order in orders:
        writer.writerow([
            order.id,
            order.order_number,
            order.customer.full_name,
            order.customer.email,
            order.total_amount,
            order.fulfillment_status,
            order.created_at
        ])

    # Return as CSV file
    from fastapi.responses import Response
    return Response(
        content=output.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=orders.csv"}
    )


# ==================== REALTIME UPDATES ====================

@router.websocket("/ws")
async def websocket_endpoint(websocket):
    """
    WebSocket endpoint for realtime updates

    This endpoint allows admin dashboards to subscribe to realtime updates
    about orders, inventory, and other system events.

    Requires admin role
    """
    # TODO: Implement websocket authentication
    await websocket.accept()
    await websocket.send_text("Connected to Shopsoma admin websocket")

    try:
        while True:
            data = await websocket.receive_text()
            # Echo back for now
            await websocket.send_text(f"Message received: {data}")
    except Exception:
        await websocket.close()


# ============================================================================
# Product sale settings (SOMA-34)
# ============================================================================

from app.schemas.product_sale import ProductSaleSettingsResponse, ProductSaleUpdate  # noqa: E402
from app.services.product_sale import (  # noqa: E402
    build_sale_settings,
    load_product_for_sale,
    recent_sale_changes,
    update_product_sale,
)


@router.get("/products/{product_id}/sale", response_model=ProductSaleSettingsResponse)
async def get_admin_product_sale(
    product_id: UUID,
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    """Sale settings plus recent sale changes made by the vendor or admins."""
    product = await load_product_for_sale(db, product_id)
    return build_sale_settings(product, await recent_sale_changes(db, product.id))


@router.put("/products/{product_id}/sale", response_model=ProductSaleSettingsResponse)
async def update_admin_product_sale(
    product_id: UUID,
    payload: ProductSaleUpdate,
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    """Update sale settings for any product without changing moderation status."""
    product = await load_product_for_sale(db, product_id)
    settings_response = await update_product_sale(
        db, product, payload, actor_user_id=current_admin.id, actor_role="admin"
    )
    settings_response.recent_changes = await recent_sale_changes(db, product.id)
    return settings_response
