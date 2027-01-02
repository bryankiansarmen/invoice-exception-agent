"""Where a waiting workflow is kept: LangGraph's own tables, in a schema apart from the cases."""

import time
from collections.abc import Iterator
from contextlib import contextmanager

import psycopg
from langgraph.checkpoint.postgres import PostgresSaver
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.rows import DictRow, dict_row

SCHEMA = "workflow"
TABLES = ("checkpoints", "checkpoint_blobs", "checkpoint_writes", "checkpoint_migrations")
_SETUP = "workflow setup"
# In seconds. A program holds a lock for a moment only, and a killed one loses it at once.
LOCK_WAIT = 10


@contextmanager
def open_checkpoints(url: str) -> Iterator[PostgresSaver]:
    with _connect(url) as db:
        saver = PostgresSaver(db)
        # The setup fails if two run at once.
        with one_at_a_time(db, _SETUP):
            db.execute(sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(sql.Identifier(SCHEMA)))
            saver.setup()
        yield saver


def clear_checkpoints(url: str) -> None:
    tables = sql.SQL(", ").join(sql.Identifier(SCHEMA, name) for name in TABLES)
    with _connect(url) as db, one_at_a_time(db, _SETUP):
        db.execute(sql.SQL("DROP TABLE IF EXISTS {}").format(tables))


def _connect(url: str) -> psycopg.Connection[DictRow]:
    """LangGraph never names a schema, so the connection has to."""
    options = f"{conninfo_to_dict(url).get('options') or ''} -c search_path={SCHEMA}".strip()
    return psycopg.connect(
        make_conninfo(url, options=options, connect_timeout=3),
        autocommit=True,
        prepare_threshold=0,
        row_factory=dict_row,
    )


@contextmanager
def one_at_a_time(db: psycopg.Connection[DictRow], name: str) -> Iterator[None]:
    """Wait until no other program runs the part with this name, but not for ever.

    It tries again and again: a waiting `pg_advisory_lock` would be a running transaction, and
    LangGraph's setup waits for those when it creates an index.
    """
    attempt = "SELECT pg_try_advisory_lock(hashtextextended(%s, 0)) AS got"
    give_up = time.monotonic() + LOCK_WAIT
    while not db.execute(attempt, (name,)).fetchone()["got"]:
        if time.monotonic() > give_up:
            raise psycopg.errors.LockNotAvailable(f"another program is still using {name!r}")
        time.sleep(0.02)
    try:
        yield
    finally:
        db.execute("SELECT pg_advisory_unlock(hashtextextended(%s, 0))", (name,))
