from invoice_agent.money import apply_bp, format_php, with_tax


def test_half_a_centavo_rounds_up():
    assert apply_bp(125, 1200) == 15
    assert apply_bp(1, 5000) == 1
    assert apply_bp(104, 1200) == 12


def test_with_tax_adds_vat():
    assert with_tax(100_000) == 112_000


def test_format_php():
    assert format_php(115_000) == "PHP 1,150.00"
    assert format_php(5) == "PHP 0.05"
