"""Data migration 1c2d3e4f5a6b: USD-priced products become NGN at the admin rate."""

from decimal import Decimal
import importlib.util
from pathlib import Path
import uuid

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.product import (
    ModerationStatus,
    Product,
    ProductStatus,
    ProductType,
    ProductVariant,
    SizeEnum,
    SizeStock,
    Variation,
)
from app.models.setting import Setting

_PATH = Path(__file__).resolve().parents[1] / "alembic" / "versions" / "1c2d3e4f5a6b_convert_usd_products_to_ngn.py"
_spec = importlib.util.spec_from_file_location("convert_usd_products_migration", _PATH)
migration = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(migration)


def _product(vendor_id, *, currency, base, compare=None, product_type=ProductType.SINGLE):
    return Product(
        id=uuid.uuid4(), vendor_id=vendor_id, title=f"{currency} item", base_price=Decimal(base),
        compare_at_price=Decimal(compare) if compare else None, currency=currency, total_stock=5,
        product_type=product_type, status=ProductStatus.ACTIVE, moderation_status=ModerationStatus.APPROVED,
    )


async def _convert(db_session: AsyncSession):
    connection = await db_session.connection()
    rate = await connection.run_sync(migration.convert_usd_products)
    await db_session.commit()
    return rate


@pytest.mark.asyncio
async def test_usd_products_convert_to_ngn_at_admin_rate(db_session: AsyncSession, vendor_user):
    vendor_id = vendor_user["vendor"].id
    db_session.add(Setting(key="exchange_rate_usd_to_ngn", value="1400.0"))
    single = _product(vendor_id, currency="USD", base="60.00", compare="72.00")
    variable = _product(vendor_id, currency="USD", base="100.00", product_type=ProductType.VARIABLE)
    naira = _product(vendor_id, currency="NGN", base="55000.00")
    db_session.add_all([single, variable, naira])
    await db_session.flush()
    size_row = ProductVariant(
        id=uuid.uuid4(), product_id=single.id, size="M", color="Black",
        price=Decimal("60.00"), sale_price=Decimal("50.00"), stock=2, is_available=True,
    )
    naira_row = ProductVariant(
        id=uuid.uuid4(), product_id=naira.id, size="M", color="Black",
        price=Decimal("55000.00"), stock=2, is_available=True,
    )
    variation = Variation(
        id=uuid.uuid4(), product_id=variable.id, title="Emerald", type="color", color_hex="#0B6E4F",
        price=Decimal("110.00"), sale_price=Decimal("90.00"), inherits_price=False,
        inherits_sale_price=False, images=[], is_active=True,
    )
    db_session.add_all([size_row, naira_row, variation])
    await db_session.flush()
    size_stock = SizeStock(
        id=uuid.uuid4(), variation_id=variation.id, size=SizeEnum.M, stock=3, sale_price=Decimal("80.00")
    )
    db_session.add(size_stock)
    await db_session.commit()

    assert await _convert(db_session) == Decimal("1400.0")

    for row in (single, variable, naira, size_row, naira_row, variation, size_stock):
        await db_session.refresh(row)
    assert (single.currency, single.base_price, single.compare_at_price) == ("NGN", Decimal("84000.00"), Decimal("100800.00"))
    assert (size_row.price, size_row.sale_price) == (Decimal("84000.00"), Decimal("70000.00"))
    assert (variable.currency, variable.base_price) == ("NGN", Decimal("140000.00"))
    assert (variation.price, variation.sale_price) == (Decimal("154000.00"), Decimal("126000.00"))
    assert size_stock.sale_price == Decimal("112000.00")
    # NGN products are untouched.
    assert (naira.base_price, naira_row.price) == (Decimal("55000.00"), Decimal("55000.00"))

    # Running again converts nothing further.
    await _convert(db_session)
    await db_session.refresh(single)
    assert single.base_price == Decimal("84000.00")


@pytest.mark.asyncio
async def test_no_conversion_without_a_valid_rate(db_session: AsyncSession, vendor_user):
    product = _product(vendor_user["vendor"].id, currency="USD", base="60.00")
    db_session.add(product)
    await db_session.commit()

    assert await _convert(db_session) is None

    await db_session.refresh(product)
    assert (product.currency, product.base_price) == ("USD", Decimal("60.00"))
