from datetime import timedelta

import pytest
from oracle import solve

from invoice_agent.generator import generate
from invoice_agent.terms import Amendment


@pytest.mark.parametrize("days_late, lowered", [(0, True), (1, False)])
def test_oracle_applies_an_amendment_from_its_first_day(days_late, lowered):
    case, answer = next(
        (c, a)
        for c, a in generate(7)
        if (a.exception_type, a.variant) == ("unit_price", "over_cap")
    )
    amendment = Amendment(
        clause_id="A9.1",
        target=answer.clause_id,
        effective=case.invoice.issue_date + timedelta(days=days_late),
        max_bp=100,
    )
    _, payable = solve(case, answer.terms, (*answer.amendments, amendment))
    assert (payable < answer.payable) == lowered
    assert lowered or payable == answer.payable
