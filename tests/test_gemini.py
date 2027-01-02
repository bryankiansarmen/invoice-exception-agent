import json
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace

import httpx
import httpx2
import pytest
from google.genai import errors, types

from invoice_agent import gemini
from invoice_agent.gemini import GeminiModel
from invoice_agent.llm import Message, ModelError, Reply, Request, ToolSpec, UnreadableReply

ASK = Message(role="user", text="Check this.")


class StubClient:
    def __init__(self, result):
        self.result = result
        self.sent = {}
        self.models = SimpleNamespace(generate_content=self._generate)

    def _generate(self, **arguments):
        self.sent = arguments
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def _response(*parts):
    return types.GenerateContentResponse(
        candidates=[types.Candidate(content=types.Content(role="model", parts=list(parts)))],
        usage_metadata=types.GenerateContentResponseUsageMetadata(
            prompt_token_count=50, candidates_token_count=7, thoughts_token_count=5
        ),
    )


def _generate(result, request):
    client = StubClient(result)
    return GeminiModel("gemini-test", "key", client).generate(request), client.sent


def _call_part(name, call_id, signature=None):
    call = types.FunctionCall(id=call_id, name=name, args={"query": "price"})
    return types.Part(function_call=call, thought_signature=signature)


def test_a_reply_goes_back_unchanged_after_being_saved():
    parts = (_call_part("search", "a", b"\x00\xff"), _call_part("read", "b"))
    reply, _ = _generate(_response(*parts), Request(system="s", messages=(ASK,)))
    assert [c.name for c in reply.message.tool_calls] == ["search", "read"]
    assert reply.message.tool_calls[0].arguments == {"query": "price"}
    assert (reply.input_tokens, reply.output_tokens) == (50, 12)

    loaded = Reply.model_validate_json(reply.model_dump_json())
    answers = tuple(
        Message(role="tool", text=f"result of {c.name}", answers=c)
        for c in loaded.message.tool_calls
    )
    _, sent = _generate(
        _response(types.Part(text="ok")),
        Request(system="s", messages=(ASK, loaded.message, *answers)),
    )
    _, model_turn, tool_turn = sent["contents"]
    assert model_turn.parts == list(parts)
    assert [
        (p.function_response.id, p.function_response.name, p.function_response.response)
        for p in tool_turn.parts
    ] == [
        ("a", "search", {"result": "result of search"}),
        ("b", "read", {"result": "result of read"}),
    ]


def test_a_request_is_translated():
    schema = {"type": "object", "properties": {"number": {"type": "string"}}}
    request = Request(
        system="Copy it.",
        messages=(Message(role="user", text="Here.", pdf=b"%PDF\xff"),),
        tools=(ToolSpec(name="search", description="Find.", parameters=schema),),
        output_schema=schema,
        thinking="medium",
    )
    reply, sent = _generate(_response(types.Part(text='{"number": "1"}')), request)
    assert reply.message.text == '{"number": "1"}'
    (content,) = sent["contents"]
    assert content.parts[0].inline_data.data == b"%PDF\xff"
    assert content.parts[0].inline_data.mime_type == "application/pdf"
    config = sent["config"]
    assert sent["model"] == "gemini-test"
    assert config.system_instruction == "Copy it."
    assert config.response_json_schema == schema
    assert config.response_mime_type == "application/json"
    assert config.thinking_config.thinking_level is types.ThinkingLevel.MEDIUM
    assert config.temperature is None
    (declared,) = config.tools[0].function_declarations
    assert (declared.name, declared.parameters_json_schema) == ("search", schema)


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (errors.ClientError(429, {}), "free limit.*run the command again"),
        (errors.ClientError(401, {}), "GEMINI_API_KEY"),
        (errors.ClientError(403, {}), "GEMINI_API_KEY"),
        (
            errors.ClientError(400, {"error": {"message": "API key not valid."}}),
            "API key not valid",
        ),
        (errors.ServerError(503, {"error": {"message": "Overloaded."}}), "503.*Overloaded"),
        (httpx.ConnectError("no network"), "Could not reach"),
        (httpx2.ConnectError("no network"), "Could not reach"),
    ],
)
def test_failures_are_explained(error, expected):
    with pytest.raises(ModelError, match=expected):
        _generate(error, Request(system="s", messages=(ASK,)))


@pytest.mark.parametrize(
    "response",
    [
        types.GenerateContentResponse(),
        types.GenerateContentResponse(candidates=[types.Candidate()]),
        _response(),
    ],
)
def test_an_empty_response_is_an_empty_reply(response):
    reply, _ = _generate(response, Request(system="s", messages=(ASK,)))
    assert (reply.message.text, reply.message.tool_calls) == ("", ())


def test_thoughts_are_left_out_of_the_text():
    parts = (types.Part(text="hmm", thought=True), types.Part(text="done"))
    reply, _ = _generate(_response(*parts), Request(system="s", messages=(ASK,)))
    assert reply.message.text == "done"


def test_only_the_attempt_that_succeeded_is_timed(monkeypatch):
    attempts = []

    class Busy(BaseHTTPRequestHandler):
        """Refuses the first request, as Gemini does when it is overloaded."""

        def do_POST(self):
            attempts.append(self.path)
            self.rfile.read(int(self.headers["Content-Length"]))
            time.sleep(0.2)
            body = {"candidates": [{"content": {"role": "model", "parts": [{"text": "ok"}]}}]}
            self.send_response(503 if len(attempts) == 1 else 200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(body).encode())

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Busy)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("GOOGLE_GEMINI_BASE_URL", f"http://127.0.0.1:{server.server_port}")
    retry = types.HttpRetryOptions(attempts=3, initial_delay=1, max_delay=1)
    monkeypatch.setattr(gemini, "_RETRY", retry)
    try:
        started = time.monotonic()
        reply = GeminiModel("gemini-test", "key").generate(Request(system="s", messages=(ASK,)))
        whole = time.monotonic() - started
    finally:
        server.shutdown()
        server.server_close()
    assert len(attempts) == 2 and reply.message.text == "ok"
    assert 0.2 <= reply.seconds < 0.9 < whole


def test_a_request_that_never_ends_is_explained():
    with pytest.raises(ModelError, match="Could not reach Gemini"):
        _generate(httpx.ReadTimeout("timed out"), Request(system="s", messages=(ASK,)))


def test_requests_have_a_time_limit(monkeypatch):
    made = {}
    monkeypatch.setattr(gemini.genai, "Client", lambda **options: made.update(options))
    GeminiModel("gemini-test", "key")
    assert made["http_options"].timeout == 120_000  # milliseconds
    assert made["http_options"].retry_options.attempts == 3


@pytest.mark.parametrize(
    "part",
    [
        types.Part(text="bad \ud800"),
        types.Part(text="bad \ud800", thought=True),
        types.Part(function_call=types.FunctionCall(name="search", args={"query": "bad \ud800"})),
    ],
)
def test_a_reply_with_a_broken_character_is_refused(part):
    """Half of a pair, as JSON can hold it. Such a text cannot be saved or sent back."""
    with pytest.raises(UnreadableReply, match="cannot be read") as raised:
        _generate(_response(part), Request(system="s", messages=(ASK,)))
    reply = raised.value.reply
    assert (reply.input_tokens, reply.output_tokens) == (50, 12)
    assert reply.message == Message(role="model")
