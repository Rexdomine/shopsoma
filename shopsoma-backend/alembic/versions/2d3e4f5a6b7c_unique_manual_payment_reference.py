"""One transfer reference can pay only one order

Revision ID: 2d3e4f5a6b7c
Revises: 1c2d3e4f5a6b
Create Date: 2026-12-14 16:40:00.000000

Mark as paid checks that a transfer reference was not used before, but two
admins entering the same reference at the same moment could both pass that
check. This adds a partial unique index on the recorded reference so the
database lets only one through.

Safe to run online: audit_logs is small, the index is partial (manual payment
rows only), and the upgrade first looks for existing duplicates and stops with
a clear message instead of failing halfway. Checked on Dec 14 2026: staging and
production have no duplicate references. Idempotent.
"""

from alembic import op


revision = "2d3e4f5a6b7c"
down_revision = "1c2d3e4f5a6b"
branch_labels = None
depends_on = None

INDEX = "uq_audit_logs_manual_payment_reference"


def upgrade() -> None:
    op.execute(
        """
        DO $$
        DECLARE duplicates integer;
        BEGIN
            SELECT count(*) INTO duplicates FROM (
                SELECT lower(new_values ->> 'reference')
                  FROM audit_logs
                 WHERE action = 'order_manual_payment_recorded'
                 GROUP BY 1
                HAVING count(*) > 1
            ) AS repeated;
            IF duplicates > 0 THEN
                RAISE EXCEPTION
                    'audit_logs has % manual payment reference(s) used more than once; '
                    'resolve them before adding %', duplicates, 'uq_audit_logs_manual_payment_reference';
            END IF;
        END $$;
        """
    )
    op.execute(
        f"""
        CREATE UNIQUE INDEX IF NOT EXISTS {INDEX}
            ON audit_logs ((lower(new_values ->> 'reference')))
         WHERE action = 'order_manual_payment_recorded';
        """
    )


def downgrade() -> None:
    op.execute(f"DROP INDEX IF EXISTS {INDEX};")
