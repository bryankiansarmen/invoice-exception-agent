"""The 8 made-up cases that the public demo shows. demo_export.py writes the file."""

import base64
from functools import cache
from importlib import resources

from pydantic import TypeAdapter

from invoice_agent.base import Record
from invoice_agent.cases import CaseStore
from invoice_agent.models import CaseRecords
from invoice_agent.result import Result

FILE = "demo_cases.json"
_REVIEWER = "Example reviewer"


class DemoCase(Record):
    records: CaseRecords
    pdf: str  # As base64.
    result: Result
    method: str
    model: str
    # Decided before the visitor arrives, to show what a decided case looks like.
    approved: bool
    # What the visitor has to know about this case.
    note: str | None


DEMO_CASES = TypeAdapter(tuple[DemoCase, ...])


@cache
def load_demo_cases() -> tuple[DemoCase, ...]:
    return DEMO_CASES.validate_json(resources.files("invoice_agent").joinpath(FILE).read_bytes())


def fill(store: CaseStore) -> None:
    """Save the cases in an empty store, with the same rules as any other case."""
    store.create_tables()
    for case in load_demo_cases():
        pdf = base64.b64decode(case.pdf)
        store.save_proposal(case.records, pdf, case.result, case.method, case.model)
        if case.approved:
            case_id = case.result.case_id
            store.approve(case_id, store.load(case_id).proposal.proposal_id, _REVIEWER)
