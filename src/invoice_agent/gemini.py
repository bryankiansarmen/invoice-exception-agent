"""Google Gemini. This is the only file that knows about Google's library."""

import time
from itertools import groupby

import httpx
import httpx2
from google import genai
from google.genai import errors, types
from pydantic_core import PydanticSerializationError

from invoice_agent.llm import Message, ModelError, Reply, Request, ToolCall, UnreadableReply

_RETRY = types.HttpRetryOptions(attempts=3, initial_delay=5, max_delay=30)
_TIMEOUT = 120_000  # Milliseconds, for each attempt. A timeout counts as an attempt that failed.


class GeminiModel:
    def __init__(self, name: str, api_key: str, client: genai.Client | None = None):
        self.name = name
        self._client = client or genai.Client(
            api_key=api_key,
            http_options=types.HttpOptions(
                timeout=_TIMEOUT,
                retry_options=_RETRY,
                # The library retries by itself, so this is the only sign of a new attempt.
                client_args={"event_hooks": {"request": [self._start_clock]}},
            ),
        )
        self._started = 0.0

    def generate(self, request: Request) -> Reply:
        self._start_clock()
        try:
            response = self._client.models.generate_content(
                model=self.name, contents=_contents(request.messages), config=_config(request)
            )
        except errors.APIError as error:
            raise ModelError(self._explain(error)) from error
        except (httpx.HTTPError, httpx2.HTTPError) as error:
            raise ModelError(f"Could not reach Gemini: {error}") from error
        reply = _reply(response, time.perf_counter() - self._started)
        try:
            reply.model_dump_json()
        except PydanticSerializationError as error:
            # Half of a surrogate pair: JSON can hold one, but UTF-8 cannot.
            unread = reply.model_copy(update={"message": Message(role="model")})
            raise UnreadableReply(unread) from error
        return reply

    def _start_clock(self, _attempt: object = None) -> None:
        self._started = time.perf_counter()

    def _explain(self, error: errors.APIError) -> str:
        if error.code == 429:
            return (
                f"The free limit for {self.name} is used up. Wait a minute, or until tomorrow if "
                "the daily limit is gone, then run the command again. Finished steps are saved."
            )
        if error.code in (401, 403):
            return f"Gemini refused the key in GEMINI_API_KEY ({error.code}): {error.message}"
        return f"Gemini could not answer ({error.code}): {error.message}"


def _config(request: Request) -> types.GenerateContentConfig:
    declarations = [
        types.FunctionDeclaration(
            name=tool.name, description=tool.description, parameters_json_schema=tool.parameters
        )
        for tool in request.tools
    ]
    return types.GenerateContentConfig(
        system_instruction=request.system,
        tools=[types.Tool(function_declarations=declarations)] if declarations else None,
        response_mime_type="application/json" if request.output_schema else None,
        response_json_schema=request.output_schema,
        thinking_config=types.ThinkingConfig(
            thinking_level=types.ThinkingLevel(request.thinking.upper())
        ),
    )


def _contents(messages: tuple[Message, ...]) -> list[types.Content]:
    contents = []
    # Gemini expects the results of one turn's calls together.
    for role, group in groupby(messages, key=lambda m: m.role):
        if role == "tool":
            contents.append(types.Content(role="user", parts=[_result_part(m) for m in group]))
        else:
            contents += [_content(m) for m in group]
    return contents


def _content(message: Message) -> types.Content:
    if message.raw is not None:
        return types.Content.model_validate(message.raw)
    parts = []
    if message.pdf is not None:
        parts.append(types.Part.from_bytes(data=message.pdf, mime_type="application/pdf"))
    if message.text:
        parts.append(types.Part(text=message.text))
    return types.Content(role=message.role, parts=parts)


def _result_part(message: Message) -> types.Part:
    return types.Part(
        function_response=types.FunctionResponse(
            id=message.answers.id, name=message.answers.name, response={"result": message.text}
        )
    )


def _reply(response: types.GenerateContentResponse, seconds: float) -> Reply:
    content = response.candidates[0].content if response.candidates else None
    parts = (content.parts if content else None) or []
    usage = response.usage_metadata or types.GenerateContentResponseUsageMetadata()
    return Reply(
        message=Message(
            role="model",
            text="".join(p.text for p in parts if p.text and not p.thought),
            tool_calls=tuple(
                ToolCall(id=c.id, name=c.name, arguments=c.args or {})
                for c in (p.function_call for p in parts)
                if c
            ),
            raw=content.model_dump(mode="json", exclude_none=True) if parts else None,
        ),
        input_tokens=usage.prompt_token_count or 0,
        output_tokens=(usage.candidates_token_count or 0) + (usage.thoughts_token_count or 0),
        seconds=seconds,
    )
