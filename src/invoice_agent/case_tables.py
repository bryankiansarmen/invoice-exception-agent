"""The tables for saved cases. The rules about posting are repeated here, inside the database.

Every statement has a {schema} to fill in, because each copy for the demo has its own.
"""

# Rows in these are never changed or removed, only added.
_PERMANENT = ("proposals", "decisions", "postings", "log")

_TABLES = """
CREATE SCHEMA IF NOT EXISTS {schema};
-- json, not jsonb: jsonb refuses a NUL character, which a model can write.
CREATE TABLE IF NOT EXISTS {schema}.cases (
    case_id text PRIMARY KEY,
    status text NOT NULL CHECK (status IN ('waiting', 'outdated', 'posted', 'closed', 'rejected')),
    records json NOT NULL,
    pdf bytea NOT NULL
);
CREATE TABLE IF NOT EXISTS {schema}.proposals (
    proposal_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    case_id text NOT NULL REFERENCES {schema}.cases,
    method text NOT NULL,
    model text NOT NULL,
    records json NOT NULL,
    result json NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (case_id, proposal_id)
);
CREATE TABLE IF NOT EXISTS {schema}.decisions (
    -- Every decision is final, so a case has one at most.
    case_id text PRIMARY KEY,
    proposal_id bigint NOT NULL,
    action text NOT NULL CHECK (action IN ('approved', 'edited', 'rejected')),
    amount bigint CHECK (amount >= 0),
    reason text NOT NULL,
    reviewer text NOT NULL CHECK (reviewer <> ''),
    decided_at timestamptz NOT NULL DEFAULT now(),
    CHECK ((action = 'rejected') = (amount IS NULL)),
    CHECK (action = 'approved' OR reason <> ''),
    UNIQUE (case_id, amount),
    FOREIGN KEY (case_id, proposal_id) REFERENCES {schema}.proposals (case_id, proposal_id)
);
CREATE TABLE IF NOT EXISTS {schema}.postings (
    case_id text PRIMARY KEY,
    amount bigint NOT NULL CHECK (amount > 0),
    supplier_id text NOT NULL,
    invoice_number text NOT NULL,
    posted_at timestamptz NOT NULL DEFAULT now(),
    -- A rejected case has no amount, so nothing can be posted for it.
    FOREIGN KEY (case_id, amount) REFERENCES {schema}.decisions (case_id, amount)
);
CREATE UNIQUE INDEX IF NOT EXISTS one_posting_per_invoice
    ON {schema}.postings (supplier_id, upper(invoice_number));
CREATE TABLE IF NOT EXISTS {schema}.log (
    log_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    case_id text NOT NULL REFERENCES {schema}.cases,
    event text NOT NULL CHECK (event IN ('proposed', 'approved', 'edited', 'rejected',
        'posted', 'closed', 'outdated', 'order_changed')),
    reviewer text,
    details json NOT NULL,
    at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS log_case ON {schema}.log (case_id);
CREATE OR REPLACE FUNCTION {schema}.refuse_change() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'Rows in % cannot be changed or removed', TG_TABLE_NAME;
END $$;
"""
_TRIGGERS = """
CREATE OR REPLACE TRIGGER no_change BEFORE UPDATE OR DELETE ON {schema}.{table}
    FOR EACH ROW EXECUTE FUNCTION {schema}.refuse_change();
CREATE OR REPLACE TRIGGER no_truncate BEFORE TRUNCATE ON {schema}.{table}
    FOR EACH STATEMENT EXECUTE FUNCTION {schema}.refuse_change();
"""

CREATE = _TABLES + "".join(_TRIGGERS.replace("{table}", table) for table in _PERMANENT)
# Not the schema, because the search index is in it.
DROP = """
DROP TABLE IF EXISTS {schema}.log, {schema}.postings, {schema}.decisions,
    {schema}.proposals, {schema}.cases;
DROP FUNCTION IF EXISTS {schema}.refuse_change();
"""
