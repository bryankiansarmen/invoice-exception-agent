import json

import pytest
from fakes import FakeModel, call, printed, says, word_search
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import START, StateGraph
from test_tracing import _traced

from invoice_agent.generator import generate
from invoice_agent.llm import Message, ModelError, Reply, UnreadableReply
from invoice_agent.matching import Difference, Settlement
from invoice_agent.models import ExceptionType
from invoice_agent.pdf import render_invoice
from invoice_agent.prompts import MAX_MODEL_CALLS
from invoice_agent.result import Result
from invoice_agent.run import (
    CaseFiles,
    ProposalState,
    case_span,
    proposal_graph,
    run_case,
    to_text,
)

CASES = [(c, a) for c, a in generate(7) if a.split == "dev"]
NO_CLAUSE = call("submit_finding", clause_id=None, reason="None fits.")


def _find(variant):
    return next((c, a) for c, a in CASES if a.variant == variant)


def _run(case, *replies):
    fake = FakeModel(replies)
    pdf = render_invoice(case.invoice, case.layout)
    return run_case(case.case_id, case.records, pdf, fake, word_search(case.records)), fake


def test_a_clean_case_never_reaches_the_agent():
    case, answer = _find("plain")
    result, fake = _run(case, says(printed(case.invoice)))
    assert result.status == "clean" and result.exception_type is ExceptionType.CLEAN
    assert result.settlement.payable == answer.payable
    assert result.model_calls == len(fake.requests) == 1


def test_a_mismatch_is_investigated():
    case, answer = _find("no_clause")
    result, _ = _run(case, says(printed(case.invoice)), NO_CLAUSE)
    assert result.status == "proposed" and result.exception_type is answer.exception_type
    assert result.settlement.payable == answer.payable
    assert result.reason == "None fits."
    assert (result.model_calls, result.input_tokens, result.output_tokens) == (2, 200, 20)


def test_an_unreadable_invoice_needs_a_person():
    case, _ = _find("plain")
    result, _ = _run(case, says(printed(case.invoice, total="PHP 1.00")))
    assert result.status == "needs_person" and "amounts" in result.reason
    assert (result.settlement, result.exception_type) == (None, None)
    assert (result.model_calls, result.input_tokens) == (1, 100)


UNREADABLE = UnreadableReply(
    Reply(message=Message(role="model"), input_tokens=100, output_tokens=10)
)


def test_an_unreadable_reply_about_the_invoice_needs_a_person():
    case, _ = _find("plain")
    result, _ = _run(case, UNREADABLE)
    assert result.status == "needs_person" and "cannot be read" in result.reason
    assert (result.model_calls, result.input_tokens, result.output_tokens) == (1, 100, 10)


def test_an_unreadable_reply_of_the_agent_needs_a_person():
    case, _ = _find("no_clause")
    search = call("search_contract", query="price")
    result, fake = _run(case, says(printed(case.invoice)), search, UNREADABLE)
    assert result.status == "needs_person" and "cannot be read" in result.reason
    assert result.settlement is None and len(result.steps) == 1
    assert result.model_calls == len(fake.requests) == 3
    assert (result.input_tokens, result.output_tokens) == (300, 30)


def test_a_file_that_is_not_a_pdf_uses_no_calls():
    case, _ = _find("plain")
    result = run_case(case.case_id, case.records, b"text", FakeModel([]), word_search(case.records))
    assert result.status == "needs_person" and result.model_calls == 0


def test_an_invoice_without_an_order_needs_a_person():
    case, _ = _find("plain")
    case = case.model_copy(update={"orders": ()})
    result, _ = _run(case, says(printed(case.invoice)))
    assert result.status == "needs_person" and result.settlement is None
    assert "order" in result.reason and result.model_calls == 1


def test_a_finding_without_evidence_needs_a_person():
    case, _ = _find("no_clause")
    bad = call(
        "submit_finding",
        clause_id="99.9",
        kind="short_delivery",
        limit="5%",
        start="2026-01-01",
        end="2026-12-31",
        reason="x",
    )
    result, _ = _run(case, says(printed(case.invoice)), bad)
    assert result.status == "needs_person" and result.settlement is None
    assert "99.9" in result.reason and result.model_calls == 2
    assert result.invoice == case.invoice


def test_a_result_carries_the_invoice_that_was_read():
    case, _ = _find("plain")
    clean, _ = _run(case, says(printed(case.invoice)))
    no_order, _ = _run(case.model_copy(update={"orders": ()}), says(printed(case.invoice)))
    exception, _ = _find("no_clause")
    proposed, _ = _run(exception, says(printed(exception.invoice)), NO_CLAUSE)
    assert clean.invoice == no_order.invoice == case.invoice
    assert proposed.invoice == exception.invoice


def test_a_result_has_no_invoice_if_reading_failed():
    case, _ = _find("plain")
    result, _ = _run(case, says("nonsense"))
    assert result.status == "needs_person" and result.invoice is None


def test_a_result_survives_json():
    case, _ = _find("no_clause")
    result, _ = _run(case, says(printed(case.invoice)), NO_CLAUSE)
    assert Result.model_validate_json(result.model_dump_json()) == result


def test_a_model_failure_is_not_a_result():
    case, _ = _find("no_clause")
    with pytest.raises(ModelError):
        _run(case, says(printed(case.invoice)), ModelError("No quota."))


def _result(**changes):
    values = {
        "case_id": "case-001",
        "status": "proposed",
        "exception_type": ExceptionType.UNIT_PRICE,
        "settlement": Settlement(
            payable=12_320_000,
            differences=(
                Difference(
                    label="unit_price BLT-010", billed="PHP 1,150.00", allowed="PHP 1,100.00"
                ),
            ),
        ),
        "clause_id": "14.2",
        "amended_by": "A2.1",
        "reason": "",
        "model_calls": 5,
        "input_tokens": 6120,
        "output_tokens": 410,
        "model_seconds": 12.5,
    }
    return Result(**values | changes)


CALLS = "Model calls: 5 (6,120 tokens in, 410 out)"


def test_a_proposal_as_text():
    assert to_text(_result()) == (
        "unit_price BLT-010   billed PHP 1,150.00   allowed PHP 1,100.00\n"
        "Clause 14.2, as changed by Amendment 2\n"
        "Proposed total: PHP 123,200.00\n"
        f"{CALLS}"
    )


def test_the_clause_line_without_an_amendment_or_a_clause():
    assert "\nClause 14.2\n" in to_text(_result(amended_by=None))
    without = to_text(_result(clause_id=None, amended_by=None))
    assert "\nNo contract clause applies\n" in without


def test_other_results_as_text():
    clean = _result(status="clean", settlement=Settlement(payable=115_000, differences=()))
    assert to_text(clean) == f"Clean match. Total: PHP 1,150.00\n{CALLS}"
    person = _result(status="needs_person", settlement=None, reason="No order fits.")
    assert to_text(person) == f"Needs a person: No order fits.\n{CALLS}"


def test_an_item_listed_twice_needs_a_person():
    # Each line would be compared with everything received, and paid twice.
    case, _ = _find("plain")
    invoice = case.invoice
    lines = invoice.lines * 2
    subtotal, tax = invoice.subtotal * 2, invoice.tax * 2
    changes = {"lines": lines, "subtotal": subtotal, "tax": tax, "total": subtotal + tax}
    case = case.model_copy(update={"invoice": invoice.model_copy(update=changes)})
    result, _ = _run(case, says(printed(case.invoice)))
    assert result.status == "needs_person" and result.settlement is None
    assert invoice.lines[0].sku in result.reason and result.model_calls == 1
    assert result.invoice == case.invoice


def test_steps_are_kept_when_there_is_no_finding():
    case, _ = _find("no_clause")
    searches = [call("search_contract", query="price")] * MAX_MODEL_CALLS
    result, _ = _run(case, says(printed(case.invoice)), *searches)
    assert result.status == "needs_person"
    assert [step.name for step in result.steps] == ["search_contract"] * MAX_MODEL_CALLS


def test_steps_are_kept_with_a_proposal():
    case, _ = _find("no_clause")
    search = call("search_contract", query="price")
    result, _ = _run(case, says(printed(case.invoice)), search, NO_CLAUSE)
    assert result.status == "proposed"
    assert [step.arguments for step in result.steps] == [{"query": "price"}]


def test_one_prompt_has_no_steps():
    case, _ = _find("no_clause")
    fake = FakeModel([says(printed(case.invoice)), NO_CLAUSE])
    pdf = render_invoice(case.invoice, case.layout)
    result = run_case(case.case_id, case.records, pdf, fake, None)
    assert result.status == "proposed" and result.steps == ()


def test_a_result_without_steps_can_be_read():
    """Cases that were saved before steps were recorded."""
    case, _ = _find("plain")
    result, _ = _run(case, says(printed(case.invoice)))
    saved = result.model_dump(mode="json")
    del saved["steps"]
    assert Result.model_validate_json(json.dumps(saved)).steps == ()


THREAD = {"configurable": {"thread_id": "case-001"}}


def _outer():
    """A graph with checkpoints that has the graph of a case as its only node."""
    graph = StateGraph(ProposalState, context_schema=CaseFiles)
    graph.add_node("propose", proposal_graph())
    graph.add_edge(START, "propose")
    return graph.compile(checkpointer=InMemorySaver())


def _files(case, *replies):
    pdf = render_invoice(case.invoice, case.layout)
    return CaseFiles(case.records, pdf, FakeModel(replies), word_search(case.records))


def _searched(case):
    return says(printed(case.invoice)), call("search_contract", query="price"), NO_CLAUSE


def test_the_graph_works_inside_a_graph_with_checkpoints():
    case, _ = _find("no_clause")
    start, files = {"case_id": case.case_id}, _files(case, *_searched(case))
    state = _outer().invoke(start, THREAD, context=files, durability="sync")
    expected, _ = _run(case, *_searched(case))
    assert Result.model_validate_json(state["result"]) == expected
    assert expected.status == "proposed" and len(expected.steps) == 1


def test_a_stopped_case_continues_at_the_investigation():
    case, _ = _find("no_clause")
    outer, start = _outer(), {"case_id": case.case_id}
    first = _files(case, says(printed(case.invoice)), ModelError("The model is busy."))
    with pytest.raises(ModelError, match="busy"):
        outer.invoke(start, THREAD, context=first, durability="sync")
    second = _files(case, NO_CLAUSE)
    state = outer.invoke(None, THREAD, context=second, durability="sync")
    result = Result.model_validate_json(state["result"])
    assert result.status == "proposed" and len(second.model.requests) == 1
    assert (result.model_calls, result.input_tokens) == (2, 200)


def test_spans_keep_their_parents_inside_another_graph():
    case, _ = _find("no_clause")

    def inside():
        files = _files(case, *_searched(case))
        with case_span(case.case_id, "agent"):
            _outer().invoke({"case_id": case.case_id}, THREAD, context=files, durability="sync")

    _, spans = _traced(lambda: (_run(case, *_searched(case)), inside()))
    names = {span.context.span_id: span.name for span in spans}
    traces = {}
    for span in spans:
        parent = names[span.parent.span_id] if span.parent else None
        traces.setdefault(span.context.trace_id, []).append((span.name, parent))
    alone, in_a_graph = traces.values()
    assert in_a_graph == alone and len(alone) == 5
