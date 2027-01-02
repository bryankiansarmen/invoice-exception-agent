"""The server behind the review page. It reads saved cases and takes decisions, on this computer
only, because there is no sign-in. It has no model and no key.
"""

import argparse
import logging
from collections.abc import Callable, Mapping
from types import MappingProxyType
from typing import Annotated

import uvicorn
from fastapi import Depends, FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.middleware.trustedhost import TrustedHostMiddleware

from invoice_agent.base import Record
from invoice_agent.cases import CaseError, CaseStore, DatabaseProblem, NotSaved, Status
from invoice_agent.money import amount_from_person
from invoice_agent.settings import database_url, reviewer
from invoice_agent.views import CaseRow, CaseView, case_row, case_view, outcome

_logger = logging.getLogger("uvicorn.error")


class Approval(Record):
    proposal_id: int


class Edit(Record):
    proposal_id: int
    amount: str
    reason: str


class Rejection(Record):
    proposal_id: int
    reason: str


class Outcome(Record):
    status: Status
    message: str


class _BadEntry(Exception):
    """What the person wrote cannot be used. The message is written for them."""


def create_app(store: CaseStore, reviewer: str) -> FastAPI:
    # The built-in documentation page loads scripts from an outside address.
    app = FastAPI(title="Invoice review", docs_url=None, redoc_url=None, openapi_url=None)
    # Another website could otherwise point its own name at this computer and read the cases.
    # Its scripts cannot send JSON here either, because no other site is given access.
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])
    add_case_routes(app, lambda request: store, reviewer)
    return app


def add_case_routes(
    app: FastAPI,
    store_for: Callable[[Request], CaseStore],
    reviewer: str,
    notes: Mapping[str, str] = MappingProxyType({}),
    longest_reason: int | None = None,
) -> None:
    """Add everything that reads or decides a case. `store_for` finds the cases of a request."""

    def opened(request: Request) -> CaseStore:
        return store_for(request)

    Store = Annotated[CaseStore, Depends(opened)]

    # The endpoints are not async, because the store waits for the database.
    @app.get("/api/cases")
    def list_cases(store: Store) -> list[CaseRow]:
        try:
            return [case_row(summary) for summary in store.summaries()]
        except NotSaved:
            return []

    @app.get("/api/cases/{case_id}")
    def show_case(case_id: str, store: Store) -> CaseView:
        return case_view(store.load(case_id), notes.get(case_id))

    @app.get("/api/cases/{case_id}/invoice.pdf")
    def show_invoice(case_id: str, store: Store) -> Response:
        return Response(store.load(case_id).pdf, media_type="application/pdf")

    @app.post("/api/cases/{case_id}/approve")
    def approve(case_id: str, body: Approval, store: Store) -> Outcome:
        return _outcome(store, case_id, store.approve(case_id, body.proposal_id, reviewer))

    @app.post("/api/cases/{case_id}/edit")
    def edit(case_id: str, body: Edit, store: Store) -> Outcome:
        check_length(body.reason)
        try:
            amount = amount_from_person(body.amount)
        except ValueError as error:
            raise _BadEntry(str(error)) from error
        status = store.edit(case_id, body.proposal_id, reviewer, amount, body.reason)
        return _outcome(store, case_id, status)

    @app.post("/api/cases/{case_id}/reject")
    def reject(case_id: str, body: Rejection, store: Store) -> Outcome:
        check_length(body.reason)
        status = store.reject(case_id, body.proposal_id, reviewer, body.reason)
        return _outcome(store, case_id, status)

    def check_length(reason: str) -> None:
        if longest_reason is not None and len(reason) > longest_reason:
            raise _BadEntry(f"Write a reason of {longest_reason} characters or fewer.")

    @app.exception_handler(NotSaved)
    def not_saved(request: Request, error: NotSaved) -> JSONResponse:
        return refusal(404, str(error))

    @app.exception_handler(CaseError)
    def refused(request: Request, error: CaseError) -> JSONResponse:
        return refusal(409, str(error))

    @app.exception_handler(_BadEntry)
    def bad_entry(request: Request, error: _BadEntry) -> JSONResponse:
        return refusal(422, str(error))

    @app.exception_handler(RequestValidationError)
    def not_understood(request: Request, error: RequestValidationError) -> JSONResponse:
        return refusal(422, "The server did not understand the request. Reload the page.")

    @app.exception_handler(DatabaseProblem)
    def database_problem(request: Request, error: DatabaseProblem) -> JSONResponse:
        # Its text is written for the command line.
        _logger.error("%s", error)
        return refusal(
            503,
            "The database could not be used. Check that it runs with `docker compose up -d db`, "
            "then reload the page to see what was saved.",
        )


def _outcome(store: CaseStore, case_id: str, status: Status) -> Outcome:
    return Outcome(status=status, message=outcome(status, store.load(case_id)))


def refusal(code: int, message: str) -> JSONResponse:
    return JSONResponse({"detail": message}, status_code=code)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="invoice-agent-server", description="Serve the saved cases to the review page."
    )
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument(
        "--database",
        metavar="URL",
        default=database_url(),
        help="PostgreSQL (default: DATABASE_URL, or the one in compose.yaml)",
    )
    parser.add_argument(
        "--workflow",
        action="store_true",
        help='continue the workflow that `invoice-agent process` started (needs the "agent" extra)',
    )
    args = parser.parse_args(argv)
    store_type = CaseStore
    if args.workflow:
        # Only here, so that the server starts without the agent's packages.
        try:
            from invoice_agent.workflow import CaseWorkflow
        except ImportError:
            parser.error('--workflow needs more packages. Run `pip install -e ".[agent]"` first.')
        store_type = CaseWorkflow
    store = store_type(args.database)
    try:
        store.upgrade_tables()
    except DatabaseProblem as error:
        # The page says the same until the database runs.
        _logger.error("%s", error)
    app = create_app(store, reviewer())
    uvicorn.run(app, host="127.0.0.1", port=args.port)
