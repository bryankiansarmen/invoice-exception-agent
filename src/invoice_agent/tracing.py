"""Send a record of each run to an OpenTelemetry server, such as Phoenix.

Other files only call `trace.get_tracer`, which does nothing until tracing starts here.
"""

import logging
import sys
from collections.abc import Callable, Sequence

from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SpanExporter, SpanExportResult

_PROJECT = "invoice-agent"
_TIMEOUT = 3  # Seconds. A run must not wait long for a server that is off.


def start_tracing(endpoint: str) -> Callable[[], None]:
    """Start sending spans. The function that is returned sends what is left, and stops."""
    # The exporter repeats every failure in the log. One line is printed below instead.
    logging.getLogger("opentelemetry.exporter").setLevel(logging.CRITICAL)
    return trace_to(OTLPSpanExporter(f"{endpoint.rstrip('/')}/v1/traces", timeout=_TIMEOUT))


def trace_to(exporter: SpanExporter) -> Callable[[], None]:
    provider = TracerProvider(resource=Resource.create({"openinference.project.name": _PROJECT}))
    provider.add_span_processor(BatchSpanProcessor(_OwnSpans(exporter)))
    trace.set_tracer_provider(provider)
    return provider.shutdown


class _OwnSpans(SpanExporter):
    """Sends the spans of this program, and gives up after the first failure."""

    def __init__(self, exporter: SpanExporter):
        self._exporter = exporter
        self._failed = False

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        # The MCP library also makes spans, which repeat each tool call twice.
        own = [s for s in spans if s.instrumentation_scope.name.startswith("invoice_agent")]
        if self._failed or not own:
            return SpanExportResult.SUCCESS
        result = self._exporter.export(own)
        if result is not SpanExportResult.SUCCESS:
            self._failed = True
            print(
                "Could not send the trace to OTEL_EXPORTER_OTLP_ENDPOINT. "
                "This does not change the result.",
                file=sys.stderr,
            )
        return result

    def shutdown(self) -> None:
        self._exporter.shutdown()
