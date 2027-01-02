"""What the program sends to a language model and gets back, whichever provider is used."""

import hashlib
import json
import re
import shutil
import time
from collections.abc import Callable
from io import BytesIO
from pathlib import Path
from typing import Any, Literal, Protocol

from opentelemetry import trace
from pydantic import ConfigDict, ValidationError
from pypdf import PdfReader
from pypdf.generic import ArrayObject, DictionaryObject, IndirectObject, StreamObject

from invoice_agent.base import Record
from invoice_agent.langfuse_client import OBSERVATION_TYPE, prompt_attributes
from invoice_agent.tracing import open_span


class ModelError(Exception):
    """The model could not be used. The message is written for the user."""


class _Saved(Record):
    # A PDF is not valid UTF-8, which is how bytes are written to JSON by default.
    model_config = ConfigDict(ser_json_bytes="base64", val_json_bytes="base64")


class ToolSpec(_Saved):
    name: str
    description: str
    parameters: dict[str, Any]


class ToolCall(_Saved):
    id: str | None
    name: str
    arguments: dict[str, Any]


class Message(_Saved):
    role: Literal["user", "model", "tool"]
    text: str = ""
    pdf: bytes | None = None
    tool_calls: tuple[ToolCall, ...] = ()
    # The call that a tool message replies to.
    answers: ToolCall | None = None
    # The provider's own copy of a model message. It has to go back unchanged.
    raw: dict[str, Any] | None = None


class Request(_Saved):
    system: str
    messages: tuple[Message, ...]
    tools: tuple[ToolSpec, ...] = ()
    output_schema: dict[str, Any] | None = None
    thinking: Literal["minimal", "medium"] = "minimal"


class Reply(_Saved):
    message: Message
    input_tokens: int
    output_tokens: int
    # How long the model took. Not counted: attempts that failed, and the waits between them.
    seconds: float = 0.0


class UnreadableReply(ModelError):
    """The model answered, but with text that cannot be saved or sent back. A person has to look.

    `reply` has no message, only what the call used.
    """

    def __init__(self, reply: Reply):
        super().__init__("The model's reply has characters that cannot be read.")
        self.reply = reply


class Model(Protocol):
    name: str

    def generate(self, request: Request) -> Reply: ...


class TracedModel:
    """A model that leaves a span for each call."""

    def __init__(self, model: Model):
        self.name = model.name
        self._model = model

    def generate(self, request: Request) -> Reply:
        with open_span("model") as span:
            span.set_attributes({"openinference.span.kind": "LLM", "llm.model_name": self.name})
            if span.is_recording():
                span.set_attribute(OBSERVATION_TYPE, "generation")
                span.set_attributes(prompt_attributes(request.system))
                # Without the PDF, and without the tools, which are the same in every call.
                unwanted = {"tools": True, "messages": {"__all__": {"pdf", "raw"}}}
                asked = request.model_dump_json(exclude=unwanted, exclude_defaults=True)
                span.set_attributes({"input.value": asked, "input.mime_type": "application/json"})
            try:
                reply = self._model.generate(request)
            except UnreadableReply as error:
                span.set_attributes(_usage(error.reply))
                raise
            if span.is_recording():
                said = reply.message.model_dump_json(exclude={"raw"}, exclude_defaults=True)
                span.set_attributes({"output.value": said, "output.mime_type": "application/json"})
            span.set_attributes(_usage(reply))
            return reply


def _usage(reply: Reply) -> dict[str, float]:
    return {
        "llm.token_count.prompt": reply.input_tokens,
        "llm.token_count.completion": reply.output_tokens,
        "llm.token_count.total": reply.input_tokens + reply.output_tokens,
        "reply.seconds": reply.seconds,
    }


class PacedModel:
    """A model that spaces out its requests, to stay under a limit per minute."""

    def __init__(
        self,
        model: Model,
        seconds_between: float = 4.5,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.name = model.name
        self._model = model
        self._seconds_between = seconds_between
        self._clock = clock
        self._sleep = sleep
        self._next = float("-inf")

    def generate(self, request: Request) -> Reply:
        wait = self._next - self._clock()
        if wait > 0:
            self._sleep(wait)
        self._next = self._clock() + self._seconds_between
        return self._model.generate(request)


class SavedReplies:
    """A model that keeps every reply on disk, so the same request is only sent once."""

    def __init__(self, model: Model, folder: Path):
        self.name = model.name
        self._model = model
        self._folder = folder
        self.used: set[str] = set()  # The names of the files that this run needed.

    def generate(self, request: Request) -> Reply:
        path = self._folder / f"{self._key(request)}.json"
        span = trace.get_current_span()
        try:
            reply = Reply.model_validate_json(path.read_bytes())
            self.used.add(path.name)
            span.set_attribute("reply.saved", True)
            return reply
        except (OSError, ValidationError):
            span.set_attribute("reply.saved", False)  # Never saved, or damaged. Either way, ask.
        reply = self._model.generate(request)
        try:
            self._folder.mkdir(parents=True, exist_ok=True)
            unfinished = path.with_suffix(".tmp")
            unfinished.write_text(reply.model_dump_json(), encoding="utf-8", newline="\n")
            unfinished.replace(path)
        except OSError as error:
            raise ModelError(f"Could not save a reply in {self._folder}: {error}") from error
        self.used.add(path.name)
        return reply

    def move_unused(self, folder: Path) -> int:
        """Move every reply that this run did not need, and return how many there were."""
        # Only names that this class gives, so that another file is never touched.
        unused = [
            path
            for path in self._folder.glob("*.json")
            if re.fullmatch(r"[0-9a-f]{64}", path.stem) and path.name not in self.used
        ]
        try:
            folder.mkdir(parents=True, exist_ok=True)
            for path in unused:
                shutil.move(path, folder / path.name)
        except OSError as error:
            raise ModelError(f"Could not move a reply from {self._folder}: {error}") from error
        return len(unused)

    def _key(self, request: Request) -> str:
        content = json.loads(request.model_dump_json())
        for saved, message in zip(content["messages"], request.messages, strict=True):
            if message.pdf is not None:
                saved["pdf"] = _pdf_content(message.pdf)
        return _hash([self.name, content])


def _pdf_content(pdf: bytes) -> str:
    """A hash of what is in a PDF. Its bytes differ between systems that compress differently."""
    try:
        # Strict, because a repair could leave something out without saying so.
        trailer = PdfReader(BytesIO(pdf), strict=True).trailer
        seen: dict[int, int] = {}
        return _hash([_unpacked(trailer.raw_get(name), seen) for name in ("/Root", "/Info")])
    except Exception:  # Any damaged PDF. pypdf raises many kinds of errors.
        return f"bytes:{hashlib.sha256(pdf).hexdigest()}"


def _unpacked(value: Any, seen: dict[int, int]) -> Any:
    """A part of a PDF as plain lists and dictionaries, without how it was compressed."""
    if isinstance(value, IndirectObject):
        # Numbered as they are met. Pages point back to their parent, so each is followed once.
        if value.idnum in seen:
            return ["seen", seen[value.idnum]]
        seen[value.idnum] = len(seen)
        return _unpacked(value.get_object(), seen)
    if isinstance(value, DictionaryObject):
        packing = ("/Length", "/Filter", "/DecodeParms") if isinstance(value, StreamObject) else ()
        content = {
            name: _unpacked(value.raw_get(name), seen)
            for name in sorted(value)
            if name not in packing
        }
        if isinstance(value, StreamObject):
            return ["stream", content, hashlib.sha256(value.get_data()).hexdigest()]
        return content
    if isinstance(value, ArrayObject):
        return [_unpacked(item, seen) for item in value]
    return f"{type(value).__name__}: {value!r}"


def _hash(content: Any) -> str:
    return hashlib.sha256(json.dumps(content, sort_keys=True).encode()).hexdigest()
