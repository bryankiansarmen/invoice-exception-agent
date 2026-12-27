import pytest
from pydantic import ValidationError

from invoice_agent.models import Charge


@pytest.mark.parametrize("amount", [10.5, 10.0])
def test_money_rejects_floats(amount):
    with pytest.raises(ValidationError):
        Charge(description="Freight", amount=amount)


def test_records_reject_unknown_fields():
    with pytest.raises(ValidationError):
        Charge(description="Freight", amount=10, exception_type="charge")


def test_records_cannot_be_changed():
    charge = Charge(description="Freight", amount=10)
    with pytest.raises(ValidationError):
        charge.amount = 20
