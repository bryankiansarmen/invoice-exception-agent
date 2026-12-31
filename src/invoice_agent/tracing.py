"""Send a record of each run to OpenTelemetry servers, such as Phoenix.

Other files only call `open_span`, which records nothing until tracing starts here.
"""

import logging
import sys
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager

from opentelemetry import trace
from opentelemetry.context import Context
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import ReadableSpan, Span, SpanProcessor, TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SpanExporter, SpanExportResult

from invoice_agent.langfuse_client import is_shared

_PROJECT = "invoice-agent"
_TIMEOUT = 3  # Seconds. A run must not wait long for a server that is off.
_BATCH = 128  # Langfuse takes 5 MB at a time, and a span can hold a whole contract.
_QUEUE = 8192


@contextmanager
def open_span(name: str) -> Iterator[trace.Span]:
    """Open a span that records only the kind of an error.

    Its text and its stack trace can name folders, and with them the user of this computer.
    """
    with trace.get_tracer(__name__).start_as_current_span(
        name, record_exception=False, set_status_on_exception=False
    ) as span:
        try:
            yield span
        except Exception as error:
            span.set_status(trace.StatusCode.ERROR, type(error).__name__)
            raise


def phoenix_exporter(endpoint: str) -> OTLPSpanExporter:
    return OTLPSpanExporter(f"{endpoint.rstrip('/')}/v1/traces", timeout=_TIMEOUT)


def start_tracing(exporters: Mapping[str, SpanExporter]) -> Callable[[], set[str]]:
    """Start sending spans to each exporter. Its name is for the line that says it failed.

    The function that is returned sends what is left, stops, and returns the names that failed.
    """
    # The exporter repeats every failure in the log. One line is printed below instead.
    logging.getLogger("opentelemetry.exporter").setLevel(logging.CRITICAL)
    provider = TracerProvider(resource=Resource.create({"openinference.project.name": _PROJECT}))
    provider.add_span_processor(_SharedAttributes())
    # Apart from each other, so that one that is off does not hold up the other.
    senders = [_OwnSpans(exporter, name) for name, exporter in exporters.items()]
    for sender in senders:
        provider.add_span_processor(
            BatchSpanProcessor(sender, max_queue_size=_QUEUE, max_export_batch_size=_BATCH)
        )
    trace.set_tracer_provider(provider)

    def stop() -> set[str]:
        provider.shutdown()
        return {sender.name for sender in senders if sender.failed}

    return stop


class _SharedAttributes(SpanProcessor):
    """Copies what describes the whole trace from each span to the ones inside it.

    Also to spans of the MCP library, because one can sit between two spans of this program.
    """

    def on_start(self, span: Span, parent_context: Context | None = None) -> None:
        parent = trace.get_current_span(parent_context)
        if isinstance(parent, ReadableSpan):
            shared = {k: v for k, v in (parent.attributes or {}).items() if is_shared(k)}
            span.set_attributes(shared)


class _OwnSpans(SpanExporter):
    """Sends the spans of this program, and gives up after the first failure."""

    def __init__(self, exporter: SpanExporter, name: str):
        self.name = name
        self.failed = False
        self._exporter = exporter

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        # The MCP library also makes spans, which repeat each tool call twice.
        own = [s for s in spans if s.instrumentation_scope.name.startswith("invoice_agent")]
        if self.failed or not own:
            return SpanExportResult.SUCCESS
        result = self._exporter.export(own)
        if result is not SpanExportResult.SUCCESS:
            self.failed = True
            print(
                f"Could not send the trace to {self.name}. This does not change the result.",
                file=sys.stderr,
            )
        return result

    def shutdown(self) -> None:
        self._exporter.shutdown()
