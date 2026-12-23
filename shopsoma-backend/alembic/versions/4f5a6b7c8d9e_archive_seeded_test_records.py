"""Archive records left behind by the HTTP test fixtures

Revision ID: 4f5a6b7c8d9e
Revises: 3e4f5a6b7c8d
Create Date: 2026-12-23 13:00:00.000000

The fixture endpoints restricted in #346 left placeholder products and one
placeholder vendor account behind. Products are archived, exactly like a
product deleted in the app, and the account and its store are switched off.
Nothing is erased.

Products are matched on every value the fixture writes, plus having no
category, images, sizes, variations or orders, so a real listing cannot match.
Data-only: the downgrade does not bring the placeholders back.
"""

import json

import sqlalchemy as sa
from alembic import op


revision = "4f5a6b7c8d9e"
down_revision = "3e4f5a6b7c8d"
branch_labels = None
depends_on = None


SEEDED_PRODUCTS = """
    SELECT p.id FROM products p
     WHERE p.title = 'Test Product'
       AND p.description = 'Test description'
       AND p.base_price = 1000
       AND p.category_id IS NULL
       AND p.status <> 'ARCHIVED'
       AND NOT EXISTS (SELECT 1 FROM product_images i WHERE i.product_id = p.id)
       AND NOT EXISTS (SELECT 1 FROM product_variants pv WHERE pv.product_id = p.id)
       AND NOT EXISTS (SELECT 1 FROM variations v WHERE v.product_id = p.id)
       AND NOT EXISTS (SELECT 1 FROM order_items oi WHERE oi.product_id = p.id)
"""

# The fixture account is only switched off while it is still an empty shell.
SEEDED_VENDORS = """
    SELECT v.id, v.user_id FROM vendors v
      JOIN users u ON u.id = v.user_id
     WHERE u.email = 'test@shopsoma.com'
       AND u.full_name = 'Test Vendor'
       AND v.business_name = 'Test Business'
       AND NOT EXISTS (SELECT 1 FROM products p WHERE p.vendor_id = v.id)
"""


def archive_seeded_records(bind) -> tuple[int, int]:
    """Archive fixture products and disable the fixture vendor; returns both counts."""
    product_ids = [str(row.id) for row in bind.execute(sa.text(SEEDED_PRODUCTS))]
    if product_ids:
        # Product rows are guarded by the stock/payment coordinator trigger, so
        # they must be claimed in this transaction before they are updated.
        keys = [{"subject_kind": "product", "subject_id": pid} for pid in product_ids]
        bind.execute(
            sa.text("SELECT coordinate_stock_payment_write(CAST(:keys AS jsonb))"),
            {"keys": json.dumps(keys)},
        )
        bind.execute(
            sa.text(
                "UPDATE products SET status = 'ARCHIVED', is_featured = false, updated_at = NOW() "
                "WHERE id = ANY(CAST(:ids AS uuid[]))"
            ),
            {"ids": product_ids},
        )

    vendors = bind.execute(sa.text(SEEDED_VENDORS)).all()
    for vendor in vendors:
        bind.execute(
            sa.text("UPDATE vendors SET approved = false, store_active = false, updated_at = NOW() WHERE id = :id"),
            {"id": vendor.id},
        )
        bind.execute(
            sa.text("UPDATE users SET is_active = false, updated_at = NOW() WHERE id = :id"),
            {"id": vendor.user_id},
        )
    return len(product_ids), len(vendors)


def upgrade() -> None:
    archive_seeded_records(op.get_bind())


def downgrade() -> None:
    # One-way data cleanup; the placeholders are not restored.
    pass
