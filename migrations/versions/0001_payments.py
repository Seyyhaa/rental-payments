from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
CREATE TABLE ledger (
    id text PRIMARY KEY, booking_id text NOT NULL, tenant_id text NOT NULL,
    category text NOT NULL CHECK (category IN ('rental','deposit','damage')),
    amount_minor bigint NOT NULL CHECK (amount_minor<>0), currency text NOT NULL,
    method text NOT NULL, receipt text NOT NULL, actor_id text NOT NULL, note text NOT NULL DEFAULT '',
    reverses_id text UNIQUE REFERENCES ledger(id), recorded_at timestamptz NOT NULL DEFAULT now(),
    request_id text NOT NULL, UNIQUE(tenant_id,receipt)
);
CREATE INDEX ledger_booking ON ledger(booking_id,category);
CREATE TABLE payment_attempts (
    reference text PRIMARY KEY, booking_id text UNIQUE NOT NULL, tenant_id text NOT NULL, merchant text NOT NULL,
    provider_ref text UNIQUE, method text NOT NULL,
    amount_minor bigint NOT NULL, currency text NOT NULL, expires_at timestamptz NOT NULL,
    provider_link_id text, checkout_url text, state text NOT NULL,
    lease_until timestamptz, next_check_at timestamptz NOT NULL DEFAULT now(),
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX attempts_poll ON payment_attempts(next_check_at)
    WHERE state IN ('pending','verified');
CREATE TABLE payment_audit (
    id text PRIMARY KEY, reference text NOT NULL, operation text NOT NULL, actor_id text NOT NULL,
    request_id text NOT NULL, created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE merchant_links (
    tenant_id text PRIMARY KEY, url text NOT NULL
);
CREATE TABLE fake_gateway (
    reference text PRIMARY KEY REFERENCES payment_attempts(reference), provider_ref text UNIQUE NOT NULL,
    merchant text NOT NULL, amount_minor bigint NOT NULL, currency text NOT NULL, approved boolean NOT NULL
);
    """)


def downgrade():
    op.execute(
        "DROP TABLE fake_gateway, merchant_links, payment_audit, payment_attempts, ledger"
    )
