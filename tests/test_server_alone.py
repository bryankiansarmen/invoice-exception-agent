import subprocess
import sys

import pytest

# The packages of the `agent` extra, which the server must not need.
HEAVY = {
    "fastembed",
    "google.genai",
    "httpx",
    "httpx2",
    "langgraph",
    "langsmith",
    "mcp",
    "opentelemetry.sdk",
    "pgvector",
    "pypdf",
    "reportlab",
}


@pytest.mark.parametrize("module", ["server", "demo_cases", "demo_server"])
def test_the_server_starts_without_the_agents_packages(module):
    # In a new process, because other tests have already loaded them in this one.
    code = f"import sys, invoice_agent.{module}; print(*sys.modules)"
    command = [sys.executable, "-c", code]
    loaded = subprocess.run(command, capture_output=True, text=True, check=True).stdout.split()
    assert HEAVY.intersection(loaded) == set()
