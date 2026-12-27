"""Stand-ins for every model, so tests need no network, no key and no download."""

import json
from collections.abc import Iterable
from functools import partial

from invoice_agent.llm import Message, Reply, Request, ToolCall
from invoice_agent.models import CaseRecords, Invoice
from invoice_agent.money import format_php
from invoice_agent.search import Search
from invoice_agent.tools import search_clauses


class FakeModel:
    name = "fake"

    def __init__(self, replies: Iterable[Reply | Exception]):
        self._replies = iter(replies)
        self.requests: list[Request] = []

    def generate(self, request: Request) -> Reply:
        self.requests.append(request)
        reply = next(self._replies)
        if isinstance(reply, Exception):
            raise reply
        return reply


class FakeEmbedder:
    """Gives each known text a direction. Texts with the same direction mean the same."""

    def __init__(self, directions: dict[str, int] | None = None):
        self._directions = directions or {}
        self.embedded: list[str] = []
        self.loaded = False

    def load(self) -> None:
        self.loaded = True

    def passages(self, texts: list[str]) -> list[list[float]]:
        self.embedded += texts
        return [self.query(text) for text in texts]

    def query(self, text: str) -> list[float]:
        vector = [0.0] * 384
        vector[self._directions.get(text, 383)] = 1.0
        return vector


class FakeReranker:
    def __init__(self, scores: dict[str, float] | None = None):
        self._scores = scores or {}
        self.asked: list[list[str]] = []
        self.loaded = False

    def load(self) -> None:
        self.loaded = True

    def scores(self, query: str, texts: list[str]) -> list[float]:
        self.asked.append(texts)
        return [self._scores.get(text, 0.0) for text in texts]


def word_search(records: CaseRecords) -> Search:
    return partial(search_clauses, records.contract.clauses)


def says(text: str) -> Reply:
    return Reply(message=Message(role="model", text=text), input_tokens=100, output_tokens=10)


def call(name: str, **arguments) -> Reply:
    return calls((name, arguments))


def calls(*named: tuple[str, dict]) -> Reply:
    tool_calls = tuple(
        ToolCall(id=f"call-{n}", name=name, arguments=arguments)
        for n, (name, arguments) in enumerate(named, start=1)
    )
    message = Message(role="model", tool_calls=tool_calls)
    return Reply(message=message, input_tokens=100, output_tokens=10)


def printed(invoice: Invoice, **changes) -> str:
    """The reply of a model that copies the invoice without a mistake, apart from `changes`."""
    fields = {
        "number": invoice.number,
        "supplier_name": invoice.supplier_name,
        "order_number": invoice.order_number,
        "issue_date": invoice.issue_date.isoformat(),
        "lines": [
            {
                "sku": line.sku,
                "description": line.description,
                "quantity": line.quantity,
                "unit_price": format_php(line.unit_price),
                "amount": format_php(line.amount),
            }
            for line in invoice.lines
        ],
        "charges": [
            {"description": c.description, "amount": format_php(c.amount)} for c in invoice.charges
        ],
        "subtotal": format_php(invoice.subtotal),
        "tax": format_php(invoice.tax),
        "total": format_php(invoice.total),
    }
    return json.dumps(fields | changes)
