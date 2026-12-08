"""Schemas for product sale settings (SOMA-34)."""

from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Dict, List, Literal, Optional
from uuid import UUID

from pydantic import BaseModel, Field, field_validator, model_validator


class SaleSizePriceUpdate(BaseModel):
    """Set (or clear with null) the sale price of one size."""

    size_stock_id: UUID
    sale_price: Optional[Decimal] = Field(None, gt=0, le=Decimal("999999.99"))

    @field_validator("sale_price")
    @classmethod
    def round_price(cls, value: Optional[Decimal]) -> Optional[Decimal]:
        return None if value is None else round(value, 2)


class VariantSalePriceUpdate(BaseModel):
    """Set (or clear with null) the sale price of one legacy size row."""

    variant_id: UUID
    sale_price: Optional[Decimal] = Field(None, gt=0, le=Decimal("999999.99"))

    @field_validator("sale_price")
    @classmethod
    def round_price(cls, value: Optional[Decimal]) -> Optional[Decimal]:
        return None if value is None else round(value, 2)


class ProductSaleUpdate(BaseModel):
    """Full sale settings for a product. Only listed sizes are changed."""

    sale_enabled: bool
    sale_type: Literal["sale", "clearance"]
    sale_starts_at: Optional[datetime] = None
    sale_ends_at: Optional[datetime] = None
    size_prices: List[SaleSizePriceUpdate] = Field(default_factory=list, max_length=500)
    # Sizes of single products stored as legacy variant rows.
    variant_prices: List[VariantSalePriceUpdate] = Field(default_factory=list, max_length=500)

    @field_validator("sale_starts_at", "sale_ends_at")
    @classmethod
    def ensure_timezone(cls, value: Optional[datetime]) -> Optional[datetime]:
        if value is None:
            return None
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value

    @model_validator(mode="after")
    def validate_window(self) -> "ProductSaleUpdate":
        if (
            self.sale_starts_at is not None
            and self.sale_ends_at is not None
            and self.sale_ends_at <= self.sale_starts_at
        ):
            raise ValueError("Sale end date must be after the start date")
        return self


class SaleSizeSettings(BaseModel):
    size_stock_id: UUID
    size: str
    stock: int
    sale_price: Optional[Decimal] = None
    # Price for this size while the sale is live (size sale, colour sale or regular).
    effective_price: Decimal


class SaleVariationSettings(BaseModel):
    id: UUID
    title: str
    type: str
    color_hex: Optional[str] = None
    is_active: bool
    regular_price: Decimal
    # Colour-level sale price set in the product editor, if any.
    colour_sale_price: Optional[Decimal] = None
    sizes: List[SaleSizeSettings] = []


class LegacySizeSettings(BaseModel):
    """A size of a single product (legacy variant row)."""

    variant_id: UUID
    size: Optional[str] = None
    color: Optional[str] = None
    stock: int
    regular_price: Decimal
    sale_price: Optional[Decimal] = None
    # Price for this size while the sale is live.
    effective_price: Decimal


class ProductSaleChange(BaseModel):
    id: UUID
    changed_at: datetime
    changed_by_user_id: Optional[UUID] = None
    actor_role: Optional[str] = None
    old_values: Dict[str, Any] = {}
    new_values: Dict[str, Any] = {}


class ProductSaleSettingsResponse(BaseModel):
    product_id: UUID
    currency: str
    product_type: str
    base_price: Decimal
    compare_at_price: Optional[Decimal] = None
    sale_enabled: bool
    sale_type: str
    sale_starts_at: Optional[datetime] = None
    sale_ends_at: Optional[datetime] = None
    sale_active: bool
    variations: List[SaleVariationSettings] = []
    # Sizes of a single product (no variations); empty for variable products.
    legacy_sizes: List[LegacySizeSettings] = []
    recent_changes: List[ProductSaleChange] = []
