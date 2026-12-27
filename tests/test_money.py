import pytest

from invoice_agent.money import apply_bp, format_php, parse_php, with_tax


def test_half_a_centavo_rounds_up():
    assert apply_bp(125, 1200) == 15
    assert apply_bp(1, 5000) == 1
    assert apply_bp(104, 1200) == 12


def test_with_tax_adds_vat():
    assert with_tax(100_000) == 112_000


def test_format_php():
    assert format_php(115_000) == "PHP 1,150.00"
    assert format_php(5) == "PHP 0.05"


@pytest.mark.parametrize("text", ["PHP 1,150.00", "1150.00", "1,150", " PHP 1150 "])
def test_parse_php(text):
    assert parse_php(text) == 115_000


@pytest.mark.parametrize("text", ["", "PHP", "-5.00", "1.234", "1,15.00", "abc", "1,150.00 USD"])
def test_parse_php_rejects_anything_unclear(text):
    with pytest.raises(ValueError):
        parse_php(text)
