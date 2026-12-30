"""Money arithmetic in whole centavos and basis points."""

import re

VAT_BP = 1200
_BP_SCALE = 10_000
_AMOUNT = re.compile(r"(?:PHP\s*)?(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d{2}))?", re.ASCII)


def apply_bp(amount: int, bp: int) -> int:
    """Return `bp` basis points of `amount`, with half a centavo rounded up."""
    return (amount * bp + _BP_SCALE // 2) // _BP_SCALE


def with_tax(subtotal: int) -> int:
    return subtotal + apply_bp(subtotal, VAT_BP)


def format_php(amount: int) -> str:
    pesos, centavos = divmod(amount, 100)
    return f"PHP {pesos:,}.{centavos:02d}"


def parse_php(text: str) -> int:
    """The reverse of `format_php`. The currency, commas and centavos may be left out."""
    found = _AMOUNT.fullmatch(text.strip())
    if not found:
        raise ValueError(f"{text!r} is not an amount in pesos")
    pesos, centavos = found.groups(default="0")
    return int(pesos.replace(",", "")) * 100 + int(centavos)


def amount_from_person(text: str) -> int:
    """`parse_php`, with an error message that says how to write an amount."""
    try:
        return parse_php(text)
    except ValueError as error:
        raise ValueError(f"{text} is not an amount in pesos. Write it like 1,000.50.") from error
