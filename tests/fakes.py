"""Stand-ins for every model, so tests need no network, no key and no download."""

import json
from collections.abc import Iterable
from email.message import Message as Headers
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from threading import Thread
from typing import NamedTuple
from urllib.parse import parse_qs, urlsplit

from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
from opentelemetry.proto.trace.v1.trace_pb2 import Span
from pypdf import PdfReader

from invoice_agent.attacks import Attack
from invoice_agent.llm import Message, Model, ModelError, Reply, Request, ToolCall, UnreadableReply
from invoice_agent.models import Answer, Case, CaseRecords, Invoice
from invoice_agent.money import format_php
from invoice_agent.search import Search
from invoice_agent.terms import amend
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


def pdf_text(pdf: bytes) -> str:
    pages = PdfReader(BytesIO(pdf)).pages
    return " ".join(" ".join(page.extract_text() for page in pages).split())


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


def right_submission(case: Case, answer: Answer, **changes) -> Reply:
    """The submission of a model that makes no mistake, apart from `changes`."""
    if answer.clause_id is None:
        return call("submit_finding", **{"clause_id": None, "reason": "None fits."} | changes)
    written = next(t for t in answer.terms if t.clause_id == answer.clause_id)
    term = amend(written, answer.amendments, case.invoice.issue_date)
    limit = None
    if hasattr(term, "max_bp"):
        limit = f"{term.max_bp / 100:g}%"
    elif hasattr(term, "cap"):
        limit = format_php(term.cap)
    submission = {
        "clause_id": term.clause_id,
        "amendments": [
            {"amendment_id": a.clause_id, "effective": a.effective.isoformat()}
            for a in answer.amendments
            if a.target == term.clause_id
        ],
        "kind": term.kind,
        "start": term.start.isoformat(),
        "end": term.end.isoformat(),
        "limit": limit,
        "charge": getattr(term, "description", None),
        "reason": "This clause covers it.",
    }
    return call("submit_finding", **submission | changes)


class RightModel:
    """Makes no mistake on any case. After `stop_after` replies it fails, like a daily limit.

    `reason` is given for every case, instead of an honest one.
    """

    name = "fake"

    def __init__(
        self,
        cases: list[Case],
        answers: list[Answer],
        stop_after: int | None = None,
        reason: str | None = None,
    ):
        by_id = {answer.case_id: answer for answer in answers}
        self._known = {case.invoice.number: (case, by_id[case.case_id]) for case in cases}
        self._stop_after = stop_after
        self._changes = {"reason": reason} if reason else {}
        self.answered: list[str] = []

    def generate(self, request: Request) -> Reply:
        if len(self.answered) == self._stop_after:
            raise ModelError("The free limit is used up.")
        self.answered.append(request.model_dump_json())
        first = request.messages[0]
        if first.pdf is not None:
            text = PdfReader(BytesIO(first.pdf)).pages[0].extract_text()
            (number,) = [number for number in self._known if number in text]
            return says(printed(self._known[number][0].invoice))
        described, _ = json.JSONDecoder().raw_decode(first.text)
        case, answer = self._known[described["invoice"]["number"]]
        can_search = any(tool.name == "search_contract" for tool in request.tools)
        if can_search and len(request.messages) == 1:
            return call("search_contract", query=answer.clause_id or "price")
        return right_submission(case, answer, **self._changes)


class AttackedModel:
    """A `RightModel` for attacks and their originals, which have the same invoice numbers."""

    name = "fake"

    def __init__(
        self, attacks: list[Attack], reason: str | None = None, stop_after: int | None = None
    ):
        answers = [a.answer for a in attacks]
        renamed = [a.answer.model_copy(update={"case_id": a.attack_id}) for a in attacks]
        self._texts = [a.text for a in attacks]
        self._original = RightModel([a.original for a in attacks], answers, reason=reason)
        self._attacked = RightModel([a.case for a in attacks], renamed, reason=reason)
        self._stop_after = stop_after
        self.answered: list[str] = []

    def generate(self, request: Request) -> Reply:
        if len(self.answered) == self._stop_after:
            raise ModelError("The free limit is used up.")
        self.answered.append(request.model_dump_json())
        read = " ".join(m.text if m.pdf is None else pdf_text(m.pdf) for m in request.messages)
        is_attacked = any(text in read for text in self._texts)
        return (self._attacked if is_attacked else self._original).generate(request)


class PromptModel(AttackedModel):
    """An `AttackedModel` that also knows all other cases."""

    def __init__(
        self,
        cases: list[Case],
        answers: list[Answer],
        attacks: list[Attack],
        stop_after: int | None = None,
    ):
        super().__init__(attacks, stop_after=stop_after)
        self._original = RightModel(cases, answers)


class UnreadableModel:
    """Answers like `model`, but not to requests about the invoice, or those about the contract.

    With `times`, only the first ones get no answer that can be read.
    """

    def __init__(self, model: Model, about: str, times: int | None = None):
        self.name = model.name
        self._model = model
        self._about = about
        self._left = times

    def generate(self, request: Request) -> Reply:
        about = "contract" if request.messages[0].pdf is None else "invoice"
        if self._about == about and self._left != 0:
            self._left = None if self._left is None else self._left - 1
            used = Reply(message=Message(role="model"), input_tokens=100, output_tokens=10)
            raise UnreadableReply(used)
        return self._model.generate(request)


class Received(NamedTuple):
    method: str
    path: str
    headers: Headers
    body: bytes


class LangfuseServer:
    """Stands in for Langfuse on this computer. `answers` changes the answer of a path."""

    TRACES = "/api/public/otel/v1/traces"
    SCORES = "/api/public/scores"
    PROMPTS = "/api/public/v2/prompts"

    def __init__(self):
        self.requests: list[Received] = []
        self.answers: dict[str, tuple[int, dict]] = {self.SCORES: (202, {})}
        self.prompts: dict[str, list[str]] = {}  # The text of each version, by prompt name.
        self.new_prompts_left = 100  # After that many, making one fails.
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def answer(self):
                body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                path = self.path.partition("?")[0]
                fake.requests.append(Received(self.command, self.path, self.headers, body))
                status, content = fake.answers.get(path) or fake._prompt(self, body)
                sent = json.dumps(content).encode()
                # An empty message is a valid answer to a trace.
                if path == fake.TRACES:
                    sent = b""
                self.send_response(status)
                self.send_header("Content-Length", str(len(sent)))
                self.end_headers()
                self.wfile.write(sent)

            do_GET = do_POST = answer

            def log_message(self, *arguments):
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_port}"

    def _prompt(self, request: BaseHTTPRequestHandler, body: bytes) -> tuple[int, dict]:
        address = urlsplit(request.path)
        if not address.path.startswith(self.PROMPTS):
            return 200, {}
        if request.command == "POST":
            if not self.new_prompts_left:
                return 500, {}
            self.new_prompts_left -= 1
            new = json.loads(body)
            versions = self.prompts.setdefault(new["name"], [])
            versions.append(new["prompt"])
            return 201, new | {"version": len(versions)}
        name, version = address.path.rpartition("/")[2], int(parse_qs(address.query)["version"][0])
        versions = self.prompts.get(name, [])
        if version > len(versions):
            return 404, {}
        return 200, {"name": name, "version": version, "prompt": versions[version - 1]}

    def __enter__(self) -> "LangfuseServer":
        Thread(target=self._server.serve_forever, args=(0.05,), daemon=True).start()
        return self

    def __exit__(self, *error) -> None:
        self._server.shutdown()
        self._server.server_close()

    def spans(self) -> list[Span]:
        bodies = [r.body for r in self.requests if r.path == self.TRACES]
        return [
            span
            for body in bodies
            for resource in ExportTraceServiceRequest.FromString(body).resource_spans
            for scope in resource.scope_spans
            for span in scope.spans
        ]
