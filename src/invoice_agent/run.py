"""Take one case from its invoice PDF to a proposed payment."""

import asyncio
import contextvars
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from langgraph.runtime import Runtime
from opentelemetry import context as otel_context
from opentelemetry import trace

from invoice_agent.agent import investigate
from invoice_agent.extraction import ExtractionError, extract_invoice
from invoice_agent.langfuse_client import OBSERVATION_TYPE, case_attributes
from invoice_agent.llm import Model, Reply, TracedModel
from invoice_agent.matching import Match, match_invoice, settle
from invoice_agent.models import CaseRecords, ExceptionType, Invoice
from invoice_agent.money import format_php
from invoice_agent.result import Result, clause_title
from invoice_agent.search import Search
from invoice_agent.tracing import open_span


@dataclass(frozen=True)
class CaseFiles:
    """What the graph of a case reads. None of it goes into the checkpoints."""

    records: CaseRecords
    pdf: bytes
    model: Model | None = None
    search: Search | None = None


class ProposalState(TypedDict, total=False):
    """`invoice` and `result` are JSON text, because PostgreSQL refuses a plain NUL character."""

    case_id: str
    invoice: str
    usage: dict[str, float]  # of the extraction
    result: str


def run_case(
    case_id: str,
    records: CaseRecords,
    pdf: bytes,
    model: Model,
    search: Search | None,
    on_trace: Callable[[str], None] | None = None,
) -> Result:
    """Without a search, the model reads the whole contract. `on_trace` gets the trace ID."""
    with case_span(case_id, "agent" if search else "prompt", on_trace) as span:
        files = CaseFiles(records, pdf, model, search)
        state = proposal_graph().invoke({"case_id": case_id}, context=files)
        result = Result.model_validate_json(state["result"])
        record_result(span, result)
        return result


@contextmanager
def case_span(
    case_id: str, method: str, on_trace: Callable[[str], None] | None = None
) -> Iterator[trace.Span]:
    with open_span(case_id) as span:
        span.set_attribute("openinference.span.kind", "AGENT")
        if span.is_recording():
            span.set_attribute(OBSERVATION_TYPE, "span")
            span.set_attributes(case_attributes(case_id, method))
            if on_trace:
                on_trace(trace.format_trace_id(span.get_span_context().trace_id))
        yield span


def record_result(span: trace.Span, result: Result) -> None:
    span.set_attribute("output.value", to_text(result))
    for name in ("status", "exception_type", "clause_id", "amended_by"):
        if (value := getattr(result, name)) is not None:
            span.set_attribute(f"result.{name}", str(value))


def proposal_graph() -> CompiledStateGraph:
    """Extract, match, investigate. A step that settles the case sets `result` and ends it."""
    graph = StateGraph(ProposalState, context_schema=CaseFiles)
    graph.add_node("extract", _extract)
    graph.add_node("match", _match)
    graph.add_node("investigate", _investigate)
    graph.add_edge(START, "extract")
    graph.add_conditional_edges("extract", _unless_finished("match"), ["match", END])
    graph.add_conditional_edges("match", _unless_finished("investigate"), ["investigate", END])
    graph.add_edge("investigate", END)
    return graph.compile()


def _unless_finished(step: str) -> Callable[[ProposalState], str]:
    return lambda state: END if "result" in state else step


def _extract(state: ProposalState, runtime: Runtime[CaseFiles]) -> ProposalState:
    files = runtime.context
    try:
        invoice, reply = extract_invoice(files.pdf, files.records, TracedModel(files.model))
    except ExtractionError as error:
        usage = _usage((error.reply,) if error.reply else ())
        return _finished(
            Result(case_id=state["case_id"], status="needs_person", reason=str(error), **usage)
        )
    return {"invoice": invoice.model_dump_json(), "usage": _usage((reply,))}


def _match(state: ProposalState, runtime: Runtime[CaseFiles]) -> ProposalState:
    invoice, match, known = _matched(state, runtime.context.records)
    known |= state["usage"]
    repeated = [sku for sku, n in Counter(line.sku for line in invoice.lines).items() if n > 1]
    if repeated:
        # Each line is compared with everything received, so the goods could be paid twice.
        reason = f"The invoice lists {', '.join(repeated)} more than once."
        return _finished(Result(**known, status="needs_person", reason=reason))
    if match.exception_type is ExceptionType.CLEAN:
        return _finished(Result(**known, status="clean", settlement=settle(invoice, match)))
    if match.order is None:
        reason = "No single order on file matches this invoice."
        return _finished(Result(**known, status="needs_person", reason=reason))
    return {}


def _investigate(state: ProposalState, runtime: Runtime[CaseFiles]) -> ProposalState:
    files = runtime.context
    invoice, match, known = _matched(state, files.records)
    model = TracedModel(files.model)
    investigation = _apart(
        lambda: asyncio.run(investigate(invoice, files.records, match, model, files.search))
    )
    used = _usage(investigation.replies)
    known |= {name: amount + used[name] for name, amount in state["usage"].items()}
    known["steps"] = investigation.steps
    finding = investigation.finding
    if finding is None:
        return _finished(Result(**known, status="needs_person", reason=investigation.problem))
    return _finished(
        Result(
            **known,
            status="proposed",
            settlement=finding.settlement,
            clause_id=finding.clause_id,
            amended_by=finding.amended_by,
            reason=finding.reason,
        )
    )


def _matched(state: ProposalState, records: CaseRecords) -> tuple[Invoice, Match, dict[str, Any]]:
    """The match is computed again in each step: it is not JSON, and it costs nothing."""
    invoice = Invoice.model_validate_json(state["invoice"])
    match = match_invoice(invoice, records)
    return (
        invoice,
        match,
        {
            "case_id": state["case_id"],
            "exception_type": match.exception_type,
            "invoice": invoice,
        },
    )


def _finished(result: Result) -> ProposalState:
    return {"result": result.model_dump_json()}


def _apart[T](run: Callable[[], T]) -> T:
    """Run without the outer graph's settings, or the inner one would use its checkpoints."""
    parent = otel_context.get_current()

    def with_parent() -> T:
        otel_context.attach(parent)
        return run()

    return contextvars.Context().run(with_parent)


def to_text(result: Result) -> str:
    match result.status:
        case "clean":
            lines = [f"Clean match. Total: {format_php(result.settlement.payable)}"]
        case "needs_person":
            lines = [f"Needs a person: {result.reason}"]
        case "proposed":
            lines = [
                f"{d.label}   billed {d.billed}   allowed {d.allowed}"
                for d in result.settlement.differences
            ]
            lines += [
                clause_title(result),
                f"Proposed total: {format_php(result.settlement.payable)}",
            ]
    lines.append(
        f"Model calls: {result.model_calls} "
        f"({result.input_tokens:,} tokens in, {result.output_tokens:,} out)"
    )
    return "\n".join(lines)


def _usage(replies: tuple[Reply, ...]) -> dict[str, float]:
    return {
        "model_calls": len(replies),
        "input_tokens": sum(reply.input_tokens for reply in replies),
        "output_tokens": sum(reply.output_tokens for reply in replies),
        "model_seconds": sum((reply.seconds for reply in replies), 0.0),
    }
