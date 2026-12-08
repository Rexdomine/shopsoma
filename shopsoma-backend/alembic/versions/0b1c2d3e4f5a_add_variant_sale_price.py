"""Per-size sale price on legacy product variants (SOMA-34 follow-up)

Revision ID: 0b1c2d3e4f5a
Revises: f8a9b0c1d2e3
Create Date: 2026-12-08 12:00:00.000000

Most live single products store their sizes as ``product_variants`` rows
rather than variations/size stocks. This adds an optional ``sale_price`` to
those rows so a single size can be put on sale.

Additive and online-safe: one nullable column, no backfill, idempotent.
"""

from alembic import op


revision = "0b1c2d3e4f5a"
down_revision = "f8a9b0c1d2e3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE product_variants ADD COLUMN IF NOT EXISTS sale_price NUMERIC(10, 2);"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE product_variants DROP COLUMN IF EXISTS sale_price;")
