import asyncio

import psycopg
import pytest
from builders import OFF, save_case
from mcp import Client

from invoice_agent.actions import build_action_server
from invoice_agent.cases import CaseStore


@pytest.fixture
def store(database_url):
    store = CaseStore(database_url)
    store.create_tables()
    return store


def _post(store, *calls):
    async def post():
        async with Client(build_action_server(store)) as client:
            return [await client.call_tool("post_payment", arguments) for arguments in calls]

    return asyncio.run(post())


def _approved(store):
    """A case that a person approved for PHP 50.00, and the arguments to post it."""
    proposal_id = save_case(store).proposal.proposal_id
    store.decide("case-001", proposal_id, "Ana", "edited", 5_000, "Agreed by phone.")
    return {"case_id": "case-001", "proposal_id": proposal_id}


def _posted(url):
    with psycopg.connect(url) as connection:
        return connection.execute("SELECT case_id, amount FROM invoice_agent.postings").fetchall()


def _text(result):
    return "\n".join(block.text for block in result.content)


def test_the_tool_has_no_amount():
    async def list_tools():
        async with Client(build_action_server(CaseStore(OFF))) as client:
            return (await client.list_tools()).tools

    (tool,) = asyncio.run(list_tools())
    assert tool.name == "post_payment" and "amount" in tool.description
    assert set(tool.input_schema["properties"]) == {"case_id", "proposal_id"}
    hints = tool.annotations
    assert (hints.read_only_hint, hints.destructive_hint) == (False, False)
    assert (hints.idempotent_hint, hints.open_world_hint) == (True, False)


def test_an_approved_amount_is_posted_once(store, database_url):
    first, second = _post(store, *[_approved(store)] * 2)
    answer = {"case_id": "case-001", "amount": 5_000, "already_posted": False}
    assert first.structured_content == answer
    assert second.structured_content == answer | {"already_posted": True}
    assert _posted(database_url) == [("case-001", 5_000)]


def test_an_amount_in_the_call_is_never_posted(store, database_url):
    _post(store, _approved(store) | {"amount": 1})
    assert _posted(database_url) == [("case-001", 5_000)]


def test_nothing_is_posted_before_a_decision(store, database_url, caplog):
    proposal_id = save_case(store).proposal.proposal_id
    (result,) = _post(store, {"case_id": "case-001", "proposal_id": proposal_id})
    assert result.is_error and "case-001 is waiting, so nothing was posted." in _text(result)
    assert _posted(database_url) == [] and "Traceback" not in caplog.text


def test_a_database_that_is_off_is_explained(caplog):
    (result,) = _post(CaseStore(OFF), {"case_id": "case-001", "proposal_id": 1})
    assert result.is_error and "docker compose up -d" in _text(result)
    assert "Traceback" not in caplog.text
