"""Signup cannot self-approve, guest checkout cannot leak, only access tokens sign in."""

from datetime import date
from types import SimpleNamespace
import uuid

from fastapi import HTTPException
import pytest
from sqlalchemy import select

from app.api.dependencies import get_current_user_from_token, get_optional_user
from app.api.v1.auth import email_service
from app.core.security import create_access_token, create_refresh_token
from app.models.user import User, UserRole
from app.models.vendor import Vendor


@pytest.fixture(autouse=True)
def no_emails(monkeypatch):
    async def skip(*args, **kwargs):
        return True

    monkeypatch.setattr(email_service, "send_verification_email", skip)
    monkeypatch.setattr(email_service, "send_welcome_email", skip)


def _claims(user):
    return {"sub": str(user.id), "email": user.email, "role": user.role.value}


def _special_tokens(user):
    claims = _claims(user)
    return {
        "refresh": create_refresh_token(claims),
        "activation": create_access_token({**claims, "purpose": "vendor_activation"}),
        "activation password": create_access_token(
            {**claims, "purpose": "vendor_activation_password"}
        ),
        "other typed": create_access_token({**claims, "type": "magic_link"}),
    }


@pytest.mark.asyncio
async def test_vendor_signup_waits_for_admin_approval(client, db_session):
    credentials = {"email": "new-brand@example.com", "password": "Password123"}
    response = await client.post(
        "/api/v1/auth/signup",
        json={**credentials, "full_name": "New Brand", "role": "vendor"},
    )
    assert response.status_code == 201

    vendor = await db_session.scalar(
        select(Vendor)
        .join(User, Vendor.user_id == User.id)
        .where(User.email == credentials["email"])
    )
    assert vendor.approved is False

    login = await client.post("/api/v1/auth/login", json=credentials)
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
    product = {"title": "Silk Dress", "description": "A dress", "base_price": 1000}
    blocked = await client.post("/api/v1/products", json=product, headers=headers)
    assert blocked.status_code == 403
    assert blocked.json()["detail"]["error_code"] == "VENDOR_NOT_APPROVED"


@pytest.mark.asyncio
async def test_customer_signup_still_works(client):
    response = await client.post(
        "/api/v1/auth/signup",
        json={
            "email": "shopper@example.com",
            "password": "Password123",
            "full_name": "New Shopper",
        },
    )
    assert response.status_code == 201
    assert response.json()["role"] == "customer"


@pytest.mark.asyncio
@pytest.mark.parametrize("is_guest", [False, True])
async def test_guest_checkout_never_returns_an_existing_profile(
    client, db_session, is_guest
):
    db_session.add(
        User(
            id=uuid.uuid4(),
            email="known@example.com",
            full_name="Private Person",
            phone_number="+2348099999999",
            date_of_birth=date(1990, 1, 2),
            gender="female",
            hashed_password=None if is_guest else "x",
            role=UserRole.CUSTOMER,
            is_active=True,
            is_guest_created=is_guest,
        )
    )
    await db_session.commit()

    response = await client.post(
        "/api/v1/auth/guest-checkout",
        json={
            "email": "known@example.com",
            "full_name": "Someone Else",
            "phone_number": "+2348012345678",
        },
    )

    assert response.status_code == 409
    assert response.json() == {"detail": "An account with this email already exists"}


@pytest.mark.asyncio
async def test_guest_checkout_still_creates_new_guests(client):
    response = await client.post(
        "/api/v1/auth/guest-checkout",
        json={
            "email": "guest@example.com",
            "full_name": "New Guest",
            "phone_number": "+2348012345678",
        },
    )
    assert response.status_code == 201
    assert response.json()["is_guest_created"] is True


@pytest.mark.asyncio
async def test_special_purpose_tokens_do_not_sign_in(client, db_session, vendor_user):
    for name, token in _special_tokens(vendor_user["user"]).items():
        response = await client.get(
            "/api/v1/auth/me", headers={"Authorization": f"Bearer {token}"}
        )
        assert response.status_code == 401, name

        # Mixed guest/user endpoints treat them as signed out.
        assert (
            await get_optional_user(SimpleNamespace(credentials=token), db_session)
            is None
        ), name

        # The order WebSocket uses its own entry point.
        with pytest.raises(HTTPException) as error:
            await get_current_user_from_token(token, db_session)
        assert error.value.status_code == 401, name


@pytest.mark.asyncio
async def test_existing_access_tokens_and_refresh_keep_working(
    client, db_session, customer_user
):
    """Customers hold long-lived access tokens issued without any marker."""
    user = customer_user["user"]
    token = customer_user["token"]
    response = await client.get("/api/v1/auth/me", headers=customer_user["headers"])
    assert response.status_code == 200
    assert (
        await get_optional_user(SimpleNamespace(credentials=token), db_session)
    ).id == user.id
    assert (await get_current_user_from_token(token, db_session)).id == user.id

    refreshed = await client.post(
        "/api/v1/auth/refresh",
        json={"refresh_token": create_refresh_token(_claims(user))},
    )
    assert refreshed.status_code == 200
    headers = {"Authorization": f"Bearer {refreshed.json()['access_token']}"}
    assert (await client.get("/api/v1/auth/me", headers=headers)).status_code == 200
