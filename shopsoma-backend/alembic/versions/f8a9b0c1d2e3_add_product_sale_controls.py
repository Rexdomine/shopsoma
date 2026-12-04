"""Product sale controls and size-level sale prices (SOMA-34)

Revision ID: f8a9b0c1d2e3
Revises: e7f8a9b0c1d2
Create Date: 2026-12-03 18:00:00.000000

Adds sale controls to ``products`` (``sale_enabled``, ``sale_type``,
``sale_starts_at``, ``sale_ends_at``) and an optional ``sale_price`` to
``size_stocks`` so a single size of a colour can be put on sale.

Additive and online-safe: new columns are nullable or use constant defaults
(no table rewrite on PostgreSQL 11+). Existing products default to
``sale_enabled = true`` and ``sale_type = 'sale'`` with no window, so every
existing compare-at / variation sale price keeps behaving exactly as before.
No backfill is required. Every statement is idempotent.
"""

from alembic import op


revision = "f8a9b0c1d2e3"
down_revision = "e7f8a9b0c1d2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE products
        ADD COLUMN IF NOT EXISTS sale_enabled BOOLEAN NOT NULL DEFAULT true,
        ADD COLUMN IF NOT EXISTS sale_type VARCHAR(20) NOT NULL DEFAULT 'sale',
        ADD COLUMN IF NOT EXISTS sale_starts_at TIMESTAMP WITH TIME ZONE,
        ADD COLUMN IF NOT EXISTS sale_ends_at TIMESTAMP WITH TIME ZONE;
        """
    )
    op.execute(
        """
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint WHERE conname = 'ck_products_sale_type'
            ) THEN
                ALTER TABLE products
                ADD CONSTRAINT ck_products_sale_type
                CHECK (sale_type IN ('sale', 'clearance')) NOT VALID;
                ALTER TABLE products VALIDATE CONSTRAINT ck_products_sale_type;
            END IF;
        END
        $$;
        """
    )
    op.execute(
        """
        ALTER TABLE size_stocks
        ADD COLUMN IF NOT EXISTS sale_price NUMERIC(10, 2);
        """
    )


def downgrade() -> None:
    op.execute("ALTER TABLE size_stocks DROP COLUMN IF EXISTS sale_price;")
    op.execute("ALTER TABLE products DROP CONSTRAINT IF EXISTS ck_products_sale_type;")
    op.execute(
        """
        ALTER TABLE products
        DROP COLUMN IF EXISTS sale_ends_at,
        DROP COLUMN IF EXISTS sale_starts_at,
        DROP COLUMN IF EXISTS sale_type,
        DROP COLUMN IF EXISTS sale_enabled;
        """
    )
