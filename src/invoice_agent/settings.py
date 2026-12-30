"""Settings that the command line and the server share."""

import os

# The database in compose.yaml.
_DATABASE = "postgresql://postgres:postgres@127.0.0.1:5433/postgres"


def database_url() -> str:
    return os.environ.get("DATABASE_URL") or _DATABASE


def reviewer() -> str:
    """The name that the log shows for a decision."""
    return os.environ.get("INVOICE_AGENT_REVIEWER", "").strip() or "reviewer"
