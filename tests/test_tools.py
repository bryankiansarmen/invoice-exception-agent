import asyncio
import json
import logging

import pytest
from fakes import word_search
from mcp import Client

from invoice_agent.base import Clause
from invoice_agent.generator import generate
from invoice_agent.search import SearchError
from invoice_agent.tools import build_server, search_clauses

CASES = generate(7)
CASE, ANSWER = next((c, a) for c, a in CASES if a.amended_by)


def _ask(records, *calls, search=None):
    async def ask():
        async with Client(build_server(records, search or word_search(records))) as client:
            return [await client.call_tool(name, arguments) for name, arguments in calls]

    return asyncio.run(ask())


def _text(result):
    return "\n".join(block.text for block in result.content)


def test_four_read_only_tools_are_offered():
    async def list_tools():
        async with Client(build_server(CASE.records, word_search(CASE.records))) as client:
            return (await client.list_tools()).tools

    tools = asyncio.run(list_tools())
    assert {t.name for t in tools} == {"get_order", "get_receipts", "search_contract", "get_clause"}
    assert all(t.annotations.read_only_hint is True and t.description for t in tools)


def test_records_are_returned_with_readable_amounts():
    order = CASE.orders[0]
    clause = CASE.contract.clauses[0]
    found_order, receipts, found_clause = _ask(
        CASE.records,
        ("get_order", {"number": order.number}),
        ("get_receipts", {"order_number": order.number}),
        ("get_clause", {"clause_id": clause.clause_id}),
    )
    assert f'"PHP {order.lines[0].unit_price / 100:,.2f}"' in _text(found_order)
    received = [r for r in CASE.receipts if r.order_number == order.number]
    assert _text(receipts).count("received_date") == len(received)
    assert json.loads(_text(found_clause)) == clause.model_dump()


@pytest.mark.parametrize(
    ("name", "arguments", "expected"),
    [
        ("get_clause", {"clause_id": "99.9"}, "No clause 99.9"),
        ("get_order", {"number": "PO-0"}, "No order PO-0"),
        ("get_receipts", {"order_number": "PO-0"}, "No order PO-0"),
    ],
)
def test_an_unknown_id_is_an_error_the_model_can_read(name, arguments, expected):
    (result,) = _ask(CASE.records, (name, arguments))
    assert result.is_error and expected in _text(result)


def test_searching_for_a_clause_number_finds_its_amendment():
    (result,) = _ask(CASE.records, ("search_contract", {"query": ANSWER.clause_id}))
    assert f'"{ANSWER.amended_by}"' in _text(result)
    assert f'"{ANSWER.clause_id}"' in _text(result)


def test_the_contract_is_searched_with_the_given_search():
    clause = CASE.contract.clauses[3]
    asked = []

    def search(query):
        asked.append(query)
        return [clause]

    (result,) = _ask(CASE.records, ("search_contract", {"query": "prices"}), search=search)
    assert asked == ["prices"] and json.loads(_text(result)) == clause.model_dump()


def _clauses(*texts):
    return tuple(Clause(clause_id=f"9.{n}", text=text) for n, text in enumerate(texts, start=1))


def test_a_clause_number_matches_only_as_a_whole():
    clauses = _clauses("In clause 16.3, read 6.", "Clause 6.30 stands.", "In clause 6.3, read 5%.")
    assert search_clauses(clauses, "6.3") == [clauses[2]]


def test_a_rare_word_outranks_a_common_one():
    clauses = _clauses("The invoice.", "The invoice.", "The invoice.", "Freight.")
    assert search_clauses(clauses, "invoice FREIGHT") == [clauses[3], *clauses[:3]]


def test_a_repeated_word_counts_once_and_ties_keep_their_order():
    clauses = _clauses("Freight.", "Freight, freight and freight.")
    assert search_clauses(clauses, "freight freight") == list(clauses)


def test_nothing_in_common_finds_nothing():
    assert search_clauses(_clauses("Freight."), "arbitration") == []
    assert search_clauses(_clauses("Freight."), "") == []


def test_only_the_best_matches_are_returned():
    assert len(search_clauses(_clauses(*["Freight."] * 9), "freight")) == 5


def test_no_tool_reveals_the_answer():
    for case, _ in CASES:
        results = _ask(
            case.records,
            *[("get_order", {"number": o.number}) for o in case.orders],
            *[("get_receipts", {"order_number": o.number}) for o in case.orders],
            ("search_contract", {"query": "price charge quantity VAT amendment clause invoice"}),
        )
        shown = "\n".join(map(_text, results))
        assert not any(result.is_error for result in results)
        for secret in ("exception_type", "payable", "variant", "needs_contract"):
            assert secret not in shown


def test_building_a_server_leaves_logging_alone(monkeypatch):
    # Otherwise every request to the model is logged over the result of the run command.
    monkeypatch.setattr(logging.root, "handlers", [])
    build_server(CASE.records, word_search(CASE.records))
    assert logging.root.handlers == []


def test_a_failed_search_is_an_error_the_client_can_read():
    def search(query):
        raise SearchError("The database stopped.")

    clause = CASE.contract.clauses[0]
    failed, found = _ask(
        CASE.records,
        ("search_contract", {"query": "freight"}),
        ("get_clause", {"clause_id": clause.clause_id}),
        search=search,
    )
    assert failed.is_error and "The database stopped." in _text(failed)
    assert json.loads(_text(found)) == clause.model_dump()
