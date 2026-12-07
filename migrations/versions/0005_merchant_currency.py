from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        ALTER TABLE merchant_links ADD COLUMN settlement_currency text NOT NULL DEFAULT 'booking'
            CHECK (settlement_currency IN ('booking','KHR'));
        ALTER TABLE payment_attempts
            ADD COLUMN settlement_minor bigint,
            ADD COLUMN settlement_currency text,
            ADD COLUMN exchange_rate numeric,
            ADD COLUMN exchange_rate_date date,
            ADD CONSTRAINT attempt_settlement_quote CHECK (
                (settlement_minor IS NULL AND settlement_currency IS NULL
                    AND exchange_rate IS NULL AND exchange_rate_date IS NULL)
                OR (method='merchant_link' AND settlement_minor IS NOT NULL AND settlement_minor > 0
                    AND settlement_currency IS NOT NULL AND settlement_currency='KHR'
                    AND currency='USD' AND exchange_rate IS NOT NULL AND exchange_rate > 0
                    AND exchange_rate_date IS NOT NULL)
            );
    """)


def downgrade():
    op.execute("""
        ALTER TABLE payment_attempts DROP CONSTRAINT attempt_settlement_quote,
            DROP COLUMN exchange_rate_date, DROP COLUMN exchange_rate,
            DROP COLUMN settlement_currency, DROP COLUMN settlement_minor;
        ALTER TABLE merchant_links DROP COLUMN settlement_currency;
    """)
