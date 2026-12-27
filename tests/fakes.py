"""A model that gives prepared replies, so tests need no network and no key."""

from collections.abc import Iterable

from invoice_agent.llm import Message, Reply, Request, ToolCall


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
