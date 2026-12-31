"""Everything that is particular to Langfuse, a service that keeps traces, prompts and scores."""

import json
import os
import subprocess
from base64 import b64encode
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from functools import cache
from pathlib import Path

import httpx
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

from invoice_agent.prompts import TEXTS, find_version, text_hash

NAME = "Langfuse"
SETTINGS = ("LANGFUSE_BASE_URL", "LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY")
OBSERVATION_TYPE = "langfuse.observation.type"
_FOLDER = Path(__file__).parent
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
    values = {name: os.environ.get(name, "").strip() for name in SETTINGS}
    missing = [name for name, value in values.items() if not value]
    if len(missing) == len(SETTINGS):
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


def case_attributes(case_id: str, method: str) -> dict[str, str]:
    """What the trace of one case is called, and what it can be filtered by."""
    attributes = {
        "langfuse.trace.name": case_id,
        "langfuse.session.id": case_id,
        "langfuse.trace.metadata.method": method,
    }
    if version := commit():
        attributes["langfuse.trace.metadata.commit"] = version
    return attributes


def is_shared(attribute: str) -> bool:
    """Whether Langfuse wants this attribute on every span of a trace, not only on the first."""
    return attribute.startswith("langfuse.trace.") or attribute == "langfuse.session.id"


def prompt_attributes(system: str) -> dict[str, str | int]:
    """Which prompt a model call used. A text that was never copied to Langfuse has only a hash."""
    attributes: dict[str, str | int] = {"prompt_hash": text_hash(system)}
    if found := find_version(system):
        attributes["langfuse.observation.prompt.name"] = found.name
        attributes["langfuse.observation.prompt.version"] = found.version
    return attributes


def sync_prompts(account: Account, lock: Path) -> dict[str, tuple[int, bool]]:
    """Copy each prompt that is not in Langfuse yet. Returns its version, and whether it is new.

    The program always uses the texts in the code. A change made in Langfuse has no effect.
    """
    versions = json.loads(lock.read_text(encoding="utf-8"))
    result = {}
    for name, text in TEXTS.items():
        known = versions.get(name)
        # The file can be from another project, so it is not enough that the text is in it.
        if known and known["hash"] == text_hash(text) and _has(account, name, known, text):
            result[name] = known["version"], False
            continue
        new = {"name": name, "type": "text", "prompt": text, "labels": ["production"]}
        answer = _ask(account, name, "POST", "", json=new)
        versions[name] = {"hash": text_hash(text), "version": answer["version"]}
        # After each one, so that a later failure does not lose it.
        saved = json.dumps(versions, indent=2, sort_keys=True) + "\n"
        lock.write_text(saved, encoding="utf-8", newline="\n")
        result[name] = answer["version"], True
    return result


def _has(account: Account, name: str, known: dict, text: str) -> bool:
    found = _ask(account, name, "GET", f"/{name}", params={"version": known["version"]})
    return found is not None and found["prompt"] == text


def _ask(account: Account, name: str, method: str, path: str, **options) -> dict | None:
    """Ask Langfuse about a prompt. None means that it does not have it."""
    try:
        answer = httpx.request(
            method,
            f"{account.base_url}/api/public/v2/prompts{path}",
            auth=(account.public_key, account.secret_key),
            timeout=_TIMEOUT,
            **options,
        )
        if method == "GET" and answer.status_code == 404:
            return None
        if answer.is_success:
            return answer.json()
        problem = f"It answered with status {answer.status_code}."
    # Without the address itself, because a key can be there by mistake.
    except (httpx.HTTPError, httpx.InvalidURL, ValueError):
        problem = "There was no usable answer from the address in LANGFUSE_BASE_URL."
    raise LangfuseError(f"Could not copy the prompt {name} to Langfuse. {problem}")


@cache
def commit() -> str | None:
    """The commit of this code, or None if it does not run from a repository."""
    # In full, because Langfuse reads a short one like 3612e42 as a number.
    command = ["git", "describe", "--always", "--dirty", "--exclude=*", "--abbrev=40"]
    try:
        done = subprocess.run(command, cwd=_FOLDER, capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return done.stdout.strip() or None if done.returncode == 0 else None


@dataclass(frozen=True)
class Score:
    """One check of one case. `time` is when its trace started."""

    trace_id: str
    name: str
    value: bool
    time: datetime


def send_scores(account: Account, scores: Sequence[Score]) -> None:
    """Send all scores in one request. It is never repeated, not even for the ones refused."""
    body = [
        {
            # The same ID and time replace a score, so one trace never has the same check twice.
            "id": f"{score.trace_id}-{score.name}",
            "traceId": score.trace_id,
            "name": score.name,
            "value": int(score.value),
            "dataType": "BOOLEAN",
            "timestamp": score.time.isoformat(),
        }
        for score in scores
    ]
    try:
        answer = httpx.post(
            f"{account.base_url}/api/public/scores",
            json=body,
            auth=(account.public_key, account.secret_key),
            timeout=_TIMEOUT,
        )
        if answer.status_code == 202:
            return
        problem = f"status {answer.status_code}"
        rejected = answer.json()["rejected"] if answer.status_code == 207 else None
    # Only the kind of error is shown, because its text may quote the request.
    except (httpx.HTTPError, httpx.InvalidURL) as error:
        problem, rejected = type(error).__name__, None
    except (ValueError, KeyError, TypeError):  # The answer does not say how many.
        rejected = None
    if rejected is not None:
        raise LangfuseError(f"Langfuse did not accept {rejected} of {len(body)} scores.")
    # "Confirm", because they can have arrived even if the answer did not.
    raise LangfuseError(
        f"Langfuse did not confirm the scores ({problem}). This does not change the result."
    )
