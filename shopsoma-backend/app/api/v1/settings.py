"""Settings API endpoints"""
import json
import logging
import os
import shutil
import subprocess
import tempfile
import time
from typing import List

from pydantic import BaseModel, EmailStr, Field
from datetime import datetime, timezone
from urllib.parse import urlparse

import anyio
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select, text
from sqlalchemy import update as sqlalchemy_update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.models.setting import Setting
from app.models.app_setting import AppSetting
from app.models.user import User
from app.models.vendor import Vendor
from app.schemas.setting import (
    SettingResponse,
    SettingUpdate,
    ExchangeRateUpdate,
    ExchangeRateResponse
)
from app.schemas.app_setting import (
    ShippingProviderSettings,
    ShippingProviderSettingsUpdate,
    AppSettingResponse,
    PayoutHoldSettings,
    PayoutHoldSettingsUpdate,
    CommissionSettings,
    CommissionSettingsUpdate,
    FeaturedRotationSettings,
    FeaturedRotationSettingsUpdate,
    DatabaseSyncResponse,
    CommerceFeatures,
    CommerceFeaturesUpdate,
    ComingSoonSettings,
    ComingSoonSettingsUpdate,
)
from app.api.dependencies import require_admin
from app.services.commission import COMMISSION_SETTING_KEY, DEFAULT_COMMISSION_RATE, normalize_commission_rate

from app.services.commerce_features import get_commerce_features
from app.schemas.app_setting import CheckoutHoldSettings, CheckoutHoldSettingsUpdate
from app.services.checkout.hold_settings import get_checkout_hold_settings, save_checkout_hold_settings
from app.schemas.email_delivery import EmailDeliveryLookupResponse
from app.services.email_delivery_lookup import MAX_LOOKUP_DAYS, DEFAULT_LOOKUP_DAYS, lookup_email_delivery, mask_email
from app.services.email_service import EmailProviderError, EmailProviderUnavailable

from app.services.shipping.provider_settings import (
    _dhl_env_ready,
    shipping_provider_settings,
)
from app.services.shipping.box_presets import (
    ShippingBoxPreset,
    ShippingBoxPresetList,
    load_box_presets,
    save_box_presets,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/settings", tags=["settings"])

LOCAL_DB_HOSTS = {"localhost", "127.0.0.1", "host.docker.internal"}


def _normalize_sync_db_url(url: str) -> str:
    if url.startswith("postgresql+asyncpg://"):
        return url.replace("postgresql+asyncpg://", "postgresql://", 1)
    return url


def _is_local_database(url: str) -> bool:
    parsed = urlparse(url)
    return (parsed.hostname or "").lower() in LOCAL_DB_HOSTS


def _run_db_sync(source_url: str, target_url: str) -> None:
    if not shutil.which("pg_dump"):
        raise RuntimeError("pg_dump is not available on PATH")
    if not shutil.which("pg_restore"):
        raise RuntimeError("pg_restore is not available on PATH")

    temp_file = tempfile.NamedTemporaryFile(suffix=".dump", delete=False)
    temp_path = temp_file.name
    temp_file.close()

    try:
        subprocess.run(
            [
                "pg_dump",
                "--format=custom",
                "--no-owner",
                "--no-privileges",
                "--file",
                temp_path,
                source_url,
            ],
            check=True,
            env=os.environ.copy(),
        )
        subprocess.run(
            [
                "pg_restore",
                "--clean",
                "--if-exists",
                "--no-owner",
                "--no-privileges",
                "--dbname",
                target_url,
                temp_path,
            ],
            check=True,
            env=os.environ.copy(),
        )
    finally:
        if os.path.exists(temp_path):
            os.remove(temp_path)


@router.get("/public/exchange-rate", response_model=ExchangeRateResponse)
async def get_public_exchange_rate(db: AsyncSession = Depends(get_db)):
    """
    Get current exchange rate (public endpoint)

    This endpoint is accessible without authentication for frontend initialization.
    """
    result = await db.execute(
        select(Setting).where(Setting.key == "exchange_rate_usd_to_ngn")
    )
    setting = result.scalar_one_or_none()

    if not setting:
        # Return default if not found
        return ExchangeRateResponse(
            rate=833.0,
            updated_at=None
        )

    try:
        rate = float(setting.value)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Invalid exchange rate format in database"
        )

    return ExchangeRateResponse(
        rate=rate,
        updated_at=setting.updated_at
    )


@router.get("/admin", response_model=List[SettingResponse])
async def get_all_settings(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_admin)
):
    """
    Get all settings (admin only)

    Requires admin authentication.
    """
    result = await db.execute(select(Setting).order_by(Setting.key))
    settings = result.scalars().all()

    return [
        SettingResponse(
            id=str(setting.id),
            key=setting.key,
            value=setting.value,
            description=setting.description,
            created_at=setting.created_at,
            updated_at=setting.updated_at
        )
        for setting in settings
    ]


@router.patch("/admin/exchange-rate", response_model=ExchangeRateResponse)
async def update_exchange_rate(
    update_data: ExchangeRateUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_admin)
):
    """
    Update exchange rate (admin only)

    Updates the USD to NGN exchange rate.
    Requires admin authentication.
    """
    result = await db.execute(
        select(Setting).where(Setting.key == "exchange_rate_usd_to_ngn")
    )
    setting = result.scalar_one_or_none()

    if not setting:
        # Create if doesn't exist
        setting = Setting(
            key="exchange_rate_usd_to_ngn",
            value=str(update_data.rate),
            description="Exchange rate from USD to NGN (1 USD = X NGN)"
        )
        db.add(setting)
    else:
        setting.value = str(update_data.rate)

    await db.commit()
    await db.refresh(setting)

    return ExchangeRateResponse(
        rate=update_data.rate,
        updated_at=setting.updated_at
    )


@router.patch("/admin/{key}", response_model=SettingResponse)
async def update_setting(
    key: str,
    update_data: SettingUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_admin)
):
    """
    Update a setting by key (admin only)

    Generic endpoint for updating any setting.
    Requires admin authentication.
    """
    result = await db.execute(
        select(Setting).where(Setting.key == key)
    )
    setting = result.scalar_one_or_none()

    if not setting:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Setting with key '{key}' not found"
        )

    setting.value = update_data.value
    await db.commit()
    await db.refresh(setting)

    return SettingResponse(
        id=str(setting.id),
        key=setting.key,
        value=setting.value,
        description=setting.description,
        created_at=setting.created_at,
        updated_at=setting.updated_at
    )


# ============================================================================
# SHIPBUBBLE SETTINGS ENDPOINTS
# ============================================================================

async def get_app_setting_value(db: AsyncSession, key: str, default: str = "") -> str:
    """Helper to get app setting value by key"""
    query = select(AppSetting).where(AppSetting.key == key)
    result = await db.execute(query)
    setting = result.scalar_one_or_none()
    return setting.value if setting else default


async def update_app_setting_value(
    db: AsyncSession, key: str, value: str, *, commit: bool = True
) -> None:
    """Update an app setting, optionally leaving commit ownership to the caller."""
    query = select(AppSetting).where(AppSetting.key == key)
    result = await db.execute(query)
    setting = result.scalar_one_or_none()

    if setting:
        setting.value = value
    else:
        # Create if doesn't exist
        new_setting = AppSetting(
            key=key,
            value=value,
            value_type="boolean" if value in ["true", "false"] else "string"
        )
        db.add(new_setting)

    if commit:
        await db.commit()


@router.get("/shipping-provider", response_model=ShippingProviderSettings)
async def get_shipping_provider_settings(
    db: AsyncSession = Depends(get_db)
):
    """
    Get shipping provider settings (public endpoint)

    Returns the effective provider and secure checkout readiness.
    """
    return await shipping_provider_settings(db)


@router.get("/public/featured-rotation", response_model=FeaturedRotationSettings)
async def get_featured_rotation_settings(db: AsyncSession = Depends(get_db)):
    """Get featured product rotation interval (public endpoint)."""
    default_minutes = 10
    rotation_str = await get_app_setting_value(
        db,
        "featured_rotation_minutes",
        str(default_minutes),
    )
    if not rotation_str:
        rotation_minutes = default_minutes
    else:
        try:
            rotation_minutes = int(rotation_str)
        except (TypeError, ValueError):
            rotation_minutes = default_minutes

    rotation_minutes = min(max(rotation_minutes, 1), 1440)

    result = await db.execute(
        select(AppSetting).where(AppSetting.key == "featured_rotation_minutes")
    )
    setting = result.scalar_one_or_none()
    updated_at = setting.updated_at if setting else None

    return FeaturedRotationSettings(rotation_minutes=rotation_minutes, updated_at=updated_at)


@router.put("/shipping-provider", response_model=ShippingProviderSettings)
async def update_shipping_provider_settings(
    settings: ShippingProviderSettingsUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_admin)
):
    """
    Update shipping provider settings (Admin only)

    Select one or more ready providers and atomically maintain the settings.
    """
    from app.core.config import settings as app_settings

    effective = await shipping_provider_settings(db)
    dhl_routing_ready = (
        app_settings.DOMESTIC_CHECKOUT_PREREQUISITES_ENABLED
        and app_settings.DOMESTIC_CHECKOUT_COHORT_PERCENTAGE == 100
        and _dhl_env_ready(app_settings)
    )
    if settings.enabled_providers is not None:
        for p in settings.enabled_providers:
            if not effective.readiness.get(p, False):
                raise HTTPException(status_code=409, detail=f"{p} is not available for secure checkout")
            if p == "dhl" and not dhl_routing_ready:
                raise HTTPException(
                    status_code=409,
                    detail="DHL requires full secure-checkout cohort routing before admin selection",
                )
        enabled_list = settings.enabled_providers
        provider_name = settings.provider
    else:
        if not effective.readiness.get(settings.provider, False):
            raise HTTPException(status_code=409, detail=f"{settings.provider} is not available for secure checkout")
        if settings.provider == "dhl" and not dhl_routing_ready:
            raise HTTPException(
                status_code=409,
                detail="DHL requires full secure-checkout cohort routing before admin selection",
            )
        provider_name = settings.provider
        if provider_name == "combined":
            enabled_list = ["dhl", "shipbubble"]
        else:
            enabled_list = [provider_name]

    # A transaction advisory lock also serializes the first write when neither
    # setting row exists. All keys and operator metadata commit together.
    await db.execute(text("SELECT pg_advisory_xact_lock(736401, 1)"))
    for key, value, value_type in (
        ("shipping_provider", provider_name, "string"),
        ("shipping_enabled_providers", json.dumps(enabled_list), "json"),
        ("shipping_use_shipbubble", "true" if "shipbubble" in enabled_list else "false", "boolean"),
    ):
        row = await db.scalar(select(AppSetting).where(AppSetting.key == key))
        if row is None:
            row = AppSetting(key=key, value_type=value_type)
            db.add(row)
        row.value = value
        row.description = f"Shipping provider updated by admin {current_user.id}"
    await db.commit()
    return await shipping_provider_settings(db)


@router.get("/admin/featured-rotation", response_model=FeaturedRotationSettings)
async def get_admin_featured_rotation_settings(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_admin)
):
    """Get featured product rotation interval (Admin only)."""
    _ = current_user
    default_minutes = 10

    result = await db.execute(
        select(AppSetting).where(AppSetting.key == "featured_rotation_minutes")
    )
    setting = result.scalar_one_or_none()

    if setting and setting.value is not None:
        try:
            rotation_minutes = int(setting.value)
        except ValueError:
            rotation_minutes = default_minutes
        updated_at = setting.updated_at
    else:
        rotation_minutes = default_minutes
        updated_at = None

    rotation_minutes = min(max(rotation_minutes, 1), 1440)

    return FeaturedRotationSettings(rotation_minutes=rotation_minutes, updated_at=updated_at)


@router.put("/admin/featured-rotation", response_model=FeaturedRotationSettings)
async def update_admin_featured_rotation_settings(
    payload: FeaturedRotationSettingsUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_admin)
):
    """Update featured product rotation interval (Admin only)."""
    _ = current_user
    await update_app_setting_value(
        db,
        "featured_rotation_minutes",
        str(payload.rotation_minutes),
    )

    result = await db.execute(
        select(AppSetting).where(AppSetting.key == "featured_rotation_minutes")
    )
    setting = result.scalar_one_or_none()
    updated_at = setting.updated_at if setting else None

    logger.info(
        "[Settings] Admin %s updated featured rotation minutes to %s",
        current_user.email,
        payload.rotation_minutes,
    )

    return FeaturedRotationSettings(
        rotation_minutes=payload.rotation_minutes,
        updated_at=updated_at,
    )


@router.get("/app-settings", response_model=List[AppSettingResponse])
async def get_all_app_settings(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_admin)
):
    """
    Get all app settings (Admin only)

    Returns all application configuration settings.
    """
    query = select(AppSetting).order_by(AppSetting.key)
    result = await db.execute(query)
    settings = result.scalars().all()

    return settings


@router.get("/admin/payout-hold", response_model=PayoutHoldSettings)
async def get_payout_hold_settings(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_admin)
):
    """Get payout hold settings (Admin only)."""
    from app.core.config import settings as app_settings

    result = await db.execute(
        select(AppSetting).where(AppSetting.key == "payout_hold_days")
    )
    setting = result.scalar_one_or_none()

    if setting and setting.value is not None:
        try:
            hold_days = int(setting.value)
        except ValueError:
            hold_days = app_settings.PAYOUT_HOLD_DAYS
        updated_at = setting.updated_at
    else:
        hold_days = app_settings.PAYOUT_HOLD_DAYS
        updated_at = None

    hold_days = max(hold_days, 0)

    return PayoutHoldSettings(hold_days=hold_days, updated_at=updated_at)


@router.put("/admin/payout-hold", response_model=PayoutHoldSettings)
async def update_payout_hold_settings(
    payload: PayoutHoldSettingsUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_admin)
):
    """Update payout hold settings (Admin only)."""
    await update_app_setting_value(db, "payout_hold_days", str(payload.hold_days))

    result = await db.execute(
        select(AppSetting).where(AppSetting.key == "payout_hold_days")
    )
    setting = result.scalar_one_or_none()
    updated_at = setting.updated_at if setting else None

    logger.info(f"[Settings] Admin {current_user.email} updated payout hold days to {payload.hold_days}")

    return PayoutHoldSettings(hold_days=payload.hold_days, updated_at=updated_at)


@router.get("/admin/commission", response_model=CommissionSettings)
async def get_commission_settings(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_admin)
):
    """Get default platform commission settings (Admin only)."""
    _ = current_user
    result = await db.execute(
        select(AppSetting).where(AppSetting.key == COMMISSION_SETTING_KEY)
    )
    setting = result.scalar_one_or_none()
    commission_rate = normalize_commission_rate(setting.value if setting else DEFAULT_COMMISSION_RATE)

    return CommissionSettings(
        commission_rate=float(commission_rate),
        updated_at=setting.updated_at if setting else None,
    )


@router.put("/admin/commission", response_model=CommissionSettings)
async def update_commission_settings(
    payload: CommissionSettingsUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_admin)
):
    """
    Update default platform commission settings.

    By default this affects new vendors only. If apply_to_existing_vendors is true,
    existing vendor commission rates are also updated for future order snapshots.
    Historical order items and payouts are not mutated.
    """
    commission_rate = normalize_commission_rate(payload.commission_rate)
    await update_app_setting_value(
        db, COMMISSION_SETTING_KEY, str(commission_rate), commit=False
    )

    if payload.apply_to_existing_vendors:
        await db.execute(
            sqlalchemy_update(Vendor).values(commission_rate=commission_rate)
        )
    await db.commit()

    result = await db.execute(
        select(AppSetting).where(AppSetting.key == COMMISSION_SETTING_KEY)
    )
    setting = result.scalar_one_or_none()

    logger.info(
        "[Settings] Admin %s updated default commission to %s%% (apply_to_existing_vendors=%s)",
        current_user.email,
        commission_rate,
        payload.apply_to_existing_vendors,
    )

    return CommissionSettings(
        commission_rate=float(commission_rate),
        updated_at=setting.updated_at if setting else None,
    )


COMING_SOON_DEFAULT_IMAGE = "/images/hero/campaign/campaign-exterior-desktop.webp"
COMING_SOON_KEYS = {
    "coming_soon_enabled",
    "coming_soon_launch_at",
    "coming_soon_image_url",
}


async def _get_coming_soon_values(db: AsyncSession) -> dict[str, str]:
    """Read all coming-soon settings from one database snapshot."""
    defaults = {
        "coming_soon_enabled": "false",
        "coming_soon_launch_at": "",
        "coming_soon_image_url": COMING_SOON_DEFAULT_IMAGE,
    }
    result = await db.execute(
        select(AppSetting.key, AppSetting.value).where(
            AppSetting.key.in_(COMING_SOON_KEYS)
        )
    )
    stored_values = dict(result.all())
    return {
        key: stored_values.get(key) or default
        for key, default in defaults.items()
    }


def _parse_coming_soon_launch_at(value: str) -> datetime | None:
    if not value:
        return None
    try:
        launch_at = datetime.fromisoformat(value)
    except ValueError:
        return None
    return launch_at if launch_at.tzinfo else launch_at.replace(tzinfo=timezone.utc)


@router.get("/public/coming-soon", response_model=ComingSoonSettings)
async def get_public_coming_soon_settings(
    db: AsyncSession = Depends(get_db),
) -> ComingSoonSettings:
    """Return the effective public coming-soon gate configuration."""
    values = await _get_coming_soon_values(db)
    launch_at = _parse_coming_soon_launch_at(values["coming_soon_launch_at"])
    enabled = values["coming_soon_enabled"].lower() == "true"
    if launch_at and launch_at <= datetime.now(timezone.utc):
        enabled = False
    return ComingSoonSettings(
        enabled=enabled,
        launch_at=launch_at,
        image_url=values["coming_soon_image_url"] or COMING_SOON_DEFAULT_IMAGE,
    )


@router.get("/admin/coming-soon", response_model=ComingSoonSettings)
async def get_admin_coming_soon_settings(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_admin),
) -> ComingSoonSettings:
    """Return the saved coming-soon gate configuration (admin only)."""
    _ = current_user
    values = await _get_coming_soon_values(db)
    return ComingSoonSettings(
        enabled=values["coming_soon_enabled"].lower() == "true",
        launch_at=_parse_coming_soon_launch_at(values["coming_soon_launch_at"]),
        image_url=values["coming_soon_image_url"] or COMING_SOON_DEFAULT_IMAGE,
    )


@router.put("/admin/coming-soon", response_model=ComingSoonSettings)
async def update_admin_coming_soon_settings(
    payload: ComingSoonSettingsUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_admin),
) -> ComingSoonSettings:
    """Update the coming-soon gate and launch countdown (admin only)."""
    default_image = "/images/hero/campaign/campaign-exterior-desktop.webp"
    launch_at = payload.launch_at
    if launch_at and launch_at.tzinfo is None:
        launch_at = launch_at.replace(tzinfo=timezone.utc)
    if launch_at:
        launch_at = launch_at.astimezone(timezone.utc)
    image_url = (payload.image_url or default_image).strip() or default_image
    await update_app_setting_value(db, "coming_soon_enabled", str(payload.enabled).lower(), commit=False)
    await update_app_setting_value(
        db,
        "coming_soon_launch_at",
        launch_at.isoformat() if launch_at else "",
        commit=False,
    )
    await update_app_setting_value(db, "coming_soon_image_url", image_url, commit=False)
    await db.commit()
    logger.info("[Settings] Admin %s updated coming-soon gate enabled=%s launch_at=%s", current_user.email, payload.enabled, launch_at)
    return ComingSoonSettings(
        enabled=payload.enabled,
        launch_at=launch_at,
        image_url=image_url,
    )


@router.post("/admin/db-sync", response_model=DatabaseSyncResponse)
async def sync_render_database(
    current_user: User = Depends(require_admin),
):
    """Sync Render database to local database (Admin only, development environments)."""
    from app.core.config import settings as app_settings

    environment = app_settings.ENVIRONMENT.lower()
    if environment not in {"development", "local"}:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Database sync is only available in local development environments.",
        )

    if not app_settings.RENDER_DATABASE_URL:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="RENDER_DATABASE_URL is not configured.",
        )

    if not _is_local_database(app_settings.DATABASE_URL):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Target database must be a local database.",
        )

    source_url = _normalize_sync_db_url(app_settings.RENDER_DATABASE_URL)
    target_url = _normalize_sync_db_url(app_settings.DATABASE_URL)

    start_time = time.monotonic()
    try:
        await anyio.to_thread.run_sync(_run_db_sync, source_url, target_url)
    except RuntimeError as exc:
        logger.exception("[Settings] Database sync failed: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=str(exc),
        )
    except subprocess.CalledProcessError as exc:
        logger.exception("[Settings] Database sync command failed: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Database sync failed. Check server logs for details.",
        )

    duration = round(time.monotonic() - start_time, 2)
    logger.info(
        "[Settings] Admin %s synced Render DB to local in %ss",
        current_user.email,
        duration,
    )

    return DatabaseSyncResponse(
        status="success",
        message="Render database synced to local database.",
        duration_seconds=duration,
    )


@router.get("/public/commerce-features", response_model=CommerceFeatures)
async def public_commerce_features(db: AsyncSession = Depends(get_db)):
    return await get_commerce_features(db)


@router.put("/admin/commerce-features", response_model=CommerceFeatures)
async def update_commerce_features(
    payload: CommerceFeaturesUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    for key, enabled in payload.model_dump().items():
        await update_app_setting_value(db, key, str(enabled).lower(), commit=False)
    await db.commit()
    return await get_commerce_features(db)


class ShippingBoxPresetsResponse(BaseModel):
    presets: List[ShippingBoxPreset]
    is_default: bool


@router.get("/admin/shipping-boxes", response_model=ShippingBoxPresetsResponse)
async def get_shipping_box_presets(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    """ShopSoma standard box catalogue used to pre-fill hub parcel measurements."""
    presets, is_default = await load_box_presets(db)
    return ShippingBoxPresetsResponse(presets=presets, is_default=is_default)


@router.put("/admin/shipping-boxes", response_model=ShippingBoxPresetsResponse)
async def update_shipping_box_presets(
    payload: ShippingBoxPresetList,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    """Replace the box catalogue. Each box must fit DHL Express piece limits."""
    presets = await save_box_presets(db, payload, actor_id=current_user.id)
    await db.commit()
    return ShippingBoxPresetsResponse(presets=presets, is_default=False)


@router.get("/public/checkout-hold", response_model=CheckoutHoldSettings)
async def get_public_checkout_hold_settings(
    db: AsyncSession = Depends(get_db),
) -> CheckoutHoldSettings:
    """Return effective checkout stock hold timers and modal-close release policy."""
    return await get_checkout_hold_settings(db)


@router.get("/admin/checkout-hold", response_model=CheckoutHoldSettings)
async def get_admin_checkout_hold_settings(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_admin),
) -> CheckoutHoldSettings:
    """Return saved checkout stock hold settings (admin only)."""
    _ = current_user
    return await get_checkout_hold_settings(db)


@router.put("/admin/checkout-hold", response_model=CheckoutHoldSettings)
async def update_admin_checkout_hold_settings(
    payload: CheckoutHoldSettingsUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_admin),
) -> CheckoutHoldSettings:
    """Update checkout stock hold duration and Paystack modal-close policy (admin only)."""
    saved = await save_checkout_hold_settings(db, payload)
    logger.info(
        "[Settings] Admin %s updated checkout hold settings: ttl=%sm grace=%sm release_on_close=%s",
        current_user.email,
        saved.reservation_ttl_minutes,
        saved.authorization_grace_minutes,
        saved.release_on_payment_close,
    )
    return saved


class EmailDeliveryLookupRequest(BaseModel):
    email: EmailStr
    days: int = Field(DEFAULT_LOOKUP_DAYS, ge=1, le=MAX_LOOKUP_DAYS)


# POST (not GET) so the customer's address stays out of URLs and request logs.
@router.post("/admin/email-delivery", response_model=EmailDeliveryLookupResponse)
async def lookup_admin_email_delivery(
    payload: EmailDeliveryLookupRequest,
    current_user: User = Depends(require_admin),
) -> EmailDeliveryLookupResponse:
    """Live, read-only lookup of an address in the email provider's delivery log (admin only)."""
    email = payload.email
    days = payload.days
    logger.info(
        "[Settings] Admin %s looked up email delivery for %s (last %s days)",
        current_user.email,
        mask_email(str(email)),
        days,
    )
    try:
        return await lookup_email_delivery(str(email), days)
    except EmailProviderUnavailable:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="The email provider isn't set up on this server, so delivery records can't be checked here.",
        )
    except EmailProviderError as exc:
        detail = "Couldn't read delivery records from the email provider. Please try again in a few minutes."
        if exc.status_code in (401, 403):
            detail = (
                "The email provider refused the lookup. Its API key may not allow reading logs "
                "from this server, so please check the key's permissions in Brevo."
            )
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=detail)
