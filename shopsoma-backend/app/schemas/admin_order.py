"""Admin order schemas with enhanced fields for super user management"""
import re

from datetime import UTC, datetime, date
from decimal import Decimal
from typing import Literal, List, Optional
from uuid import UUID

from pydantic import BaseModel, Field, field_validator, model_validator

from app.models.order import PaymentStatus, FulfillmentStatus
from app.models.vendor_pickup import PickupStatus


_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")


# ============================================================================
# REQUEST SCHEMAS
# ============================================================================

class ManualPaymentRecord(BaseModel):
    """Record a payment taken outside Paystack (e.g. direct bank transfer)."""

    method: Literal["bank_transfer", "card_outside_paystack", "cash", "other"]
    amount: Decimal = Field(..., gt=0)
    reference: str = Field(..., min_length=1, max_length=100)
    note: Optional[str] = Field(None, max_length=500)

    @field_validator("reference")
    @classmethod
    def _reference_not_blank(cls, value: str) -> str:
        cleaned = " ".join(value.split())
        if not cleaned:
            raise ValueError("Reference is required")
        return cleaned


class OrderStatusUpdate(BaseModel):
    """Update order fulfillment status"""
    fulfillment_status: FulfillmentStatus
    admin_notes: Optional[str] = None

    # Pickup window fields (for PICKUP_SCHEDULED status)
    pickup_window_start: Optional[str] = None
    pickup_window_end: Optional[str] = None
    courier_name: Optional[str] = None
    rider_id: Optional[str] = None


class ShippingInfoUpdate(BaseModel):
    """Update shipping information"""
    delivery_provider: Optional[str] = None
    tracking_number: Optional[str] = None
    estimated_delivery_date: Optional[date] = None
    admin_notes: Optional[str] = None


class PickupStatusUpdate(BaseModel):
    """Update pickup status"""
    pickup_status: Optional[PickupStatus] = None
    scheduled_pickup_date: Optional[datetime] = None
    actual_pickup_date: Optional[datetime] = None
    pickup_window_start: Optional[datetime] = None
    pickup_window_end: Optional[datetime] = None
    logistics_partner: Optional[str] = None
    courier_name: Optional[str] = None
    rider_id: Optional[str] = None
    tracking_number: Optional[str] = None
    qc_notes: Optional[str] = None
    admin_notes: Optional[str] = None


class BulkStatusUpdate(BaseModel):
    """Bulk update order statuses"""
    order_ids: List[UUID] = Field(..., min_length=1)
    fulfillment_status: FulfillmentStatus
    admin_notes: Optional[str] = None


class RefundRequest(BaseModel):
    """Process order refund"""
    reason: str = Field(..., min_length=10, max_length=500)
    refund_amount: Optional[Decimal] = Field(None, gt=0)
    refund_type: str = Field(default="full", pattern="^(full|partial)$")
    admin_notes: Optional[str] = None

    @field_validator('refund_amount')
    @classmethod
    def validate_refund_amount(cls, v, info):
        if info.data.get('refund_type') == 'partial' and v is None:
            raise ValueError('Refund amount is required for partial refunds')
        return v


class CancelOrderRequest(BaseModel):
    """Cancel order"""
    cancellation_reason: str = Field(..., min_length=10, max_length=500)
    refund: bool = Field(default=True, description="Whether to process refund")
    admin_notes: Optional[str] = None


# ============================================================================
# RESPONSE SCHEMAS
# ============================================================================

class CustomerInfo(BaseModel):
    """Customer information for admin view"""
    id: UUID
    first_name: Optional[str]
    last_name: Optional[str]
    email: str
    phone: Optional[str]

    class Config:
        from_attributes = True


class VendorInfo(BaseModel):
    """Vendor information for admin view"""
    id: UUID
    business_name: str
    contact_email: Optional[str]
    contact_phone: Optional[str]

    class Config:
        from_attributes = True


class AddressInfo(BaseModel):
    """Address information"""
    id: UUID
    full_name: str
    phone: str
    street_address: str
    address_line1: Optional[str] = None
    address_line2: Optional[str] = None
    house_number: Optional[str] = None
    city: str
    state: str
    country: str
    postal_code: str

    class Config:
        from_attributes = True


class PickupInfo(BaseModel):
    """Pickup information"""
    id: UUID
    order_item_id: Optional[UUID] = None
    vendor_id: Optional[UUID] = None
    status: PickupStatus
    ready_for_pickup_at: Optional[datetime] = None
    estimated_production_days: Optional[int] = None
    scheduled_pickup_date: Optional[datetime]
    actual_pickup_date: Optional[datetime]
    pickup_window_start: Optional[datetime]
    pickup_window_end: Optional[datetime]
    logistics_partner: Optional[str]
    courier_name: Optional[str]
    rider_id: Optional[str]
    tracking_number: Optional[str]
    qc_center_arrival_date: Optional[datetime]
    qc_approved_date: Optional[datetime]
    qc_rejected_date: Optional[datetime]
    qc_notes: Optional[str]
    vendor_notes: Optional[str]
    admin_notes: Optional[str]

    class Config:
        from_attributes = True


ReadinessStateValue = Literal[
    "being_prepared", "ready_for_pickup", "pickup_scheduled", "picked_up", "cancelled"
]


class OrderItemDetail(BaseModel):
    """Order item with vendor information"""
    id: UUID
    product_id: UUID
    product_title: str
    product_image_url: Optional[str] = None
    variant_details: Optional[dict]
    unit_price: Decimal
    currency: str
    quantity: int
    subtotal: Decimal
    commission_rate: Decimal
    commission_amount: Decimal
    vendor_payout: Decimal
    fulfillment_status: FulfillmentStatus
    vendor: VendorInfo
    # Made-to-order readiness is tracked per item/vendor, never order-wide.
    made_to_order: bool = False
    ready_for_pickup_at: Optional[datetime] = None
    readiness_state: Optional[ReadinessStateValue] = None
    pickup: Optional[PickupInfo] = None
    # Admin-side production tracking
    order_type: str = "rtw"
    production_duration: Optional[str] = None
    estimated_production_days: Optional[int] = None
    production_start_date: Optional[datetime] = None
    production_due_date: Optional[datetime] = None
    working_days_left: Optional[int] = None
    is_production_overdue: bool = False
    is_production_completed: bool = False

    class Config:
        from_attributes = True


class ReadyPackageInfo(BaseModel):
    """Minimal ready-package metadata for admin shadow-quote selection."""
    id: UUID
    current_version: int
    hub_id: UUID
    ready_at: datetime

    class Config:
        from_attributes = True


DHLSelectionBlocker = Literal[
    "order_cancelled", "package_not_ready", "custody_handed_off", "active_seal_missing",
    "active_intent_missing", "selected_dhl_quote_missing", "active_booking_exists",
    "reconciliation_required", "expired_claim_requires_recovery", "inconsistent_persisted_state",
    "parcel_not_measured",
]


class DHLParcelMeasurement(BaseModel):
    """Measurements of the current package version and DHL billing context."""

    measurement_source: Literal["estimated", "hub_measured"]
    box_preset_code: Optional[str] = None
    weight_kg: Decimal
    length_cm: Decimal
    width_cm: Decimal
    height_cm: Decimal
    volumetric_weight_kg: Decimal
    billable_weight_kg: Decimal
    estimated_contents_weight_kg: Optional[Decimal] = None


class DHLOperationPackage(BaseModel):
    package_id: UUID
    package_version: int
    origin_hub_id: UUID
    package_state: Literal["packing", "sealed", "ready"]
    ready_at: Optional[datetime]
    seal_id: Optional[UUID]
    intent_id: Optional[UUID]
    active_booking_id: Optional[UUID]
    selection_eligible: bool
    selection_blockers: List[DHLSelectionBlocker]
    parcel: Optional[DHLParcelMeasurement] = None


class DHLParcelMeasurementRequest(BaseModel):
    """Hub scale weight and box dimensions for the sealed parcel."""

    box_preset_code: Optional[str] = Field(None, max_length=50)
    weight_kg: Decimal = Field(..., gt=0, le=1000)
    length_cm: Decimal = Field(..., gt=0, le=1000)
    width_cm: Decimal = Field(..., gt=0, le=1000)
    height_cm: Decimal = Field(..., gt=0, le=1000)


class DHLOperationBooking(BaseModel):
    booking_id: UUID
    intent_id: UUID
    package_id: UUID
    package_version: int
    seal_id: UUID
    origin_hub_id: UUID
    created_at: datetime
    classification: Literal["pending", "success", "failure", "unknown"]
    outbound_state: str
    tracking_number: Optional[str]
    label_available: bool
    handoff_recorded_at: Optional[datetime]
    last_tracking_refresh_at: Optional[datetime]
    reconciliation_state: Literal["not_required", "in_progress", "required", "expired_claim_requires_recovery", "resolved", "inconsistent"]
    reconciliation_resolution: Optional[Literal["confirm_success", "confirm_failure"]]
    reconciliation_recorded_at: Optional[datetime]
    pickup_confirmation_number: Optional[str] = None
    pickup_scheduled_for: Optional[datetime] = None
    pickup_requested_at: Optional[datetime] = None


class DHLOperations(BaseModel):
    read_at: datetime
    packages: List[DHLOperationPackage]
    bookings: List[DHLOperationBooking]


class OrderListItem(BaseModel):
    """Order in list view"""
    id: UUID
    order_number: str
    customer: CustomerInfo
    total_amount: Decimal
    currency: str
    payment_status: PaymentStatus
    fulfillment_status: FulfillmentStatus
    created_at: datetime
    vendor_count: int = 0
    item_count: int = 0

    class Config:
        from_attributes = True


class OrderDetail(BaseModel):
    """Complete order detail for admin"""
    id: UUID
    order_number: str
    customer: CustomerInfo

    # Address Information
    shipping_address: Optional[AddressInfo]
    billing_address: Optional[AddressInfo]

    # Pricing
    currency: str
    subtotal: Decimal
    shipping_cost: Decimal
    tax_amount: Decimal
    discount_amount: Decimal
    promo_code: Optional[str] = None
    total_amount: Decimal

    # Status
    payment_status: PaymentStatus
    fulfillment_status: FulfillmentStatus

    # Delivery
    delivery_provider: Optional[str]
    tracking_number: Optional[str]
    estimated_delivery_date: Optional[date]
    delivered_at: Optional[datetime]

    # Notes
    customer_notes: Optional[str]
    admin_notes: Optional[str]

    # Timestamps
    created_at: datetime
    updated_at: datetime
    confirmed_at: Optional[datetime]
    cancelled_at: Optional[datetime]
    cancellation_reason: Optional[str]

    # Items and Pickups
    items: List[OrderItemDetail]
    pickups: List[PickupInfo]
    ready_packages: List[ReadyPackageInfo] = Field(default_factory=list)
    dhl_operations: DHLOperations

    class Config:
        from_attributes = True


class OrderStats(BaseModel):
    """Order statistics for admin dashboard"""
    total_orders: int
    total_revenue: Decimal
    pending_orders: int
    processing_orders: int
    shipped_orders: int
    delivered_orders: int
    cancelled_orders: int
    pending_payment: int
    failed_payment: int
    average_order_value: Decimal
    orders_today: int
    revenue_today: Decimal


class ShadowQuoteResult(BaseModel):
    """Redacted operator-safe shadow quote evidence summary (no credentials, no raw payload)."""
    order_id: UUID
    shadow_quote_id: UUID
    result_kind: str = Field(..., pattern="^(success|no_service|failed)$")
    environment: str
    adapter_version: str
    provider: str = "dhl"
    offers_count: int = 0
    offers_redacted: List[dict] = Field(default_factory=list)
    gate_status: dict = Field(default_factory=dict)
    quoted_at: datetime
    note: Optional[str] = None

    class Config:
        from_attributes = True

class DHLBookingRequest(BaseModel):
    intent_id: UUID
    package_id: UUID
    package_version: int = Field(..., ge=1)
    seal_id: UUID
    idempotency_key: str = Field(..., min_length=1, max_length=200)


class DHLBookingResult(BaseModel):
    booking_id: UUID
    order_id: UUID
    intent_id: UUID
    result_kind: str = Field(..., pattern="^(booked|failure|unknown|pending)$")
    outbound_state: str
    provider_reference: Optional[str] = None
    tracking_number: Optional[str] = None
    label_media_type: Optional[str] = None
    label_sha256: Optional[str] = None
    booked_at: Optional[datetime] = None
    note: Optional[str] = None
    replayed: bool = False

    class Config:
        from_attributes = True


class DHLBookingReconciliationRequest(BaseModel):
    resolution: str = Field(..., pattern="^(confirm_failure|confirm_success)$")
    provider_reference: Optional[str] = Field(None, min_length=1, max_length=120)
    tracking_number: Optional[str] = Field(None, min_length=1, max_length=120)
    label_media_type: Optional[str] = Field(None, min_length=1, max_length=80)
    label_content_base64: Optional[str] = Field(None, min_length=1)
    provider_absence_evidence_ref: Optional[str] = Field(None, min_length=1, max_length=200)
    provider_absence_evidence_sha256: Optional[str] = Field(None, min_length=64, max_length=64)

    @field_validator(
        'provider_reference',
        'tracking_number',
        'label_media_type',
        'label_content_base64',
        'provider_absence_evidence_ref',
        'provider_absence_evidence_sha256',
    )
    @classmethod
    def validate_optional_text(cls, value: Optional[str]):
        if value is None:
            return None
        normalized = value.strip()
        if not normalized:
            raise ValueError('optional reconciliation fields must not be blank')
        return normalized

    @field_validator('provider_absence_evidence_ref')
    @classmethod
    def validate_provider_absence_evidence_ref(cls, value: Optional[str]):
        if value is None:
            return None
        if '://' in value or value.startswith('/') or '..' in value:
            raise ValueError('provider_absence_evidence_ref must be a private reference path, not a URL or absolute path')
        return value

    @field_validator('provider_absence_evidence_sha256')
    @classmethod
    def validate_provider_absence_evidence_sha256(cls, value: Optional[str]):
        if value is None:
            return None
        normalized = value.lower()
        if _SHA256_HEX_RE.fullmatch(normalized) is None:
            raise ValueError('provider_absence_evidence_sha256 must be a lowercase SHA-256 hex digest')
        return normalized

    @model_validator(mode='after')
    def validate_resolution_requirements(self):
        if self.resolution == 'confirm_success':
            if (
                self.provider_reference is None
                or self.tracking_number is None
                or self.label_media_type is None
                or self.label_content_base64 is None
            ):
                raise ValueError(
                    'provider_reference, tracking_number, label_media_type, and label_content_base64 are required for confirm_success'
                )
            if (
                self.provider_absence_evidence_ref is not None
                or self.provider_absence_evidence_sha256 is not None
            ):
                raise ValueError(
                    'confirm_success must not include provider_absence_evidence_ref or provider_absence_evidence_sha256'
                )
        else:
            if (
                self.provider_absence_evidence_ref is None
                or self.provider_absence_evidence_sha256 is None
            ):
                raise ValueError(
                    'provider_absence_evidence_ref and provider_absence_evidence_sha256 are required for confirm_failure'
                )
            if (
                self.provider_reference is not None
                or self.tracking_number is not None
                or self.label_media_type is not None
                or self.label_content_base64 is not None
            ):
                raise ValueError(
                    'confirm_failure must not include provider_reference, tracking_number, label_media_type, or label_content_base64'
                )
        return self


class DHLHandoffRequest(BaseModel):
    occurred_at: datetime
    idempotency_key: str = Field(..., min_length=1, max_length=200)
    counterparty: str = Field(..., min_length=1, max_length=120)
    evidence_ref: str = Field(..., min_length=1, max_length=200)
    evidence_sha256: str = Field(..., min_length=64, max_length=64)

    @field_validator('occurred_at')
    @classmethod
    def validate_occurred_at(cls, value: datetime) -> datetime:
        if value.utcoffset() is None:
            raise ValueError('occurred_at must be timezone-aware')
        return value.astimezone(UTC)

    @field_validator('counterparty')
    @classmethod
    def validate_counterparty(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError('counterparty must not be empty')
        return normalized

    @field_validator('evidence_ref')
    @classmethod
    def validate_evidence_ref(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError('evidence_ref must not be empty')
        if '://' in normalized or normalized.startswith('/') or '..' in normalized:
            raise ValueError('evidence_ref must be a private reference path, not a URL or absolute path')
        return normalized

    @field_validator('evidence_sha256')
    @classmethod
    def validate_evidence_sha256(cls, value: str) -> str:
        normalized = value.strip().lower()
        if _SHA256_HEX_RE.fullmatch(normalized) is None:
            raise ValueError('evidence_sha256 must be a lowercase SHA-256 hex digest')
        return normalized


class DHLHandoffResult(BaseModel):
    booking_id: UUID
    outbound_state: str
    occurred_at: datetime
    custody_event_id: UUID

    class Config:
        from_attributes = True


class DHLTrackingRefreshRequest(BaseModel):
    booking_id: UUID
    idempotency_key: str = Field(..., min_length=1, max_length=200)


class DHLTrackingRefreshResult(BaseModel):
    booking_id: UUID
    tracking_number: str
    outbound_state: str
    customer_status: str
    observations_recorded: int
    refreshed_at: datetime

    class Config:
        from_attributes = True


class DHLPickupRequest(BaseModel):
    planned_pickup_at: Optional[datetime] = None
    close_time: str = Field(default="18:00", min_length=4, max_length=5)
    location: str = Field(default="reception", min_length=1, max_length=80)
    special_instruction: str = Field(
        default="Collect ready parcel from ShopSoma Hub reception",
        min_length=1,
        max_length=75,
    )


class DHLPickupResult(BaseModel):
    booking_id: UUID
    order_id: UUID
    tracking_number: str
    pickup_confirmation_number: str
    pickup_scheduled_for: datetime
    pickup_requested_at: datetime
    replayed: bool = False

    class Config:
        from_attributes = True


class PaginatedOrders(BaseModel):
    """Paginated order list response"""
    orders: List[OrderListItem]
    total: int
    page: int
    page_size: int
    total_pages: int
