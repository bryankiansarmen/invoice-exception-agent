"""Saved cases. The model proposes an amount, and only a person's decision can post one."""

import json
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from typing import Any, Literal, get_args

import psycopg
from psycopg import sql

from invoice_agent.base import Record
from invoice_agent.case_tables import CREATE, DROP, UPGRADE
from invoice_agent.database import explain
from invoice_agent.models import CaseRecords, Invoice
from invoice_agent.money import format_php
from invoice_agent.result import Result

Status = Literal["waiting", "outdated", "approved", "posted", "closed", "rejected"]
DecisionAction = Literal["approved", "edited", "rejected"]
_ACTIONS = get_args(DecisionAction)

# JSON is read as text, so that pydantic checks it.
_CASE = "SELECT status, records::text, pdf FROM {schema}.cases WHERE case_id = %s"
_LATEST = """
SELECT proposal_id, method, model, created_at, records::text, result::text
FROM {schema}.proposals WHERE case_id = %s ORDER BY proposal_id DESC LIMIT 1
"""
_LOG = """
SELECT at, event, reviewer, details FROM {schema}.log WHERE case_id = %s ORDER BY log_id
"""
_SUMMARIES = """
SELECT DISTINCT ON (c.case_id) c.case_id, c.status, p.proposal_id, p.result::text,
    c.records::text <> p.records::text, d.amount
FROM {schema}.cases c
JOIN {schema}.proposals p ON p.case_id = c.case_id
LEFT JOIN {schema}.decisions d ON d.case_id = c.case_id
ORDER BY c.case_id, p.proposal_id DESC
"""


class CaseError(Exception):
    """A case could not be saved, read or decided. The message is written for the user."""


class NotSaved(CaseError):
    """The case is not saved, or no case is."""


class NoTables(NotSaved):
    """The schema has no cases, or does not exist."""


class DatabaseProblem(CaseError):
    """The database could not be used."""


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


class CaseSummary(Record):
    case_id: str
    status: Status
    # The latest proposal.
    proposal_id: int
    result: Result
    needs_processing: bool
    # What a person decided. None if nobody did yet, or if the invoice was rejected.
    amount: int | None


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
        return _needs_processing(self.status, self.records != self.proposal.records)

    @property
    def summary(self) -> CaseSummary:
        amounts = [entry.details["amount"] for entry in self.log if entry.event in _ACTIONS]
        return CaseSummary(
            case_id=self.case_id,
            status=self.status,
            proposal_id=self.proposal.proposal_id,
            result=self.proposal.result,
            needs_processing=self.needs_processing,
            amount=amounts[-1] if amounts else None,
        )


class Posting(Record):
    case_id: str
    amount: int
    already_posted: bool


class OrderChange(Record):
    order_number: str
    sku: str
    before: int
    after: int


class _Connection:
    """Fills in the schema of every statement.

    A search_path would not do, because a connection pool shares it between programs.
    """

    def __init__(self, raw: psycopg.Connection, schema: str):
        self.raw = raw
        self._schema = sql.Identifier(schema)

    def execute(self, statement: str, values: tuple | None = None) -> psycopg.Cursor:
        return self.raw.execute(sql.SQL(statement).format(schema=self._schema), values)


class CaseStore:
    def __init__(self, url: str, schema: str = "invoice_agent", connect_timeout: int = 3):
        self._url = url
        self._schema = schema
        self._connect_timeout = connect_timeout

    def create_tables(self) -> None:
        """Safe to repeat. Saved cases stay as they are, also those of an older version."""
        self._prepare_tables(create=True)

    def upgrade_tables(self) -> None:
        """Only bring tables of an older version up to date. Safe to repeat."""
        self._prepare_tables(create=False)

    def _prepare_tables(self, create: bool) -> None:
        with self._connect() as connection:
            # One program at a time, because two cannot create the same schema at once.
            cases, claims = (
                sql.Identifier(self._schema, table).as_string()
                for table in ("cases", "invoice_claims")
            )
            connection.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (cases,))
            # CREATE locks tables that exist too, which can deadlock with a decision.
            has_cases, has_claims = connection.execute(
                "SELECT to_regclass(%s) IS NOT NULL, to_regclass(%s) IS NOT NULL", (cases, claims)
            ).fetchone()
            if has_cases and not has_claims:
                connection.execute(UPGRADE)
            elif create and not has_cases:
                connection.execute(CREATE)

    def find(self, case_id: str) -> SavedCase | None:
        with self._connect() as connection:
            # All three queries see the same moment, even if someone decides the case meanwhile.
            connection.raw.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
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
            CaseSummary(
                case_id=case_id,
                status=status,
                proposal_id=proposal_id,
                result=Result.model_validate_json(result),
                needs_processing=_needs_processing(status, changed),
                amount=amount,
            )
            for case_id, status, proposal_id, result, changed, amount in rows
        ]

    def save_proposal(
        self, records: CaseRecords, pdf: bytes, result: Result, method: str, model: str
    ) -> int:
        """Save what was proposed from these records, unless they changed in the meantime.

        Return the number of the proposal.
        """
        case_id = result.case_id
        stored = records.model_dump_json()
        with self._connect() as connection:
            is_new = connection.execute(
                "INSERT INTO {schema}.cases (case_id, status, records, pdf) "
                "VALUES (%s, 'waiting', %s, %s) ON CONFLICT DO NOTHING",
                (case_id, stored, pdf),
            ).rowcount
            if not is_new:
                status, on_file = _lock(connection, case_id)
                latest = _latest_proposal(connection, case_id)
                if not _needs_processing(status, on_file != latest.records):
                    raise CaseError(f"{case_id} is already saved.")
                if on_file != records:
                    raise CaseError(
                        f"The records of {case_id} changed while it was being processed. "
                        "Run `invoice-agent process` again."
                    )
                _set_status(connection, case_id, "waiting")
            (proposal_id,) = connection.execute(
                "INSERT INTO {schema}.proposals (case_id, method, model, records, result) "
                "VALUES (%s, %s, %s, %s, %s) RETURNING proposal_id",
                (case_id, method, model, stored, result.model_dump_json()),
            ).fetchone()
            payable = result.settlement.payable if result.settlement else None
            details = {"proposal_id": proposal_id, "status": result.status, "payable": payable}
            _add_to_log(connection, case_id, "proposed", details)
            return proposal_id

    def count_proposals(self, case_id: str) -> int:
        """Of a case that is saved or not."""
        with self._connect() as connection:
            (count,) = connection.execute(
                "SELECT count(*) FROM {schema}.proposals WHERE case_id = %s", (case_id,)
            ).fetchone()
        return count

    def approve(self, case_id: str, proposal_id: int, reviewer: str) -> Status:
        """Post the proposed amount.

        This and the two methods below return the new status. "outdated" means that the records
        changed, so nothing was decided. A CaseError means that nothing was changed.
        """
        return self._decide(case_id, proposal_id, reviewer, "approved", None, "", post=True)

    def edit(
        self, case_id: str, proposal_id: int, reviewer: str, amount: int, reason: str
    ) -> Status:
        """Post another amount."""
        return self._decide(case_id, proposal_id, reviewer, "edited", amount, reason, post=True)

    def reject(self, case_id: str, proposal_id: int, reviewer: str, reason: str) -> Status:
        """Refuse the invoice, and post nothing."""
        return self._decide(case_id, proposal_id, reviewer, "rejected", None, reason, post=True)

    def decide(
        self,
        case_id: str,
        proposal_id: int,
        reviewer: str,
        action: DecisionAction,
        amount: int | None = None,
        reason: str = "",
    ) -> Status:
        """Save a decision with the same checks, and leave the posting to `post_approved`.

        The new status is "approved" if there is an amount to post.
        """
        if (action == "edited") != (amount is not None):
            raise CaseError("Give an amount to edit it, and only then.")
        return self._decide(case_id, proposal_id, reviewer, action, amount, reason, post=False)

    def post_approved(self, case_id: str, proposal_id: int) -> Posting:
        """Post the amount that a person decided on. Safe to repeat."""
        with self._connect() as connection:
            status, _ = _lock(connection, case_id)
            if status not in ("approved", "posted"):
                raise CaseError(f"{case_id} is {status}, so nothing was posted.")
            decided, amount, reviewer = connection.execute(
                "SELECT proposal_id, amount, reviewer FROM {schema}.decisions WHERE case_id = %s",
                (case_id,),
            ).fetchone()
            if proposal_id != decided:
                raise CaseError(
                    f"The decision on {case_id} is about proposal {decided}, not {proposal_id}. "
                    "Nothing was posted."
                )
            if status == "approved":
                # Nobody can add a proposal after the decision, so the latest is the decided one.
                invoice = _latest_proposal(connection, case_id).result.invoice
                _post(connection, case_id, amount, invoice, reviewer)
            return Posting(case_id=case_id, amount=amount, already_posted=status == "posted")

    def _decide(
        self,
        case_id: str,
        proposal_id: int,
        reviewer: str,
        action: DecisionAction,
        amount: int | None,
        reason: str,
        post: bool,
    ) -> Status:
        reviewer, reason = _storable(reviewer), _storable(reason)
        if not reviewer:
            raise CaseError("Give the name of the reviewer.")
        with self._connect() as connection:
            status, records = _lock(connection, case_id)
            proposal = _latest_proposal(connection, case_id)
            _check_can_be_decided(case_id, status, proposal, proposal_id)
            invoice = proposal.result.invoice
            if action != "rejected":
                if invoice is None:
                    raise CaseError(
                        f"The invoice of {case_id} could not be read, so it can only be rejected."
                    )
                if records != proposal.records:
                    # Returned, not raised, because an error would undo the new status.
                    _set_status(connection, case_id, "outdated")
                    details = {"proposal_id": proposal_id}
                    _add_to_log(connection, case_id, "outdated", details, reviewer)
                    return "outdated"
                if action == "approved":
                    amount = _proposed_amount(case_id, proposal)
                if not 0 <= amount <= invoice.total:
                    raise CaseError(
                        "The amount has to be from zero to the billed total, "
                        f"{format_php(invoice.total)}."
                    )
            if action != "approved" and not reason:
                raise CaseError("Give a reason.")
            if amount:
                _check_not_invoiced_before(invoice, records)

            connection.execute(
                "INSERT INTO {schema}.decisions "
                "(case_id, proposal_id, action, amount, reason, reviewer) "
                "VALUES (%s, %s, %s, %s, %s, %s)",
                (case_id, proposal_id, action, amount, reason, reviewer),
            )
            details = {"proposal_id": proposal_id, "amount": amount, "reason": reason}
            _add_to_log(connection, case_id, action, details, reviewer)
            if amount:
                _claim(connection, case_id, invoice)
                if post:
                    _post(connection, case_id, amount, invoice, reviewer)
                    return "posted"
                status = "approved"
            elif amount == 0:
                status = "closed"
                _add_to_log(connection, case_id, "closed", {}, reviewer)
            else:
                status = "rejected"
            _set_status(connection, case_id, status)
            return status

    def change_order(self, case_id: str) -> OrderChange:
        """Add 1 to the first quantity on the stored order, to show what an approval does then.

        The status stays the same, because the approval has to notice the change by itself.
        """
        with self._connect() as connection:
            status, records = _lock(connection, case_id)
            if status not in ("waiting", "outdated"):
                raise CaseError(f"{case_id} is already {status}, so its order stays as it is.")
            if not records.orders:
                raise CaseError(f"{case_id} has no order on file to change.")
            invoice = _latest_proposal(connection, case_id).result.invoice
            named = invoice.order_number if invoice else None
            numbers = [order.number for order in records.orders]
            position = numbers.index(named) if named in numbers else 0
            order = records.orders[position]
            first, *others = order.lines
            more = first.model_copy(update={"quantity": first.quantity + 1})
            orders = list(records.orders)
            orders[position] = order.model_copy(update={"lines": (more, *others)})
            changed = records.model_copy(update={"orders": tuple(orders)})
            connection.execute(
                "UPDATE {schema}.cases SET records = %s WHERE case_id = %s",
                (changed.model_dump_json(), case_id),
            )
            change = OrderChange(
                order_number=order.number,
                sku=first.sku,
                before=first.quantity,
                after=more.quantity,
            )
            _add_to_log(connection, case_id, "order_changed", change.model_dump())
            return change

    def clear(self) -> int:
        """Delete every case, decision, posting and log entry, and return how many cases."""
        with self._connect() as connection:
            (count,) = connection.execute("SELECT count(*) FROM {schema}.cases").fetchone()
            connection.execute(DROP)
        return count

    @contextmanager
    def _connect(self) -> Iterator[_Connection]:
        """One transaction, with every failure explained."""
        try:
            with psycopg.connect(self._url, connect_timeout=self._connect_timeout) as raw:
                yield _Connection(raw, self._schema)
        except psycopg.errors.UndefinedTable as error:
            if "invoice_claims" in str(error):
                raise NoTables(
                    "These cases were saved by an older version. Restart `invoice-agent-server`, "
                    "or run `invoice-agent decide`."
                ) from error
            raise NoTables("No cases are saved yet. Run `invoice-agent process` first.") from error
        except psycopg.Error as error:
            raise DatabaseProblem(explain(error)) from error


def _needs_processing(status: Status, records_changed: bool) -> bool:
    return status == "outdated" or (status == "waiting" and records_changed)


def _lock(connection: _Connection, case_id: str) -> tuple[Status, CaseRecords]:
    """Keep everyone else from changing the case until the transaction ends."""
    row = connection.execute(
        "SELECT status, records::text FROM {schema}.cases WHERE case_id = %s FOR UPDATE",
        (case_id,),
    ).fetchone()
    if row is None:
        raise _not_saved(case_id)
    return row[0], CaseRecords.model_validate_json(row[1])


def _latest_proposal(connection: _Connection, case_id: str) -> Proposal:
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


def _check_can_be_decided(
    case_id: str, status: Status, proposal: Proposal, proposal_id: int
) -> None:
    if status == "outdated":
        raise CaseError(
            f"The records of {case_id} changed after the proposal. "
            f"Run `invoice-agent process {case_id}` first."
        )
    if status != "waiting":
        raise CaseError(f"{case_id} is already {status}.")
    if proposal_id < proposal.proposal_id:
        raise CaseError(
            f"{case_id} has a newer proposal, number {proposal.proposal_id}. "
            "Look at that one first."
        )
    if proposal_id != proposal.proposal_id:
        raise CaseError(
            f"{case_id} has no proposal {proposal_id}. The latest is {proposal.proposal_id}."
        )


def _proposed_amount(case_id: str, proposal: Proposal) -> int:
    settlement = proposal.result.settlement
    if settlement is None:
        raise CaseError(f"{case_id} has no proposed amount. Edit the amount, or reject it.")
    return settlement.payable


def _check_not_invoiced_before(invoice: Invoice, records: CaseRecords) -> None:
    for earlier in records.prior_invoices:
        same_supplier = earlier.supplier_id == invoice.supplier_id
        if same_supplier and earlier.number.upper() == invoice.number.upper():
            raise CaseError(
                f"An earlier invoice from this supplier has the number {earlier.number}, so "
                "nothing can be posted. Edit the amount to zero, or reject it."
            )


def _claim(connection: _Connection, case_id: str, invoice: Invoice) -> None:
    """Keep the invoice number for this case, so that no other case can be paid for it."""
    number = _storable(invoice.number)
    claimed = connection.execute(
        "INSERT INTO {schema}.invoice_claims (case_id, supplier_id, invoice_number) "
        "VALUES (%s, %s, %s) ON CONFLICT DO NOTHING",
        (case_id, invoice.supplier_id, number),
    ).rowcount
    if not claimed:
        (status,) = connection.execute(
            "SELECT status FROM {schema}.cases JOIN {schema}.invoice_claims USING (case_id) "
            "WHERE supplier_id = %s AND upper(invoice_number) = upper(%s)",
            (invoice.supplier_id, number),
        ).fetchone()
        raise CaseError(
            f"Invoice {invoice.number} from this supplier has already been {status} for another "
            "case. Edit the amount to zero, or reject it."
        )


def _post(
    connection: _Connection, case_id: str, amount: int, invoice: Invoice, reviewer: str
) -> None:
    connection.execute(
        "INSERT INTO {schema}.postings (case_id, amount, supplier_id, invoice_number) "
        "VALUES (%s, %s, %s, %s)",
        (case_id, amount, invoice.supplier_id, _storable(invoice.number)),
    )
    details = {"amount": amount, "invoice_number": invoice.number}
    _add_to_log(connection, case_id, "posted", details, reviewer)
    _set_status(connection, case_id, "posted")


def _storable(text: str) -> str:
    """PostgreSQL text cannot hold a NUL, and a lone surrogate cannot be sent at all."""
    return text.replace("\0", " ").encode(errors="replace").decode().strip()


def _set_status(connection: _Connection, case_id: str, status: Status) -> None:
    connection.execute(
        "UPDATE {schema}.cases SET status = %s WHERE case_id = %s", (status, case_id)
    )


def _add_to_log(
    connection: _Connection,
    case_id: str,
    event: str,
    details: dict[str, Any],
    reviewer: str | None = None,
) -> None:
    connection.execute(
        "INSERT INTO {schema}.log (case_id, event, reviewer, details) VALUES (%s, %s, %s, %s)",
        (case_id, event, reviewer, json.dumps(details)),
    )


def _not_saved(case_id: str) -> NotSaved:
    return NotSaved(f"{case_id} is not saved. Run `invoice-agent process {case_id}` first.")
