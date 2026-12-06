"""Source-driven annual interest calculation over the immutable cash ledger."""
from dataclasses import dataclass, replace
from datetime import date
from decimal import Context, Decimal, localcontext
from typing import Tuple

from cgt_matching.database import SourceOccurrence
from cgt_matching.models import SourceRef
from cgt_matching.preparation import MonthlyFxRate, reviewed_monthly_fx_rate

from .cash_ledger import CashEvent, CashLedger, FundIncomeEvent
from .income_fx import daily_cash_rate


ORDINARY_INTEREST = 'ordinary_credit_interest'
SECURITIES_LENDING_INTEREST = 'securities_lending_interest'
DEBIT_INTEREST = 'debit_interest'
TAXABLE = 'taxable'
EXCLUDED = 'excluded_non_deducted'


class InterestCalculationError(ValueError):
    pass


@dataclass(frozen=True)
class InterestDecision:
    source: SourceRef
    tax_year_start: int
    category: str
    treatment: str
    classification: str
    decision_reference: str
    reviewed: bool


@dataclass(frozen=True)
class InterestFact:
    source: SourceRef
    account_id: str
    event_date: date
    source_currency: str
    source_amount: Decimal
    category: str
    treatment: str
    classification: str
    decision_reference: str
    rate_month: str
    units_per_gbp: Decimal
    gbp_per_unit: Decimal
    exact_gbp: Decimal
    rate_provenance: str
    source_occurrences: Tuple[SourceOccurrence, ...]
    fx_method: str = 'hmrc_monthly'
    fx_rate_date: object = None


@dataclass(frozen=True)
class AnnualInterestResult:
    tax_year_start: int
    evidence_cutoff: date
    facts: Tuple[InterestFact, ...]
    taxable_facts: Tuple[InterestFact, ...]
    exclusions: Tuple[InterestFact, ...]
    ordinary_interest_gbp: Decimal
    securities_lending_interest_gbp: Decimal
    taxable_interest_gbp: Decimal
    status: str = 'Taxable interest calculation only; no allowance, liability or return mapping'


def _tax_year_end(tax_year_start):
    if type(tax_year_start) is not int or tax_year_start < 1900:
        raise InterestCalculationError('Tax year start must be an explicit year')
    return date(tax_year_start + 1, 4, 5)


def _sum(values):
    with localcontext(Context(prec=200)):
        return sum(values, Decimal(0))


def add_fund_payment_interest(result, ledger, payments, tax_year_start, evidence_cutoff):
    """Include paid fund savings once, using the original cash conversion and provenance."""
    if not payments:
        return result
    occurrences = {}
    for occurrence in ledger.source_occurrences:
        occurrences.setdefault(occurrence.source, []).append(occurrence)
    facts = []
    for event, conversion, decision in payments:
        source_occurrences = tuple(sorted(occurrences.get(event.source, ()),
            key=lambda item: (item.file_sha256, item.locator)))
        if not source_occurrences:
            raise InterestCalculationError('Fund payment source occurrence provenance is missing')
        facts.append(InterestFact(event.source, event.account_id, event.event_date,
            event.currency, event.amount, ORDINARY_INTEREST, TAXABLE, decision.classification,
            decision.decision_reference, conversion.rate_month, conversion.units_per_gbp,
            conversion.gbp_per_unit, conversion.exact_gbp, conversion.rate_provenance,
            source_occurrences, conversion.fx_method, conversion.fx_rate_date))
    if result is None:
        result = AnnualInterestResult(tax_year_start, evidence_cutoff, (), (), (), Decimal(0), Decimal(0), Decimal(0))
    def in_source_order(rows):
        return tuple(sorted(rows, key=lambda row: (row.event_date, row.source)))
    ordinary = _sum((result.ordinary_interest_gbp, *(fact.exact_gbp for fact in facts)))
    return replace(result, facts=in_source_order(result.facts + tuple(facts)),
        taxable_facts=in_source_order(result.taxable_facts + tuple(facts)),
        ordinary_interest_gbp=ordinary, taxable_interest_gbp=_sum((ordinary, result.securities_lending_interest_gbp)))


def calculate_interest(ledger, tax_year_start, evidence_cutoff,
                       monthly_rates, decisions, fx_method='hmrc_monthly',
                       daily_rates=None, *, period_end=None,
                       monthly_representation='reviewed_gbp_per_unit'):
    """Calculate reviewed interest for a complete year or explicit observed end.

    Foreign amounts use the reviewed GBP-per-unit representation retained by
    ``MonthlyFxRate`` by default. The application may explicitly select a stored
    canonical units reference instead. There is no daily-rate or missing-month fallback.
    """
    if not isinstance(ledger, CashLedger):
        raise InterestCalculationError('Interest calculation requires a cash ledger')
    year_end = _tax_year_end(tax_year_start)
    year_start = date(tax_year_start, 4, 6)
    if period_end is not None:
        if type(period_end) is not date or not year_start <= period_end <= year_end:
            raise InterestCalculationError("Observed period end must lie within the tax year")
        if period_end < year_end and evidence_cutoff != period_end:
            raise InterestCalculationError('Observed interest cutoff must equal the observed period end')
        year_end = period_end
    if type(evidence_cutoff) is not date or evidence_cutoff < year_end:
        raise InterestCalculationError('Evidence cutoff must include the complete tax year')
    if not isinstance(monthly_rates, dict):
        raise InterestCalculationError('Reviewed monthly rates must be keyed explicitly')
    if fx_method not in ('hmrc_monthly', 'ibkr_trade_date'):
        raise InterestCalculationError('Unsupported interest FX method')

    selected = tuple(event for event in ledger.events
        if event.broker_type in ('Broker Interest Received', 'Broker Interest Paid')
        and year_start <= event.event_date <= year_end
        and event.event_date <= evidence_cutoff)
    canonical_ids = [event.source.canonical_id for event in selected]
    if len(canonical_ids) != len(set(canonical_ids)):
        raise InterestCalculationError('Interest sources must have unique canonical identities')

    decision_map = {}
    for decision in decisions:
        if (not isinstance(decision, InterestDecision) or
                decision.source in decision_map):
            raise InterestCalculationError('Interest decisions must be unique and source-bound')
        decision_map[decision.source] = decision
    selected_refs = {event.source for event in selected}
    if set(decision_map) != selected_refs:
        raise InterestCalculationError(
            'Every selected interest source requires exactly one reviewed decision')

    occurrences = {}
    for occurrence in ledger.source_occurrences:
        occurrences.setdefault(occurrence.source, []).append(occurrence)

    facts = []
    for event in selected:
        if (not isinstance(event, CashEvent) or
                not isinstance(event.amount, Decimal) or
                not event.amount.is_finite()):
            raise InterestCalculationError('Interest source amount must be an exact Decimal')
        decision = decision_map[event.source]
        if (decision.reviewed is not True or
                decision.tax_year_start != tax_year_start or
                not decision.classification.strip() or
                not decision.decision_reference.strip()):
            raise InterestCalculationError('Interest classification must be reviewed for this tax year')
        description = dict(event.attributes).get('description', '')
        if event.broker_type == 'Broker Interest Received':
            if (event.amount < 0 or decision.treatment != TAXABLE or
                    decision.category not in
                    (ORDINARY_INTEREST, SECURITIES_LENDING_INTEREST)):
                raise InterestCalculationError('Credit interest needs a reviewed taxable classification')
            is_lending = 'MANAGED SECURITIES (SYEP) INTEREST' in description.upper()
            if is_lending != (decision.category == SECURITIES_LENDING_INTEREST):
                raise InterestCalculationError('Interest category disagrees with source description')
        else:
            if (event.amount > 0 or decision.treatment != EXCLUDED or
                    decision.category != DEBIT_INTEREST):
                raise InterestCalculationError('Debit interest needs an explicit non-deducted exclusion')

        month = event.event_date.strftime('%Y-%m')
        if event.currency == 'GBP':
            units = gbp_per_unit = Decimal(1)
            provenance = 'GBP source amount; identity conversion'
        elif fx_method == 'ibkr_trade_date':
            try:
                rate = daily_cash_rate(daily_rates, event.currency, event.event_date, event.source)
            except ValueError as exc:
                raise InterestCalculationError(str(exc)) from exc
            gbp_per_unit, provenance = rate.gbp_per_unit, rate.source
            with localcontext(Context(prec=200)):
                units = Decimal(1) / gbp_per_unit
        else:
            rate = monthly_rates.get((event.currency, month))
            if not isinstance(rate, MonthlyFxRate) or rate.currency != event.currency:
                raise InterestCalculationError(
                    'Missing or conflicting reviewed monthly rate for {} {}'.format(
                        event.currency, month))
            try:
                selected_rate = reviewed_monthly_fx_rate(rate, event.event_date, monthly_representation)
            except ValueError as exc:
                raise InterestCalculationError(str(exc)) from exc
            units = rate.units_per_gbp
            gbp_per_unit = selected_rate.gbp_per_unit
            provenance = selected_rate.source
        with localcontext(Context(prec=200)):
            exact_gbp = event.amount * gbp_per_unit
        source_occurrences = tuple(sorted(occurrences.get(event.source, ()),
            key=lambda item: (item.file_sha256, item.locator)))
        if not source_occurrences and not isinstance(event, FundIncomeEvent):
            raise InterestCalculationError('Interest source occurrence provenance is missing')
        facts.append(InterestFact(event.source, event.account_id, event.event_date,
            event.currency, event.amount, decision.category, decision.treatment,
            decision.classification, decision.decision_reference, month, units,
            gbp_per_unit, exact_gbp, provenance, source_occurrences,
            fx_method, event.event_date if fx_method == 'ibkr_trade_date' else None))

    facts = tuple(sorted(facts, key=lambda item:
        (item.event_date, item.source.canonical_id, item.source.version_id)))
    taxable = tuple(item for item in facts if item.treatment == TAXABLE)
    excluded = tuple(item for item in facts if item.treatment == EXCLUDED)
    ordinary = _sum(item.exact_gbp for item in taxable
                    if item.category == ORDINARY_INTEREST)
    lending = _sum(item.exact_gbp for item in taxable
                   if item.category == SECURITIES_LENDING_INTEREST)
    return AnnualInterestResult(tax_year_start, evidence_cutoff, facts, taxable,
        excluded, ordinary, lending, _sum((ordinary, lending)))
