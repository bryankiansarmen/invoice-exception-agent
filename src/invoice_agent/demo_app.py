"""What the host starts: the demo server, with its settings from the environment."""

import os

from psycopg import ProgrammingError
from psycopg.conninfo import conninfo_to_dict

from invoice_agent.copies import Copies
from invoice_agent.demo_server import create_demo_app

_SHORTEST_SECRET = 32


def _setting(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(f"Set {name}.")
    return value


def _secret(name: str) -> str:
    value = _setting(name)
    if len(value) < _SHORTEST_SECRET:
        raise RuntimeError(f"{name} has to have {_SHORTEST_SECRET} characters or more.")
    return value


def _database_url() -> str:
    value = _setting("DATABASE_URL")
    try:
        conninfo_to_dict(value)
    except ProgrammingError:
        # The error repeats the address, which has a password in it, so it is left out.
        raise RuntimeError("DATABASE_URL is not a PostgreSQL address.") from None
    return value


_url, _host = _database_url(), _setting("DEMO_HOST")
_page_secret, _cron_secret = _secret("DEMO_SECRET"), _secret("CRON_SECRET")
if _page_secret == _cron_secret:
    raise RuntimeError("DEMO_SECRET and CRON_SECRET have to be different.")

app = create_demo_app(Copies(_url), _host, _page_secret, _cron_secret)
