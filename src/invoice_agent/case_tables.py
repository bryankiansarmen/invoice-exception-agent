"""The tables for saved cases. The rules about posting are repeated here, inside the database.

Every statement has a {schema} to fill in, because each copy for the demo has its own.
"""

# Rows in these are never changed or removed, only added.
_PERMANENT = ("proposals", "decisions", "invoice_claims", "postings", "log")

_STATUS = "status IN ('waiting', 'outdated', 'approved', 'posted', 'closed', 'rejected')"
_CLAIMS = """-- The invoice numbers that a person allowed an amount for, posted or not.
CREATE TABLE IF NOT EXISTS {schema}.invoice_claims (
    case_id text PRIMARY KEY REFERENCES {schema}.decisions,
    supplier_id text NOT NULL,
    invoice_number text NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS one_claim_per_invoice
    ON {schema}.invoice_claims (supplier_id, upper(invoice_number));
"""
# An older program that still runs writes no claim, so this stops it from posting.
_HAS_CLAIM = (
    "CONSTRAINT postings_claim_fkey FOREIGN KEY (case_id) REFERENCES {schema}.invoice_claims"
)

_TABLES = """
CREATE SCHEMA IF NOT EXISTS {schema};
-- json, not jsonb: jsonb refuses a NUL character, which a model can write.
CREATE TABLE IF NOT EXISTS {schema}.cases (
    case_id text PRIMARY KEY,
    status text NOT NULL CONSTRAINT cases_status_check CHECK ({status}),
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
{claims}
CREATE TABLE IF NOT EXISTS {schema}.postings (
    case_id text PRIMARY KEY,
    amount bigint NOT NULL CHECK (amount > 0),
    supplier_id text NOT NULL,
    invoice_number text NOT NULL,
    posted_at timestamptz NOT NULL DEFAULT now(),
    {has_claim},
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

_UPGRADE = """
ALTER TABLE {schema}.cases DROP CONSTRAINT cases_status_check,
    ADD CONSTRAINT cases_status_check CHECK ({status});
{claims}
INSERT INTO {schema}.invoice_claims (case_id, supplier_id, invoice_number)
    SELECT case_id, supplier_id, invoice_number FROM {schema}.postings;
ALTER TABLE {schema}.postings ADD {has_claim};
"""


def _filled(tables: str, permanent: tuple[str, ...]) -> str:
    tables = tables.replace("{status}", _STATUS).replace("{claims}", _CLAIMS)
    tables = tables.replace("{has_claim}", _HAS_CLAIM)
    return tables + "".join(_TRIGGERS.replace("{table}", table) for table in permanent)


CREATE = _filled(_TABLES, _PERMANENT)
# For tables without invoice_claims. cases comes first, because a decision locks it first too.
UPGRADE = _filled(_UPGRADE, ("invoice_claims",))
# Not the schema, because the search index is in it.
DROP = """
DROP TABLE IF EXISTS {schema}.log, {schema}.postings, {schema}.invoice_claims,
    {schema}.decisions, {schema}.proposals, {schema}.cases;
DROP FUNCTION IF EXISTS {schema}.refuse_change();
"""
