import pytest

from invoice_agent.baseline import predict
from invoice_agent.generator import generate
from invoice_agent.models import Answer, ExceptionType, Prediction
from invoice_agent.scoring import Rate, score, to_checks, to_markdown

CASES = generate(7)
ANSWERS = [answer for _, answer in CASES]
PREDICTIONS = [predict(case) for case, _ in CASES]


def make_answer(case_id, split, exception_type, needs_contract=False):
    return Answer(
        case_id=case_id,
        split=split,
        variant="made_up",
        exception_type=exception_type,
        payable=100,
        needs_contract=needs_contract,
        clause_id="4.1" if needs_contract else None,
        amended_by=None,
        terms=(),
        amendments=(),
    )


def make_prediction(case_id, exception_type, payable=100):
    return Prediction(case_id=case_id, exception_type=exception_type, payable=payable)


def test_baseline_totals():
    scores = score(ANSWERS, PREDICTIONS)

    def total(name):
        rates = [getattr(s, name) for s in scores.values()]
        return sum(r.correct for r in rates), sum(r.total for r in rates)

    assert total("amount") == (87, 120)
    assert total("contract_amount") == (12, 45)
    assert total("exception_type") == (113, 120)
    assert total("false_alarms") == (0, 30)


def test_each_score_counts_the_right_cases():
    answers = [
        make_answer("a", "dev", ExceptionType.CLEAN),
        make_answer("b", "dev", ExceptionType.CLEAN),
        make_answer("c", "dev", ExceptionType.CHARGE, needs_contract=True),
        make_answer("d", "held_back", ExceptionType.CHARGE),
    ]
    predictions = [
        make_prediction("d", ExceptionType.CHARGE),
        make_prediction("c", ExceptionType.CHARGE, payable=99),
        make_prediction("b", ExceptionType.QUANTITY),
        make_prediction("a", ExceptionType.CLEAN),
    ]
    scores = score(answers, predictions)
    assert list(scores) == ["dev", "held_back"]
    assert scores["dev"].amount == Rate(correct=2, total=3)
    assert scores["dev"].contract_amount == Rate(correct=0, total=1)
    assert scores["dev"].exception_type == Rate(correct=2, total=3)
    assert scores["dev"].false_alarms == Rate(correct=1, total=2)
    assert scores["held_back"].amount == Rate(correct=1, total=1)
    assert scores["held_back"].false_alarms == Rate(correct=0, total=0)


@pytest.mark.parametrize(
    "predictions",
    [
        PREDICTIONS[1:],
        PREDICTIONS + PREDICTIONS[:1],
    ],
)
def test_missing_or_repeated_predictions_stop_scoring(predictions):
    with pytest.raises(ValueError, match="case-001"):
        score(ANSWERS, predictions)


def test_an_extra_prediction_stops_scoring():
    extra = make_prediction("case-999", ExceptionType.CLEAN)
    with pytest.raises(ValueError, match="case-999"):
        score(ANSWERS, [*PREDICTIONS, extra])


def test_table_shows_counts_beside_percentages():
    answers = [make_answer(f"c{n}", "dev", ExceptionType.CHARGE) for n in range(8)]
    predictions = [
        make_prediction(f"c{n}", ExceptionType.CHARGE, payable=100 if n < 5 else 1)
        for n in range(8)
    ]
    table = to_markdown(score(answers, predictions), seed=7)
    assert "5/8 (62.5%)" in table
    assert "0/0 (n/a)" in table


def test_the_checks_of_one_case():
    with_clause = make_answer("case-001", "dev", ExceptionType.UNIT_PRICE, True)
    assert to_checks(with_clause, with_clause.payable, with_clause.clause_id) == {
        "amount_correct": True,
        "clause_correct": True,
        "sent_to_person": False,
    }
    assert to_checks(with_clause, None, None) == {
        "amount_correct": False,
        "clause_correct": False,
        "sent_to_person": True,
    }
    without_clause = make_answer("case-002", "dev", ExceptionType.CLEAN)
    assert "clause_correct" not in to_checks(without_clause, without_clause.payable, None)
