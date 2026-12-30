"""The server behind the review page. It reads saved cases and takes decisions, on this computer
only, because there is no sign-in. It has no model and no key.
"""

import argparse
import logging

import uvicorn
from fastapi import FastAPI, Request, Response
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


class _NotAnAmount(Exception):
    """The message is written for the user."""


def create_app(store: CaseStore, reviewer: str) -> FastAPI:
    # The built-in documentation page loads scripts from an outside address.
    app = FastAPI(title="Invoice review", docs_url=None, redoc_url=None, openapi_url=None)
    # Another website could otherwise point its own name at this computer and read the cases.
    # Its scripts cannot send JSON here either, because no other site is given access.
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])

    # The endpoints are not async, because the store waits for the database.
    @app.get("/api/cases")
    def list_cases() -> list[CaseRow]:
        try:
            return [case_row(summary) for summary in store.summaries()]
        except NotSaved:
            return []

    @app.get("/api/cases/{case_id}")
    def show_case(case_id: str) -> CaseView:
        return case_view(store.load(case_id))

    @app.get("/api/cases/{case_id}/invoice.pdf")
    def show_invoice(case_id: str) -> Response:
        return Response(store.load(case_id).pdf, media_type="application/pdf")

    @app.post("/api/cases/{case_id}/approve")
    def approve(case_id: str, body: Approval) -> Outcome:
        return _outcome(case_id, store.approve(case_id, body.proposal_id, reviewer))

    @app.post("/api/cases/{case_id}/edit")
    def edit(case_id: str, body: Edit) -> Outcome:
        try:
            amount = amount_from_person(body.amount)
        except ValueError as error:
            raise _NotAnAmount(str(error)) from error
        status = store.edit(case_id, body.proposal_id, reviewer, amount, body.reason)
        return _outcome(case_id, status)

    @app.post("/api/cases/{case_id}/reject")
    def reject(case_id: str, body: Rejection) -> Outcome:
        return _outcome(case_id, store.reject(case_id, body.proposal_id, reviewer, body.reason))

    def _outcome(case_id: str, status: Status) -> Outcome:
        return Outcome(status=status, message=outcome(status, store.load(case_id)))

    @app.exception_handler(NotSaved)
    def not_saved(request: Request, error: NotSaved) -> JSONResponse:
        return _refusal(404, str(error))

    @app.exception_handler(CaseError)
    def refused(request: Request, error: CaseError) -> JSONResponse:
        return _refusal(409, str(error))

    @app.exception_handler(_NotAnAmount)
    def not_an_amount(request: Request, error: _NotAnAmount) -> JSONResponse:
        return _refusal(422, str(error))

    @app.exception_handler(RequestValidationError)
    def not_understood(request: Request, error: RequestValidationError) -> JSONResponse:
        return _refusal(422, "The server did not understand the request. Reload the page.")

    @app.exception_handler(DatabaseProblem)
    def database_problem(request: Request, error: DatabaseProblem) -> JSONResponse:
        # Its text is written for the command line.
        _logger.error("%s", error)
        return _refusal(
            503,
            "The database could not be used. Check that it runs with `docker compose up -d db`, "
            "then reload the page to see what was saved.",
        )

    return app


def _refusal(code: int, message: str) -> JSONResponse:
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
    args = parser.parse_args(argv)
    app = create_app(CaseStore(args.database), reviewer())
    uvicorn.run(app, host="127.0.0.1", port=args.port)
