"""Money arithmetic in whole centavos and basis points."""

VAT_BP = 1200
_BP_SCALE = 10_000


def apply_bp(amount: int, bp: int) -> int:
    """Return `bp` basis points of `amount`, with half a centavo rounded up."""
    return (amount * bp + _BP_SCALE // 2) // _BP_SCALE


def with_tax(subtotal: int) -> int:
    return subtotal + apply_bp(subtotal, VAT_BP)


def format_php(amount: int) -> str:
    pesos, centavos = divmod(amount, 100)
    return f"PHP {pesos:,}.{centavos:02d}"
