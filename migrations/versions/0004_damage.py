from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        CREATE TABLE damage_assessments (
            id text PRIMARY KEY, booking_id text NOT NULL, tenant_id text NOT NULL,
            amount_minor bigint NOT NULL CHECK (amount_minor>0), currency text NOT NULL,
            receipt text NOT NULL, actor_id text NOT NULL, note text NOT NULL,
            recorded_at timestamptz NOT NULL DEFAULT now(), request_id text NOT NULL,
            UNIQUE (tenant_id,receipt)
        );
        CREATE INDEX damage_booking ON damage_assessments(booking_id);
    """)


def downgrade():
    op.execute("DROP TABLE damage_assessments")
