"""Private copies of the demo's cases, one for each visitor, for 24 hours."""

import re
import secrets
from collections.abc import Iterator
from contextlib import contextmanager, suppress

import psycopg
from psycopg import sql

from invoice_agent.cases import CaseStore, DatabaseProblem, NoTables
from invoice_agent.database import explain
from invoice_agent.demo_cases import fill

# Long enough for a database that has to wake up first.
_CONNECT_TIMEOUT = 10
# How many old copies one visitor's start removes, so that it stays quick.
_REMOVED_AT_START = 10

_CREATE = """
CREATE SCHEMA IF NOT EXISTS demo;
CREATE TABLE IF NOT EXISTS demo.copies (
    copy_id text PRIMARY KEY,
    created_at timestamptz NOT NULL DEFAULT now(),
    ready boolean NOT NULL DEFAULT false
);
"""
_LIVE = "ready AND created_at > now() - interval '24 hours'"
# A copy that is not ready after 10 minutes was abandoned halfway.
_EXPIRED = """
SELECT copy_id FROM demo.copies
WHERE created_at <= now() - CASE WHEN ready THEN interval '24 hours' ELSE interval '10 minutes' END
ORDER BY created_at LIMIT %s
"""


class Busy(Exception):
    """Every place is taken."""


class NoCopy(Exception):
    """There is no such copy, or it has ended."""


class _CopyStore(CaseStore):
    """The cases of one copy, which can be removed between two statements."""

    @contextmanager
    def _connect(self) -> Iterator:
        try:
            with super()._connect() as connection:
                yield connection
        except NoTables as error:
            raise NoCopy from error


class Copies:
    def __init__(self, url: str, limit: int = 200):
        self._url = url
        self._limit = limit

    def create_tables(self) -> None:
        """Safe to repeat."""
        with self._connect() as connection:
            _one_at_a_time(connection)
            connection.execute(_CREATE)

    def start(self, replace: str | None = None) -> str:
        """Make a new copy and return its ID. `replace` is the visitor's old one."""
        if _is_id(replace):
            self._remove(replace)
        self.remove_expired(_REMOVED_AT_START)
        copy_id = secrets.token_hex(16)
        with self._connect() as connection:
            _one_at_a_time(connection)
            (count,) = connection.execute("SELECT count(*) FROM demo.copies").fetchone()
            if count >= self._limit:
                raise Busy
            connection.execute("INSERT INTO demo.copies (copy_id) VALUES (%s)", (copy_id,))
        try:
            fill(self._store(copy_id))
            with self._connect() as connection:
                connection.execute(
                    "UPDATE demo.copies SET ready = true WHERE copy_id = %s", (copy_id,)
                )
        except Exception:
            # If this fails too, remove_expired does it later.
            with suppress(DatabaseProblem):
                self._remove(copy_id)
            raise
        return copy_id

    def open(self, copy_id: str | None) -> CaseStore:
        if not _is_id(copy_id):
            raise NoCopy
        with self._connect() as connection:
            query = f"SELECT 1 FROM demo.copies WHERE copy_id = %s AND {_LIVE}"
            if connection.execute(query, (copy_id,)).fetchone() is None:
                raise NoCopy
        return self._store(copy_id)

    def remove_expired(self, most: int | None = None) -> int:
        """Remove old copies, the oldest first, and return how many."""
        with self._connect() as connection:
            expired = connection.execute(_EXPIRED, (most,)).fetchall()
        return sum(self._remove(copy_id) for (copy_id,) in expired)

    def _remove(self, copy_id: str) -> bool:
        """One transaction for each copy, because many at once could use up the lock table."""
        with self._connect() as connection:
            # Someone else may be removing the same copy now.
            found = connection.execute(
                "SELECT 1 FROM demo.copies WHERE copy_id = %s FOR UPDATE SKIP LOCKED", (copy_id,)
            ).fetchone()
            if found is None:
                return False
            schema = sql.Identifier(_schema(copy_id))
            connection.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(schema))
            connection.execute("DELETE FROM demo.copies WHERE copy_id = %s", (copy_id,))
            return True

    def _store(self, copy_id: str) -> CaseStore:
        return _CopyStore(self._url, _schema(copy_id), _CONNECT_TIMEOUT)

    @contextmanager
    def _connect(self) -> Iterator[psycopg.Connection]:
        """One transaction, with every failure explained."""
        try:
            with psycopg.connect(self._url, connect_timeout=_CONNECT_TIMEOUT) as connection:
                yield connection
        except psycopg.Error as error:
            raise DatabaseProblem(explain(error)) from error


def _is_id(value: str | None) -> bool:
    return value is not None and re.fullmatch("[0-9a-f]{32}", value) is not None


def _schema(copy_id: str) -> str:
    return f"copy_{copy_id}"


def _one_at_a_time(connection: psycopg.Connection) -> None:
    """Until the transaction ends."""
    connection.execute("SELECT pg_advisory_xact_lock(hashtext('demo.copies'))")
