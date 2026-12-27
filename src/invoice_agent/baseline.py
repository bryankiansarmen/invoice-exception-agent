"""Rules-only predictions. This baseline never reads the contract."""

from invoice_agent.matching import match_invoice, settle
from invoice_agent.models import Case, Prediction


def predict(case: Case) -> Prediction:
    match = match_invoice(case.invoice, case.records)
    return Prediction(
        case_id=case.case_id,
        exception_type=match.exception_type,
        payable=settle(case.invoice, match).payable,
    )
