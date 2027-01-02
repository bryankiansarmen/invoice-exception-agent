"""Runs one case with the settings for LangSmith in the environment. A test starts it."""

from fakes import FakeModel, call, printed, says
from langchain_core.tracers.langchain import wait_for_all_tracers

from invoice_agent.generator import generate
from invoice_agent.pdf import render_invoice
from invoice_agent.run import run_case

case = next(case for case, answer in generate(7) if answer.variant == "no_clause")
pdf = render_invoice(case.invoice, case.layout)
model = FakeModel(
    [says(printed(case.invoice)), call("submit_finding", clause_id=None, reason="None fits.")]
)
print(run_case("case-001", case.records, pdf, model, None).status)
wait_for_all_tracers()
