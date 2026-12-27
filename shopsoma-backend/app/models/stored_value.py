"""Stored value in minor units. A ledger entry always uses its instrument's currency."""

from uuid import uuid4

from sqlalchemy import (
    DDL,
    BigInteger,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Numeric,
    String,
    UniqueConstraint,
    Uuid,
    event,
    func,
    text,
)

from app.core.base import Base


class StoredValue(Base):
    __tablename__ = "stored_values"
    id = Column(Uuid, primary_key=True, default=uuid4)
    owner_id = Column(Uuid, ForeignKey("users.id"), index=True)
    kind = Column(String(12), nullable=False)
    currency = Column(String(3), nullable=False)
    source = Column(String(160), nullable=False, unique=True)
    expires_at = Column(DateTime(timezone=True))
    claimed_at = Column(DateTime(timezone=True))
    __table_args__ = (
        CheckConstraint("owner_id IS NOT NULL OR kind = 'gift'"),
        CheckConstraint(
            "claimed_at IS NULL OR (kind = 'gift' AND owner_id IS NOT NULL)"
        ),
        CheckConstraint("currency IN ('NGN','USD')"),
        CheckConstraint("kind IN ('gift','refund','promotion')"),
        CheckConstraint("(kind = 'promotion') = (expires_at IS NOT NULL)"),
    )


class ValueEntry(Base):
    __tablename__ = "stored_value_entries"
    id = Column(Uuid, primary_key=True, default=uuid4)
    value_id = Column(Uuid, ForeignKey("stored_values.id"), nullable=False)
    operation = Column(String(12), nullable=False)
    key = Column(String(160), nullable=False)
    amount = Column(BigInteger, nullable=False)
    parent_id = Column(Uuid)
    order_id = Column(Uuid, ForeignKey("orders.id"))
    allocation_id = Column(
        Uuid,
        ForeignKey(
            "stored_value_allocations.id",
            use_alter=True,
            name="fk_value_refund_allocation",
        ),
    )
    created_at = Column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    __table_args__ = (
        UniqueConstraint("value_id", "key"),
        UniqueConstraint("id", "value_id"),
        ForeignKeyConstraint(
            ["parent_id", "value_id"],
            ["stored_value_entries.id", "stored_value_entries.value_id"],
        ),
        CheckConstraint("amount > 0"),
        CheckConstraint(
            "operation IN ('issue','hold','release','capture','refund','expire')"
        ),
        CheckConstraint(
            "(operation IN ('release','capture','refund')) = (parent_id IS NOT NULL)"
        ),
        CheckConstraint("(operation = 'refund') = (allocation_id IS NOT NULL)"),
        CheckConstraint(
            "(operation IN ('hold','release','capture','refund')) = (order_id IS NOT NULL)"
        ),
        Index(
            "uq_value_issue",
            "value_id",
            unique=True,
            postgresql_where=text("operation = 'issue'"),
        ),
        Index(
            "uq_value_close",
            "parent_id",
            unique=True,
            postgresql_where=text("operation IN ('capture','release')"),
        ),
        Index("ix_value_allocation_refunds", "allocation_id", unique=True),
    )


class ValueAllocation(Base):
    """One source's share of an item, its tax, delivery or delivery tax."""

    __tablename__ = "stored_value_allocations"
    id = Column(Uuid, primary_key=True, default=uuid4)
    order_id = Column(Uuid, ForeignKey("orders.id"), nullable=False)
    item_id = Column(Uuid)
    component = Column(String(12), nullable=False)
    capture_id = Column(Uuid, ForeignKey("stored_value_entries.id"))
    payment_id = Column(Uuid, ForeignKey("payments.id"))
    source_currency = Column(String(3), nullable=False)
    currency = Column(String(3), nullable=False)
    source_amount = Column(BigInteger, nullable=False)
    checkout_amount = Column(BigInteger, nullable=False)
    fx_rate = Column(Numeric(24, 10))
    fx_approval = Column(String(160))
    quoted_at = Column(DateTime(timezone=True))
    __table_args__ = (
        ForeignKeyConstraint(
            ["item_id", "order_id"], ["order_items.id", "order_items.order_id"]
        ),
        CheckConstraint("component IN ('item','item_tax','delivery','delivery_tax')"),
        CheckConstraint("(item_id IS NOT NULL) = (component IN ('item','item_tax'))"),
        CheckConstraint("(capture_id IS NULL) <> (payment_id IS NULL)"),
        CheckConstraint("source_amount >= 0 AND checkout_amount > 0"),
        CheckConstraint(
            "currency IN ('NGN','USD') AND source_currency IN ('NGN','USD')"
        ),
        CheckConstraint(
            "(currency = source_currency AND source_amount = checkout_amount AND fx_rate IS NULL AND fx_approval IS NULL AND quoted_at IS NULL) OR (currency <> source_currency AND capture_id IS NOT NULL AND fx_rate > 0 AND fx_rate IS NOT NULL AND fx_approval IS NOT NULL AND quoted_at IS NOT NULL)"
        ),
        Index("ix_value_allocations_order", "order_id"),
        Index("ix_value_allocations_capture", "capture_id"),
    )


# Metadata-created test databases enforce the same append-only policy as Alembic.
event.listen(
    ValueAllocation.__table__,
    "after_create",
    DDL("""
        CREATE OR REPLACE FUNCTION validate_stored_value_reference() RETURNS trigger
        LANGUAGE plpgsql AS $$ BEGIN
            IF NEW.operation IN ('capture', 'release') AND NOT EXISTS (
                SELECT 1 FROM stored_value_entries h
                WHERE h.id = NEW.parent_id AND h.operation = 'hold'
                  AND h.order_id = NEW.order_id AND h.amount = NEW.amount
            ) THEN
                RAISE EXCEPTION 'Invalid stored value hold';
            END IF;
            IF NEW.operation = 'refund' AND NOT EXISTS (
                SELECT 1 FROM stored_value_allocations a
                JOIN stored_value_entries c ON c.id = a.capture_id
                WHERE a.id = NEW.allocation_id AND c.operation = 'capture'
                  AND a.capture_id = NEW.parent_id AND a.order_id = NEW.order_id
                  AND a.source_amount = NEW.amount
            ) THEN
                RAISE EXCEPTION 'Invalid stored value refund';
            END IF;
            RETURN NEW;
        END $$;
        CREATE TRIGGER validate_value_reference BEFORE INSERT ON stored_value_entries
        FOR EACH ROW EXECUTE FUNCTION validate_stored_value_reference()
    """).execute_if(dialect="postgresql"),
)
event.listen(
    ValueEntry.__table__,
    "after_drop",
    DDL("DROP FUNCTION IF EXISTS validate_stored_value_reference()").execute_if(
        dialect="postgresql"
    ),
)
for table in (StoredValue.__table__, ValueEntry.__table__, ValueAllocation.__table__):
    event.listen(
        table,
        "after_create",
        DDL("""
        CREATE OR REPLACE FUNCTION reject_stored_value_mutation() RETURNS trigger
        LANGUAGE plpgsql AS $$ BEGIN
        IF TG_TABLE_NAME = 'stored_values' AND TG_OP = 'UPDATE' THEN
            IF OLD.owner_id IS NULL AND NEW.owner_id IS NOT NULL AND NEW.claimed_at IS NOT NULL
               AND (to_jsonb(NEW) - 'owner_id' - 'claimed_at') = (to_jsonb(OLD) - 'owner_id' - 'claimed_at') THEN
                RETURN NEW;
            END IF;
        END IF;
        RAISE EXCEPTION 'Stored value history is immutable'; END $$;
        CREATE TRIGGER immutable_history BEFORE UPDATE OR DELETE ON %(table)s
        FOR EACH ROW EXECUTE FUNCTION reject_stored_value_mutation()
    """).execute_if(dialect="postgresql"),
    )
