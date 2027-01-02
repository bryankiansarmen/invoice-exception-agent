"""What a person sees of a saved case. The rules for deciding it are in cases.py."""

import json
from datetime import date
from typing import Literal

from pydantic import TypeAdapter, ValidationError

from invoice_agent.base import Clause, Record
from invoice_agent.cases import CaseSummary, LogEntry, SavedCase, Status
from invoice_agent.emails import Email, draft_email
from invoice_agent.matching import Difference
from invoice_agent.models import Contract, ExceptionType, Receipt
from invoice_agent.money import format_php
from invoice_agent.result import Result, ToolStep, clause_title

Tab = Literal["waiting", "clean", "done"]
Action = Literal["approve", "edit", "reject"]

_TITLES = {
    ExceptionType.CLEAN: "No differences found",
    ExceptionType.UNIT_PRICE: "Unit price differs",
    ExceptionType.QUANTITY: "Quantity differs",
    ExceptionType.DUPLICATE: "Billed before",
    ExceptionType.ORDER_NUMBER: "Order number differs",
    ExceptionType.TAX_TOTAL: "Tax or total differs",
    ExceptionType.CHARGE: "Charge differs",
}
_DECIDED = {"approved": "Approved", "edited": "Edited", "rejected": "Rejected"}


class CaseRow(Record):
    case_id: str
    proposal_id: int
    tab: Tab
    status: Status
    title: str
    supplier: str | None
    invoice_number: str | None
    billed: str | None
    proposed: str | None
    # What a person decided to post.
    approved: str | None
    needs_processing: bool
    contract_not_checked: bool


class Decision(Record):
    action: str
    amount: str | None
    reason: str
    reviewer: str


class ShownDifference(Difference):
    # The supplier chose the name of a charge. All other labels are ours.
    label_copied: bool


class ShownStep(Record):
    """What the agent looked up. The answer is either clauses or text."""

    tool: str
    asked: str
    clauses: tuple[Clause, ...]
    text: str


# What the tools return for an order and a receipt: as on file, but with amounts as text.
class _OrderLine(Record):
    sku: str
    description: str
    quantity: int
    unit_price: str


class _Order(Record):
    number: str
    supplier_id: str
    issue_date: date
    lines: tuple[_OrderLine, ...]


_ORDER_OR_RECEIPT = TypeAdapter(_Order | Receipt)


class CaseView(Record):
    row: CaseRow
    # What a person can do now.
    actions: tuple[Action, ...]
    differences: tuple[ShownDifference, ...]
    # None if the contract was not read.
    clause_title: str | None
    # The clause that applies, then its amendment.
    clauses: tuple[Clause, ...]
    reason: str
    # The one that the proposal is based on.
    contract: Contract
    decision: Decision | None
    # The draft to the supplier, if less than the billed total was approved.
    email: Email | None
    log: tuple[str, ...]
    steps: tuple[ShownStep, ...]
    # Only in the public demo: what the visitor has to know about this case.
    note: str | None = None


def case_row(summary: CaseSummary) -> CaseRow:
    result = summary.result
    invoice, settlement = result.invoice, result.settlement
    return CaseRow(
        case_id=summary.case_id,
        proposal_id=summary.proposal_id,
        tab=_tab(summary),
        status=summary.status,
        title=_title(result),
        supplier=invoice.supplier_name if invoice else None,
        invoice_number=invoice.number if invoice else None,
        billed=format_php(invoice.total) if invoice else None,
        proposed=format_php(settlement.payable) if settlement else None,
        approved=_amount(summary.amount),
        needs_processing=summary.needs_processing,
        contract_not_checked=result.exception_type is ExceptionType.CLEAN,
    )


def case_view(saved: SavedCase, note: str | None = None) -> CaseView:
    result = saved.proposal.result
    contract = saved.proposal.records.contract
    found = result.settlement.differences if result.settlement else ()
    differences = tuple(_shown(difference) for difference in found)
    decision = _decision(saved)
    email = None
    if decision:
        as_proposed = decision.action == "Approved"
        email = draft_email(result, differences, saved.summary.amount, decision.reason, as_proposed)
    by_id = {clause.clause_id: clause for clause in contract.clauses}
    return CaseView(
        row=case_row(saved.summary),
        actions=_actions(saved),
        differences=differences,
        clause_title=clause_title(result) if result.status == "proposed" else None,
        clauses=tuple(by_id[x] for x in (result.clause_id, result.amended_by) if x in by_id),
        reason=result.reason,
        contract=contract,
        decision=decision,
        email=email,
        log=tuple(log_line(entry) for entry in saved.log),
        steps=tuple(_shown_step(step) for step in result.steps),
        note=note,
    )


def _shown_step(step: ToolStep) -> ShownStep:
    values = step.arguments.values()
    asked = ", ".join(v if isinstance(v, str) else json.dumps(v) for v in values)
    clauses, text = (), step.output
    # Not splitlines, which also splits at characters that a clause can contain.
    lines = text.split("\n")
    if text == "[]":
        text = "Nothing found."
    else:
        try:
            clauses = tuple(Clause.model_validate_json(line) for line in lines)
            text = ""
        except ValidationError:
            text = _in_words(lines) or text
    return ShownStep(tool=step.name, asked=asked, clauses=clauses, text=text)


def _in_words(lines: list[str]) -> str | None:
    """Orders and receipts for a person to read, or None if it is something else."""
    try:
        records = [_ORDER_OR_RECEIPT.validate_json(line) for line in lines]
    except ValidationError:
        return None
    shown = []
    for record in records:
        if isinstance(record, _Order):
            shown.append(
                f"Order {record.number} from supplier {record.supplier_id}, {record.issue_date}"
            )
            shown += [
                f"{x.sku} {x.description}: {x.quantity:,} at {x.unit_price}" for x in record.lines
            ]
        else:
            shown.append(f"Receipt for order {record.order_number}, {record.received_date}")
            shown += [f"{x.sku}: {x.quantity:,}" for x in record.lines]
    return "\n".join(shown)


def log_line(entry: LogEntry) -> str:
    details = entry.details
    parts = [f"{entry.at.astimezone():%Y-%m-%d %H:%M}  {entry.event}"]
    if "proposal_id" in details:
        parts.append(f"proposal {details['proposal_id']}")
    amount = details.get("amount", details.get("payable"))
    if amount is not None:
        parts.append(format_php(amount))
    if entry.event == "order_changed":
        parts.append(
            f"{details['order_number']}, {details['sku']}: "
            f"{details['before']:,} to {details['after']:,}"
        )
    if entry.reviewer:
        parts.append(f"by {entry.reviewer}")
    if details.get("reason"):
        parts.append(details["reason"])
    return "  ".join(parts)


def outcome(status: Status, saved: SavedCase) -> str:
    """Say what a decision did. `saved` is the case after it."""
    case_id = saved.case_id
    if status == "outdated":
        return (
            f"The records of {case_id} changed after the proposal, so nothing was posted. "
            f"Run `invoice-agent process {case_id}` to get a new proposal."
        )
    if status == "posted":
        return f"{case_id}: posted {_amount(saved.summary.amount)}"
    if status == "approved":
        return f"{case_id}: approved {_amount(saved.summary.amount)}, not posted yet"
    return f"{case_id}: {status}, nothing was posted"


def _tab(summary: CaseSummary) -> Tab:
    if summary.status not in ("waiting", "outdated"):
        return "done"
    if summary.result.status == "clean" and not summary.needs_processing:
        return "clean"
    return "waiting"


def _title(result: Result) -> str:
    if result.invoice is None:
        return "Invoice could not be read"
    # An invoice that lists an item twice needs a person, although each line matches.
    clean = result.exception_type is ExceptionType.CLEAN
    if result.exception_type is None or (clean and result.status == "needs_person"):
        return "Needs a person"
    return _TITLES[result.exception_type]


def _actions(saved: SavedCase) -> tuple[Action, ...]:
    if saved.status != "waiting" or saved.needs_processing:
        return ()
    result = saved.proposal.result
    if result.invoice is None:
        return ("reject",)
    if result.settlement is None or result.settlement.payable > result.invoice.total:
        return ("edit", "reject")
    return ("approve", "edit", "reject")


def _shown(difference: Difference) -> ShownDifference:
    """The labels in matching.py start with the kind of difference."""
    kind, _, rest = difference.label.partition(" ")
    is_charge = kind == "charge"
    return ShownDifference(
        label=rest if is_charge else f"{kind.replace('_', ' ').capitalize()} {rest}".rstrip(),
        label_copied=is_charge,
        billed=difference.billed,
        allowed=difference.allowed,
    )


def _decision(saved: SavedCase) -> Decision | None:
    for entry in saved.log:
        if entry.event in _DECIDED:
            return Decision(
                action=_DECIDED[entry.event],
                amount=_amount(entry.details["amount"]),
                reason=entry.details["reason"],
                reviewer=entry.reviewer,
            )
    return None


def _amount(centavos: int | None) -> str | None:
    return None if centavos is None else format_php(centavos)
