"""Policy-supplied UK income-tax baseline, with 2024/25 compatibility calls.

This module deliberately does not calculate, sequence or approve FTCR.  It
provides the pre-relief income-tax baseline needed before HS263 can be applied.
"""

from dataclasses import dataclass, replace
from decimal import Context, Decimal, ROUND_DOWN, localcontext
from typing import Optional
from .tax_policy import LiabilityPolicy, liability_policy, require_supported_liability_year


ZERO = Decimal(0)


@dataclass(frozen=True)
class IncomeTaxInputs:
    non_savings_income: Decimal
    savings_income: Decimal
    uk_dividends: Decimal
    foreign_dividends: Decimal
    # Resolve omitted values from the calculation's policy, never at import time.
    personal_allowance: Optional[Decimal] = None
    basic_rate_band: Optional[Decimal] = None
    additional_rate_threshold: Optional[Decimal] = None
    starting_rate_for_savings: Optional[Decimal] = None
    dividend_allowance: Optional[Decimal] = None
    taxpayer_region: str = 'England, Wales or Northern Ireland'


@dataclass(frozen=True)
class IncomeTaxBaseline:
    total_income: Decimal
    personal_allowance_used: Decimal
    taxable_non_savings: Decimal
    taxable_savings: Decimal
    taxable_dividends: Decimal
    savings_starting_rate_used: Decimal
    personal_savings_allowance_used: Decimal
    dividend_allowance_used: Decimal
    non_savings_tax: Decimal
    savings_tax: Decimal
    dividend_tax: Decimal
    income_tax_before_reliefs: Decimal


@dataclass(frozen=True)
class ReturnBoxInputs:
    pensions_and_state_benefits: Decimal
    other_non_savings_income: Decimal
    savings_income: Decimal
    uk_dividends: Decimal
    foreign_dividends: Decimal


@dataclass(frozen=True)
class ReturnTaxPresentation:
    inputs: IncomeTaxInputs
    baseline: IncomeTaxBaseline
    non_savings_tax: Decimal
    savings_tax: Decimal
    dividend_tax: Decimal
    income_tax_before_reliefs: Decimal


def _tax_slice(amount, position, lower, upper, rate):
    start = max(position, lower)
    end = min(position + amount, upper)
    return max(ZERO, end - start) * rate


def _round_down(value, unit):
    return value.quantize(unit, rounding=ROUND_DOWN)


def _displayed_tax(amount, position, bands):
    """Sum tax after each displayed rate-band component is penny-truncated."""
    return sum((_round_down(_tax_slice(amount, position, lower, upper, rate),
                            Decimal('.01'))
                for lower, upper, rate in bands), ZERO)


def _resolved_inputs(inputs, policy):
    if not isinstance(policy, LiabilityPolicy):
        raise TypeError('Supply a resolved LiabilityPolicy')
    defaults = dict(personal_allowance=policy.personal_allowance,
        basic_rate_band=policy.basic_limit, additional_rate_threshold=policy.higher_limit,
        starting_rate_for_savings=policy.starting_savings, dividend_allowance=policy.dividend_allowance)
    return replace(inputs, **{name: value for name, value in defaults.items()
                             if getattr(inputs, name) is None})


def calculate_baseline(inputs, policy, allowance_allocation=None):
    """Calculate income tax before reducers/FTCR, preserving exact decimals.

    Personal Allowance is allocated to non-savings, then savings, then
    dividends.  This is the beneficial ordering for the recovered facts.  The
    function rejects Scottish non-savings rates because taxpayer region remains
    a review input rather than an assumption.
    """
    require_supported_liability_year(policy.year)
    inputs = _resolved_inputs(inputs, policy)
    if inputs.taxpayer_region != 'England, Wales or Northern Ireland':
        raise ValueError('This baseline implements England, Wales or Northern Ireland rates only')
    amounts = (inputs.non_savings_income, inputs.savings_income,
               inputs.uk_dividends, inputs.foreign_dividends)
    if any(not isinstance(value, Decimal) or not value.is_finite() or value < ZERO for value in amounts):
        raise ValueError('Income inputs cannot be negative')

    allowance = min(inputs.personal_allowance, sum(amounts, ZERO))
    remaining = allowance
    ns_allowance = min(remaining, inputs.non_savings_income)
    remaining -= ns_allowance
    savings_allowance = min(remaining, inputs.savings_income)
    remaining -= savings_allowance
    dividends = inputs.uk_dividends + inputs.foreign_dividends
    dividend_pa = min(remaining, dividends)
    if allowance_allocation is not None:
        ns_allowance, savings_allowance, dividend_pa = allowance_allocation
        if (sum(allowance_allocation, ZERO) != allowance or
                any(a < ZERO or a > income for a, income in zip(allowance_allocation,
                    (inputs.non_savings_income, inputs.savings_income, dividends)))):
            raise ValueError('Invalid Personal Allowance allocation')

    taxable_ns = inputs.non_savings_income - ns_allowance
    taxable_savings = inputs.savings_income - savings_allowance
    taxable_dividends_gross = dividends - dividend_pa
    total_taxable = taxable_ns + taxable_savings + taxable_dividends_gross

    basic_limit = inputs.basic_rate_band
    additional_limit = inputs.additional_rate_threshold
    ns_tax = (_tax_slice(taxable_ns, ZERO, ZERO, basic_limit, policy.income_rates[0]) +
              _tax_slice(taxable_ns, ZERO, basic_limit, additional_limit, policy.income_rates[1]) +
              _tax_slice(taxable_ns, ZERO, additional_limit, Decimal('Infinity'), policy.income_rates[2]))

    starting_available = max(ZERO, inputs.starting_rate_for_savings - taxable_ns)
    starting_used = min(taxable_savings, starting_available)
    savings_after_starting = taxable_savings - starting_used
    highest_band_position = total_taxable
    if highest_band_position > additional_limit:
        psa_limit = policy.savings_allowances[2]
    elif highest_band_position > basic_limit:
        psa_limit = policy.savings_allowances[1]
    else:
        psa_limit = policy.savings_allowances[0]
    psa_used = min(savings_after_starting, psa_limit)

    savings_position = taxable_ns + starting_used + psa_used
    taxable_savings_charged = savings_after_starting - psa_used
    savings_tax = (
        _tax_slice(taxable_savings_charged, savings_position, ZERO, basic_limit, policy.income_rates[0]) +
        _tax_slice(taxable_savings_charged, savings_position, basic_limit, additional_limit, policy.income_rates[1]) +
        _tax_slice(taxable_savings_charged, savings_position, additional_limit,
                   Decimal('Infinity'), policy.income_rates[2]))

    dividend_allowance_used = min(taxable_dividends_gross, inputs.dividend_allowance)
    taxable_dividends = taxable_dividends_gross - dividend_allowance_used
    dividend_position = taxable_ns + taxable_savings + dividend_allowance_used
    dividend_tax = (
        _tax_slice(taxable_dividends, dividend_position, ZERO, basic_limit, policy.dividend_rates[0]) +
        _tax_slice(taxable_dividends, dividend_position, basic_limit, additional_limit, policy.dividend_rates[1]) +
        _tax_slice(taxable_dividends, dividend_position, additional_limit,
                   Decimal('Infinity'), policy.dividend_rates[2]))

    return IncomeTaxBaseline(
        sum(amounts, ZERO), allowance, taxable_ns, taxable_savings,
        taxable_dividends, starting_used, psa_used, dividend_allowance_used,
        ns_tax, savings_tax, dividend_tax, ns_tax + savings_tax + dividend_tax)


def calculate_personal_income(non_savings, savings, dividends, gross_reliefs=ZERO, *, policy):
    """Taper, extend bands and allocate PA beneficially using the same baseline.

    Tax is piecewise linear in taxable non-savings N and savings S, with
    dividends T-N-S. Test intersections of the income/allowance bounds and
    rate/nil-rate boundaries; there is no rounded grid or floating-point search.
    """
    require_supported_liability_year(policy.year)
    with localcontext(Context(prec=200)):
        amounts = (non_savings, savings, dividends, gross_reliefs)
        if any(not isinstance(v, Decimal) or not v.is_finite() or v < ZERO for v in amounts):
            raise ValueError('Income and qualifying reliefs must be finite nonnegative Decimals')
        total = non_savings + savings + dividends
        ani = max(ZERO, total - gross_reliefs)
        pa = max(ZERO, policy.personal_allowance - max(ZERO, ani - policy.taper_start) / 2)
        inputs = _resolved_inputs(IncomeTaxInputs(non_savings, savings, dividends, ZERO,
            personal_allowance=pa, basic_rate_band=policy.basic_limit + gross_reliefs,
            additional_rate_threshold=policy.higher_limit + gross_reliefs), policy)
        used = min(pa, total)
        taxable = total - used
        basic, higher = inputs.basic_rate_band, inputs.additional_rate_threshold
        psa = (policy.savings_allowances[2] if taxable > higher else
            policy.savings_allowances[1] if taxable > basic else policy.savings_allowances[0])
        start, da = policy.starting_savings, policy.dividend_allowance
        vertical = {ZERO, non_savings, max(ZERO, non_savings-used), start,
                    basic, higher, basic-psa, higher-psa}
        horizontal = {ZERO, savings, max(ZERO, savings-used), psa}
        diagonal = {taxable, taxable-dividends, start+psa, basic, higher,
                    taxable-da, basic-da, higher-da}
        points = {(n,s) for n in vertical for s in horizontal}
        points.update((n,k-n) for n in vertical for k in diagonal)
        points.update((k-s,s) for s in horizontal for k in diagonal)
        best = None
        for n, s in sorted(points):
            # Conserve the allowance budget directly. Reconstructing taxable
            # dividends from the rounded total can reject a feasible boundary
            # allocation at high Decimal precision (or change its PA sum).
            non_savings_pa, savings_pa = non_savings-n, savings-s
            allocation = (non_savings_pa, savings_pa,
                          used-(non_savings_pa+savings_pa))
            if any(a < ZERO or a > income for a, income in
                   zip(allocation, (non_savings, savings, dividends))):
                continue
            value = calculate_baseline(inputs, policy, allocation)
            if best is None or value.income_tax_before_reliefs < best.income_tax_before_reliefs:
                best = value
        return dict(adjusted_net_income_gbp=ani, personal_allowance_gbp=pa,
            gross_band_extension_gbp=gross_reliefs, baseline=best)


def calculate_return_presentation(boxes, policy):
    """Calculate the pre-relief online-return presentation from return boxes.

    The SA100 instruction is applied at the box boundary: income pence are
    dropped before categories are combined.  Tax for each displayed income
    class is then rounded down to pennies, matching the recovered HMRC draft.
    This function does not accept or subtract FTCR.
    """
    values = (boxes.pensions_and_state_benefits,
              boxes.other_non_savings_income, boxes.savings_income,
              boxes.uk_dividends, boxes.foreign_dividends)
    if any(value < ZERO for value in values):
        raise ValueError('Return box inputs cannot be negative')
    whole = tuple(_round_down(value, Decimal('1')) for value in values)
    inputs = _resolved_inputs(IncomeTaxInputs(
        non_savings_income=whole[0] + whole[1], savings_income=whole[2],
        uk_dividends=whole[3], foreign_dividends=whole[4],
        taxpayer_region='England, Wales or Northern Ireland'), policy)
    baseline = calculate_baseline(inputs, policy)
    basic_limit = inputs.basic_rate_band
    additional_limit = inputs.additional_rate_threshold
    main_bands = ((ZERO, basic_limit, policy.income_rates[0]),
                  (basic_limit, additional_limit, policy.income_rates[1]),
                  (additional_limit, Decimal('Infinity'), policy.income_rates[2]))
    dividend_bands = ((ZERO, basic_limit, policy.dividend_rates[0]),
                      (basic_limit, additional_limit, policy.dividend_rates[1]),
                      (additional_limit, Decimal('Infinity'), policy.dividend_rates[2]))
    non_savings_tax = _displayed_tax(baseline.taxable_non_savings, ZERO,
                                     main_bands)
    charged_savings = (baseline.taxable_savings -
                       baseline.savings_starting_rate_used -
                       baseline.personal_savings_allowance_used)
    savings_position = (baseline.taxable_non_savings +
                        baseline.savings_starting_rate_used +
                        baseline.personal_savings_allowance_used)
    savings_tax = _displayed_tax(charged_savings, savings_position, main_bands)
    dividend_position = (baseline.taxable_non_savings +
                         baseline.taxable_savings +
                         baseline.dividend_allowance_used)
    dividend_tax = _displayed_tax(baseline.taxable_dividends,
                                  dividend_position, dividend_bands)
    return ReturnTaxPresentation(
        inputs, baseline, non_savings_tax, savings_tax, dividend_tax,
        non_savings_tax + savings_tax + dividend_tax)


def calculate_2024_25_baseline(inputs, allowance_allocation=None):
    """Historical public entry point; resolve only the built-in 2024/25 policy."""
    return calculate_baseline(inputs, liability_policy(2024), allowance_allocation)


def calculate_2024_25_personal_income(non_savings, savings, dividends, gross_reliefs=ZERO):
    return calculate_personal_income(non_savings, savings, dividends, gross_reliefs,
                                     policy=liability_policy(2024))


def calculate_2024_25_return_presentation(boxes):
    return calculate_return_presentation(boxes, liability_policy(2024))
