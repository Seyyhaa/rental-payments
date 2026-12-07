from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        ALTER TABLE payment_attempts
            ADD COLUMN gateway text NOT NULL DEFAULT 'payway' CHECK (gateway IN ('payway','khqrpay')),
            ADD COLUMN qr_string text,
            ADD COLUMN provider_expires_at timestamptz;
        ALTER TABLE payment_attempts DROP CONSTRAINT attempt_settlement_quote;
        ALTER TABLE payment_attempts ADD CONSTRAINT attempt_settlement_quote CHECK (
            (settlement_minor IS NULL AND settlement_currency IS NULL
                AND exchange_rate IS NULL AND exchange_rate_date IS NULL)
            OR ((method='merchant_link' OR gateway='khqrpay') AND settlement_minor IS NOT NULL
                AND settlement_minor > 0 AND settlement_currency IS NOT NULL AND settlement_currency='KHR'
                AND currency='USD' AND exchange_rate IS NOT NULL AND exchange_rate > 0
                AND exchange_rate_date IS NOT NULL)
        );
    """)


def downgrade():
    op.execute("""
        ALTER TABLE payment_attempts DROP CONSTRAINT attempt_settlement_quote,
            DROP COLUMN provider_expires_at, DROP COLUMN qr_string, DROP COLUMN gateway;
        ALTER TABLE payment_attempts ADD CONSTRAINT attempt_settlement_quote CHECK (
            (settlement_minor IS NULL AND settlement_currency IS NULL
                AND exchange_rate IS NULL AND exchange_rate_date IS NULL)
            OR (method='merchant_link' AND settlement_minor IS NOT NULL AND settlement_minor > 0
                AND settlement_currency IS NOT NULL AND settlement_currency='KHR'
                AND currency='USD' AND exchange_rate IS NOT NULL AND exchange_rate > 0
                AND exchange_rate_date IS NOT NULL)
        ) NOT VALID;
    """)
