"""Reusable sequential HS263 income Foreign Tax Credit Relief calculation.

Tax rates and allowances are intentionally supplied by a liability callback.
The HS263 engine therefore owns only item ordering, successive removal and the
three-way limitation; tax-year rules remain in the relevant income-tax module.
"""

from dataclasses import dataclass
from decimal import Context, Decimal, ROUND_HALF_EVEN, localcontext
from functools import cache
from itertools import permutations
from operator import sub
from typing import Tuple


ZERO = Decimal(0)
ORDERING = ('descending treaty-limited tax rate (12-decimal comparison), then '
            'descending candidate amount and immutable item identity')
EXHAUSTIVE_LIMIT = 6
GREEDY_LIMIT = 96


class Hs263Error(ValueError):
    pass


@dataclass(frozen=True)
class Hs263Item:
    item_id: str
    foreign_income_gbp: Decimal
    treaty_limited_tax_gbp: Decimal


@dataclass(frozen=True)
class Hs263Row:
    sequence: int
    item_id: str
    ordering_rate: Decimal
    foreign_income_gbp: Decimal
    treaty_limited_tax_gbp: Decimal
    liability_with_item_gbp: Decimal
    liability_without_item_gbp: Decimal
    attributable_uk_tax_gbp: Decimal
    permitted_credit_gbp: Decimal
    uk_tax_restriction_gbp: Decimal


@dataclass(frozen=True)
class Hs263Schedule:
    tax_year: str
    calculation_view: str
    ordering: str
    opening_foreign_income_gbp: Decimal
    opening_liability_gbp: Decimal
    closing_foreign_income_gbp: Decimal
    closing_liability_gbp: Decimal
    rows: Tuple[Hs263Row, ...]
    treaty_limited_candidate_gbp: Decimal
    attributable_uk_tax_gbp: Decimal
    permitted_credit_gbp: Decimal
    uk_tax_restriction_gbp: Decimal


@dataclass(frozen=True)
class Hs263Optimisation:
    schedule: Hs263Schedule
    status: str
    upper_bound_gbp: Decimal
    baseline_credit_gbp: Decimal


def _validate(items, opening_foreign_income, *, credit_sources_only=False):
    if (not isinstance(opening_foreign_income, Decimal) or
            not opening_foreign_income.is_finite() or
            opening_foreign_income < ZERO):
        raise Hs263Error('Opening foreign income must be a non-negative Decimal')
    seen = set()
    for item in items:
        if (not isinstance(item, Hs263Item) or not item.item_id.strip() or
                item.item_id in seen):
            raise Hs263Error('HS263 items require unique non-empty identities')
        seen.add(item.item_id)
        values = (item.foreign_income_gbp, item.treaty_limited_tax_gbp)
        if any(not isinstance(value, Decimal) or not value.is_finite() or value < ZERO
               for value in values):
            raise Hs263Error('HS263 amounts must be finite non-negative Decimals')
        if item.foreign_income_gbp == ZERO and item.treaty_limited_tax_gbp != ZERO:
            raise Hs263Error('Foreign tax cannot attach to zero foreign income')
    with localcontext(Context(prec=200)):
        amounts = tuple(item.foreign_income_gbp for item in items
                        if not credit_sources_only or item.treaty_limited_tax_gbp)
        rounded_income = sum(amounts, ZERO)
        income = _exact_sum(amounts) if credit_sources_only else rounded_income
        if income > opening_foreign_income and opening_foreign_income != rounded_income:
            raise Hs263Error('Qualifying item income exceeds opening foreign income')


def _rate(item):
    if item.foreign_income_gbp == ZERO:
        return ZERO
    # FX reciprocal arithmetic can leave immaterial residuals far beyond the
    # reviewed treaty-rate precision.  They must not determine source order.
    return (item.treaty_limited_tax_gbp / item.foreign_income_gbp).quantize(
        Decimal('.000000000001'), rounding=ROUND_HALF_EVEN)


def beneficial_order(items):
    """Return the documented deterministic HS263 ordering.

    HMRC indicates that the source bearing the highest foreign-tax rate will
    usually be most beneficial first.  Stable tie-breaks put the larger credit
    first, then use the immutable item identity for reproducibility.
    """
    ordered = sorted(items, key=lambda item: item.item_id)
    ordered = sorted(ordered, key=lambda item: item.treaty_limited_tax_gbp,
                     reverse=True)
    return tuple(sorted(ordered, key=_rate, reverse=True))


def calculate_sequential_hs263(items, opening_foreign_income, liability,
                               tax_year, calculation_view):
    """Apply HS263 successively using the supplied pre-FTCR liability function.

    ``liability`` receives the foreign income remaining after prior items have
    been removed.  It must recompute the complete UK income-tax liability before
    FTCR for that tax year's rules and the requested calculation view.
    """
    items = tuple(items)
    _validate(items, opening_foreign_income)
    if not callable(liability) or not tax_year.strip() or not calculation_view.strip():
        raise Hs263Error('Liability callback, tax year and calculation view are required')
    with localcontext(Context(prec=200)):
        return _schedule(beneficial_order(items), opening_foreign_income, liability,
                         tax_year, calculation_view, ORDERING)


def _arithmetic(values):
    nonzero = tuple(value for value in values if value)
    if not nonzero:
        return Context()
    # Align all decimal places and leave space for carries when summing.
    digits = (max(value.adjusted() for value in nonzero) -
              min(value.as_tuple().exponent for value in nonzero) + 1)
    return Context(prec=digits + len(str(len(nonzero))) + 1)


def _exact_sum(values, start=ZERO):
    values = tuple(value for value in values if value)
    arithmetic = _arithmetic((start, *values))
    result = start
    for value in values:
        result = arithmetic.add(result, value)
    return result


def _exact_difference(left, right):
    if not left:
        return right.copy_negate()
    if not right:
        return left
    return _arithmetic((left, right)).subtract(left, right)


def _marginal_tax(current_liability, after_liability, difference):
    if (not isinstance(after_liability, Decimal) or
            not after_liability.is_finite() or after_liability < ZERO or
            after_liability > current_liability):
        raise Hs263Error('Removing foreign income must not increase liability')
    return difference(current_liability, after_liability)


def _schedule(items, opening, liability, tax_year, calculation_view, ordering, *,
              income_subtract=None):
    difference = sub if income_subtract is None else _exact_difference
    total = sum if income_subtract is None else _exact_sum
    income_subtract = income_subtract or sub
    remaining = opening
    opening_liability = liability(remaining)
    if not isinstance(opening_liability, Decimal) or not opening_liability.is_finite():
        raise Hs263Error('Liability callback must return a finite Decimal')
    current_liability = opening_liability
    rows = []
    for sequence, item in enumerate(items, 1):
        after_income = income_subtract(remaining, item.foreign_income_gbp)
        after_liability = liability(after_income)
        attributable = _marginal_tax(current_liability, after_liability, difference)
        permitted = min(item.treaty_limited_tax_gbp, attributable)
        rows.append(Hs263Row(
            sequence, item.item_id, _rate(item), item.foreign_income_gbp,
            item.treaty_limited_tax_gbp, current_liability, after_liability,
            attributable, permitted, difference(item.treaty_limited_tax_gbp, permitted)))
        remaining, current_liability = after_income, after_liability
    candidate = total((row.treaty_limited_tax_gbp for row in rows), ZERO)
    attributable = total((row.attributable_uk_tax_gbp for row in rows), ZERO)
    permitted = total((row.permitted_credit_gbp for row in rows), ZERO)
    return Hs263Schedule(
        tax_year, calculation_view, ordering, opening,
        opening_liability, remaining, current_liability, tuple(rows),
        candidate, attributable, permitted, difference(candidate, permitted))


def _greedy_order(items, opening, liability, income_subtract):
    def small_first(item):
        return item.foreign_income_gbp, -item.treaty_limited_tax_gbp, item.item_id

    positive = sorted(items, key=small_first)
    if len(positive) > GREEDY_LIMIT:
        # Keep large schedules linear after the initial sort.
        return tuple(positive), 'smaller positive-cap sources first'

    sequence = []
    remaining = opening
    current_liability = liability(remaining)
    while positive:
        # Prefer a full cap and the smallest income it can use. If none can
        # reach its cap here, take the largest immediate credit in this state.
        best = -Decimal(1)
        for item in positive:
            after_income = income_subtract(remaining, item.foreign_income_gbp)
            after_liability = liability(after_income)
            credit = min(item.treaty_limited_tax_gbp,
                         _marginal_tax(current_liability, after_liability, _exact_difference))
            if credit > best:
                chosen, next_income, next_liability = item, after_income, after_liability
                best = credit
            if credit == item.treaty_limited_tax_gbp:
                chosen, next_income, next_liability = item, after_income, after_liability
                break
        sequence.append(chosen)
        positive.remove(chosen)
        remaining, current_liability = next_income, next_liability
    return tuple(sequence), 'smaller sources reaching their cap, then greatest immediate credit'


def optimise_hs263(items, opening_foreign_income, liability, tax_year, calculation_view):
    """Compare permitted sequences of sources with a positive credit cap.

    The fixed-order calculation remains a feasible candidate. Search all orders
    for up to six sources, or compare a deterministic alternative for larger
    populations. An attained credit ceiling proves maximality without search.
    """
    items = tuple(items)
    _validate(items, opening_foreign_income, credit_sources_only=True)
    if not callable(liability) or not tax_year.strip() or not calculation_view.strip():
        raise Hs263Error('Liability callback, tax year and calculation view are required')
    tax = cache(liability)
    with localcontext(Context(prec=200)):
        items = tuple(item for item in items if item.treaty_limited_tax_gbp)
        amounts = tuple(item.foreign_income_gbp for item in items)
        exact_total = _exact_sum(amounts)
        opening = opening_foreign_income
        if opening == sum(amounts, ZERO):
            opening = exact_total
        # A given set of removed sources must leave the same balance in
        # every order, including at pound thresholds and full removal.
        income_subtract = _arithmetic((opening, *amounts)).subtract
        ordered = beneficial_order(items)
        baseline = _schedule(ordered, opening, tax, tax_year, calculation_view, ORDERING,
                             income_subtract=income_subtract)
        ceiling = min(baseline.treaty_limited_candidate_gbp,
                      _exact_difference(baseline.opening_liability_gbp, baseline.closing_liability_gbp))
        best = baseline
        exhaustive = len(items) <= EXHAUSTIVE_LIMIT
        if best.permitted_credit_gbp < ceiling:
            if exhaustive:
                candidates = permutations(ordered)
                description = 'exhaustive search of source orderings'
            else:
                candidate, description = _greedy_order(ordered, opening, tax, income_subtract)
                candidates = (candidate,)
            for candidate in candidates:
                alt = _schedule(candidate, opening, tax, tax_year, calculation_view, description,
                                income_subtract=income_subtract)
                if alt.permitted_credit_gbp > best.permitted_credit_gbp:
                    best = alt
                if best.permitted_credit_gbp >= ceiling:
                    break
        proven = exhaustive or best.permitted_credit_gbp >= ceiling
        return Hs263Optimisation(best, 'proven_maximum' if proven else 'best_order_found',
                                 best.permitted_credit_gbp if proven else ceiling,
                                 baseline.permitted_credit_gbp)
