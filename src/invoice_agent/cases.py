"""Saved cases. The model proposes an amount, and only a person's decision can post one."""

import json
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from typing import Any, Literal

import psycopg

from invoice_agent.base import Record
from invoice_agent.case_tables import CREATE, DROP
from invoice_agent.database import explain
from invoice_agent.models import CaseRecords
from invoice_agent.run import Result

Status = Literal["waiting", "outdated", "posted", "closed", "rejected"]

# JSON is read as text, so that pydantic checks it.
_CASE = "SELECT status, records::text, pdf FROM invoice_agent.cases WHERE case_id = %s"
_LATEST = """
SELECT proposal_id, method, model, created_at, records::text, result::text
FROM invoice_agent.proposals WHERE case_id = %s ORDER BY proposal_id DESC LIMIT 1
"""
_LOG = """
SELECT at, event, reviewer, details FROM invoice_agent.log WHERE case_id = %s ORDER BY log_id
"""
_SUMMARIES = """
SELECT DISTINCT ON (case_id) case_id, status, result::text
FROM invoice_agent.cases JOIN invoice_agent.proposals USING (case_id)
ORDER BY case_id, proposal_id DESC
"""


class CaseError(Exception):
    """A case could not be saved, read or decided. The message is written for the user."""


class Proposal(Record):
    proposal_id: int
    method: str
    model: str
    created_at: datetime
    # What the proposal was based on.
    records: CaseRecords
    result: Result


class LogEntry(Record):
    at: datetime
    event: str
    reviewer: str | None
    details: dict[str, Any]


class SavedCase(Record):
    case_id: str
    status: Status
    # What is on file now.
    records: CaseRecords
    pdf: bytes
    # The latest one.
    proposal: Proposal
    # Oldest first.
    log: tuple[LogEntry, ...]

    @property
    def needs_processing(self) -> bool:
        return _needs_processing(self.status, self.records, self.proposal)


class CaseSummary(Record):
    case_id: str
    status: Status
    result: Result


class CaseStore:
    def __init__(self, url: str):
        self._url = url

    def create_tables(self) -> None:
        """Safe to repeat. Saved cases stay as they are."""
        with self._connect() as connection:
            connection.execute(CREATE)

    def find(self, case_id: str) -> SavedCase | None:
        with self._connect() as connection:
            # All three queries see the same moment, even if someone decides the case meanwhile.
            connection.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
            row = connection.execute(_CASE, (case_id,)).fetchone()
            if row is None:
                return None
            status, records, pdf = row
            entries = connection.execute(_LOG, (case_id,)).fetchall()
            return SavedCase(
                case_id=case_id,
                status=status,
                records=CaseRecords.model_validate_json(records),
                pdf=pdf,
                proposal=_latest_proposal(connection, case_id),
                log=tuple(
                    LogEntry(at=at, event=event, reviewer=reviewer, details=details)
                    for at, event, reviewer, details in entries
                ),
            )

    def load(self, case_id: str) -> SavedCase:
        saved = self.find(case_id)
        if saved is None:
            raise _not_saved(case_id)
        return saved

    def summaries(self) -> list[CaseSummary]:
        """Every case by ID, without what makes a case large."""
        with self._connect() as connection:
            rows = connection.execute(_SUMMARIES).fetchall()
        return [
            CaseSummary(case_id=case_id, status=status, result=Result.model_validate_json(result))
            for case_id, status, result in rows
        ]

    def save_proposal(
        self, records: CaseRecords, pdf: bytes, result: Result, method: str, model: str
    ) -> None:
        """Save what was proposed from these records, unless they changed in the meantime."""
        case_id = result.case_id
        stored = records.model_dump_json()
        with self._connect() as connection:
            is_new = connection.execute(
                "INSERT INTO invoice_agent.cases (case_id, status, records, pdf) "
                "VALUES (%s, 'waiting', %s, %s) ON CONFLICT DO NOTHING",
                (case_id, stored, pdf),
            ).rowcount
            if not is_new:
                status, on_file = _lock(connection, case_id)
                latest = _latest_proposal(connection, case_id)
                if not _needs_processing(status, on_file, latest):
                    raise CaseError(f"{case_id} is already saved.")
                if on_file != records:
                    raise CaseError(
                        f"The records of {case_id} changed while it was being processed. "
                        "Run `invoice-agent process` again."
                    )
                _set_status(connection, case_id, "waiting")
            (proposal_id,) = connection.execute(
                "INSERT INTO invoice_agent.proposals (case_id, method, model, records, result) "
                "VALUES (%s, %s, %s, %s, %s) RETURNING proposal_id",
                (case_id, method, model, stored, result.model_dump_json()),
            ).fetchone()
            payable = result.settlement.payable if result.settlement else None
            details = {"proposal_id": proposal_id, "status": result.status, "payable": payable}
            _add_to_log(connection, case_id, "proposed", details)

    def clear(self) -> int:
        """Delete every case, decision, posting and log entry, and return how many cases."""
        with self._connect() as connection:
            (count,) = connection.execute("SELECT count(*) FROM invoice_agent.cases").fetchone()
            connection.execute(DROP)
        return count

    @contextmanager
    def _connect(self) -> Iterator[psycopg.Connection]:
        """One transaction, with every failure explained."""
        try:
            with psycopg.connect(self._url, connect_timeout=3) as connection:
                yield connection
        except psycopg.errors.UndefinedTable as error:
            raise CaseError("No cases are saved yet. Run `invoice-agent process` first.") from error
        except psycopg.Error as error:
            raise CaseError(explain(error)) from error


def _needs_processing(status: Status, records: CaseRecords, proposal: Proposal) -> bool:
    return status == "outdated" or (status == "waiting" and records != proposal.records)


def _lock(connection: psycopg.Connection, case_id: str) -> tuple[Status, CaseRecords]:
    """Keep everyone else from changing the case until the transaction ends."""
    row = connection.execute(
        "SELECT status, records::text FROM invoice_agent.cases WHERE case_id = %s FOR UPDATE",
        (case_id,),
    ).fetchone()
    if row is None:
        raise _not_saved(case_id)
    return row[0], CaseRecords.model_validate_json(row[1])


def _latest_proposal(connection: psycopg.Connection, case_id: str) -> Proposal:
    proposal_id, method, model, created_at, records, result = connection.execute(
        _LATEST, (case_id,)
    ).fetchone()
    return Proposal(
        proposal_id=proposal_id,
        method=method,
        model=model,
        created_at=created_at,
        records=CaseRecords.model_validate_json(records),
        result=Result.model_validate_json(result),
    )


def _set_status(connection: psycopg.Connection, case_id: str, status: Status) -> None:
    connection.execute(
        "UPDATE invoice_agent.cases SET status = %s WHERE case_id = %s", (status, case_id)
    )


def _add_to_log(
    connection: psycopg.Connection,
    case_id: str,
    event: str,
    details: dict[str, Any],
    reviewer: str | None = None,
) -> None:
    connection.execute(
        "INSERT INTO invoice_agent.log (case_id, event, reviewer, details) VALUES (%s, %s, %s, %s)",
        (case_id, event, reviewer, json.dumps(details)),
    )


def _not_saved(case_id: str) -> CaseError:
    return CaseError(f"{case_id} is not saved. Run `invoice-agent process {case_id}` first.")
