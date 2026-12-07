from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade():
    op.execute(
        "ALTER TABLE payment_attempts ADD COLUMN provider_approved_at timestamptz"
    )


def downgrade():
    op.execute("ALTER TABLE payment_attempts DROP COLUMN provider_approved_at")
