"""Admins get one delivered email per order

Revision ID: 3e4f5a6b7c8d
Revises: 2d3e4f5a6b7c
Create Date: 2026-12-15 12:30:00.000000

When DHL or ShipBubble report an order delivered, Shopsoma emails the admin
team once. The send is claimed by writing an audit_logs row first, and this
partial unique index lets only one claim per order through, so a webhook and
a tracking sync landing at the same moment cannot both send.

Safe to run online: the index is partial and covers a new action that no
existing row uses, so it starts empty. Idempotent.
"""

from alembic import op


revision = "3e4f5a6b7c8d"
down_revision = "2d3e4f5a6b7c"
branch_labels = None
depends_on = None

INDEX = "uq_audit_logs_admin_delivered_email"


def upgrade() -> None:
    op.execute(
        f"""
        CREATE UNIQUE INDEX IF NOT EXISTS {INDEX}
            ON audit_logs (entity_id)
         WHERE action = 'order_admin_delivered_email_sent';
        """
    )


def downgrade() -> None:
    op.execute(f"DROP INDEX IF EXISTS {INDEX};")
