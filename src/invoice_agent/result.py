"""What the agent proposes for one case. The server reads it too, so no agent package is needed."""

from typing import Any, Literal

from invoice_agent.base import Record
from invoice_agent.matching import Settlement
from invoice_agent.models import ExceptionType, Invoice


class ToolStep(Record):
    """One call to a tool: what the agent asked, and the answer it was given."""

    name: str
    arguments: dict[str, Any]
    output: str


class Result(Record):
    case_id: str
    status: Literal["clean", "proposed", "needs_person"]
    # Both are None if the case stopped before they were known.
    exception_type: ExceptionType | None = None
    settlement: Settlement | None = None
    clause_id: str | None = None
    amended_by: str | None = None
    reason: str = ""
    # None if it could not be read.
    invoice: Invoice | None = None
    model_calls: int
    input_tokens: int
    output_tokens: int
    model_seconds: float
    # What the agent looked up. Empty with one prompt, and in cases saved before this was recorded.
    steps: tuple[ToolStep, ...] = ()


def clause_title(result: Result) -> str:
    if result.clause_id is None:
        return "No contract clause applies"
    line = f"Clause {result.clause_id}"
    if result.amended_by:
        number = result.amended_by.removeprefix("A").partition(".")[0]
        line += f", as changed by Amendment {number}"
    return line
