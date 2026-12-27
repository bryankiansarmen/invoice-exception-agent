import pytest

from invoice_agent.baseline import predict
from invoice_agent.generator import generate
from invoice_agent.models import ExceptionType

CASES = generate(7)
BLIND_SPOTS = {
    ("unit_price", "within"),
    ("unit_price", "over_cap"),
    ("quantity", "within"),
    ("charge", "within"),
    ("charge", "over_cap"),
    ("tax_total", "exempt"),
}


def test_amount_is_wrong_only_where_a_clause_changes_it():
    for case, answer in CASES:
        correct = predict(case).payable == answer.payable
        assert correct == ((answer.exception_type, answer.variant) not in BLIND_SPOTS), answer


def test_type_is_missed_only_for_tax_exemptions():
    for case, answer in CASES:
        correct = predict(case).exception_type == answer.exception_type
        assert correct == (answer.variant != "exempt"), answer


def test_contract_is_never_read():
    for case, _ in CASES:
        blank = case.model_copy(
            update={"contract": case.contract.model_copy(update={"clauses": ()})}
        )
        assert predict(blank) == predict(case)


def test_no_matching_order_goes_to_a_person():
    case = CASES[0][0].model_copy(update={"orders": (), "prior_invoices": ()})
    prediction = predict(case)
    assert (prediction.exception_type, prediction.payable) == (ExceptionType.ORDER_NUMBER, 0)


def test_two_orders_that_could_match_go_to_a_person():
    case = next(c for c, a in CASES if a.variant == "missing")
    twins = tuple(
        order.model_copy(update={"number": f"{order.number}-{copy}"})
        for order in case.orders
        for copy in ("A", "B")
    )
    prediction = predict(case.model_copy(update={"orders": twins}))
    assert (prediction.exception_type, prediction.payable) == (ExceptionType.ORDER_NUMBER, 0)


def test_goods_that_never_arrived_are_not_paid():
    case = next(c for c, a in CASES if a.variant == "plain")
    prediction = predict(case.model_copy(update={"receipts": ()}))
    assert (prediction.exception_type, prediction.payable) == (ExceptionType.QUANTITY, 0)


@pytest.mark.parametrize("field", ["subtotal", "amount"])
def test_wrong_sums_are_caught(field):
    case = next(c for c, a in CASES if a.variant == "plain")
    invoice = case.invoice
    if field == "subtotal":
        subtotal = invoice.subtotal + 100
        tax = subtotal * 12 // 100
        changed = invoice.model_copy(
            update={"subtotal": subtotal, "tax": tax, "total": subtotal + tax}
        )
    else:
        line = invoice.lines[0]
        changed = invoice.model_copy(
            update={
                "lines": (line.model_copy(update={"amount": line.amount + 100}), *invoice.lines[1:])
            }
        )
    prediction = predict(case.model_copy(update={"invoice": changed}))
    assert prediction.exception_type is ExceptionType.TAX_TOTAL
    assert prediction.payable == invoice.total
