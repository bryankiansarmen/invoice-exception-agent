"""Everything that is particular to Langfuse, a service that keeps traces, prompts and scores."""

import os
from base64 import b64encode
from dataclasses import dataclass, field

from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

NAME = "Langfuse"
_TIMEOUT = 10  # Seconds. It is on the internet, so it needs longer than Phoenix.


class LangfuseError(Exception):
    """Langfuse could not be used. The message is written for the user."""


@dataclass(frozen=True)
class Account:
    base_url: str
    public_key: str = field(repr=False)
    secret_key: str = field(repr=False)


def account_from_environment() -> Account | None:
    """The account in the three settings, or None if none of them is set."""
    names = ("LANGFUSE_BASE_URL", "LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY")
    values = {name: os.environ.get(name, "").strip() for name in names}
    missing = [name for name, value in values.items() if not value]
    if len(missing) == len(names):
        return None
    if missing:
        raise LangfuseError(f"To use Langfuse, also set {' and '.join(missing)}.")
    base_url, public_key, secret_key = values.values()
    return Account(base_url.rstrip("/"), public_key, secret_key)


def trace_exporter(account: Account) -> OTLPSpanExporter:
    signed = b64encode(f"{account.public_key}:{account.secret_key}".encode()).decode()
    return OTLPSpanExporter(
        f"{account.base_url}/api/public/otel/v1/traces",
        headers={"Authorization": f"Basic {signed}", "x-langfuse-ingestion-version": "4"},
        timeout=_TIMEOUT,
    )
