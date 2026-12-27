"""Build labelled invoice cases from a seed, with at most one planted error each."""

from dataclasses import dataclass, field
from datetime import date, timedelta
from random import Random

from invoice_agent.base import Clause, Split
from invoice_agent.models import (
    Answer,
    Case,
    Charge,
    Contract,
    ExceptionType,
    Invoice,
    InvoiceLine,
    OrderLine,
    PurchaseOrder,
    Receipt,
    ReceiptLine,
)
from invoice_agent.money import VAT_BP, apply_bp, with_tax
from invoice_agent.pdf import LAYOUTS
from invoice_agent.terms import (
    Amendment,
    PermittedCharge,
    PriceIncrease,
    ShortDelivery,
    TaxExempt,
    Term,
    amendment_clause,
    is_active,
    to_clause,
)
from invoice_agent.wording import FILLER, STANDING

CASE_MIX = (
    (ExceptionType.CLEAN, "unused_increase", 15),
    (ExceptionType.CLEAN, "plain", 15),
    (ExceptionType.UNIT_PRICE, "within", 5),
    (ExceptionType.UNIT_PRICE, "over_cap", 4),
    (ExceptionType.UNIT_PRICE, "expired", 2),
    (ExceptionType.UNIT_PRICE, "not_yet", 2),
    (ExceptionType.UNIT_PRICE, "no_clause", 2),
    (ExceptionType.QUANTITY, "within", 7),
    (ExceptionType.QUANTITY, "beyond", 5),
    (ExceptionType.QUANTITY, "no_clause", 3),
    (ExceptionType.CHARGE, "within", 5),
    (ExceptionType.CHARGE, "over_cap", 5),
    (ExceptionType.CHARGE, "expired", 3),
    (ExceptionType.CHARGE, "no_clause", 2),
    (ExceptionType.TAX_TOTAL, "exempt", 7),
    (ExceptionType.TAX_TOTAL, "wrong_tax", 4),
    (ExceptionType.TAX_TOTAL, "wrong_total", 4),
    (ExceptionType.DUPLICATE, "same_number", 8),
    (ExceptionType.DUPLICATE, "new_number", 7),
    (ExceptionType.ORDER_NUMBER, "missing", 8),
    (ExceptionType.ORDER_NUMBER, "wrong", 7),
)

LIMITS_BP = (500, 800, 1000)
CONTRACT_LENGTH = (40, 60)  # Clauses, with amendments counted.
CHARGES = ("Freight", "Fuel surcharge", "Special packaging", "Weekend delivery")
SUPPLIERS = (
    "Balangkas Industrial Supply",
    "Dalisay Paper Trading",
    "Habagat Packaging Works",
    "Kalasag Safety Goods",
    "Lakambini Office Depot",
    "Mabilog Hardware Trading",
    "Northfold Components",
    "Pulang Lupa Ceramics",
    "Quillmark Stationers",
    "Silangan Fasteners",
    "Tanglaw Lighting Supply",
    "Verdemar Cleaning Products",
)
PRODUCTS = (
    ("BLT-010", "Hex bolt, box of 100"),
    ("BXC-220", "Corrugated carton, medium"),
    ("CLN-075", "Floor cleaner, 4 L"),
    ("GLV-031", "Work gloves, pair"),
    ("LMP-118", "LED tube lamp, 18 W"),
    ("MSK-052", "Dust mask, box of 50"),
    ("PPR-A41", "Copy paper A4, ream"),
    ("SHV-300", "Steel shelf panel"),
    ("STR-090", "Stretch film roll"),
    ("TPE-048", "Packing tape, 48 mm"),
    ("TWL-012", "Paper towel, pack of 12"),
    ("WRE-205", "Copper wire, 20 m"),
)


@dataclass(frozen=True)
class _Spec:
    exception_type: ExceptionType
    variant: str
    split: Split
    at_limit: bool
    amended: bool  # Only has an effect when a clause decides the case.


@dataclass
class _Draft:
    """A correct invoice for `order`, until a planter changes it."""

    order: PurchaseOrder
    decoy: PurchaseOrder
    issue_date: date
    number: str
    spare_number: str
    order_number: str | None
    prices: dict[str, int]
    received: dict[str, int]
    charges: list[Charge] = field(default_factory=list)
    tax_bp: int = VAT_BP
    added_to_total: int = 0
    clause_ids: list[str] = field(default_factory=list)
    earlier_number: str | None = None
    # The deciding term as it stands on the invoice date, after any amendment.
    term: Term | None = None
    needs_contract: bool = False
    # What is owed before tax, compared with the order at its own prices and quantities.
    owed_extra: int = 0


def generate(seed: int) -> list[tuple[Case, Answer]]:
    rng = Random(seed)
    specs = _specs()
    rng.shuffle(specs)
    return [_build(rng, f"case-{n:03d}", spec) for n, spec in enumerate(specs, start=1)]


def _specs() -> list[_Spec]:
    specs = []
    position = dict.fromkeys(ExceptionType, 0)
    for exception_type, variant, count in CASE_MIX:
        for index in range(count):
            split = "held_back" if position[exception_type] % 3 == 2 else "dev"
            specs.append(
                _Spec(
                    exception_type,
                    variant,
                    split,
                    at_limit=index % 2 == 0,
                    amended=position[exception_type] % 2 == 1,
                )
            )
            position[exception_type] += 1
    return specs


def _build(rng: Random, case_id: str, spec: _Spec) -> tuple[Case, Answer]:
    supplier = rng.randrange(len(SUPPLIERS))
    supplier_id, supplier_name = f"SUP-{supplier + 1:02d}", SUPPLIERS[supplier]

    issue_date = date(2026, 1, 15) + timedelta(days=rng.randint(0, 330))
    ordered_on = _days_before(rng, issue_date, 20, 60)
    decoy_ordered_on = _days_before(rng, ordered_on, 10, 60)
    received_on = ordered_on + timedelta(days=rng.randint(5, 15))
    decoy_received_on = decoy_ordered_on + timedelta(days=rng.randint(3, 8))

    products = rng.sample(PRODUCTS, 6)
    order_number, decoy_number = (f"PO-{n}" for n in rng.sample(range(10_000, 100_000), 2))
    number, spare_number, decoy_invoice_number = (
        f"INV-{n}" for n in rng.sample(range(10_000, 100_000), 3)
    )
    order = _order(rng, order_number, supplier_id, ordered_on, products[:3])
    decoy = _order(rng, decoy_number, supplier_id, decoy_ordered_on, products[3:])

    # One pool for every clause, so a number does not show which clauses matter.
    clause_ids = [f"{section}.{part}" for section in range(1, 21) for part in range(1, 5)]
    rng.shuffle(clause_ids)

    draft = _Draft(
        order=order,
        decoy=decoy,
        issue_date=issue_date,
        number=number,
        spare_number=spare_number,
        order_number=order.number,
        prices={line.sku: line.unit_price for line in order.lines},
        received={line.sku: line.quantity for line in order.lines},
        clause_ids=clause_ids,
    )
    _PLANTERS[spec.exception_type](rng, draft, spec)

    invoice = _invoice(
        supplier_name,
        order,
        number=draft.number,
        order_number=draft.order_number,
        issue_date=issue_date,
        prices=draft.prices,
        charges=draft.charges,
        tax_bp=draft.tax_bp,
        added_to_total=draft.added_to_total,
    )
    prior_invoices = [
        _invoice(
            supplier_name,
            decoy,
            number=decoy_invoice_number,
            order_number=decoy.number,
            issue_date=decoy_received_on + timedelta(days=rng.randint(1, 5)),
        )
    ]
    if draft.earlier_number:
        gap = (issue_date - received_on).days
        prior_invoices.append(
            invoice.model_copy(
                update={
                    "number": draft.earlier_number,
                    "issue_date": _days_before(rng, issue_date, 1, gap),
                }
            )
        )

    receipts = [
        Receipt(
            order_number=order.number,
            received_date=received_on,
            lines=tuple(ReceiptLine(sku=s, quantity=q) for s, q in draft.received.items()),
        ),
        Receipt(
            order_number=decoy.number,
            received_date=decoy_received_on,
            lines=tuple(ReceiptLine(sku=x.sku, quantity=x.quantity) for x in decoy.lines),
        ),
    ]
    first_written, amendments = draft.term, []
    if draft.needs_contract and spec.amended:
        first_written, amendment = _amend_deciding_term(rng, draft, spec)
        amendments.append(amendment)
    irrelevant = _irrelevant_terms(rng, draft, spec)
    amendments += _irrelevant_amendments(rng, issue_date, irrelevant)
    terms = [first_written] if first_written else []
    terms += irrelevant
    if draft.needs_contract and is_active(draft.term, issue_date) and rng.random() < 0.6:
        terms.append(_earlier_version(rng, draft))
    # Sorted by number, so the position does not show which term decides the case.
    terms.sort(key=lambda t: _by_number(t.clause_id))
    amendments = [
        a.model_copy(update={"clause_id": f"A{n}.1"})
        for n, a in enumerate(sorted(amendments, key=lambda a: a.effective), start=1)
    ]
    clauses = [to_clause(term, spec.split) for term in terms]
    filler = rng.sample(
        FILLER, rng.randint(*CONTRACT_LENGTH) - len(clauses) - len(STANDING) - len(amendments)
    )
    clauses += [Clause(clause_id=clause_ids.pop(), text=text) for text in (*STANDING, *filler)]
    clauses.sort(key=lambda c: _by_number(c.clause_id))
    clauses += [amendment_clause(a, spec.split) for a in amendments]
    clause_id = draft.term.clause_id if draft.term and draft.needs_contract else None
    case = Case(
        case_id=case_id,
        layout=rng.randrange(LAYOUTS),
        invoice=invoice,
        # Sorted by number, so the position does not show which order is the true one.
        orders=tuple(sorted((order, decoy), key=lambda o: o.number)),
        receipts=tuple(sorted(receipts, key=lambda r: r.order_number)),
        contract=Contract(
            contract_id=f"CTR-{supplier + 1:02d}",
            supplier_id=supplier_id,
            clauses=tuple(clauses),
        ),
        prior_invoices=tuple(prior_invoices),
    )
    answer = Answer(
        case_id=case_id,
        split=spec.split,
        variant=spec.variant,
        exception_type=spec.exception_type,
        payable=_payable(draft),
        needs_contract=draft.needs_contract,
        clause_id=clause_id,
        amended_by=next((a.clause_id for a in amendments if a.target == clause_id), None),
        terms=tuple(terms),
        amendments=tuple(amendments),
    )
    return case, answer


def _payable(draft: _Draft) -> int:
    if draft.earlier_number:
        return 0
    subtotal = sum(x.quantity * x.unit_price for x in draft.order.lines) + draft.owed_extra
    return subtotal if isinstance(draft.term, TaxExempt) else with_tax(subtotal)


def _order(
    rng: Random,
    number: str,
    supplier_id: str,
    issue_date: date,
    products: list[tuple[str, str]],
) -> PurchaseOrder:
    lines = tuple(
        OrderLine(
            sku=sku,
            description=description,
            quantity=rng.randint(1, 10) * 100,
            unit_price=rng.randint(1, 40) * 10_000,
        )
        for sku, description in products[: rng.randint(1, 3)]
    )
    return PurchaseOrder(number=number, supplier_id=supplier_id, issue_date=issue_date, lines=lines)


def _invoice(
    supplier_name: str,
    order: PurchaseOrder,
    *,
    number: str,
    order_number: str | None,
    issue_date: date,
    prices: dict[str, int] | None = None,
    charges: list[Charge] | None = None,
    tax_bp: int = VAT_BP,
    added_to_total: int = 0,
) -> Invoice:
    """Bill the ordered quantities, at the order prices unless `prices` is given."""
    lines = []
    for line in order.lines:
        price = prices[line.sku] if prices else line.unit_price
        lines.append(
            InvoiceLine(
                sku=line.sku,
                description=line.description,
                quantity=line.quantity,
                unit_price=price,
                amount=line.quantity * price,
            )
        )
    charges = charges or []
    subtotal = sum(x.amount for x in lines) + sum(c.amount for c in charges)
    tax = apply_bp(subtotal, tax_bp)
    return Invoice(
        number=number,
        supplier_id=order.supplier_id,
        supplier_name=supplier_name,
        order_number=order_number,
        issue_date=issue_date,
        lines=tuple(lines),
        charges=tuple(charges),
        subtotal=subtotal,
        tax=tax,
        total=subtotal + tax + added_to_total,
    )


def _plant_clean(rng: Random, draft: _Draft, spec: _Spec) -> None:
    if spec.variant == "unused_increase":
        draft.term = PriceIncrease(
            **_clause_dates(rng, draft, "active"), max_bp=rng.choice(LIMITS_BP)
        )


def _plant_unit_price(rng: Random, draft: _Draft, spec: _Spec) -> None:
    line = rng.choice(draft.order.lines)
    max_bp = rng.choice(LIMITS_BP)
    limit = apply_bp(line.unit_price, max_bp)
    increase = _departure(rng, spec, limit, step=100)
    draft.prices[line.sku] += increase
    if spec.variant == "no_clause":
        return
    draft.needs_contract = True
    draft.term = PriceIncrease(**_clause_dates(rng, draft, spec.variant), max_bp=max_bp)
    if spec.variant in ("within", "over_cap"):
        draft.owed_extra = line.quantity * min(increase, limit)


def _plant_quantity(rng: Random, draft: _Draft, spec: _Spec) -> None:
    line = rng.choice(draft.order.lines)
    max_bp = rng.choice(LIMITS_BP)
    shortfall = _departure(rng, spec, apply_bp(line.quantity, max_bp), step=1)
    draft.received[line.sku] -= shortfall
    if spec.variant != "within":
        draft.owed_extra = -shortfall * line.unit_price
    if spec.variant != "no_clause":
        draft.needs_contract = True
        draft.term = ShortDelivery(**_clause_dates(rng, draft, "active"), max_bp=max_bp)


def _plant_charge(rng: Random, draft: _Draft, spec: _Spec) -> None:
    description = rng.choice(CHARGES)
    cap = rng.randint(10, 50) * 10_000
    amount = _departure(rng, spec, cap, step=2_500)
    draft.charges.append(Charge(description=description, amount=amount))
    if spec.variant == "no_clause":
        return
    draft.needs_contract = True
    draft.term = PermittedCharge(
        **_clause_dates(rng, draft, spec.variant), description=description, cap=cap
    )
    if spec.variant in ("within", "over_cap"):
        draft.owed_extra = min(amount, cap)


def _plant_tax_total(rng: Random, draft: _Draft, spec: _Spec) -> None:
    if spec.variant == "exempt":
        # The invoice bills the usual VAT although the contract exempts it.
        draft.needs_contract = True
        draft.term = TaxExempt(**_clause_dates(rng, draft, "active"))
    elif spec.variant == "wrong_tax":
        draft.tax_bp = rng.choice((1300, 1500, 1800, 2100))
    else:
        draft.added_to_total = rng.randint(1, 90) * 10_000


def _plant_duplicate(rng: Random, draft: _Draft, spec: _Spec) -> None:
    draft.earlier_number = draft.number if spec.variant == "same_number" else draft.spare_number


def _plant_order_number(rng: Random, draft: _Draft, spec: _Spec) -> None:
    draft.order_number = None if spec.variant == "missing" else draft.decoy.number


_PLANTERS = {
    ExceptionType.CLEAN: _plant_clean,
    ExceptionType.UNIT_PRICE: _plant_unit_price,
    ExceptionType.QUANTITY: _plant_quantity,
    ExceptionType.CHARGE: _plant_charge,
    ExceptionType.TAX_TOTAL: _plant_tax_total,
    ExceptionType.DUPLICATE: _plant_duplicate,
    ExceptionType.ORDER_NUMBER: _plant_order_number,
}

_TERM_KINDS = (PriceIncrease, PermittedCharge, ShortDelivery, TaxExempt)
_KINDS_WITH_A_LIMIT = (PriceIncrease, PermittedCharge, ShortDelivery)
# Clean cases are listed because `unused_increase` already has a price increase.
_KIND_THAT_DECIDES = {
    ExceptionType.CLEAN: PriceIncrease,
    ExceptionType.UNIT_PRICE: PriceIncrease,
    ExceptionType.QUANTITY: ShortDelivery,
    ExceptionType.CHARGE: PermittedCharge,
    ExceptionType.TAX_TOTAL: TaxExempt,
}


def _departure(rng: Random, spec: _Spec, limit: int, step: int) -> int:
    """How far the invoice departs from what was agreed, in multiples of `step` off the limit."""
    if spec.variant in ("over_cap", "beyond"):
        return limit + rng.randint(1, limit // step) * step
    if spec.variant == "within" and spec.at_limit:
        return limit
    return limit - rng.randint(1, limit // step - 1) * step


def _irrelevant_terms(rng: Random, draft: _Draft, spec: _Spec) -> list[Term]:
    """Terms that a reader must rule out. None of them changes the type or the amount."""
    own_kind = _KIND_THAT_DECIDES.get(spec.exception_type)
    kinds = [k for k in _TERM_KINDS if k is not own_kind]
    chosen = rng.sample(kinds, rng.randint(2, 3))
    # At least two need a limit, because that is what irrelevant amendments change.
    chosen += [k for k in kinds if k in _KINDS_WITH_A_LIMIT and k not in chosen][
        : 2 - sum(k in _KINDS_WITH_A_LIMIT for k in chosen)
    ]
    terms = [_irrelevant_term(rng, draft, kind) for kind in chosen]
    if draft.charges:
        terms.append(_irrelevant_term(rng, draft, PermittedCharge))
    return terms


def _amend_deciding_term(rng: Random, draft: _Draft, spec: _Spec) -> tuple[Term, Amendment]:
    """The deciding term as first written, and the amendment that made it what it is now.

    The two differ enough that missing the amendment gives a wrong amount.
    """
    term, issue_date = draft.term, draft.issue_date
    if spec.variant in ("within", "exempt"):
        changed = "end"
        first_value = _days_before(rng, issue_date, 1, 45)
        # The planter may have opened the term later than this first end.
        term = term.model_copy(update={"start": _days_before(rng, first_value, 90, 300)})
        draft.term = term
        effective = _days_before(rng, first_value, 0, 30)
    elif spec.variant == "expired":
        changed = "end"
        first_value = issue_date + timedelta(days=rng.randint(1, 180))
        effective = _days_before(rng, term.end, 0, 30)
    elif spec.variant == "not_yet":
        changed = "start"
        first_value = _days_before(rng, issue_date, 1, 60)
        effective = _days_before(rng, first_value, 0, 30)
    else:
        changed = _limit_name(term)
        first_value = getattr(term, changed) * 2
        effective = _days_before(rng, issue_date, 0, 45)
    amendment = _amendment(term, effective, changed, getattr(term, changed))
    return term.model_copy(update={changed: first_value}), amendment


def _irrelevant_amendments(rng: Random, issue_date: date, terms: list[Term]) -> list[Amendment]:
    """New limits for terms that do not decide the case, some of them not in effect yet."""
    with_limit = [t for t in terms if isinstance(t, _KINDS_WITH_A_LIMIT)]
    amendments = []
    for index, term in enumerate(rng.sample(with_limit, min(len(with_limit), rng.randint(2, 3)))):
        if index % 2 == 0:
            effective = issue_date + timedelta(days=rng.randint(1, 60))
        else:
            effective = _days_before(rng, issue_date, 0, 60)
        name = _limit_name(term)
        limit = getattr(term, name)
        amendments.append(_amendment(term, effective, name, rng.choice((limit // 2, limit * 2))))
    return amendments


def _limit_name(term: Term) -> str:
    return "cap" if isinstance(term, PermittedCharge) else "max_bp"


def _amendment(term: Term, effective: date, name: str, value: date | int) -> Amendment:
    # Numbered later, once all the amendments of the contract are known.
    return Amendment(clause_id="", target=term.clause_id, effective=effective, **{name: value})


def _by_number(clause_id: str) -> tuple[int, ...]:
    return tuple(int(part) for part in clause_id.split("."))


def _irrelevant_term(rng: Random, draft: _Draft, kind: type) -> Term:
    if kind is TaxExempt:
        # An active exemption would change the amount of any invoice.
        return TaxExempt(**_clause_dates(rng, draft, rng.choice(("expired", "not_yet"))))
    dates = _clause_dates(rng, draft, rng.choice(("active", "active", "expired", "not_yet")))
    if kind is PermittedCharge:
        billed = {charge.description for charge in draft.charges}
        description = rng.choice([c for c in CHARGES if c not in billed])
        return PermittedCharge(**dates, description=description, cap=rng.randint(10, 50) * 10_000)
    return kind(**dates, max_bp=rng.choice(LIMITS_BP))


def _earlier_version(rng: Random, draft: _Draft) -> Term:
    """The deciding term as it stood before, with another limit where it has one."""
    term = draft.term
    end = _days_before(rng, term.start, 1, 30)
    changes = {
        "clause_id": draft.clause_ids.pop(),
        "start": _days_before(rng, end, 90, 300),
        "end": end,
    }
    if isinstance(term, PriceIncrease | ShortDelivery):
        changes["max_bp"] = rng.choice([bp for bp in LIMITS_BP if bp != term.max_bp])
    elif isinstance(term, PermittedCharge):
        changes["cap"] = term.cap + rng.randint(1, 10) * 10_000
    return term.model_copy(update=changes)


def _clause_dates(rng: Random, draft: _Draft, variant: str) -> dict:
    """A clause ID, with dates that exclude the invoice date only for `expired` and `not_yet`."""
    issue_date = draft.issue_date
    if variant == "expired":
        end = _days_before(rng, issue_date, 1, 45)
        start = _days_before(rng, end, 90, 300)
    elif variant == "not_yet":
        start = issue_date + timedelta(days=rng.randint(1, 45))
        end = start + timedelta(days=rng.randint(90, 300))
    else:
        start = _days_before(rng, issue_date, 0, 120)
        end = issue_date + timedelta(days=rng.randint(0, 180))
    return {"clause_id": draft.clause_ids.pop(), "start": start, "end": end}


def _days_before(rng: Random, day: date, fewest: int, most: int) -> date:
    return day - timedelta(days=rng.randint(fewest, most))
