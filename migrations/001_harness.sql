CREATE TABLE IF NOT EXISTS harness_erp_epochs (
    erp_url text PRIMARY KEY,
    epoch text NOT NULL DEFAULT '',
    reset_pending boolean NOT NULL DEFAULT false
);

CREATE TABLE IF NOT EXISTS harness_batches (
    run_id text PRIMARY KEY,
    effect_scope text NOT NULL,
    batch_key text NOT NULL,
    UNIQUE (effect_scope, batch_key)
);

CREATE TABLE IF NOT EXISTS harness_decisions (
    run_id text NOT NULL REFERENCES harness_batches (run_id),
    invoice_id text NOT NULL,
    decision jsonb NOT NULL,
    PRIMARY KEY (run_id, invoice_id)
);

CREATE TABLE IF NOT EXISTS harness_events (
    sequence bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    run_id text NOT NULL REFERENCES harness_batches (run_id),
    invoice_id text NOT NULL,
    kind text NOT NULL,
    name text NOT NULL,
    request jsonb NOT NULL,
    result jsonb NOT NULL,
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE INDEX IF NOT EXISTS harness_events_by_invoice
    ON harness_events (run_id, invoice_id, sequence);

CREATE TABLE IF NOT EXISTS harness_intents (
    effect_scope text NOT NULL,
    invoice_id text NOT NULL,
    slot text NOT NULL CHECK (slot IN ('primary', 'draft')),
    tool text NOT NULL,
    args json NOT NULL,
    key text NOT NULL UNIQUE,
    receipt text,
    PRIMARY KEY (effect_scope, invoice_id, slot)
);
