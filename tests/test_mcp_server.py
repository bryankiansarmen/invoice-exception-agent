import asyncio
import json
import subprocess
import sys
from pathlib import Path

import psycopg
import pytest
from builders import OFF
from fakes import FakeEmbedder, FakeReranker
from mcp import Client, StdioServerParameters
from mcp.client.stdio import stdio_client
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict

from invoice_agent.search import ClauseIndex
from invoice_agent.storage import load_answers, load_case_files, load_split

COMMAND = ("-c", "from invoice_agent.cli import main; raise SystemExit(main())", "mcp-server")


@pytest.fixture(scope="module")
def case_id(dataset):
    amended = (a.case_id for a in load_answers(dataset) if a.amended_by)
    return next(name for name in amended if load_split(dataset, name) == "dev")


def _start(folder, *arguments):
    # Another program starts the server, so it can be in any folder.
    return subprocess.run(
        [sys.executable, *COMMAND, *arguments],
        cwd=folder,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_the_command_serves_four_read_only_tools(dataset, case_id, tmp_path):
    records, _ = load_case_files(dataset, case_id)
    order, clause = records.orders[0], records.contract.clauses[0]
    receipts = [r for r in records.receipts if r.order_number == order.number]
    calls = {
        "get_order": {"number": order.number},
        "get_receipts": {"order_number": order.number},
        "search_contract": {"query": clause.clause_id},
        "get_clause": {"clause_id": clause.clause_id},
    }
    server = StdioServerParameters(
        command=sys.executable,
        args=[*COMMAND, case_id, "--data", str(dataset.resolve())],
        cwd=tmp_path,
    )

    async def ask():
        async with Client(stdio_client(server)) as client:
            tools = (await client.list_tools()).tools
            return tools, {name: await client.call_tool(name, calls[name]) for name in calls}

    tools, results = asyncio.run(ask())
    assert {tool.name for tool in tools} == set(calls)
    assert all(tool.annotations.read_only_hint is True for tool in tools)
    assert not any(result.is_error for result in results.values())
    found = {
        name: [json.loads(block.text) for block in result.content]
        for name, result in results.items()
    }
    assert found["get_order"][0]["number"] == order.number
    assert len(found["get_receipts"]) == len(receipts)
    assert clause.model_dump() in found["search_contract"]
    assert found["get_clause"] == [clause.model_dump()]


def test_only_messages_are_written_to_stdout(dataset, case_id, tmp_path):
    done = _start(tmp_path, case_id, "--data", str(dataset.resolve()))
    assert (done.returncode, done.stdout) == (0, "")
    assert case_id in done.stderr and len(done.stderr.splitlines()) == 1


@pytest.mark.parametrize(
    "kind, message",
    [
        ("held back", "is held back"),
        ("unknown", "No case called"),
        ("no data", "invoice-agent generate"),
    ],
)
def test_a_case_that_cannot_be_served(dataset, case_id, tmp_path, kind, message):
    data = tmp_path / "missing" if kind == "no data" else dataset.resolve()
    if kind == "held back":
        names = (answer.case_id for answer in load_answers(dataset))
        case_id = next(name for name in names if load_split(dataset, name) != "dev")
    elif kind == "unknown":
        case_id = "case-999"
    done = _start(tmp_path, case_id, "--data", str(data))
    assert (done.returncode, done.stdout) == (2, "")
    assert message in done.stderr and "Traceback" not in done.stderr


def test_hybrid_search_without_a_database(dataset, case_id, tmp_path):
    hybrid = ("--search", "hybrid", "--database", OFF)
    done = _start(tmp_path, case_id, "--data", str(dataset.resolve()), *hybrid)
    assert (done.returncode, done.stdout) == (2, "")
    assert "Could not use the database" in done.stderr and "Traceback" not in done.stderr


def test_the_server_outlives_a_database_that_stops(dataset, case_id, database_url, tmp_path):
    records, _ = load_case_files(dataset, case_id)
    clause = records.contract.clauses[0]
    ClauseIndex(database_url, FakeEmbedder(), FakeReranker()).build({case_id: records.contract})
    # The real command and database. Only the two language models are replaced.
    code = f"""
import sys
sys.path.insert(0, {str(Path(__file__).parent)!r})
from fakes import FakeEmbedder, FakeReranker
from invoice_agent import cli

cli.LocalEmbedder, cli.LocalReranker = FakeEmbedder, FakeReranker
sys.exit(cli.main())
"""
    data = str(dataset.resolve())
    server = StdioServerParameters(
        command=sys.executable,
        args=["-c", code, "mcp-server", case_id, "--data", data, "--search", "hybrid"],
        # As in the README: the client gives the address, because the server does not inherit it.
        env={"DATABASE_URL": database_url},
        cwd=tmp_path,
    )
    name = conninfo_to_dict(database_url)["dbname"]

    def allow_connections(allowed):
        with psycopg.connect(database_url, dbname="postgres", autocommit=True) as connection:
            change = "ALTER DATABASE {} ALLOW_CONNECTIONS {}"
            connection.execute(sql.SQL(change).format(sql.Identifier(name), sql.Literal(allowed)))

    async def ask():
        async with Client(stdio_client(server)) as client:

            async def search():
                return await client.call_tool("search_contract", {"query": clause.clause_id})

            before = await search()
            allow_connections(False)
            during = await search()
            other = await client.call_tool("get_clause", {"clause_id": clause.clause_id})
            allow_connections(True)
            return before, during, other, await search()

    before, during, other, after = asyncio.run(ask())
    assert not before.is_error and during.is_error and not other.is_error
    assert "Could not use the database" in during.content[0].text
    assert "Traceback" not in during.content[0].text
    assert after.content == before.content and not after.is_error


def test_ctrl_c_stops_the_server_while_it_waits_for_its_client(dataset, case_id, tmp_path):
    # Windows can send Ctrl+C only to a whole console, so the server raises the signal itself.
    now = tmp_path / "now"
    code = f"""
import signal, sys, threading, time
from pathlib import Path
from invoice_agent.cli import main

def press():
    while not Path({str(now)!r}).exists():
        time.sleep(0.05)
    signal.raise_signal(signal.SIGINT)

threading.Thread(target=press, daemon=True).start()
sys.exit(main())
"""
    hello = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "test", "version": "1"},
        },
    }
    arguments = ["mcp-server", case_id, "--data", str(dataset.resolve())]
    with subprocess.Popen(
        [sys.executable, "-c", code, *arguments],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    ) as server:
        try:
            server.stdin.write(json.dumps(hello) + "\n")
            server.stdin.flush()
            assert json.loads(server.stdout.readline())["id"] == 1
            now.touch()
            server.wait(timeout=10)
            assert "Traceback" not in server.stderr.read()
        finally:
            server.kill()
