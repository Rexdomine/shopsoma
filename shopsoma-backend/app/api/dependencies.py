"""
API dependencies for authentication and authorization
"""
from typing import Optional
from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from uuid import UUID

from app.core.database import get_db
from app.core.config import settings
from app.core.security import decode_access_token
from app.models.user import User, UserRole
from app.models.vendor import Vendor
from app.schemas.auth import TokenData

# Keep the application's established 403 response for missing credentials.
security = HTTPBearer(auto_error=False)


async def get_current_user_from_token(
    token: str,
    db: AsyncSession
) -> User:
    """
    Get current authenticated user from JWT token string (for WebSocket)

    Args:
        token: JWT token string
        db: Database session

    Returns:
        Current user object

    Raises:
        HTTPException: If token is invalid or user not found
    """
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )

    payload = decode_access_token(token)

    if payload is None:
        raise credentials_exception

    user_id: str = payload.get("sub")
    email: str = payload.get("email")

    if user_id is None or email is None:
        raise credentials_exception

    try:
        user_uuid = UUID(user_id)
    except ValueError:
        raise credentials_exception

    # Fetch user from database
    result = await db.execute(select(User).where(User.id == user_uuid))
    user = result.scalar_one_or_none()

    if user is None:
        raise credentials_exception

    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Inactive user account"
        )

    return user


async def get_current_user(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(security),
    db: AsyncSession = Depends(get_db)
) -> User:
    """
    Get current authenticated user from JWT token

    Args:
        credentials: HTTP Bearer credentials
        db: Database session

    Returns:
        Current user object

    Raises:
        HTTPException: If token is invalid or user not found
    """
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )

    if credentials is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Not authenticated",
        )

    token = credentials.credentials
    payload = decode_access_token(token)

    if payload is None:
        raise credentials_exception

    user_id: str = payload.get("sub")
    email: str = payload.get("email")
    role: str = payload.get("role")

    if user_id is None or email is None:
        raise credentials_exception

    try:
        user_uuid = UUID(user_id)
    except ValueError:
        raise credentials_exception

    # Fetch user from database
    result = await db.execute(select(User).where(User.id == user_uuid))
    user = result.scalar_one_or_none()

    if user is None:
        raise credentials_exception

    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Inactive user account"
        )

    return user


async def get_current_active_user(
    current_user: User = Depends(get_current_user)
) -> User:
    """Get current active user"""
    if not current_user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Inactive user"
        )
    return current_user


async def get_current_customer(
    current_user: User = Depends(get_current_active_user)
) -> User:
    """Require customer role"""
    if current_user.role != UserRole.CUSTOMER:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Customer access required"
        )
    return current_user


async def get_current_vendor(
    current_user: User = Depends(get_current_active_user)
) -> User:
    """Require vendor role"""
    print(f"[get_current_vendor] User ID: {current_user.id}, Email: {current_user.email}, Role: {current_user.role}")

    if current_user.role != UserRole.VENDOR:
        print(f"[get_current_vendor] ERROR: User role is {current_user.role}, not VENDOR")
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "message": "Vendor access required",
                "error_code": "INVALID_ROLE",
                "user_role": current_user.role.value,
                "required_role": "vendor"
            }
        )

    print(f"[get_current_vendor] SUCCESS: User has VENDOR role")
    return current_user


async def get_current_admin(
    current_user: User = Depends(get_current_active_user)
) -> User:
    """Require admin role"""
    if current_user.role != UserRole.ADMIN:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin access required"
        )
    return current_user


# Alias for consistency with naming conventions
require_admin = get_current_admin


def require_http_seed_enabled() -> None:
    """Allow explicitly enabled fixture operations only outside production."""
    if (
        not settings.ENABLE_HTTP_SEED_ENDPOINTS
        or settings.ENVIRONMENT.strip().lower() not in {"development", "test", "staging"}
    ):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")


async def get_optional_user(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(HTTPBearer(auto_error=False)),
    db: AsyncSession = Depends(get_db)
) -> Optional[User]:
    """
    Get current user if authenticated, None otherwise
    Used for endpoints that work for both authenticated and guest users

    Args:
        credentials: Optional HTTP Bearer credentials
        db: Database session

    Returns:
        User object if authenticated, None otherwise
    """
    if credentials is None:
        return None

    try:
        token = credentials.credentials
        payload = decode_access_token(token)

        if payload is None:
            return None

        user_id: str = payload.get("sub")

        if user_id is None:
            return None

        user_uuid = UUID(user_id)

        # Fetch user from database
        result = await db.execute(select(User).where(User.id == user_uuid))
        user = result.scalar_one_or_none()

        if user and user.is_active:
            return user

        return None
    except Exception:
        return None


def require_roles(*allowed_roles: UserRole):
    """
    Dependency factory for requiring specific roles

    Usage:
        @app.get("/vendor/dashboard", dependencies=[Depends(require_roles(UserRole.VENDOR))])

    Args:
        *allowed_roles: Variable number of allowed roles

    Returns:
        Dependency function
    """
    async def role_checker(current_user: User = Depends(get_current_active_user)) -> User:
        if current_user.role not in allowed_roles:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Access denied. Required roles: {', '.join([r.value for r in allowed_roles])}"
            )
        return current_user

    return role_checker


# ==================== VENDOR-SPECIFIC DEPENDENCIES ====================

async def get_vendor_profile(
    current_user: User = Depends(get_current_vendor),
    db: AsyncSession = Depends(get_db)
) -> Vendor:
    """
    Get vendor profile for current authenticated vendor user

    Args:
        current_user: Current authenticated user with vendor role
        db: Database session

    Returns:
        Vendor profile

    Raises:
        HTTPException: If vendor profile not found
    """
    # Enhanced logging for debugging
    print(f"[get_vendor_profile] Looking for vendor with user_id: {current_user.id}")
    print(f"[get_vendor_profile] User email: {current_user.email}, Role: {current_user.role}")

    result = await db.execute(
        select(Vendor).where(Vendor.user_id == current_user.id)
    )
    vendor = result.scalar_one_or_none()

    if vendor is None:
        print(f"[get_vendor_profile] ERROR: No vendor found for user_id {current_user.id}")
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "message": "Vendor profile not found. Please complete vendor registration.",
                "error_code": "VENDOR_PROFILE_NOT_FOUND",
                "user_id": str(current_user.id),
                "user_email": current_user.email
            }
        )

    print(f"[get_vendor_profile] SUCCESS: Found vendor {vendor.business_name} (id: {vendor.id})")
    return vendor


async def get_approved_vendor(
    vendor: Vendor = Depends(get_vendor_profile)
) -> Vendor:
    """
    Ensure vendor is approved for operations

    Args:
        vendor: Vendor profile

    Returns:
        Approved vendor profile

    Raises:
        HTTPException: If vendor not approved
    """
    print(f"[get_approved_vendor] Checking approval for vendor: {vendor.business_name}")
    print(f"[get_approved_vendor] Vendor ID: {vendor.id}, Approved: {vendor.approved}")

    if not vendor.approved:
        print(f"[get_approved_vendor] ERROR: Vendor not approved")
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "message": "Vendor account pending approval. Please wait for admin approval.",
                "error_code": "VENDOR_NOT_APPROVED",
                "vendor_id": str(vendor.id),
                "business_name": vendor.business_name
            }
        )

    print(f"[get_approved_vendor] SUCCESS: Vendor is approved")
    return vendor


async def get_completed_vendor(
    vendor: Vendor = Depends(get_approved_vendor),
) -> Vendor:
    """Require approved vendors to complete onboarding before operations."""
    if vendor.is_onboarding:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "message": "Complete vendor onboarding before using dashboard operations.",
                "error_code": "VENDOR_ONBOARDING_INCOMPLETE",
                "remaining_requirements": [
                    requirement
                    for requirement, complete in (
                        ("brand_info", vendor.brand_info_completed),
                        ("featured_storefront_image", bool(vendor.featured_storefront_image_url)),
                        ("payout_info", vendor.payout_info_completed),
                    )
                    if not complete
                ],
            },
        )
    return vendor

async def get_kyc_submitted_vendor(
    vendor: Vendor = Depends(get_vendor_profile)
) -> Vendor:
    """
    Ensure vendor has submitted KYC documents

    Args:
        vendor: Vendor profile

    Returns:
        Vendor with KYC submitted

    Raises:
        HTTPException: If KYC not submitted
    """
    from app.models.vendor import KYCStatus

    if vendor.kyc_status == KYCStatus.PENDING:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Please submit KYC documents to continue"
        )

    return vendor
