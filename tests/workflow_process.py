"""One case in a program of its own, so that a test can kill it.

`python workflow_process.py URL STOP` works until STOP, prints READY and sleeps.
`python workflow_process.py URL finish` does what a person does after the restart.
"""

import sys
import time

from fakes import FakeModel, call, printed, says

from invoice_agent.generator import generate
from invoice_agent.pdf import render_invoice
from invoice_agent.run import CaseFiles
from invoice_agent.workflow import CaseWorkflow

STOPS = {
    "after save": "save_proposal",
    "waiting": None,
    "after decision": "decide",
    "after posting": "post_approved",
}


def _sleep() -> None:
    print("READY", flush=True)
    time.sleep(600)


def _stop_after(workflow: CaseWorkflow, name: str) -> None:
    work = getattr(workflow, name)

    def work_and_sleep(*arguments):
        work(*arguments)
        _sleep()

    setattr(workflow, name, work_and_sleep)


def _approve(workflow: CaseWorkflow) -> None:
    workflow.approve("case-001", workflow.load("case-001").proposal.proposal_id, "Ana")


def _start(workflow: CaseWorkflow, stop: str) -> None:
    if STOPS[stop]:
        _stop_after(workflow, STOPS[stop])
    case = next(case for case, answer in generate(7) if answer.variant == "no_clause")
    found = call("submit_finding", clause_id=None, reason="None fits.")
    model = FakeModel([says(printed(case.invoice)), found])
    files = CaseFiles(case.records, render_invoice(case.invoice, case.layout), model)
    workflow.create_tables()
    workflow.propose("case-001", files, "prompt", "fake")
    if stop == "waiting":
        _sleep()
    _approve(workflow)


def _finish(workflow: CaseWorkflow) -> None:
    workflow.catch_up("case-001")
    if workflow.load("case-001").status == "waiting":
        _approve(workflow)
    else:
        workflow.resume()


if __name__ == "__main__":
    url, step = sys.argv[1:]
    if step == "finish":
        _finish(CaseWorkflow(url))
    else:
        _start(CaseWorkflow(url), step)
