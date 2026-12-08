"""Immutable foundations for future SA108 reporting.

This module defines reportable facts, reviewed classifications and tax-year
form policy.  It deliberately performs no aggregation, tax calculation or
return rendering.
"""
from dataclasses import dataclass, field, fields
from datetime import date
from decimal import Context, Decimal, localcontext
import re
from typing import Optional, Tuple

from .models import Match, SourceRef
from .annual_policy_data import bundled_policy, load_bundled_policies, require_fields, sa108_edition, string_list


class Sa108ReportingError(ValueError):
    """A reporting fact, classification or policy is not safe to consume."""


OTHER_ASSETS = 'other_property_assets_and_gains'
LISTED_SHARES = 'listed_shares_and_securities'
UNLISTED_SHARES = 'unlisted_shares_and_securities'
SA108_CATEGORIES = (OTHER_ASSETS, LISTED_SHARES, UNLISTED_SHARES)

CAPITAL = 'capital'
OFFSHORE_INCOME_GAIN = 'offshore_income_gain'
EXCLUDED = 'excluded'
UNRESOLVED = 'unresolved'
TAX_TREATMENTS = (CAPITAL, OFFSHORE_INCOME_GAIN, EXCLUDED, UNRESOLVED)

NOT_OFFSHORE_FUND = 'not_offshore_fund'
REPORTING_FUND = 'reporting_fund'
NON_REPORTING_FUND = 'non_reporting_fund'
OFFSHORE_STATUS_UNRESOLVED = 'unresolved'
OFFSHORE_STATUSES = (NOT_OFFSHORE_FUND, REPORTING_FUND,
                     NON_REPORTING_FUND, OFFSHORE_STATUS_UNRESOLVED)


def _nonempty(value, name):
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise Sa108ReportingError(name + ' must be a nonempty trimmed string')


def _exact_amount(value, name, nonnegative=False):
    if not isinstance(value, Decimal) or not value.is_finite():
        raise Sa108ReportingError(name + ' must be a finite Decimal')
    if nonnegative and value < 0:
        raise Sa108ReportingError(name + ' must not be negative')


@dataclass(frozen=True)
class ReportingDisposal:
    """One exact, source-traceable disposal fact before SA108 aggregation."""
    disposal_id: str
    tax_year_start: int
    tax_date: date
    asset_kind: str
    instrument_id: str
    treatment: str
    category: str
    count_key: str
    quantity: Decimal
    proceeds_gbp: Decimal
    disposal_fees_gbp: Decimal
    acquisition_cost_gbp: Decimal
    allowable_costs_gbp: Decimal
    gain_gbp: Decimal
    matches: Tuple[Match, ...]
    source_refs: Tuple[SourceRef, ...]
    classification_provenance: str
    matching_rules: Tuple[str, ...] = ()
    fee_credit_gbp: Decimal = Decimal(0)
    reconciliation_residuals: Tuple[Tuple[str, Decimal], ...] = field(default=(), init=False)

    def __post_init__(self):
        for value, name in ((self.disposal_id, 'Disposal ID'),
                            (self.asset_kind, 'Asset kind'),
                            (self.instrument_id, 'Instrument ID'),
                            (self.treatment, 'Treatment'),
                            (self.count_key, 'Count key'),
                            (self.classification_provenance,
                             'Classification provenance')):
            _nonempty(value, name)
        if (type(self.tax_year_start) is not int or
                self.tax_year_start < 1900):
            raise Sa108ReportingError('Invalid tax-year start')
        if type(self.tax_date) is not date:
            raise Sa108ReportingError('Tax date must be a date')
        start = date(self.tax_year_start, 4, 6)
        end = date(self.tax_year_start + 1, 4, 5)
        if not start <= self.tax_date <= end:
            raise Sa108ReportingError('Tax date is outside the selected tax year')
        if self.category not in SA108_CATEGORIES:
            raise Sa108ReportingError('Unsupported SA108 category')
        _exact_amount(self.quantity, 'Quantity', nonnegative=True)
        if self.quantity == 0:
            raise Sa108ReportingError('Quantity must be positive')
        _exact_amount(self.proceeds_gbp, 'Proceeds', nonnegative=True)
        _exact_amount(self.fee_credit_gbp, 'Audited fee credit', nonnegative=True)
        if self.fee_credit_gbp and self.asset_kind not in ('written_option', 'purchased_option'):
            raise Sa108ReportingError('Signed fee credits are supported only for audited options')
        _exact_amount(self.disposal_fees_gbp, 'Disposal fees', nonnegative=not bool(self.fee_credit_gbp))
        _exact_amount(self.acquisition_cost_gbp, 'Acquisition cost', nonnegative=True)
        _exact_amount(self.allowable_costs_gbp, 'Allowable costs', nonnegative=not bool(self.fee_credit_gbp))
        _exact_amount(self.gain_gbp, 'Gain')
        with localcontext(Context(prec=200)):
            if self.disposal_fees_gbp + self.fee_credit_gbp < 0 or self.allowable_costs_gbp + self.fee_credit_gbp < 0:
                raise Sa108ReportingError('Negative option costs exceed the audited fee credit')
            reconciled_cost = (
                self.disposal_fees_gbp + self.acquisition_cost_gbp)
            reconciled_gain = self.proceeds_gbp - self.allowable_costs_gbp
        from .reporting_precision import reconcile
        residuals = []
        reconcile(self.allowable_costs_gbp, reconciled_cost, 'Allowable costs', residuals)
        reconcile(self.gain_gbp, reconciled_gain, 'Gain', residuals)
        object.__setattr__(self, 'reconciliation_residuals', tuple(residuals))
        if (not isinstance(self.matches, tuple) or
                any(not isinstance(item, Match) for item in self.matches)):
            raise Sa108ReportingError('Matches must be a tuple')
        if (not isinstance(self.matching_rules, tuple) or
                any(not isinstance(item, str) or not item.strip()
                    for item in self.matching_rules)):
            raise Sa108ReportingError('Matching rules must be a tuple of names')
        if (not isinstance(self.source_refs, tuple) or not self.source_refs or
                any(not isinstance(item, SourceRef) for item in self.source_refs)):
            raise Sa108ReportingError('Source references must be a nonempty tuple')


@dataclass(frozen=True)
class ReportingExclusion:
    """One reviewed disposal outcome that must remain outside SA108."""
    disposal_id: str
    tax_year_start: int
    tax_date: date
    asset_kind: str
    instrument_id: str
    tax_treatment: str
    offshore_fund_status: str
    quantity: Decimal
    proceeds_gbp: Decimal
    disposal_fees_gbp: Decimal
    acquisition_cost_gbp: Decimal
    allowable_costs_gbp: Decimal
    gain_gbp: Decimal
    matches: Tuple[Match, ...]
    source_refs: Tuple[SourceRef, ...]
    classification_provenance: str

    def __post_init__(self):
        for value, name in ((self.disposal_id, 'Exclusion disposal ID'),
                            (self.asset_kind, 'Excluded asset kind'),
                            (self.instrument_id, 'Excluded instrument ID'),
                            (self.classification_provenance,
                             'Exclusion classification provenance')):
            _nonempty(value, name)
        if self.tax_treatment not in (OFFSHORE_INCOME_GAIN, EXCLUDED):
            raise Sa108ReportingError('Unsupported non-SA108 tax treatment')
        if self.offshore_fund_status not in OFFSHORE_STATUSES or (
                self.offshore_fund_status == OFFSHORE_STATUS_UNRESOLVED):
            raise Sa108ReportingError('Excluded disposal needs resolved offshore status')
        if type(self.tax_year_start) is not int or type(self.tax_date) is not date:
            raise Sa108ReportingError('Invalid excluded-disposal tax year')
        if not (date(self.tax_year_start, 4, 6) <= self.tax_date <=
                date(self.tax_year_start + 1, 4, 5)):
            raise Sa108ReportingError('Excluded disposal date is outside its tax year')
        for value, name in ((self.quantity, 'Excluded quantity'),
                            (self.proceeds_gbp, 'Excluded proceeds'),
                            (self.disposal_fees_gbp, 'Excluded disposal fees'),
                            (self.acquisition_cost_gbp, 'Excluded acquisition cost'),
                            (self.allowable_costs_gbp, 'Excluded allowable costs')):
            _exact_amount(value, name, nonnegative=True)
        if self.quantity == 0:
            raise Sa108ReportingError('Excluded quantity must be positive')
        _exact_amount(self.gain_gbp, 'Excluded gain')
        with localcontext(Context(prec=200)):
            reconciled_cost = (
                self.disposal_fees_gbp + self.acquisition_cost_gbp)
            reconciled_gain = self.proceeds_gbp - self.allowable_costs_gbp
        if self.allowable_costs_gbp != reconciled_cost:
            raise Sa108ReportingError('Excluded allowable costs do not reconcile')
        if self.gain_gbp != reconciled_gain:
            raise Sa108ReportingError('Excluded gain does not reconcile')
        if (not isinstance(self.matches, tuple) or
                any(not isinstance(item, Match) for item in self.matches)):
            raise Sa108ReportingError('Excluded matches must be a tuple')
        if (not isinstance(self.source_refs, tuple) or not self.source_refs or
                any(not isinstance(item, SourceRef) for item in self.source_refs) or
                len(self.source_refs) != len(set(self.source_refs))):
            raise Sa108ReportingError('Excluded source references are incomplete')


@dataclass(frozen=True)
class ReportingClassification:
    """A reviewed, effective-dated tax/reporting decision for an instrument."""
    instrument_id: str
    effective_from: date
    effective_to: Optional[date]
    tax_treatment: str
    sa108_category: Optional[str]
    offshore_fund_status: str
    evidence: str
    reviewed: bool

    def __post_init__(self):
        _nonempty(self.instrument_id, 'Instrument ID')
        _nonempty(self.evidence, 'Classification evidence')
        if type(self.effective_from) is not date:
            raise Sa108ReportingError('Effective-from must be a date')
        if (self.effective_to is not None and
                (type(self.effective_to) is not date or
                 self.effective_to < self.effective_from)):
            raise Sa108ReportingError('Invalid classification effective period')
        if self.tax_treatment not in TAX_TREATMENTS:
            raise Sa108ReportingError('Unsupported tax treatment')
        if self.offshore_fund_status not in OFFSHORE_STATUSES:
            raise Sa108ReportingError('Unsupported offshore-fund status')
        if self.reviewed is not True:
            raise Sa108ReportingError('Classification must be explicitly reviewed')
        if self.tax_treatment == CAPITAL:
            if self.sa108_category not in SA108_CATEGORIES:
                raise Sa108ReportingError('Capital treatment requires an SA108 category')
        elif self.sa108_category is not None:
            raise Sa108ReportingError('Non-capital treatment cannot select an SA108 category')
        if (self.offshore_fund_status == OFFSHORE_STATUS_UNRESOLVED and
                self.tax_treatment != UNRESOLVED):
            raise Sa108ReportingError('Unresolved offshore status must remain unresolved')


@dataclass(frozen=True)
class ReportingCompletenessIssue:
    scope: str
    reason: str
    source_refs: Tuple[SourceRef, ...]
    blocks_return_reporting: bool

    def __post_init__(self):
        _nonempty(self.scope, 'Issue scope')
        _nonempty(self.reason, 'Issue reason')
        if (not isinstance(self.source_refs, tuple) or
                any(not isinstance(item, SourceRef) for item in self.source_refs)):
            raise Sa108ReportingError('Issue source references must be a tuple')
        if type(self.blocks_return_reporting) is not bool:
            raise Sa108ReportingError('Blocking status must be boolean')


@dataclass(frozen=True)
class ReportingCompleteness:
    calculation_complete: bool
    classification_complete: bool
    return_reportable: bool
    issues: Tuple[ReportingCompletenessIssue, ...]

    def __post_init__(self):
        if any(type(value) is not bool for value in (
                self.calculation_complete, self.classification_complete,
                self.return_reportable)):
            raise Sa108ReportingError('Completeness states must be boolean')
        if (not isinstance(self.issues, tuple) or
                any(not isinstance(item, ReportingCompletenessIssue)
                    for item in self.issues)):
            raise Sa108ReportingError('Completeness issues must be a tuple')
        if self.return_reportable and not (
                self.calculation_complete and self.classification_complete):
            raise Sa108ReportingError('Reportable status requires complete calculation and classification')
        if (self.return_reportable and
                any(item.blocks_return_reporting for item in self.issues)):
            raise Sa108ReportingError('Reportable status conflicts with a blocking issue')


@dataclass(frozen=True)
class Sa108SectionPolicy:
    category: str
    label: str
    count_box: str
    proceeds_box: str
    allowable_costs_box: str
    gains_box: str
    losses_box: str
    fig_claim_box: Optional[str] = None

    def __post_init__(self):
        if self.category not in SA108_CATEGORIES:
            raise Sa108ReportingError('Unsupported policy category')
        for value, name in ((self.label, 'Section label'),
                            (self.count_box, 'Count box'),
                            (self.proceeds_box, 'Proceeds box'),
                            (self.allowable_costs_box, 'Allowable-costs box'),
                            (self.gains_box, 'Gains box'),
                            (self.losses_box, 'Losses box')):
            _nonempty(value, name)
        if self.fig_claim_box is not None:
            _nonempty(self.fig_claim_box, 'FIG claim box')


@dataclass(frozen=True)
class Sa108TaxYearPolicy:
    tax_year_start: int
    period_start: date
    period_end: date
    form_name: str
    disposal_value_filing_threshold: Decimal
    annual_exempt_amount_individual: Decimal
    annual_exempt_amount_most_trustees: Decimal
    sections: Tuple[Sa108SectionPolicy, ...]
    fig_regime_available: bool = False
    rate_change_review_from: Optional[date] = None
    rate_change_adjustment_box: Optional[str] = None
    brought_forward_loss_boxes: Tuple[str, ...] = ()

    def __post_init__(self):
        if type(self.tax_year_start) is not int or self.tax_year_start < 1900:
            raise Sa108ReportingError('Invalid policy tax-year start')
        expected_start = date(self.tax_year_start, 4, 6)
        expected_end = date(self.tax_year_start + 1, 4, 5)
        if self.period_start != expected_start or self.period_end != expected_end:
            raise Sa108ReportingError('Policy period does not match its tax year')
        _nonempty(self.form_name, 'Form name')
        for value, name in (
                (self.disposal_value_filing_threshold, 'Filing threshold'),
                (self.annual_exempt_amount_individual, 'Individual annual exempt amount'),
                (self.annual_exempt_amount_most_trustees, 'Trust annual exempt amount')):
            _exact_amount(value, name, nonnegative=True)
        if (not isinstance(self.sections, tuple) or
                {section.category for section in self.sections} != set(SA108_CATEGORIES) or
                len(self.sections) != len(SA108_CATEGORIES)):
            raise Sa108ReportingError('Policy must define each supported SA108 category once')
        if type(self.fig_regime_available) is not bool:
            raise Sa108ReportingError('FIG availability must be boolean')
        fig_boxes = tuple(section.fig_claim_box for section in self.sections)
        if self.fig_regime_available != all(fig_boxes):
            raise Sa108ReportingError('FIG policy and category boxes disagree')
        if (self.rate_change_review_from is None) != (
                self.rate_change_adjustment_box is None):
            raise Sa108ReportingError('Rate-change date and adjustment box must be supplied together')
        if self.brought_forward_loss_boxes:
            if len(self.brought_forward_loss_boxes) != 2 or len(set(self.brought_forward_loss_boxes)) != 2:
                raise Sa108ReportingError('Specify distinct brought-forward loss boxes')
            for box in self.brought_forward_loss_boxes:
                _nonempty(box, 'Brought-forward loss box')
        if (self.rate_change_review_from is not None and
                not self.period_start <= self.rate_change_review_from <= self.period_end):
            raise Sa108ReportingError('Rate-change review date is outside the tax year')

    def section(self, category):
        """Return one category definition without performing aggregation."""
        for section in self.sections:
            if section.category == category:
                return section
        raise Sa108ReportingError('Unsupported SA108 category')


def _bundled_sa108(year):
    revision, reporting = bundled_policy('reporting', year)
    return sa108_from_definition(revision, reporting)


def sa108_from_definition(identity, reporting):
    year_fields = sa108_edition(identity.tax_year_start)
    raw_policy = reporting.get('sa108')
    require_fields(raw_policy, (item.name for item in fields(Sa108TaxYearPolicy)
                                if item.name not in year_fields), 'SA108 policy')
    values = dict(raw_policy, **year_fields)
    for key in ('period_start', 'period_end', 'rate_change_review_from'):
        if key == 'rate_change_review_from' and values[key] is None:
            continue
        raw = values[key]
        if not isinstance(raw, str) or not re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}', raw):
            raise Sa108ReportingError('Invalid SA108 policy date')
        values[key] = date.fromisoformat(raw)
    for key in ('disposal_value_filing_threshold', 'annual_exempt_amount_individual',
                'annual_exempt_amount_most_trustees'):
        raw = values[key]
        if not isinstance(raw, str) or not re.fullmatch(r'[0-9]+(?:\.[0-9]+)?', raw):
            raise Sa108ReportingError('SA108 policy amounts require exact decimal strings')
        values[key] = Decimal(raw)
    if not isinstance(values['sections'], list):
        raise Sa108ReportingError('Invalid SA108 policy sections')
    for section in values['sections']:
        require_fields(section, (item.name for item in fields(Sa108SectionPolicy)), 'SA108 section')
    values['sections'] = tuple(Sa108SectionPolicy(**section) for section in values['sections'])
    values['brought_forward_loss_boxes'] = string_list(
        values['brought_forward_loss_boxes'], 'SA108 loss boxes', count=2)
    if any(not re.fullmatch(r'CG[0-9]+ [0-9]+(?:\.[0-9]+)?', box)
           for box in values['brought_forward_loss_boxes']):
        raise Sa108ReportingError('Invalid SA108 loss box reference')
    policy = Sa108TaxYearPolicy(**values)
    boxes = [box for section in policy.sections for box in (
        section.count_box, section.proceeds_box, section.allowable_costs_box,
        section.gains_box, section.losses_box, section.fig_claim_box) if box is not None]
    boxes.extend(box.split(' ')[-1] for box in policy.brought_forward_loss_boxes)
    if policy.rate_change_adjustment_box is not None:
        boxes.append(policy.rate_change_adjustment_box)
    if (len(boxes) != len(set(boxes))
            or any(not re.fullmatch(r'[0-9]+(?:\.[0-9]+)?', box) for box in boxes)):
        raise Sa108ReportingError('Invalid or duplicate SA108 box')
    return policy


SA108_POLICIES = tuple(load_bundled_policies('reporting', _bundled_sa108).values())
SA108_2024_25 = next((policy for policy in SA108_POLICIES if policy.tax_year_start == 2024), None)
SA108_2025_26 = next((policy for policy in SA108_POLICIES if policy.tax_year_start == 2025), None)


def validate_calculation_year(tax_year_start):
    """Retain the existing share engine's year bounds, independently of forms."""
    if type(tax_year_start) is not int or not 2008 <= tax_year_start <= 9998:
        raise ValueError('Calculation tax-year start must be an integer from 2008 to 9998')


def has_sa108_policy(tax_year_start):
    try:
        sa108_policy(tax_year_start)
    except Sa108ReportingError:
        return False
    return True


def sa108_policy(tax_year_start):
    """Select a reviewed policy; unsupported years fail closed."""
    from .annual_return_policy import resolve_return_policy
    try:
        capital = resolve_return_policy(tax_year_start).capital
    except (OSError, ValueError) as error:
        raise Sa108ReportingError('No reviewed SA108 policy for tax year') from error
    return next((policy for policy in SA108_POLICIES if policy == capital), capital)
