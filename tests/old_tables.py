"""The tables as they were before decisions and postings were separated.

This is a copy on purpose. It stays as it is when the program changes.
"""

OLD_TABLES = """
CREATE SCHEMA IF NOT EXISTS invoice_agent;
-- json, not jsonb: jsonb refuses a NUL character, which a model can write.
CREATE TABLE IF NOT EXISTS invoice_agent.cases (
    case_id text PRIMARY KEY,
    status text NOT NULL CHECK (status IN ('waiting', 'outdated', 'posted', 'closed', 'rejected')),
    records json NOT NULL,
    pdf bytea NOT NULL
);
CREATE TABLE IF NOT EXISTS invoice_agent.proposals (
    proposal_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    case_id text NOT NULL REFERENCES invoice_agent.cases,
    method text NOT NULL,
    model text NOT NULL,
    records json NOT NULL,
    result json NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (case_id, proposal_id)
);
CREATE TABLE IF NOT EXISTS invoice_agent.decisions (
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
    FOREIGN KEY (case_id, proposal_id) REFERENCES invoice_agent.proposals (case_id, proposal_id)
);
CREATE TABLE IF NOT EXISTS invoice_agent.postings (
    case_id text PRIMARY KEY,
    amount bigint NOT NULL CHECK (amount > 0),
    supplier_id text NOT NULL,
    invoice_number text NOT NULL,
    posted_at timestamptz NOT NULL DEFAULT now(),
    -- A rejected case has no amount, so nothing can be posted for it.
    FOREIGN KEY (case_id, amount) REFERENCES invoice_agent.decisions (case_id, amount)
);
CREATE UNIQUE INDEX IF NOT EXISTS one_posting_per_invoice
    ON invoice_agent.postings (supplier_id, upper(invoice_number));
CREATE TABLE IF NOT EXISTS invoice_agent.log (
    log_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    case_id text NOT NULL REFERENCES invoice_agent.cases,
    event text NOT NULL CHECK (event IN ('proposed', 'approved', 'edited', 'rejected',
        'posted', 'closed', 'outdated', 'order_changed')),
    reviewer text,
    details json NOT NULL,
    at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS log_case ON invoice_agent.log (case_id);
CREATE OR REPLACE FUNCTION invoice_agent.refuse_change() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'Rows in % cannot be changed or removed', TG_TABLE_NAME;
END $$;

CREATE OR REPLACE TRIGGER no_change BEFORE UPDATE OR DELETE ON invoice_agent.proposals
    FOR EACH ROW EXECUTE FUNCTION invoice_agent.refuse_change();
CREATE OR REPLACE TRIGGER no_truncate BEFORE TRUNCATE ON invoice_agent.proposals
    FOR EACH STATEMENT EXECUTE FUNCTION invoice_agent.refuse_change();

CREATE OR REPLACE TRIGGER no_change BEFORE UPDATE OR DELETE ON invoice_agent.decisions
    FOR EACH ROW EXECUTE FUNCTION invoice_agent.refuse_change();
CREATE OR REPLACE TRIGGER no_truncate BEFORE TRUNCATE ON invoice_agent.decisions
    FOR EACH STATEMENT EXECUTE FUNCTION invoice_agent.refuse_change();

CREATE OR REPLACE TRIGGER no_change BEFORE UPDATE OR DELETE ON invoice_agent.postings
    FOR EACH ROW EXECUTE FUNCTION invoice_agent.refuse_change();
CREATE OR REPLACE TRIGGER no_truncate BEFORE TRUNCATE ON invoice_agent.postings
    FOR EACH STATEMENT EXECUTE FUNCTION invoice_agent.refuse_change();

CREATE OR REPLACE TRIGGER no_change BEFORE UPDATE OR DELETE ON invoice_agent.log
    FOR EACH ROW EXECUTE FUNCTION invoice_agent.refuse_change();
CREATE OR REPLACE TRIGGER no_truncate BEFORE TRUNCATE ON invoice_agent.log
    FOR EACH STATEMENT EXECUTE FUNCTION invoice_agent.refuse_change();
"""
