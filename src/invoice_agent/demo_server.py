"""The server of the public demo. Only the demo's page may call it, and each visitor decides
cases in a private copy.
"""

import hmac
import logging
import re
from collections.abc import Awaitable, Callable
from threading import Lock

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse

from invoice_agent.base import Record
from invoice_agent.cases import CaseStore, DatabaseProblem, NotSaved
from invoice_agent.copies import Busy, Copies, NoCopy
from invoice_agent.demo_cases import load_demo_cases
from invoice_agent.server import add_case_routes, refusal

REVIEWER = "Demo visitor"
LONGEST_REASON = 500
_COPY = "X-Demo-Copy"
_REMOVE_EXPIRED = "/api/demo/remove-expired"

_logger = logging.getLogger("uvicorn.error")


class Started(Record):
    copy_id: str


class Removed(Record):
    removed: int


def create_demo_app(copies: Copies, host: str, secret: str, cron_secret: str) -> FastAPI:
    app = FastAPI(title="Invoice review demo", docs_url=None, redoc_url=None, openapi_url=None)
    prepared = _Prepared(copies)

    @app.middleware("http")
    async def check_caller(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        if request.url.path == _REMOVE_EXPIRED:
            # The host's daily job calls this one, perhaps at another address.
            if not _same(request.headers.get("Authorization"), f"Bearer {cron_secret}"):
                return refusal(401, "Only the daily job can do this.")
        elif not (
            _same(request.headers.get("X-Demo-Secret"), secret)
            and _name(request.headers.get("Host", "")) == _name(host)
        ):
            return refusal(403, "This server only answers the demo's page.")
        return await call_next(request)

    @app.post("/api/demo/copies", status_code=201)
    def start(request: Request) -> Started:
        return Started(copy_id=prepared.copies().start(replace=request.headers.get(_COPY)))

    @app.get(_REMOVE_EXPIRED)
    def remove_expired() -> Removed:
        return Removed(removed=prepared.copies().remove_expired())

    def store_for(request: Request) -> CaseStore:
        return prepared.copies().open(request.headers.get(_COPY))

    notes = {case.result.case_id: case.note for case in load_demo_cases() if case.note}
    add_case_routes(app, store_for, REVIEWER, notes, LONGEST_REASON)

    @app.exception_handler(Busy)
    def busy(request: Request, error: Busy) -> JSONResponse:
        message = "The demo is busy: too many people are trying it. Try again later."
        return refusal(503, message)

    @app.exception_handler(NoCopy)
    def no_copy(request: Request, error: NoCopy) -> JSONResponse:
        return refusal(410, "Your copy has ended. Press Start for a new one.")

    # These two replace the ones for the command line's user.
    @app.exception_handler(NotSaved)
    def not_saved(request: Request, error: NotSaved) -> JSONResponse:
        return refusal(404, "There is no such case.")

    @app.exception_handler(DatabaseProblem)
    def database_problem(request: Request, error: DatabaseProblem) -> JSONResponse:
        # Whoever has a copy's ID can open the copy, so it stays out of the log.
        _logger.error("%s", re.sub("[0-9a-f]{32}", "(ID)", str(error)))
        return refusal(503, "The demo is not available right now. Try again in a minute.")

    return app


class _Prepared:
    """Creates the demo's table before the first use, not at the start, so that the server can
    start while the database sleeps.
    """

    def __init__(self, copies: Copies):
        self._copies = copies
        self._lock = Lock()
        self._done = False

    def copies(self) -> Copies:
        with self._lock:
            if not self._done:
                self._copies.create_tables()
                self._done = True
        return self._copies


def _same(given: str | None, expected: str) -> bool:
    # As bytes, because compare_digest refuses other text. Headers arrive as latin-1.
    return hmac.compare_digest((given or "").encode("latin-1"), expected.encode())


def _name(host: str) -> str:
    """Without the port."""
    return host.partition(":")[0].lower()
