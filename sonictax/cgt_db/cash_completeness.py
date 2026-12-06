"""Annual cash-event coverage without changing any tax calculation."""
from dataclasses import dataclass
from datetime import date
from decimal import Context, Decimal, localcontext
from typing import Tuple

from cgt_matching.database import SourceOccurrence
from cgt_matching.models import SourceRef

from .cash_ledger import CashEvent, CashLedger


CALCULATED = 'calculated'
EXCLUDED = 'excluded'
UNRESOLVED = 'unresolved'
STATUSES = (CALCULATED, EXCLUDED, UNRESOLVED)


class CashCompletenessError(ValueError):
    pass


@dataclass(frozen=True)
class CashCoverageDecision:
    source: SourceRef
    tax_year_start: int
    status: str
    treatment: str
    reason: str
    coverage_reference: str
    decision_reference: str
    reviewed: bool


@dataclass(frozen=True)
class CashCoverageFact:
    source: SourceRef
    account_id: str
    broker_transaction_id: str
    broker_type: str
    event_date: date
    currency: str
    source_amount: Decimal
    status: str
    treatment: str
    reason: str
    coverage_reference: str
    decision_reference: str
    source_occurrences: Tuple[SourceOccurrence, ...]


@dataclass(frozen=True)
class CashCoverageTotal:
    status: str
    currency: str
    event_count: int
    charges: Decimal
    reimbursements: Decimal
    net_amount: Decimal


@dataclass(frozen=True)
class AnnualCashCompletenessManifest:
    tax_year_start: int
    evidence_cutoff: date
    facts: Tuple[CashCoverageFact, ...]
    totals: Tuple[CashCoverageTotal, ...]
    calculated_count: int
    excluded_count: int
    unresolved_count: int
    coverage_complete: bool
    tax_treatment_complete: bool
    status: str


def _tax_year_end(tax_year_start):
    if type(tax_year_start) is not int or tax_year_start < 1900:
        raise CashCompletenessError('Tax year start must be an explicit year')
    return date(tax_year_start + 1, 4, 5)


def _sum(values):
    with localcontext(Context(prec=200)):
        return sum(values, Decimal(0))


def build_cash_completeness_manifest(ledger, tax_year_start, evidence_cutoff,
                                     decisions, *, period_end=None):
    """Account for every cash source in a year or explicit observed period.

    A coverage decision records an existing calculation, a reviewed exclusion,
    or an explicit unresolved item. It never changes the source event or feeds
    an income, share or option calculation.
    """
    if not isinstance(ledger, CashLedger):
        raise CashCompletenessError('Cash completeness requires a cash ledger')
    year_end = _tax_year_end(tax_year_start)
    year_start = date(tax_year_start, 4, 6)
    if period_end is not None:
        if type(period_end) is not date or not year_start <= period_end <= year_end:
            raise CashCompletenessError("Observed period end must lie within the tax year")
        if period_end < year_end and evidence_cutoff != period_end:
            raise CashCompletenessError('Observed cash cutoff must equal the observed period end')
        year_end = period_end
    if type(evidence_cutoff) is not date or evidence_cutoff < year_end:
        raise CashCompletenessError(
            'Evidence cutoff must include the complete tax year')

    selected = tuple(event for event in ledger.events
        if year_start <= event.event_date <= year_end
        and event.event_date <= evidence_cutoff)
    canonical_ids = [event.source.canonical_id for event in selected]
    if len(canonical_ids) != len(set(canonical_ids)):
        raise CashCompletenessError(
            'Cash sources must have unique canonical identities')

    decision_map = {}
    for decision in decisions:
        if (not isinstance(decision, CashCoverageDecision) or
                decision.source in decision_map):
            raise CashCompletenessError(
                'Cash coverage decisions must be unique and source-bound')
        decision_map[decision.source] = decision
    selected_refs = {event.source for event in selected}
    if set(decision_map) != selected_refs:
        raise CashCompletenessError(
            'Every selected cash source requires exactly one coverage decision')

    occurrences = {}
    for occurrence in ledger.source_occurrences:
        occurrences.setdefault(occurrence.source, []).append(occurrence)

    facts = []
    for event in selected:
        if (not isinstance(event, CashEvent) or
                not isinstance(event.amount, Decimal) or
                not event.amount.is_finite()):
            raise CashCompletenessError(
                'Cash source amount must be an exact Decimal')
        decision = decision_map[event.source]
        text = (decision.treatment, decision.reason,
                decision.coverage_reference, decision.decision_reference)
        if (decision.reviewed is not True or
                decision.tax_year_start != tax_year_start or
                decision.status not in STATUSES or
                any(not isinstance(value, str) or not value.strip()
                    for value in text)):
            raise CashCompletenessError(
                'Cash coverage decision is incomplete or unreviewed')
        source_occurrences = tuple(sorted(occurrences.get(event.source, ()),
            key=lambda item: (item.file_sha256, item.locator)))
        if not source_occurrences:
            raise CashCompletenessError(
                'Cash source occurrence provenance is missing')
        facts.append(CashCoverageFact(event.source, event.account_id,
            event.broker_transaction_id, event.broker_type, event.event_date,
            event.currency, event.amount, decision.status,
            decision.treatment, decision.reason, decision.coverage_reference,
            decision.decision_reference, source_occurrences))

    facts = tuple(sorted(facts, key=lambda item:
        (item.event_date, item.source.canonical_id, item.source.version_id)))
    totals = []
    for status in STATUSES:
        currencies = sorted({item.currency for item in facts
                             if item.status == status})
        for currency in currencies:
            rows = tuple(item for item in facts
                if item.status == status and item.currency == currency)
            charges = _sum(item.source_amount for item in rows
                           if item.source_amount < 0)
            reimbursements = _sum(item.source_amount for item in rows
                                  if item.source_amount > 0)
            totals.append(CashCoverageTotal(status, currency, len(rows),
                charges, reimbursements, _sum((charges, reimbursements))))

    calculated = sum(item.status == CALCULATED for item in facts)
    excluded = sum(item.status == EXCLUDED for item in facts)
    unresolved = sum(item.status == UNRESOLVED for item in facts)
    if calculated + excluded + unresolved != len(facts):
        raise CashCompletenessError('Cash coverage counts do not reconcile')
    return AnnualCashCompletenessManifest(tax_year_start, evidence_cutoff,
        facts, tuple(totals), calculated, excluded, unresolved, True,
        unresolved == 0,
        'complete' if unresolved == 0 else 'complete_with_unresolved_items')
