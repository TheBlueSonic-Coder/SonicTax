"""Deterministic annual SA108 result over completed category subtotals."""
from dataclasses import dataclass
from decimal import Context, Decimal, localcontext
from typing import Tuple

from .models import SourceRef
from .option_aggregation import StandaloneOptionSubtotal
from .option_reporting import OptionBridgeExclusion
from .sa108_reporting import (
    LISTED_SHARES, OTHER_ASSETS, UNLISTED_SHARES, ReportingCompletenessIssue,
    ReportingDisposal, ReportingExclusion, Sa108ReportingError, sa108_policy)
from .share_aggregation import ShareCategorySubtotal
from .reporting_precision import reconcile


@dataclass(frozen=True)
class CategoryCompleteness:
    category: str
    status: str
    complete_and_reportable: bool


@dataclass(frozen=True)
class AnnualCompletenessItem:
    issue_category: str
    reporting_scopes: Tuple[str, ...]
    reason: str
    source_refs: Tuple[SourceRef, ...]
    blocks_return_reporting: bool


@dataclass(frozen=True)
class AnnualCompletenessManifest:
    calculation_complete: bool
    classification_complete: bool
    sa108_reportable: bool
    category_statuses: Tuple[CategoryCompleteness, ...]
    issues: Tuple[AnnualCompletenessItem, ...]
    scope_note: str = (
        'SA108 completeness does not establish completeness of the entire '
        'Self Assessment return')


@dataclass(frozen=True)
class AnnualSa108Result:
    tax_year_start: int
    categories: Tuple[object, ...]
    disposal_count: int
    gross_proceeds_gbp: Decimal
    allowable_costs_gbp: Decimal
    gross_gains_gbp: Decimal
    gross_losses_gbp: Decimal
    net_gain_gbp: Decimal
    disposal_ids: Tuple[str, ...]
    source_refs: Tuple[SourceRef, ...]
    facts: Tuple[ReportingDisposal, ...]
    reporting_exclusions: Tuple[ReportingExclusion, ...]
    bridge_exclusions: Tuple[OptionBridgeExclusion, ...]
    completeness: AnnualCompletenessManifest
    status: str
    reconciliation_residuals: Tuple[Tuple[str, Decimal], ...] = ()


def _sum(values):
    with localcontext(Context(prec=200)):
        return sum(values, Decimal(0))


def _validate_subtotal(subtotal, category, tax_year_start, section, residuals):
    if subtotal.tax_year_start != tax_year_start or subtotal.category != category:
        raise Sa108ReportingError('Annual category belongs to another scope')
    if ((subtotal.count_box, subtotal.proceeds_box,
         subtotal.allowable_costs_box, subtotal.gains_box,
         subtotal.losses_box) !=
            (section.count_box, section.proceeds_box,
             section.allowable_costs_box, section.gains_box,
             section.losses_box)):
        raise Sa108ReportingError('Annual category boxes disagree with policy')
    if (not isinstance(subtotal.facts, tuple) or
            any(not isinstance(item, ReportingDisposal)
                for item in subtotal.facts)):
        raise Sa108ReportingError('Annual category lacks immutable facts')
    ids = tuple(item.disposal_id for item in subtotal.facts)
    proceeds = _sum(item.proceeds_gbp for item in subtotal.facts)
    costs = _sum(item.allowable_costs_gbp for item in subtotal.facts)
    gains = _sum(item.gain_gbp for item in subtotal.facts
                 if item.gain_gbp > 0)
    losses = _sum(-item.gain_gbp for item in subtotal.facts
                  if item.gain_gbp < 0)
    net = _sum(item.gain_gbp for item in subtotal.facts)
    with localcontext(Context(prec=200)):
        proceeds_reconciliation = proceeds - costs
        gain_reconciliation = gains - losses
    if (any(item.tax_year_start != tax_year_start or item.category != category
            for item in subtotal.facts) or
            subtotal.disposal_count != len(subtotal.facts) or
            subtotal.disposal_ids != ids or
            subtotal.gross_proceeds_gbp != proceeds or
            subtotal.allowable_costs_gbp != costs or
            subtotal.gross_gains_gbp != gains or
            subtotal.gross_losses_gbp != losses or
            subtotal.net_gain_gbp != net):
        raise Sa108ReportingError('Annual category subtotal does not reconcile')
    reconcile(net, proceeds_reconciliation, 'Annual category proceeds/costs', residuals)
    reconcile(net, gain_reconciliation, 'Annual category gains/losses', residuals)
    expected_complete = subtotal.completeness.return_reportable
    expected_status = ('complete_and_reportable' if expected_complete else
                       'blocked_subtotal')
    if (subtotal.complete_and_reportable != expected_complete or
            subtotal.status != expected_status):
        raise Sa108ReportingError('Annual category completeness is inconsistent')


def _manifest(subtotals):
    grouped = {}
    statuses = []
    for subtotal in subtotals:
        statuses.append(CategoryCompleteness(
            subtotal.category, subtotal.status,
            subtotal.complete_and_reportable))
        for issue in subtotal.completeness.issues:
            if not isinstance(issue, ReportingCompletenessIssue):
                raise Sa108ReportingError('Annual completeness issue is invalid')
            key = (issue.scope, issue.reason, issue.source_refs,
                   issue.blocks_return_reporting)
            grouped.setdefault(key, set()).add(subtotal.category)
    issues = tuple(AnnualCompletenessItem(
        key[0], tuple(sorted(scopes)), key[1], key[2], key[3])
        for key, scopes in sorted(grouped.items(), key=lambda item: (
            item[0][0], item[0][1], item[0][2], item[0][3])))
    calculation_complete = all(
        item.completeness.calculation_complete for item in subtotals)
    classification_complete = all(
        item.completeness.classification_complete for item in subtotals)
    reportable = (calculation_complete and classification_complete and
                  all(item.complete_and_reportable for item in subtotals) and
                  not any(item.blocks_return_reporting for item in issues))
    return AnnualCompletenessManifest(
        calculation_complete, classification_complete, reportable,
        tuple(statuses), issues)


def aggregate_annual_sa108(listed, unlisted, options, *, policy=None):
    """Combine category subtotals without recalculating their underlying facts."""
    if (not isinstance(listed, ShareCategorySubtotal) or
            not isinstance(unlisted, ShareCategorySubtotal) or
            not isinstance(options, StandaloneOptionSubtotal)):
        raise Sa108ReportingError('Annual aggregation requires category subtotals')
    years = {listed.tax_year_start, unlisted.tax_year_start,
             options.tax_year_start}
    if len(years) != 1:
        raise Sa108ReportingError('Annual categories belong to different tax years')
    tax_year_start = years.pop()
    policy = sa108_policy(tax_year_start) if policy is None else policy
    if policy.tax_year_start != tax_year_start:
        raise Sa108ReportingError('Annual reporting policy belongs to a different tax year')
    categories = (listed, unlisted, options)
    residuals = list(options.reconciliation_residuals)
    for subtotal, category in zip(
            categories, (LISTED_SHARES, UNLISTED_SHARES, OTHER_ASSETS)):
        _validate_subtotal(
            subtotal, category, tax_year_start, policy.section(category), residuals)

    if listed.exclusions != unlisted.exclusions:
        raise Sa108ReportingError('Share category exclusions are inconsistent')
    exclusions = tuple(sorted(
        listed.exclusions, key=lambda item: (item.tax_date, item.disposal_id)))
    if (any(not isinstance(item, ReportingExclusion) for item in exclusions) or
            any(item.tax_year_start != tax_year_start for item in exclusions) or
            len({item.disposal_id for item in exclusions}) != len(exclusions)):
        raise Sa108ReportingError('Duplicate or invalid reporting exclusion')
    bridges = tuple(sorted(
        options.bridge_exclusions,
        key=lambda item: (item.tax_date, item.category, item.treatment,
                          item.source_refs, item.bridge_ids)))
    if any(not isinstance(item, OptionBridgeExclusion) for item in bridges):
        raise Sa108ReportingError('Invalid annual bridge exclusion')
    bridge_events = {}
    for item in bridges:
        event_source = item.source_refs[-1]
        for bridge_id in item.bridge_ids:
            previous = bridge_events.get(bridge_id)
            if previous is not None and previous != event_source:
                raise Sa108ReportingError('Duplicate bridge identity in annual result')
            bridge_events[bridge_id] = event_source

    facts = tuple(item for subtotal in categories for item in subtotal.facts)
    identities = [item.disposal_id for item in facts]
    if len(identities) != len(set(identities)):
        raise Sa108ReportingError('Duplicate disposal identity across categories')
    exclusion_ids = {item.disposal_id for item in exclusions}
    if exclusion_ids.intersection(identities):
        raise Sa108ReportingError('Excluded disposal also appears in SA108 totals')

    proceeds = _sum(item.gross_proceeds_gbp for item in categories)
    costs = _sum(item.allowable_costs_gbp for item in categories)
    gains = _sum(item.gross_gains_gbp for item in categories)
    losses = _sum(item.gross_losses_gbp for item in categories)
    net = _sum(item.net_gain_gbp for item in categories)
    fact_proceeds = _sum(item.proceeds_gbp for item in facts)
    fact_costs = _sum(item.allowable_costs_gbp for item in facts)
    fact_net = _sum(item.gain_gbp for item in facts)
    with localcontext(Context(prec=200)):
        proceeds_reconciliation = proceeds - costs
        gain_reconciliation = gains - losses
    for actual, expected, label in (
            (proceeds, fact_proceeds, 'Annual SA108 fact proceeds'),
            (costs, fact_costs, 'Annual SA108 fact costs'),
            (net, fact_net, 'Annual SA108 fact net'),
            (net, proceeds_reconciliation, 'Annual SA108 proceeds/costs'),
            (net, gain_reconciliation, 'Annual SA108 gains/losses')):
        reconcile(actual, expected, label, residuals)

    source_refs = tuple(sorted(
        {source for subtotal in categories for source in subtotal.source_refs} |
        {source for item in exclusions for source in item.source_refs} |
        {source for item in exclusions for match in item.matches
         for source in match.source_refs} |
        {source for item in bridges for source in item.source_refs}))
    manifest = _manifest(categories)
    status = ('complete_and_reportable' if manifest.sa108_reportable else
              'blocked_annual_result')
    return AnnualSa108Result(
        tax_year_start, categories,
        sum(item.disposal_count for item in categories), proceeds, costs,
        gains, losses, net, tuple(identities), source_refs, facts, exclusions,
        bridges, manifest, status, tuple(residuals))
