"""Convert USD-priced products to NGN at the admin exchange rate

Revision ID: 1c2d3e4f5a6b
Revises: 0b1c2d3e4f5a
Create Date: 2026-12-08 12:45:00.000000

USD checkout is switched off until Stripe is ready, so products saved in USD
(e.g. Gloria & Co's, entered from the USD bulk-upload example) showed dollar
prices to an NGN-only shop. Convert every USD price field to NGN using the
admin setting ``exchange_rate_usd_to_ngn`` and mark the products as NGN.

Data-only and one-way: the downgrade does not restore USD prices. If the rate
setting is missing or not a positive number, nothing is converted.
"""

from decimal import Decimal, InvalidOperation

import sqlalchemy as sa
from alembic import op


revision = "1c2d3e4f5a6b"
down_revision = "0b1c2d3e4f5a"
branch_labels = None
depends_on = None


USD_PRODUCTS = "SELECT id FROM products WHERE currency = 'USD'"

CONVERSIONS = (
    # Child rows first: they are selected through products still marked USD.
    f"""
    UPDATE size_stocks SET sale_price = ROUND(sale_price * :rate, 2)
    WHERE sale_price IS NOT NULL
      AND variation_id IN (SELECT id FROM variations WHERE product_id IN ({USD_PRODUCTS}))
    """,
    f"""
    UPDATE variations
    SET price = ROUND(price * :rate, 2), sale_price = ROUND(sale_price * :rate, 2)
    WHERE product_id IN ({USD_PRODUCTS})
    """,
    f"""
    UPDATE product_variants
    SET price = ROUND(price * :rate, 2), sale_price = ROUND(sale_price * :rate, 2)
    WHERE product_id IN ({USD_PRODUCTS})
    """,
    """
    UPDATE products
    SET base_price = ROUND(base_price * :rate, 2),
        compare_at_price = ROUND(compare_at_price * :rate, 2),
        currency = 'NGN',
        updated_at = NOW()
    WHERE currency = 'USD'
    """,
)


def _usd_to_ngn_rate(bind) -> Decimal | None:
    raw = bind.execute(
        sa.text("SELECT value FROM settings WHERE key = 'exchange_rate_usd_to_ngn'")
    ).scalar()
    try:
        rate = Decimal(str(raw)) if raw is not None else None
    except InvalidOperation:
        return None
    return rate if rate is not None and rate > 0 else None


def convert_usd_products(bind) -> Decimal | None:
    """Convert all USD products on ``bind``; returns the rate used, if any."""
    rate = _usd_to_ngn_rate(bind)
    if rate is None:
        return None
    for statement in CONVERSIONS:
        bind.execute(sa.text(statement), {"rate": rate})
    return rate


def upgrade() -> None:
    convert_usd_products(op.get_bind())


def downgrade() -> None:
    # One-way data conversion; USD prices are not restored.
    pass
