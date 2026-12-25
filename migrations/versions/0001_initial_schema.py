"""Initial schema: every table, constraint and trigger.

Revision ID: 0001
Revises:
"""

from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None

# Plain SQL on purpose: the constraints and triggers ARE the design, so they are written
# where a reader can see them. One database, one schema per owner:
#   payments  - everything the payments API writes in one transaction (money, ledger, outbox)
#   webhooks  - the webhook dispatcher's delivery log
UP = """
CREATE SCHEMA payments;
CREATE SCHEMA webhooks;

-- ---------------------------------------------------------------- merchants & keys
CREATE TABLE payments.merchants (
    id            TEXT PRIMARY KEY CHECK (id LIKE 'mer\\_%'),
    name          TEXT NOT NULL CHECK (length(name) > 0),
    webhook_url   TEXT,
    webhook_secret_encrypted TEXT,
    status        TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'suspended')),
    rate_limit_rps   INTEGER CHECK (rate_limit_rps > 0),
    rate_limit_burst INTEGER CHECK (rate_limit_burst > 0),
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE payments.api_keys (
    id          TEXT PRIMARY KEY CHECK (id LIKE 'key\\_%'),
    merchant_id TEXT NOT NULL REFERENCES payments.merchants (id),
    key_prefix  TEXT NOT NULL,
    key_hash    TEXT NOT NULL UNIQUE,           -- SHA-256 hex of the secret; never the secret
    mode        TEXT NOT NULL CHECK (mode IN ('test', 'live')),
    revoked_at  TIMESTAMPTZ,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX api_keys_merchant_idx ON payments.api_keys (merchant_id);

-- ---------------------------------------------------------------- payments & refunds
CREATE TABLE payments.payments (
    id              TEXT PRIMARY KEY CHECK (id LIKE 'pay\\_%'),
    merchant_id     TEXT NOT NULL REFERENCES payments.merchants (id),
    amount          BIGINT NOT NULL CHECK (amount > 0),
    currency        TEXT NOT NULL DEFAULT 'INR' CHECK (currency = 'INR'),
    status          TEXT NOT NULL CHECK (status IN (
        'created', 'authorized', 'captured', 'partially_refunded', 'refunded',
        'failed', 'voided')),
    captured_amount BIGINT NOT NULL DEFAULT 0 CHECK (captured_amount >= 0),
    refunded_amount BIGINT NOT NULL DEFAULT 0 CHECK (refunded_amount >= 0),
    acquirer_ref    TEXT,
    version         INTEGER NOT NULL DEFAULT 1,  -- optimistic locking
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT captured_within_amount CHECK (captured_amount <= amount),
    CONSTRAINT refunded_within_captured CHECK (refunded_amount <= captured_amount)
);
CREATE INDEX payments_merchant_created_idx ON payments.payments (merchant_id, created_at DESC, id DESC);
CREATE INDEX payments_merchant_status_idx ON payments.payments (merchant_id, status);

-- Only the transitions in the spec's state machine are allowed. A status that stays the
-- same (a second partial refund) is not a transition.
CREATE FUNCTION payments.check_payment_transition() RETURNS trigger AS $$
BEGIN
    IF NEW.status IS DISTINCT FROM OLD.status AND NOT (
        (OLD.status, NEW.status) IN (
            ('created', 'authorized'), ('created', 'failed'),
            ('authorized', 'captured'), ('authorized', 'voided'),
            ('captured', 'partially_refunded'), ('captured', 'refunded'),
            ('partially_refunded', 'refunded'))
    ) THEN
        RAISE EXCEPTION 'illegal payment transition % -> %', OLD.status, NEW.status
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END $$ LANGUAGE plpgsql;

CREATE TRIGGER payments_transition_guard
    BEFORE UPDATE ON payments.payments
    FOR EACH ROW EXECUTE FUNCTION payments.check_payment_transition();

CREATE TABLE payments.payment_events (
    id          TEXT PRIMARY KEY CHECK (id LIKE 'pev\\_%'),
    payment_id  TEXT NOT NULL REFERENCES payments.payments (id),
    from_status TEXT,
    to_status   TEXT NOT NULL,
    reason      TEXT,
    actor       TEXT NOT NULL,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX payment_events_payment_idx ON payments.payment_events (payment_id, created_at);

-- A payment can take several partial refunds, so there is deliberately no UNIQUE on payment_id.
CREATE TABLE payments.refunds (
    id         TEXT PRIMARY KEY CHECK (id LIKE 'ref\\_%'),
    payment_id TEXT NOT NULL REFERENCES payments.payments (id),
    amount     BIGINT NOT NULL CHECK (amount > 0),
    status     TEXT NOT NULL CHECK (status IN ('pending', 'succeeded', 'failed')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX refunds_payment_idx ON payments.refunds (payment_id);

-- Safety net behind the row lock: at commit, refunds that are not failed can never add up
-- to more than the captured amount.
CREATE FUNCTION payments.check_refund_total() RETURNS trigger AS $$
DECLARE total BIGINT; captured BIGINT;
BEGIN
    SELECT COALESCE(SUM(amount), 0) INTO total
      FROM payments.refunds WHERE payment_id = NEW.payment_id AND status <> 'failed';
    SELECT captured_amount INTO captured FROM payments.payments WHERE id = NEW.payment_id;
    IF total > captured THEN
        RAISE EXCEPTION 'refunds (%) exceed captured amount (%) for %', total, captured, NEW.payment_id
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NULL;
END $$ LANGUAGE plpgsql;

CREATE CONSTRAINT TRIGGER refunds_total_guard
    AFTER INSERT OR UPDATE ON payments.refunds
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW EXECUTE FUNCTION payments.check_refund_total();

-- ---------------------------------------------------------------- idempotency
CREATE TABLE payments.idempotency_keys (
    merchant_id   TEXT NOT NULL REFERENCES payments.merchants (id),
    key           TEXT NOT NULL CHECK (length(key) BETWEEN 1 AND 255),
    request_hash  TEXT NOT NULL,
    status        TEXT NOT NULL CHECK (status IN ('in_progress', 'completed')),
    response_code INTEGER,
    response_body JSONB,
    locked_until  TIMESTAMPTZ,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (merchant_id, key)
);
CREATE INDEX idempotency_keys_created_idx ON payments.idempotency_keys (created_at);

-- ---------------------------------------------------------------- ledger
CREATE TABLE payments.ledger_accounts (
    id          TEXT PRIMARY KEY CHECK (id LIKE 'acc\\_%'),
    owner_type  TEXT NOT NULL CHECK (owner_type IN ('platform', 'merchant')),
    owner_id    TEXT REFERENCES payments.merchants (id),
    type        TEXT NOT NULL CHECK (type IN (
        'customer_funds_receivable', 'merchant_payable', 'gateway_fee_revenue',
        'refunds_payable', 'acquirer_settlement', 'rounding')),
    currency    TEXT NOT NULL DEFAULT 'INR' CHECK (currency = 'INR'),
    normal_side TEXT NOT NULL CHECK (normal_side IN ('debit', 'credit')),
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT owner_matches_type CHECK ((owner_type = 'merchant') = (owner_id IS NOT NULL))
);
CREATE UNIQUE INDEX ledger_accounts_owner_type_uq
    ON payments.ledger_accounts (owner_type, COALESCE(owner_id, ''), type, currency);

CREATE TABLE payments.ledger_transactions (
    id         TEXT PRIMARY KEY CHECK (id LIKE 'ltx\\_%'),
    payment_id TEXT REFERENCES payments.payments (id),
    kind       TEXT NOT NULL CHECK (kind IN ('capture', 'refund', 'fee', 'payout', 'reversal')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX ledger_transactions_payment_idx ON payments.ledger_transactions (payment_id);

CREATE TABLE payments.ledger_entries (
    id             TEXT PRIMARY KEY CHECK (id LIKE 'led\\_%'),
    transaction_id TEXT NOT NULL REFERENCES payments.ledger_transactions (id),
    account_id     TEXT NOT NULL REFERENCES payments.ledger_accounts (id),
    direction      TEXT NOT NULL CHECK (direction IN ('debit', 'credit')),
    amount         BIGINT NOT NULL CHECK (amount > 0),
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX ledger_entries_txn_idx ON payments.ledger_entries (transaction_id);
CREATE INDEX ledger_entries_account_idx ON payments.ledger_entries (account_id, created_at);

-- Rule 1: every ledger transaction has >= 2 entries and debits = credits. Deferred, so the
-- entries can be inserted one by one and are only judged when the transaction commits.
CREATE FUNCTION payments.check_ledger_balanced() RETURNS trigger AS $$
DECLARE txn TEXT; debits BIGINT; credits BIGINT; n BIGINT;
BEGIN
    txn := NEW.id;
    IF TG_TABLE_NAME = 'ledger_entries' THEN
        txn := NEW.transaction_id;
    END IF;
    SELECT COALESCE(SUM(amount) FILTER (WHERE direction = 'debit'), 0),
           COALESCE(SUM(amount) FILTER (WHERE direction = 'credit'), 0),
           COUNT(*)
      INTO debits, credits, n
      FROM payments.ledger_entries WHERE transaction_id = txn;
    IF n < 2 OR debits <> credits THEN
        RAISE EXCEPTION 'unbalanced ledger transaction %: % entries, debits %, credits %',
            txn, n, debits, credits USING ERRCODE = 'check_violation';
    END IF;
    RETURN NULL;
END $$ LANGUAGE plpgsql;

CREATE CONSTRAINT TRIGGER ledger_entries_balanced
    AFTER INSERT ON payments.ledger_entries
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW EXECUTE FUNCTION payments.check_ledger_balanced();

-- Also catches a transaction header inserted with no entries at all.
CREATE CONSTRAINT TRIGGER ledger_transactions_balanced
    AFTER INSERT ON payments.ledger_transactions
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW EXECUTE FUNCTION payments.check_ledger_balanced();

-- Rule 2 and the audit trail: these tables are append-only.
CREATE FUNCTION payments.forbid_change() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION '% is append-only: % is not allowed', TG_TABLE_NAME, TG_OP
        USING ERRCODE = 'integrity_constraint_violation';
END $$ LANGUAGE plpgsql;

CREATE TRIGGER ledger_entries_append_only BEFORE UPDATE OR DELETE ON payments.ledger_entries
    FOR EACH ROW EXECUTE FUNCTION payments.forbid_change();
CREATE TRIGGER ledger_transactions_append_only BEFORE UPDATE OR DELETE ON payments.ledger_transactions
    FOR EACH ROW EXECUTE FUNCTION payments.forbid_change();
CREATE TRIGGER payment_events_append_only BEFORE UPDATE OR DELETE ON payments.payment_events
    FOR EACH ROW EXECUTE FUNCTION payments.forbid_change();

-- ---------------------------------------------------------------- outbox
-- seq orders rows for the relay. Two transactions on one payment are serialised by the
-- payment row lock, so for one payment seq order is commit order.
CREATE TABLE payments.outbox (
    id           TEXT PRIMARY KEY CHECK (id LIKE 'evt\\_%'),  -- also the event_id
    seq          BIGINT GENERATED ALWAYS AS IDENTITY,
    aggregate_id TEXT NOT NULL,
    event_type   TEXT NOT NULL,
    payload      JSONB NOT NULL,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    published_at TIMESTAMPTZ
);
CREATE INDEX outbox_unpublished_idx ON payments.outbox (seq) WHERE published_at IS NULL;
CREATE INDEX outbox_aggregate_idx ON payments.outbox (aggregate_id, seq);

-- ---------------------------------------------------------------- webhook delivery log
CREATE TABLE webhooks.webhook_deliveries (
    id              TEXT PRIMARY KEY CHECK (id LIKE 'whd\\_%'),
    event_id        TEXT NOT NULL,
    merchant_id     TEXT NOT NULL REFERENCES payments.merchants (id),
    attempt         INTEGER NOT NULL CHECK (attempt >= 1),
    status          TEXT NOT NULL CHECK (status IN ('succeeded', 'failed', 'dead_lettered')),
    response_code   INTEGER,
    latency_ms      INTEGER CHECK (latency_ms >= 0),
    next_attempt_at TIMESTAMPTZ,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (event_id, attempt)
);
CREATE INDEX webhook_deliveries_merchant_idx ON webhooks.webhook_deliveries (merchant_id, created_at DESC);
"""

DOWN = """
DROP SCHEMA webhooks CASCADE;
DROP SCHEMA payments CASCADE;
"""


def _run_script(sql: str) -> None:
    """Run a multi-statement script. SQLAlchemy's asyncpg adapter prepares each statement,
    which allows only one command, so go to the raw driver connection (simple protocol)."""
    from sqlalchemy.util import await_only

    raw = op.get_bind().connection.driver_connection
    await_only(raw.execute(sql))


def upgrade() -> None:
    _run_script(UP)


def downgrade() -> None:
    _run_script(DOWN)
