"""Add stored value, immutable entries and order funding allocations."""

from alembic import op

revision = "4f5a6b7c8d9e"
down_revision = "3e4f5a6b7c8d"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        CREATE TABLE stored_values (
            id UUID NOT NULL,
            owner_id UUID,
            kind VARCHAR(12) NOT NULL,
            currency VARCHAR(3) NOT NULL,
            source VARCHAR(160) NOT NULL,
            expires_at TIMESTAMP WITH TIME ZONE,
            claimed_at TIMESTAMP WITH TIME ZONE,
            CHECK (owner_id IS NOT NULL OR kind = 'gift'),
            CHECK (claimed_at IS NULL OR (kind = 'gift' AND owner_id IS NOT NULL)),
            PRIMARY KEY (id),
            CHECK (currency IN ('NGN','USD')),
            CHECK (kind IN ('gift','refund','promotion')),
            CHECK ((kind = 'promotion') = (expires_at IS NOT NULL)),
            FOREIGN KEY(owner_id) REFERENCES users (id),
            UNIQUE (source)
        );
        CREATE TABLE stored_value_entries (
            id UUID NOT NULL,
            value_id UUID NOT NULL,
            operation VARCHAR(12) NOT NULL,
            key VARCHAR(160) NOT NULL,
            amount BIGINT NOT NULL,
            parent_id UUID,
            order_id UUID,
            allocation_id UUID,
            created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
            PRIMARY KEY (id),
            UNIQUE (value_id, key),
            UNIQUE (id, value_id),
            FOREIGN KEY(parent_id, value_id) REFERENCES stored_value_entries (id, value_id),
            CHECK (amount > 0),
            CHECK (operation IN ('issue','hold','release','capture','refund','expire')),
            CHECK ((operation IN ('release','capture','refund')) = (parent_id IS NOT NULL)),
            CHECK ((operation = 'refund') = (allocation_id IS NOT NULL)),
            CHECK ((operation IN ('hold','release','capture','refund')) = (order_id IS NOT NULL)),
            FOREIGN KEY(value_id) REFERENCES stored_values (id),
            FOREIGN KEY(order_id) REFERENCES orders (id)
        );
        CREATE TABLE stored_value_allocations (
            id UUID NOT NULL,
            order_id UUID NOT NULL,
            item_id UUID,
            component VARCHAR(12) NOT NULL,
            capture_id UUID,
            payment_id UUID,
            source_currency VARCHAR(3) NOT NULL,
            currency VARCHAR(3) NOT NULL,
            source_amount BIGINT NOT NULL,
            checkout_amount BIGINT NOT NULL,
            fx_rate NUMERIC(24, 10),
            fx_approval VARCHAR(160),
            quoted_at TIMESTAMP WITH TIME ZONE,
            PRIMARY KEY (id),
            FOREIGN KEY(item_id, order_id) REFERENCES order_items (id, order_id),
            CHECK (component IN ('item','item_tax','delivery','delivery_tax')),
            CHECK ((item_id IS NOT NULL) = (component IN ('item','item_tax'))),
            CHECK ((capture_id IS NULL) <> (payment_id IS NULL)),
            CHECK (source_amount >= 0 AND checkout_amount > 0),
            CHECK (currency IN ('NGN','USD') AND source_currency IN ('NGN','USD')),
            CHECK ((currency = source_currency AND source_amount = checkout_amount AND fx_rate IS NULL AND fx_approval IS NULL AND quoted_at IS NULL) OR (currency <> source_currency AND capture_id IS NOT NULL AND fx_rate > 0 AND fx_rate IS NOT NULL AND fx_approval IS NOT NULL AND quoted_at IS NOT NULL)),
            FOREIGN KEY(order_id) REFERENCES orders (id),
            FOREIGN KEY(capture_id) REFERENCES stored_value_entries (id),
            FOREIGN KEY(payment_id) REFERENCES payments (id)
        );
        CREATE INDEX ix_stored_values_owner_id ON stored_values (owner_id);
        CREATE UNIQUE INDEX ix_value_allocation_refunds ON stored_value_entries (allocation_id);
        CREATE UNIQUE INDEX uq_value_close ON stored_value_entries (parent_id) WHERE operation IN ('capture','release');
        CREATE UNIQUE INDEX uq_value_issue ON stored_value_entries (value_id) WHERE operation = 'issue';
        CREATE INDEX ix_value_allocations_capture ON stored_value_allocations (capture_id);
        CREATE INDEX ix_value_allocations_order ON stored_value_allocations (order_id);
        ALTER TABLE stored_value_entries ADD CONSTRAINT fk_value_refund_allocation FOREIGN KEY(allocation_id) REFERENCES stored_value_allocations (id);
        CREATE FUNCTION reject_stored_value_mutation() RETURNS trigger
        LANGUAGE plpgsql AS $$ BEGIN
        IF TG_TABLE_NAME = 'stored_values' AND TG_OP = 'UPDATE' THEN
            IF OLD.owner_id IS NULL AND NEW.owner_id IS NOT NULL AND NEW.claimed_at IS NOT NULL
               AND (to_jsonb(NEW) - 'owner_id' - 'claimed_at') = (to_jsonb(OLD) - 'owner_id' - 'claimed_at') THEN
                RETURN NEW;
            END IF;
        END IF;
        RAISE EXCEPTION 'Stored value history is immutable'; END $$;
        CREATE FUNCTION validate_stored_value_reference() RETURNS trigger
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
        FOR EACH ROW EXECUTE FUNCTION validate_stored_value_reference();
    """)
    for table in ("stored_values", "stored_value_entries", "stored_value_allocations"):
        op.execute(f"""
            CREATE TRIGGER immutable_history BEFORE UPDATE OR DELETE ON {table}
            FOR EACH ROW EXECUTE FUNCTION reject_stored_value_mutation()
        """)


def downgrade():
    op.execute("""
        LOCK TABLE stored_values IN ACCESS EXCLUSIVE MODE;
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM stored_values) OR EXISTS (SELECT 1 FROM stored_value_allocations) THEN
                RAISE EXCEPTION 'Refusing to drop stored value history';
            END IF;
        END $$;
        ALTER TABLE stored_value_entries DROP CONSTRAINT fk_value_refund_allocation;
        DROP TABLE stored_value_allocations, stored_value_entries, stored_values;
        DROP FUNCTION reject_stored_value_mutation();
        DROP FUNCTION validate_stored_value_reference();
    """)
