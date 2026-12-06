"""Auditable distribution and withholding-correction reconciliation.

Broker records remain immutable. Issuer evidence, broker corrections and
reviewed UK decisions stay separate. This module does not calculate relief.
"""
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Optional, Tuple

from cgt_matching.models import SourceRef
from cgt_db.cash_ledger import CashLedger, DISTRIBUTION_TYPES
from cgt_db.income_fx import IncomeFxConversion


class IncomeReconciliationError(ValueError):
    pass


@dataclass(frozen=True)
class IssuerClassificationEvidence:
    distribution_source: SourceRef
    issuer_classification: str
    evidence_reference: str
    evidence_status: str
    resolved: bool


@dataclass(frozen=True)
class UkIncomeDecision:
    distribution_source: SourceRef
    uk_classification: str
    uk_period: str
    amount_basis: str
    payment_in_lieu_treatment: str
    decision_reference: str
    reviewed: bool


@dataclass(frozen=True)
class WithholdingAdjustmentDecision:
    account_id: str
    action_id: str
    conid: str
    currency: str
    uk_period: str
    fx_treatment: str
    decision_reference: str
    reviewed: bool


@dataclass(frozen=True)
class WithholdingLeg:
    source: SourceRef
    role: str
    amount: Decimal
    event_date: date
    exact_gbp: Optional[Decimal]
    paired_source: Optional[SourceRef]


@dataclass(frozen=True)
class DistributionLeg:
    source: SourceRef
    broker_type: str
    amount: Decimal
    event_date: date
    exact_gbp: Optional[Decimal]
    issuer_evidence: Optional[IssuerClassificationEvidence]
    uk_decision: Optional[UkIncomeDecision]


@dataclass(frozen=True)
class DistributionReconciliation:
    account_id: str
    action_id: str
    conid: str
    currency: str
    broker_symbol: str
    distributions: Tuple[DistributionLeg, ...]
    withholding: Tuple[WithholdingLeg, ...]
    adjustment_decision: Optional[WithholdingAdjustmentDecision]
    source_net_withholding: Decimal
    event_date_gbp_net_withholding: Optional[Decimal]
    status: str


def _source_reviews(items, item_type, label):
    result = {}
    for item in items:
        if not isinstance(item, item_type):
            raise IncomeReconciliationError('Invalid {} review input'.format(label))
        key = item.distribution_source
        if key in result:
            raise IncomeReconciliationError('Duplicate {} review input'.format(label))
        result[key] = item
    return result


def _adjustment_reviews(items):
    result = {}
    for item in items:
        if not isinstance(item, WithholdingAdjustmentDecision):
            raise IncomeReconciliationError('Invalid withholding adjustment decision')
        key = (item.account_id, item.action_id, item.conid, item.currency)
        if key in result:
            raise IncomeReconciliationError('Duplicate withholding adjustment decision')
        if (not item.reviewed or not item.uk_period.strip() or
                not item.fx_treatment.strip() or not item.decision_reference.strip()):
            raise IncomeReconciliationError('Adjustment decisions must be explicit and reviewed')
        result[key] = item
    return result


def reconcile_distribution_withholding(ledger, conversions, period_start,
                                        period_end, issuer_evidence=(),
                                        uk_decisions=(), adjustment_decisions=()):
    """Build exact broker-action groups and classify correction mechanics only.

    A positive later withholding leg is a reversal only when it offsets exactly
    one earlier negative charge. Dates and event-date GBP values are preserved.
    UK-period and tax-purpose FX conclusions require reviewed inputs.
    """
    if not isinstance(ledger, CashLedger) or type(period_start) is not date or type(period_end) is not date:
        raise IncomeReconciliationError('A cash ledger and explicit date window are required')
    if period_start > period_end:
        raise IncomeReconciliationError('Reconciliation period is reversed')
    evidence = _source_reviews(issuer_evidence, IssuerClassificationEvidence, 'issuer evidence')
    decisions = _source_reviews(uk_decisions, UkIncomeDecision, 'UK income decision')
    for decision in decisions.values():
        if (not decision.reviewed or not decision.uk_classification.strip() or
                not decision.uk_period.strip() or not decision.amount_basis.strip() or
                not decision.decision_reference.strip()):
            raise IncomeReconciliationError('UK income decisions must be explicit and reviewed')
    adjustment_map = _adjustment_reviews(adjustment_decisions)
    converted = {}
    for conversion in conversions:
        if not isinstance(conversion, IncomeFxConversion) or conversion.source in converted:
            raise IncomeReconciliationError('Conversions must be unique income conversion rows')
        converted[conversion.source] = conversion

    def key(event):
        return event.account_id, event.action_id, event.conid, event.currency

    groups = {}
    for event in ledger.events:
        if event.broker_type in DISTRIBUTION_TYPES and period_start <= event.event_date <= period_end:
            if not event.action_id or not event.conid:
                raise IncomeReconciliationError('In-period distribution has no complete broker action identity')
            groups.setdefault(key(event), {'distributions': [], 'withholding': []})['distributions'].append(event)
    for event in ledger.events:
        if event.broker_type == 'Withholding Tax' and key(event) in groups:
            groups[key(event)]['withholding'].append(event)

    results = []
    used_evidence, used_decisions, used_adjustments = set(), set(), set()
    for group_key, group in sorted(groups.items()):
        distribution_legs = []
        for event in sorted(group['distributions'], key=lambda row: row.source):
            issuer, decision = evidence.get(event.source), decisions.get(event.source)
            if issuer is not None:
                used_evidence.add(event.source)
            if decision is not None:
                used_decisions.add(event.source)
            fx = converted.get(event.source)
            distribution_legs.append(DistributionLeg(event.source, event.broker_type,
                event.amount, event.event_date, fx.exact_gbp if fx else None, issuer, decision))

        originals = sorted((event for event in group['withholding']
            if period_start <= event.event_date <= period_end), key=lambda row: row.source)
        later = sorted((event for event in group['withholding']
            if not period_start <= event.event_date <= period_end), key=lambda row: row.source)
        # Same-year and later reversals use the same exact-source rule. Never
        # infer a match from a ticker, net amount, or unrelated broker action.
        available = [e for e in originals + later if e.amount < 0]
        pairs = {}
        for event in sorted((e for e in originals + later if e.amount > 0),
                            key=lambda row: (row.event_date, row.source)):
            matches = [original for original in available
                       if original.amount == -event.amount and original.event_date <= event.event_date
                       and dict(original.attributes).get('description', '') == dict(event.attributes).get('description', '')]
            if len(matches) != 1:
                raise IncomeReconciliationError('Positive withholding correction lacks one exact original charge')
            original = matches[0]
            available.remove(original)
            pairs[event.source], pairs[original.source] = original.source, event.source

        withholding_legs = []
        original_sources = {event.source for event in originals}
        for event in originals + later:
            if event.amount > 0:
                role = 'reversal'
            elif event.source in original_sources:
                role = 'replacement_charge' if any(e.amount > 0 and e.event_date <= event.event_date for e in originals) and event.source not in pairs else 'original_charge'
            elif event.amount < 0:
                role = 'replacement_charge'
            else:
                role = 'zero_correction'
            fx = converted.get(event.source)
            withholding_legs.append(WithholdingLeg(event.source, role, event.amount,
                event.event_date, fx.exact_gbp if fx else None, pairs.get(event.source)))

        adjustment = adjustment_map.get(group_key)
        has_correction = bool(later)
        if adjustment is not None:
            if not has_correction:
                raise IncomeReconciliationError('Adjustment decision targets a group with no correction')
            used_adjustments.add(group_key)
        issues = []
        missing_issuer = sum(leg.issuer_evidence is None for leg in distribution_legs)
        unresolved_issuer = sum(leg.issuer_evidence is not None and
                                not leg.issuer_evidence.resolved for leg in distribution_legs)
        missing_uk = sum(leg.uk_decision is None for leg in distribution_legs)
        if missing_issuer:
            issues.append('{} issuer evidence review(s) unresolved'.format(missing_issuer))
        if unresolved_issuer:
            issues.append('{} issuer evidence gap(s) explicit'.format(unresolved_issuer))
        if missing_uk:
            issues.append('{} UK treatment decision(s) unresolved'.format(missing_uk))
        if has_correction and adjustment is None:
            issues.append('adjustment UK period/FX decision unresolved')
        source_net = sum((leg.amount for leg in withholding_legs), Decimal(0))
        gbp_values = [leg.exact_gbp for leg in withholding_legs]
        gbp_net = sum(gbp_values, Decimal(0)) if all(value is not None for value in gbp_values) else None
        results.append(DistributionReconciliation(group_key[0], group_key[1],
            group_key[2], group_key[3], group['distributions'][0].broker_symbol,
            tuple(distribution_legs), tuple(withholding_legs), adjustment,
            source_net, gbp_net, 'complete' if not issues else '; '.join(issues)))

    if set(evidence) != used_evidence:
        raise IncomeReconciliationError('Issuer evidence references a distribution outside the reconciliation')
    if set(decisions) != used_decisions:
        raise IncomeReconciliationError('UK decision references a distribution outside the reconciliation')
    if set(adjustment_map) != used_adjustments:
        raise IncomeReconciliationError('Adjustment decision references a group outside the reconciliation')
    return tuple(results)
