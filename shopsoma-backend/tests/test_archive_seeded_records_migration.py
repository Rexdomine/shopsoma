"""Data migration 4f5a6b7c8d9e: fixture leftovers are archived, real listings are not."""

from decimal import Decimal
import importlib.util
from pathlib import Path
import uuid

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.product import ModerationStatus, Product, ProductStatus, ProductVariant
from app.models.user import User, UserRole
from app.models.vendor import KYCStatus, Vendor

_PATH = Path(__file__).resolve().parents[1] / "alembic" / "versions" / "4f5a6b7c8d9e_archive_seeded_test_records.py"
_spec = importlib.util.spec_from_file_location("archive_seeded_records_migration", _PATH)
migration = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(migration)


def _product(vendor_id, **overrides):
    values = {
        "id": uuid.uuid4(), "vendor_id": vendor_id, "title": "Test Product",
        "description": "Test description", "base_price": Decimal("1000"), "is_featured": True,
        "status": ProductStatus.ACTIVE, "moderation_status": ModerationStatus.APPROVED,
    }
    return Product(**{**values, **overrides})


async def _run(db_session: AsyncSession):
    connection = await db_session.connection()
    counts = await connection.run_sync(migration.archive_seeded_records)
    await db_session.commit()
    return counts


async def _seeded_vendor(db_session: AsyncSession):
    user = User(
        id=uuid.uuid4(), email="test@shopsoma.com", full_name="Test Vendor", hashed_password="x",
        role=UserRole.VENDOR, email_verified=True, is_active=True,
    )
    db_session.add(user)
    await db_session.flush()
    vendor = Vendor(
        id=uuid.uuid4(), user_id=user.id, business_name="Test Business",
        kyc_status=KYCStatus.APPROVED, approved=True, store_active=True,
    )
    db_session.add(vendor)
    await db_session.flush()
    return user, vendor


@pytest.mark.asyncio
async def test_only_fixture_records_are_archived(db_session: AsyncSession, vendor_user):
    vendor_id = vendor_user["vendor"].id
    active = _product(vendor_id)
    inactive = _product(vendor_id, status=ProductStatus.INACTIVE)
    renamed = _product(vendor_id, title="Bamboo Cuff")
    repriced = _product(vendor_id, base_price=Decimal("45000"))
    with_sizes = _product(vendor_id)
    db_session.add_all([active, inactive, renamed, repriced, with_sizes])
    await db_session.flush()
    db_session.add(ProductVariant(
        id=uuid.uuid4(), product_id=with_sizes.id, size="M", color="Black",
        price=Decimal("1000"), stock=1, is_available=True,
    ))
    user, vendor = await _seeded_vendor(db_session)
    await db_session.commit()

    assert await _run(db_session) == (2, 1)

    rows = (active, inactive, renamed, repriced, with_sizes, user, vendor, vendor_user["vendor"])
    for row in rows:
        await db_session.refresh(row)
    assert {active.status, inactive.status} == {ProductStatus.ARCHIVED}
    assert active.is_featured is False
    assert {renamed.status, repriced.status, with_sizes.status} == {ProductStatus.ACTIVE}
    assert (user.is_active, vendor.approved, vendor.store_active) == (False, False, False)
    # Same business name, different account: untouched.
    assert vendor_user["vendor"].approved is True

    # Running again finds no more products.
    assert (await _run(db_session))[0] == 0


@pytest.mark.asyncio
async def test_fixture_account_with_products_is_left_alone(db_session: AsyncSession):
    user, vendor = await _seeded_vendor(db_session)
    db_session.add(_product(vendor.id, title="Real item"))
    await db_session.commit()

    assert await _run(db_session) == (0, 0)

    await db_session.refresh(user)
    assert user.is_active is True
