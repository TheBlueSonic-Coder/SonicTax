"""Exact SA108 share-category aggregation over immutable reporting facts."""
from dataclasses import dataclass
from decimal import Context, Decimal, localcontext
from typing import Tuple

from .models import SourceRef
from .sa108_reporting import (
    LISTED_SHARES, UNLISTED_SHARES, ReportingCompleteness,
    ReportingDisposal, ReportingExclusion, Sa108ReportingError, sa108_policy)
from .share_reporting import ShareReportingResult


@dataclass(frozen=True)
class ShareCategorySubtotal:
    tax_year_start: int
    category: str
    count_box: str
    proceeds_box: str
    allowable_costs_box: str
    gains_box: str
    losses_box: str
    disposal_count: int
    gross_proceeds_gbp: Decimal
    allowable_costs_gbp: Decimal
    gross_gains_gbp: Decimal
    gross_losses_gbp: Decimal
    net_gain_gbp: Decimal
    disposal_ids: Tuple[str, ...]
    source_refs: Tuple[SourceRef, ...]
    facts: Tuple[ReportingDisposal, ...]
    exclusions: Tuple[ReportingExclusion, ...]
    completeness: ReportingCompleteness
    complete_and_reportable: bool
    status: str


ListedShareSubtotal = ShareCategorySubtotal
UnlistedShareSubtotal = ShareCategorySubtotal


def _sum(values):
    with localcontext(Context(prec=200)):
        return sum(values, Decimal(0))


def _validate_fact(fact, tax_year_start):
    if not isinstance(fact, ReportingDisposal):
        raise Sa108ReportingError('Share aggregation requires reporting facts')
    if fact.tax_year_start != tax_year_start:
        raise Sa108ReportingError('Reporting fact belongs to another tax year')
    if fact.asset_kind != 'ordinary_share' or fact.treatment not in ('sale', 'dissolution'):
        raise Sa108ReportingError('Unsupported fact in share reporting result')
    if fact.category not in (LISTED_SHARES, UNLISTED_SHARES):
        raise Sa108ReportingError('Unsupported share category')
    if not fact.disposal_id or not fact.count_key or not fact.instrument_id:
        raise Sa108ReportingError('Share fact lacks canonical identity')
    if (not isinstance(fact.source_refs, tuple) or not fact.source_refs or
            any(not isinstance(item, SourceRef) for item in fact.source_refs) or
            len(set(fact.source_refs)) != len(fact.source_refs)):
        raise Sa108ReportingError('Share fact lacks unique source provenance')
    if fact.treatment == 'dissolution' and (len(fact.source_refs) != 1 or fact.disposal_fees_gbp):
        raise Sa108ReportingError('Dissolution requires one broker removal source and zero disposal fees')
    amounts = (fact.proceeds_gbp, fact.disposal_fees_gbp,
               fact.acquisition_cost_gbp, fact.allowable_costs_gbp,
               fact.gain_gbp)
    if any(not isinstance(value, Decimal) or not value.is_finite()
           for value in amounts):
        raise Sa108ReportingError('Share fact contains a non-exact amount')
    if any(value < 0 for value in amounts[:-1]):
        raise Sa108ReportingError('Share fact contains a negative proceeds or cost amount')
    if fact.allowable_costs_gbp != (
            fact.disposal_fees_gbp + fact.acquisition_cost_gbp):
        raise Sa108ReportingError('Share fact allowable costs do not reconcile')
    if fact.gain_gbp != fact.proceeds_gbp - fact.allowable_costs_gbp:
        raise Sa108ReportingError('Share fact gain does not reconcile')


def _aggregate_shares(result, category, policy):
    """Aggregate one reviewed share category without recalculation."""
    if not isinstance(result, ShareReportingResult):
        raise Sa108ReportingError('Share aggregation requires adapter output')
    if (not isinstance(result.disposals, tuple) or
            not isinstance(result.exclusions, tuple) or
            any(not isinstance(item, ReportingExclusion)
                for item in result.exclusions) or
            not isinstance(result.completeness, ReportingCompleteness)):
        raise Sa108ReportingError('Invalid share reporting result')
    policy = sa108_policy(result.tax_year_start) if policy is None else policy
    if policy.tax_year_start != result.tax_year_start:
        raise Sa108ReportingError('Share reporting policy belongs to a different tax year')
    section = policy.section(category)

    identities, count_keys = set(), set()
    for fact in result.disposals:
        _validate_fact(fact, result.tax_year_start)
        if fact.disposal_id in identities:
            raise Sa108ReportingError('Duplicate canonical disposal identity')
        identities.add(fact.disposal_id)
        if fact.category == category:
            if fact.count_key in count_keys:
                raise Sa108ReportingError('Duplicate share-category count identity')
            count_keys.add(fact.count_key)

    facts = tuple(sorted(
        (fact for fact in result.disposals if fact.category == category),
        key=lambda item: (item.tax_date, item.disposal_id)))
    proceeds = _sum(fact.proceeds_gbp for fact in facts)
    costs = _sum(fact.allowable_costs_gbp for fact in facts)
    gains = _sum(fact.gain_gbp for fact in facts if fact.gain_gbp > 0)
    losses = _sum(-fact.gain_gbp for fact in facts if fact.gain_gbp < 0)
    net = _sum(fact.gain_gbp for fact in facts)
    if net != gains - losses or net != proceeds - costs:
        raise Sa108ReportingError('Share-category subtotal does not reconcile')

    source_refs = tuple(sorted(
        {source for fact in facts for source in fact.source_refs} |
        {source for fact in facts for match in fact.matches
         for source in match.source_refs}))
    complete = result.completeness.return_reportable
    status = 'complete_and_reportable' if complete else 'blocked_subtotal'
    exclusions = tuple(sorted(
        result.exclusions, key=lambda item: (item.tax_date, item.disposal_id)))
    return ShareCategorySubtotal(
        result.tax_year_start, category, section.count_box,
        section.proceeds_box, section.allowable_costs_box,
        section.gains_box, section.losses_box, len(facts), proceeds, costs,
        gains, losses, net, tuple(fact.disposal_id for fact in facts),
        source_refs, facts, exclusions, result.completeness, complete, status)


def aggregate_listed_shares(result, *, policy=None):
    """Aggregate reviewed listed facts without regrouping or recalculation."""
    return _aggregate_shares(result, LISTED_SHARES, policy)


def aggregate_unlisted_shares(result, *, policy=None):
    """Aggregate reviewed unlisted facts without regrouping or recalculation."""
    return _aggregate_shares(result, UNLISTED_SHARES, policy)
