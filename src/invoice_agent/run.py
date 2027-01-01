"""Take one case from its invoice PDF to a proposed payment."""

import asyncio
from collections import Counter
from collections.abc import Callable

from opentelemetry import trace

from invoice_agent.agent import investigate
from invoice_agent.extraction import ExtractionError, extract_invoice
from invoice_agent.langfuse_client import OBSERVATION_TYPE, case_attributes
from invoice_agent.llm import Model, Reply, TracedModel
from invoice_agent.matching import match_invoice, settle
from invoice_agent.models import CaseRecords, ExceptionType
from invoice_agent.money import format_php
from invoice_agent.result import Result, clause_title
from invoice_agent.search import Search
from invoice_agent.tracing import open_span


def run_case(
    case_id: str,
    records: CaseRecords,
    pdf: bytes,
    model: Model,
    search: Search | None,
    on_trace: Callable[[str], None] | None = None,
) -> Result:
    """Without a search, the model reads the whole contract. `on_trace` gets the trace ID."""
    with open_span(case_id) as span:
        span.set_attribute("openinference.span.kind", "AGENT")
        if span.is_recording():
            span.set_attribute(OBSERVATION_TYPE, "span")
            span.set_attributes(case_attributes(case_id, "agent" if search else "prompt"))
            if on_trace:
                on_trace(trace.format_trace_id(span.get_span_context().trace_id))
        result = _run_case(case_id, records, pdf, TracedModel(model), search)
        span.set_attribute("output.value", to_text(result))
        for name in ("status", "exception_type", "clause_id", "amended_by"):
            if (value := getattr(result, name)) is not None:
                span.set_attribute(f"result.{name}", str(value))
        return result


def _run_case(
    case_id: str, records: CaseRecords, pdf: bytes, model: Model, search: Search | None
) -> Result:
    try:
        invoice, reply = extract_invoice(pdf, records, model)
    except ExtractionError as error:
        replies = (error.reply,) if error.reply else ()
        return Result(case_id=case_id, status="needs_person", reason=str(error), **_usage(replies))

    match = match_invoice(invoice, records)
    known = {"case_id": case_id, "exception_type": match.exception_type, "invoice": invoice}
    repeated = [sku for sku, n in Counter(line.sku for line in invoice.lines).items() if n > 1]
    if repeated:
        # Each line is compared with everything received, so the goods could be paid twice.
        reason = f"The invoice lists {', '.join(repeated)} more than once."
        return Result(**known, status="needs_person", reason=reason, **_usage((reply,)))
    if match.exception_type is ExceptionType.CLEAN:
        return Result(
            **known, status="clean", settlement=settle(invoice, match), **_usage((reply,))
        )
    if match.order is None:
        reason = "No single order on file matches this invoice."
        return Result(**known, status="needs_person", reason=reason, **_usage((reply,)))

    investigation = asyncio.run(investigate(invoice, records, match, model, search))
    usage = _usage((reply, *investigation.replies))
    steps = investigation.steps
    finding = investigation.finding
    if finding is None:
        return Result(
            **known, status="needs_person", reason=investigation.problem, steps=steps, **usage
        )
    return Result(
        **known,
        status="proposed",
        settlement=finding.settlement,
        clause_id=finding.clause_id,
        amended_by=finding.amended_by,
        reason=finding.reason,
        steps=steps,
        **usage,
    )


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
