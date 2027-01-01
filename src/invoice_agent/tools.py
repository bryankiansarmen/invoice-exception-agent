"""Read-only MCP tools over the buyer's records for one case."""

import math
import re
from collections import Counter
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from invoice_agent.base import Clause, Record
from invoice_agent.models import CaseRecords, PurchaseOrder
from invoice_agent.money import format_php
from invoice_agent.search import Search, SearchError

_READ_ONLY = ToolAnnotations(read_only_hint=True)
_MONEY = {"unit_price", "amount", "subtotal", "tax", "total"}
_TOKEN = re.compile(r"a?\d+(?:\.\d+)*|[a-z]+")


def build_server(records: CaseRecords, search: Search) -> MCPServer:
    server = MCPServer("invoice-records", log_level=None)
    orders = {order.number: order for order in records.orders}
    clauses = {clause.clause_id: clause for clause in records.contract.clauses}

    def find_order(number: str) -> PurchaseOrder:
        if number not in orders:
            raise ToolError(f"No order {number}. The orders on file are {', '.join(orders)}.")
        return orders[number]

    @server.tool(annotations=_READ_ONLY)
    def get_order(number: str) -> dict[str, Any]:
        """Get a purchase order: its supplier, date, items, quantities and unit prices."""
        return show(find_order(number))

    @server.tool(annotations=_READ_ONLY)
    def get_receipts(order_number: str) -> list[dict[str, Any]]:
        """Get the goods receipts for a purchase order, with the quantities that arrived."""
        number = find_order(order_number).number
        return [show(receipt) for receipt in records.receipts if receipt.order_number == number]

    @server.tool(annotations=_READ_ONLY)
    def search_contract(query: str) -> list[dict[str, Any]]:
        """Find contract clauses by topic or by clause number, best first.

        Amendments are separate clauses that name the number of the clause they change, so
        search for a clause number, such as "6.3", to find its amendments.
        """
        try:
            return [show(clause) for clause in search(query)]
        except SearchError as error:
            # Any other kind of error makes the server log a traceback.
            raise ToolError(str(error)) from error

    @server.tool(annotations=_READ_ONLY)
    def get_clause(clause_id: str) -> dict[str, Any]:
        """Get one contract clause by its number, such as "6.3" or "A2.1"."""
        if clause_id not in clauses:
            raise ToolError(f"No clause {clause_id}. Use search_contract to find its number.")
        return show(clauses[clause_id])

    return server


def search_clauses(clauses: tuple[Clause, ...], query: str, limit: int = 5) -> list[Clause]:
    """The clauses that share the most words with the query. Kept to compare other searches with."""
    words = [_words(f"{clause.clause_id} {clause.text}") for clause in clauses]
    frequency = Counter(word for found in words for word in found)
    wanted = _words(query)
    scored = []
    for clause, found in zip(clauses, words, strict=True):
        # Sorted, because float sums depend on their order and sets have none.
        shared = sorted(wanted & found)
        if shared:
            score = sum(math.log(1 + len(clauses) / frequency[word]) for word in shared)
            scored.append((score, clause))
    scored.sort(key=lambda pair: pair[0], reverse=True)
    return [clause for _, clause in scored[:limit]]


def show(record: Record) -> dict[str, Any]:
    """The record as the model sees it, with amounts written as they are on paper."""
    return _with_amounts(record.model_dump(mode="json"))


def _with_amounts(value: Any) -> Any:
    match value:
        case dict():
            return {
                key: format_php(item) if key in _MONEY else _with_amounts(item)
                for key, item in value.items()
            }
        case list():
            return [_with_amounts(item) for item in value]
    return value


def _words(text: str) -> set[str]:
    return set(_TOKEN.findall(text.lower()))
