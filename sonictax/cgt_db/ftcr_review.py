"""Item-level foreign tax credit relief attribution and eligibility review.

This module prepares auditable candidates only.  It does not calculate the UK
income-tax limitation or approve an FTCR claim.  Immutable broker records and
the earlier income classifications remain inputs to the review.
"""
from dataclasses import dataclass
from decimal import Decimal
from typing import Optional, Tuple

from cgt_db.income_reconciliation import DistributionReconciliation
from cgt_matching.models import SourceRef


QUALIFYING = 'qualifying_candidate'
EXCLUDED = 'excluded'
PENDING = 'pending_review'
ELIGIBILITY_STATUSES = (QUALIFYING, EXCLUDED, PENDING)


class FtcrReviewError(ValueError):
    pass


@dataclass(frozen=True)
class TreatyLimit:
    country_code: str
    country_name: str
    qualifying_tax: str
    dividend_rate: Decimal
    reference: str
    reviewed: bool


@dataclass(frozen=True)
class FtcrEligibilityDecision:
    account_id: str
    action_id: str
    conid: str
    currency: str
    country_code: str
    status: str
    reason: str
    decision_reference: str
    payment_in_lieu_eligibility_reviewed: bool
    reviewed: bool


@dataclass(frozen=True)
class FtcrReviewItem:
    item_id: str
    account_id: str
    action_id: str
    conid: str
    symbol: str
    country_code: str
    country_name: str
    currency: str
    distribution_sources: Tuple[SourceRef, ...]
    distribution_types: Tuple[str, ...]
    distribution_dates: Tuple[object, ...]
    source_gross_income: Decimal
    gross_income_gbp: Decimal
    withholding_sources: Tuple[SourceRef, ...]
    withholding_roles: Tuple[str, ...]
    withholding_dates: Tuple[object, ...]
    source_net_withholding: Decimal
    net_foreign_tax_gbp: Decimal
    fx_provenance: Tuple[str, ...]
    treaty_rate: Optional[Decimal]
    treaty_cap_gbp: Optional[Decimal]
    treaty_limited_tax_gbp: Decimal
    qualifying_candidate_gbp: Decimal
    review_amount_gbp: Decimal
    excluded_amount_gbp: Decimal
    status: str
    review_reason: str
    decision_reference: str
    contains_payment_in_lieu: bool
    contains_correction_chain: bool
    uk_tax_cap_status: str = 'not calculated; Stage 3 personal tax calculation required'


@dataclass(frozen=True)
class PersonalTaxInput:
    name: str
    amount_gbp: Optional[Decimal]
    status: str
    source_reference: str
    note: str


def _decision_key(item):
    return item.account_id, item.action_id, item.conid, item.currency


def _validate_treaties(treaties):
    result = {}
    for item in treaties:
        if (not isinstance(item, TreatyLimit) or item.country_code in result or
                not item.reviewed or not item.country_code.strip() or
                not item.country_name.strip() or not item.qualifying_tax.strip() or
                not item.reference.strip() or not isinstance(item.dividend_rate, Decimal) or
                not item.dividend_rate.is_finite() or item.dividend_rate < 0 or
                item.dividend_rate > 1):
            raise FtcrReviewError('Treaty limits must be unique, explicit and reviewed')
        result[item.country_code] = item
    return result


def _validate_decisions(decisions):
    result = {}
    for item in decisions:
        if (not isinstance(item, FtcrEligibilityDecision) or
                _decision_key(item) in result or not item.reviewed or
                item.status not in ELIGIBILITY_STATUSES or
                not item.country_code.strip() or not item.reason.strip() or
                not item.decision_reference.strip()):
            raise FtcrReviewError('Eligibility decisions must be unique, explicit and reviewed')
        result[_decision_key(item)] = item
    return result


def build_ftcr_review_schedule(reconciliations, decisions, treaties, fx_provenance):
    """Return treaty-limited review items without calculating the UK tax cap.

    One item is one exact broker action group.  This avoids repeating a group
    withholding amount across multiple source legs.  Every leg and date remains
    available on the returned item.  ``fx_provenance`` is keyed by source ref.
    """
    treaty_map = _validate_treaties(treaties)
    decision_map = _validate_decisions(decisions)
    result, used = [], set()
    for group in reconciliations:
        if not isinstance(group, DistributionReconciliation):
            raise FtcrReviewError('Schedule requires reconciled distribution groups')
        key = _decision_key(group)
        decision = decision_map.get(key)
        if decision is None:
            raise FtcrReviewError('Every distribution group needs one eligibility decision')
        used.add(key)
        treaty = treaty_map.get(decision.country_code)
        if decision.status != EXCLUDED and treaty is None:
            raise FtcrReviewError('Non-excluded item needs a reviewed treaty limit')
        if any(leg.exact_gbp is None for leg in group.distributions + group.withholding):
            raise FtcrReviewError('Every FTCR source leg needs an explicit GBP conversion')
        contains_pil = any(leg.broker_type == 'Payment In Lieu Of Dividends'
                           for leg in group.distributions)
        if contains_pil and decision.status == QUALIFYING and not decision.payment_in_lieu_eligibility_reviewed:
            raise FtcrReviewError('Payment in lieu cannot qualify without an explicit FTCR review')
        gross_gbp = sum((leg.exact_gbp for leg in group.distributions), Decimal(0))
        if gross_gbp < 0:
            raise FtcrReviewError('Foreign distribution gross income cannot be negative')
        # An exact zero source-currency chain can acquire an immaterial residual
        # when repeating reciprocal FX values are summed at finite precision.
        net_tax = (Decimal(0) if group.source_net_withholding == 0 else
                   -sum((leg.exact_gbp for leg in group.withholding), Decimal(0)))
        if net_tax < 0:
            raise FtcrReviewError('Net withholding refund requires a separate eligibility decision')
        treaty_rate = treaty.dividend_rate if treaty is not None else None
        treaty_cap = gross_gbp * treaty_rate if treaty_rate is not None else None
        limited = min(net_tax, treaty_cap) if treaty_cap is not None else Decimal(0)
        candidate = limited if decision.status == QUALIFYING else Decimal(0)
        review = limited if decision.status == PENDING else Decimal(0)
        excluded = net_tax if decision.status == EXCLUDED else net_tax - limited
        all_sources = tuple(leg.source for leg in group.distributions + group.withholding)
        try:
            provenance = tuple(fx_provenance[source] for source in all_sources)
        except KeyError as exc:
            raise FtcrReviewError('Every FTCR source leg needs FX provenance') from exc
        result.append(FtcrReviewItem(
            '{}|{}|{}|{}'.format(*key), group.account_id, group.action_id,
            group.conid, group.broker_symbol, decision.country_code,
            treaty.country_name if treaty is not None else 'Excluded non-foreign item',
            group.currency, tuple(leg.source for leg in group.distributions),
            tuple(leg.broker_type for leg in group.distributions),
            tuple(leg.event_date for leg in group.distributions),
            sum((leg.amount for leg in group.distributions), Decimal(0)), gross_gbp,
            tuple(leg.source for leg in group.withholding),
            tuple(leg.role for leg in group.withholding),
            tuple(leg.event_date for leg in group.withholding),
            group.source_net_withholding, net_tax, provenance, treaty_rate,
            treaty_cap, limited, candidate, review, excluded, decision.status,
            decision.reason, decision.decision_reference, contains_pil,
            any(leg.role in ('reversal', 'replacement_charge') for leg in group.withholding)))
    if set(decision_map) != used:
        raise FtcrReviewError('Eligibility decision references a group outside the schedule')
    return tuple(result)

