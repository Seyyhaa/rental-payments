from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("ALTER TABLE payment_attempts ADD COLUMN resolution text")


def downgrade():
    op.execute("ALTER TABLE payment_attempts DROP COLUMN resolution")
