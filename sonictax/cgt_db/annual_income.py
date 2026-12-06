"""Calculation-neutral annual investment-income aggregation."""
from dataclasses import dataclass
from datetime import date
from decimal import Context, Decimal, localcontext
from typing import Optional, Tuple

from cgt_matching.models import SourceRef
from cgt_matching.treasury_bills import TreasuryBillRedemption

from .cash_completeness import (CALCULATED, EXCLUDED as CASH_EXCLUDED,
    UNRESOLVED as CASH_UNRESOLVED, AnnualCashCompletenessManifest)
from .cash_ledger import DISTRIBUTION_TYPES
from .ftcr_review import (QUALIFYING, FtcrReviewItem)
from .hs263 import Hs263Schedule
from .income_fx import IncomeFxConversion
from .income_reconciliation import DistributionReconciliation
from .income_reporting import (FOREIGN_WITHHOLDING, TAXABLE_DIVIDEND,
    UK_PID_TAX, UK_REIT_PID, IncomeReportingDecision)
from .interest import (AnnualInterestResult, InterestFact,
    ORDINARY_INTEREST, SECURITIES_LENDING_INTEREST)


UK_INTEREST = 'uk_interest'
FOREIGN_INTEREST = 'foreign_interest'
FOREIGN_MISCELLANEOUS = 'foreign_miscellaneous_income'
UNRESOLVED_INTEREST = 'unresolved'
INTEREST_REPORTING_CATEGORIES = (
    UK_INTEREST, FOREIGN_INTEREST, FOREIGN_MISCELLANEOUS, UNRESOLVED_INTEREST)
FTCR_UNAPPROVED = 'unapproved'
FTCR_APPROVED = 'approved'
FTCR_NOT_CLAIMED = 'not_claimed'
FTCR_CLAIM_STATUSES = (FTCR_UNAPPROVED, FTCR_APPROVED, FTCR_NOT_CLAIMED)
ZERO = Decimal(0)


class AnnualIncomeError(ValueError):
    pass


@dataclass(frozen=True)
class InterestReportingDecision:
    source: SourceRef
    tax_year_start: int
    country_code: str
    country_name: str
    reporting_category: str
    decision_reference: str
    reviewed: bool
    account_id: str = ''
    event_date: Optional[date] = None
    original_description: str = ''
    calculated_category: str = ''
    evidence: str = ''
    qualification: str = ''
    approval_provenance: str = ''
    reporting_mapping_complete: bool = True


@dataclass(frozen=True)
class FtcrClaimDecision:
    tax_year_start: int
    status: str
    claimed_amount_gbp: Optional[Decimal]
    calculation_view: str
    decision_reference: str
    reviewed: bool


@dataclass(frozen=True)
class AnnualIncomeSourceFact:
    source: SourceRef
    account_id: str
    action_group_id: str
    broker_type: str
    uk_category: str
    country_code: str
    country_name: str
    source_currency: str
    source_amount: Decimal
    exact_gbp: Decimal
    fx_provenance: str
    decision_reference: str
    payment_in_lieu: bool


@dataclass(frozen=True)
class AnnualInterestReportingFact:
    source: SourceRef
    calculated_category: str
    exact_gbp: Decimal
    country_code: str
    country_name: str
    reporting_category: str
    decision_reference: str
    classification_complete: bool
    evidence: str = ''
    qualification: str = ''
    approval_provenance: str = ''
    reporting_mapping_complete: bool = True


@dataclass(frozen=True)
class CountryIncomeSubtotal:
    country_code: str
    country_name: str
    taxable_dividends_gbp: Decimal
    payment_in_lieu_gbp: Decimal
    ordinary_interest_gbp: Decimal
    securities_lending_interest_gbp: Decimal
    gross_foreign_income_gbp: Decimal
    net_foreign_withholding_gbp: Decimal
    treaty_limited_candidate_gbp: Decimal
    hs263_permitted_credit_gbp: Decimal
    distribution_sources: Tuple[SourceRef, ...]
    interest_sources: Tuple[SourceRef, ...]
    ftcr_item_ids: Tuple[str, ...]
    dds_profit_gbp: Decimal = Decimal(0)

    @property
    def foreign_savings_income_gbp(self):
        return _sum((self.ordinary_interest_gbp, self.dds_profit_gbp)) if self.country_code != 'GB' else Decimal(0)


@dataclass(frozen=True)
class AnnualIncomeIssue:
    scope: str
    reason: str
    sources: Tuple[SourceRef, ...]
    blocking: bool


@dataclass(frozen=True)
class AnnualInvestmentIncomeResult:
    tax_year_start: int
    evidence_cutoff: date
    source_facts: Tuple[AnnualIncomeSourceFact, ...]
    interest_facts: Tuple[AnnualInterestReportingFact, ...]
    distribution_reconciliations: Tuple[DistributionReconciliation, ...]
    ftcr_items: Tuple[FtcrReviewItem, ...]
    hs263_schedule: Optional[Hs263Schedule]
    interest_result: AnnualInterestResult
    cash_manifest: AnnualCashCompletenessManifest
    country_subtotals: Tuple[CountryIncomeSubtotal, ...]
    uk_taxable_dividends_gbp: Decimal
    foreign_taxable_dividends_gbp: Decimal
    payment_in_lieu_gbp: Decimal
    pid_net_cash_gbp: Decimal
    pid_tax_gbp: Decimal
    pid_gross_gbp: Decimal
    ordinary_interest_gbp: Decimal
    securities_lending_interest_gbp: Decimal
    taxable_interest_gbp: Decimal
    gross_foreign_income_gbp: Decimal
    net_foreign_withholding_gbp: Decimal
    treaty_limited_candidate_gbp: Decimal
    hs263_permitted_credit_gbp: Optional[Decimal]
    hs263_calculation_view: str
    ftcr_claim_status: str
    ftcr_claimed_amount_gbp: Optional[Decimal]
    cash_event_count: int
    cash_calculated_count: int
    cash_excluded_count: int
    cash_unresolved_count: int
    issues: Tuple[AnnualIncomeIssue, ...]
    calculation_complete: bool
    classification_complete: bool
    cash_coverage_complete: bool
    ftcr_claim_resolved: bool
    reportable: bool
    treasury_bill_redemptions: Tuple[TreasuryBillRedemption, ...] = ()

    @property
    def dds_profit_gbp(self):
        return _sum(row.taxable_profit_gbp for row in self.treasury_bill_redemptions)

    @property
    def foreign_savings_income_gbp(self):
        return _sum(row.foreign_savings_income_gbp for row in self.country_subtotals)


def _sum(values):
    with localcontext(Context(prec=200)):
        return sum(values, ZERO)


def _tax_year_end(tax_year_start):
    if type(tax_year_start) is not int or tax_year_start < 1900:
        raise AnnualIncomeError('Tax year start must be an explicit year')
    return date(tax_year_start + 1, 4, 5)


def _unique(items, key, label):
    result = {}
    for item in items:
        identity = key(item)
        if identity in result:
            raise AnnualIncomeError('Duplicate {}'.format(label))
        result[identity] = item
    return result


def _claim(decision, tax_year_start, schedule):
    if decision is None:
        return FtcrClaimDecision(tax_year_start, FTCR_UNAPPROVED, None,
            schedule.calculation_view if schedule is not None else '',
            'No reviewed FTCR claim decision supplied', False)
    if (not isinstance(decision, FtcrClaimDecision) or
            decision.tax_year_start != tax_year_start or
            decision.status not in FTCR_CLAIM_STATUSES or
            not isinstance(decision.decision_reference, str) or
            not decision.decision_reference.strip()):
        raise AnnualIncomeError('FTCR claim decision is invalid')
    amount = decision.claimed_amount_gbp
    if amount is not None and (not isinstance(amount, Decimal) or
                               not amount.is_finite() or amount < ZERO):
        raise AnnualIncomeError('FTCR claimed amount must be a non-negative Decimal')
    if decision.status == FTCR_APPROVED:
        if (decision.reviewed is not True or schedule is None or amount is None or
                decision.calculation_view != schedule.calculation_view or
                amount > schedule.permitted_credit_gbp):
            raise AnnualIncomeError('Approved FTCR claim must match a reviewed HS263 view')
    elif decision.status == FTCR_NOT_CLAIMED:
        if decision.reviewed is not True or amount not in (None, ZERO):
            raise AnnualIncomeError('A reviewed not-claimed decision cannot claim relief')
    elif amount is not None:
        raise AnnualIncomeError('An unapproved FTCR claim cannot contain a claimed amount')
    return decision


def aggregate_annual_investment_income(tax_year_start, evidence_cutoff,
        conversions, income_decisions, reconciliations, ftcr_items,
        interest_result, cash_manifest, interest_reporting_decisions=(),
        hs263_schedule=None, ftcr_claim_decision=None, *, noncash_distributions=(),
        treasury_bill_redemptions=(), treasury_bill_issues=(), noncash_interest=()):
    """Join completed income facts without rerunning their calculations."""
    year_end = _tax_year_end(tax_year_start)
    year_start = date(tax_year_start, 4, 6)
    if type(evidence_cutoff) is not date or evidence_cutoff < year_end:
        raise AnnualIncomeError('Evidence cutoff must include the complete tax year')
    if (not isinstance(interest_result, AnnualInterestResult) or
            interest_result.tax_year_start != tax_year_start or
            interest_result.evidence_cutoff != evidence_cutoff):
        raise AnnualIncomeError('Interest result tax year or cutoff is inconsistent')
    if (not isinstance(cash_manifest, AnnualCashCompletenessManifest) or
            cash_manifest.tax_year_start != tax_year_start or
            cash_manifest.evidence_cutoff != evidence_cutoff):
        raise AnnualIncomeError('Cash manifest tax year or cutoff is inconsistent')

    conversions = tuple(conversions)
    income_decisions = tuple(income_decisions)
    reconciliations = tuple(reconciliations)
    ftcr_items = tuple(ftcr_items)
    bills = tuple(treasury_bill_redemptions)
    for bill in bills:
        if (not isinstance(bill, TreasuryBillRedemption) or not year_start <= bill.maturity_date <= year_end
                or not bill.taxable_profit_gbp.is_finite() or bill.taxable_profit_gbp < 0):
            raise AnnualIncomeError('Treasury bill result is invalid or belongs to another tax year')
    bill_sources = tuple(ref for bill in bills for ref in bill.source_refs)
    if len(set(bill_sources)) != len(bill_sources):
        raise AnnualIncomeError('Treasury bill source appears in multiple results')
    dds_profit = _sum(bill.taxable_profit_gbp for bill in bills)
    conversion_map = _unique(conversions, lambda item: item.source,
                             'income conversion source')
    decision_map = _unique(income_decisions, lambda item: item.source,
                           'income decision source')
    if (any(not isinstance(item, IncomeFxConversion) for item in conversions) or
            any(not isinstance(item, IncomeReportingDecision)
                for item in income_decisions)):
        raise AnnualIncomeError('Income conversions and decisions are invalid')
    if set(conversion_map) != set(decision_map):
        raise AnnualIncomeError('Every converted income source needs one reviewed decision')

    period = '{}/{}'.format(tax_year_start, str(tax_year_start + 1)[-2:])
    for decision in income_decisions:
        if (decision.reviewed is not True or decision.uk_period != period or
                not decision.classification.strip() or
                not decision.decision_reference.strip()):
            raise AnnualIncomeError('Income decision is not reviewed for this tax year')

    group_map = _unique(reconciliations,
        lambda item: (item.account_id, item.action_id, item.conid, item.currency),
        'distribution reconciliation group')
    if any(not isinstance(item, DistributionReconciliation)
           for item in reconciliations):
        raise AnnualIncomeError('Distribution reconciliation input is invalid')
    ftcr_map = _unique(ftcr_items, lambda item: item.item_id, 'FTCR item')
    if any(not isinstance(item, FtcrReviewItem) for item in ftcr_items):
        raise AnnualIncomeError('FTCR item input is invalid')
    if set(ftcr_map) != {'{}|{}|{}|{}'.format(*key) for key in group_map}:
        raise AnnualIncomeError('Every reconciliation group needs one matching FTCR item')

    source_groups = {}
    withholding_roles = {}
    for key, group in group_map.items():
        item_id = '{}|{}|{}|{}'.format(*key)
        item = ftcr_map[item_id]
        expected_distributions = tuple(leg.source for leg in group.distributions)
        expected_withholding = tuple(leg.source for leg in group.withholding)
        if (item.distribution_sources != expected_distributions or
                item.withholding_sources != expected_withholding or
                item.withholding_roles != tuple(leg.role for leg in group.withholding)):
            raise AnnualIncomeError('FTCR item source or correction-chain identity disagrees')
        for leg in group.distributions:
            source = leg.source
            conversion = conversion_map.get(source)
            if (conversion is None or conversion.broker_type != leg.broker_type or
                    conversion.source_currency != group.currency or
                    conversion.source_amount != leg.amount or
                    conversion.exact_gbp != leg.exact_gbp):
                raise AnnualIncomeError(
                    'Distribution conversion disagrees with its reconciled source fact')
            if source in source_groups:
                raise AnnualIncomeError('Distribution source belongs to multiple groups')
            source_groups[source] = item
        for leg in group.withholding:
            conversion = conversion_map.get(leg.source)
            if (conversion is None or
                    conversion.broker_type != 'Withholding Tax' or
                    conversion.source_currency != group.currency or
                    conversion.source_amount != leg.amount or
                    conversion.exact_gbp != leg.exact_gbp):
                raise AnnualIncomeError(
                    'Withholding conversion disagrees with its reconciled source fact')
            if leg.source in withholding_roles:
                raise AnnualIncomeError('Withholding source belongs to multiple groups')
            withholding_roles[leg.source] = (item, leg.role)

    distribution_sources = {source for source, conversion in conversion_map.items()
                            if conversion.broker_type in DISTRIBUTION_TYPES}
    withholding_sources = {source for source, conversion in conversion_map.items()
                           if conversion.broker_type == 'Withholding Tax'}
    if distribution_sources != set(source_groups):
        raise AnnualIncomeError('Distribution source population does not match action groups')
    if withholding_sources != set(withholding_roles):
        raise AnnualIncomeError('Withholding source population does not match correction groups')

    source_facts = []
    pid_net = pid_tax = ZERO
    for source in sorted(distribution_sources):
        conversion, decision, item = (conversion_map[source],
                                      decision_map[source], source_groups[source])
        if decision.category not in (TAXABLE_DIVIDEND, UK_REIT_PID):
            raise AnnualIncomeError('Distribution decision has a withholding category')
        if decision.category == UK_REIT_PID and item.country_code != 'GB':
            raise AnnualIncomeError('UK PID country attribution must be GB')
        category = decision.category
        if category == UK_REIT_PID:
            pid_net += conversion.exact_gbp
        source_amount = conversion.source_amount
        source_facts.append(AnnualIncomeSourceFact(source, item.account_id,
            item.item_id, conversion.broker_type, category, item.country_code,
            item.country_name, conversion.source_currency, source_amount,
            conversion.exact_gbp, conversion.rate_provenance,
            decision.decision_reference,
            conversion.broker_type == 'Payment In Lieu Of Dividends'))
    for source in sorted(withholding_sources):
        conversion, decision = conversion_map[source], decision_map[source]
        if decision.category not in (FOREIGN_WITHHOLDING, UK_PID_TAX):
            raise AnnualIncomeError('Withholding decision has a distribution category')
        if decision.category == UK_PID_TAX:
            if conversion.exact_gbp > ZERO:
                raise AnnualIncomeError('UK PID tax must be a charge or zero')
            pid_tax -= conversion.exact_gbp

    interest_decision_map = _unique(tuple(interest_reporting_decisions),
        lambda item: item.source, 'interest reporting decision')
    taxable_interest_sources = {item.source for item in interest_result.taxable_facts}
    if not set(interest_decision_map).issubset(taxable_interest_sources):
        raise AnnualIncomeError('Interest reporting decision references an unused source')
    issues = []
    interest_facts = []
    for fact in interest_result.taxable_facts:
        decision = interest_decision_map.get(fact.source)
        complete = bool(isinstance(decision, InterestReportingDecision) and
            decision.reviewed is True and
            decision.tax_year_start == tax_year_start and
            decision.reporting_category in INTEREST_REPORTING_CATEGORIES and
            decision.reporting_category != UNRESOLVED_INTEREST and
            decision.country_code.strip() and decision.country_name.strip() and
            decision.decision_reference.strip() and
            decision.account_id == fact.account_id and
            decision.event_date == fact.event_date and
            decision.calculated_category == fact.category and
            decision.original_description.strip() and
            decision.evidence.strip() and decision.qualification.strip() and
            decision.approval_provenance.strip() and
            ((decision.reporting_category == UK_INTEREST and
              decision.country_code == 'GB') or
             (decision.reporting_category in (FOREIGN_INTEREST, FOREIGN_MISCELLANEOUS) and
              decision.country_code != 'GB')))
        if not complete:
            issues.append(AnnualIncomeIssue('interest_classification',
                'Interest country or reporting category remains unresolved',
                (fact.source,), True))
        elif decision.reporting_mapping_complete is not True:
            issues.append(AnnualIncomeIssue('interest_reporting_mapping',
                'Final Self Assessment reporting box remains unresolved',
                (fact.source,), True))
        interest_facts.append(AnnualInterestReportingFact(fact.source,
            fact.category, fact.exact_gbp,
            decision.country_code if complete else '',
            decision.country_name if complete else '',
            decision.reporting_category if complete else UNRESOLVED_INTEREST,
            decision.decision_reference if complete else '', complete,
            decision.evidence if complete else '',
            decision.qualification if complete else '',
            decision.approval_provenance if complete else '',
            decision.reporting_mapping_complete if complete else False))

    if hs263_schedule is not None:
        if (not isinstance(hs263_schedule, Hs263Schedule) or
                hs263_schedule.tax_year != period):
            raise AnnualIncomeError('HS263 schedule tax year is inconsistent')
        qualifying = {item.item_id for item in ftcr_items
                      if item.status == QUALIFYING}
        row_map = _unique(hs263_schedule.rows, lambda item: item.item_id,
                          'HS263 item identity')
        if set(row_map) != qualifying:
            raise AnnualIncomeError('HS263 rows must match qualifying FTCR items exactly')
        if hs263_schedule.treaty_limited_candidate_gbp != _sum(
                item.qualifying_candidate_gbp for item in ftcr_items):
            raise AnnualIncomeError('HS263 candidate total disagrees with FTCR items')
    else:
        row_map = {}
    claim = _claim(ftcr_claim_decision, tax_year_start, hs263_schedule)

    manifest_map = _unique(cash_manifest.facts, lambda item: item.source,
                           'cash-manifest source')
    in_year_income = {source for source, conversion in conversion_map.items()
        if year_start <= conversion.event_date <= year_end}
    noncash_map=_unique(noncash_distributions,lambda f:f.source,'noncash distribution source')
    calculated_map={f.source:f for f in source_facts}
    if any(not isinstance(f,AnnualIncomeSourceFact) or f.uk_category!='taxable_dividend' or
            f.broker_type!='Dividends' or f.source not in in_year_income or
            calculated_map.get(f.source)!=f or f.source in manifest_map for f in noncash_distributions):
        raise AnnualIncomeError('Noncash distribution must match its reconciled valued income fact and remain outside broker cash coverage')
    from .cash_ledger import FundIncomeEvent
    taxable_by_source = {f.source: f for f in interest_result.taxable_facts}
    noncash_interest_refs = set()
    for event in noncash_interest:
        fact = taxable_by_source.get(event.source)
        if (not isinstance(event, FundIncomeEvent) or event.period_id <= 0 or
                event.source != SourceRef(str(-event.period_id), str(-event.period_id)) or
                event.source in manifest_map or event.source in noncash_interest_refs or
                not fact or fact.event_date != event.event_date or fact.account_id != event.account_id or
                event.currency != 'GBP' or fact.exact_gbp != event.amount):
            raise AnnualIncomeError('Fund interest must match the valued noncash reporting period')
        noncash_interest_refs.add(event.source)
    expected_calculated = (in_year_income-set(noncash_map)) | (taxable_interest_sources - noncash_interest_refs)
    manifest_calculated = {source for source, item in manifest_map.items()
                           if item.status == CALCULATED}
    if expected_calculated != manifest_calculated:
        raise AnnualIncomeError('Calculated cash-manifest sources do not match income facts')
    for fact in interest_result.exclusions:
        item = manifest_map.get(fact.source)
        if item is None or item.status != CASH_EXCLUDED:
            raise AnnualIncomeError('Interest exclusion is not preserved by cash completeness')
    for source, (_item, role) in withholding_roles.items():
        conversion = conversion_map[source]
        if source not in manifest_map and not (conversion.event_date > year_end and
                role in ('reversal', 'replacement_charge', 'zero_correction')):
            raise AnnualIncomeError('Outside-year withholding is not an explicit correction leg')
    for item in cash_manifest.facts:
        if item.status == CASH_UNRESOLVED:
            issues.append(AnnualIncomeIssue('cash_tax_treatment', item.reason,
                (item.source,), True))

    source_facts = tuple(sorted(source_facts,
        key=lambda item: (item.country_code, item.action_group_id, item.source)))
    interest_facts = tuple(sorted(interest_facts, key=lambda item: item.source))
    countries = sorted(({'US'} if bills else set()) | {item.country_code for item in source_facts} |
                       {item.country_code for item in interest_facts
                        if item.classification_complete})
    country_subtotals = []
    for code in countries:
        distributions = tuple(item for item in source_facts
                              if item.country_code == code)
        interests = tuple(item for item in interest_facts
                          if item.country_code == code)
        country_items = tuple(item for item in ftcr_items
                              if item.country_code == code)
        names = ({item.country_name for item in distributions} |
                 {item.country_name for item in interests} |
                 {item.country_name for item in country_items})
        if not names and code == 'US' and bills:
            names = {'United States'}
        if len(names) != 1:
            raise AnnualIncomeError('Country name evidence is inconsistent')
        country_subtotals.append(CountryIncomeSubtotal(code, next(iter(names)),
            _sum(item.exact_gbp for item in distributions
                 if item.uk_category == TAXABLE_DIVIDEND),
            _sum(item.exact_gbp for item in distributions
                 if item.payment_in_lieu),
            _sum(item.exact_gbp for item in interests
                 if item.calculated_category == ORDINARY_INTEREST),
            _sum(item.exact_gbp for item in interests
                 if item.calculated_category == SECURITIES_LENDING_INTEREST),
            _sum(item.gross_income_gbp for item in country_items
                 if item.country_code != 'GB') + (dds_profit if code == 'US' else Decimal(0)),
            _sum(item.net_foreign_tax_gbp for item in country_items
                 if item.country_code != 'GB'),
            _sum(item.qualifying_candidate_gbp for item in country_items),
            _sum(row_map[item.item_id].permitted_credit_gbp
                 for item in country_items if item.item_id in row_map),
            tuple(item.source for item in distributions),
            tuple(item.source for item in interests),
            tuple(sorted(item.item_id for item in country_items)),
            dds_profit if code == 'US' else Decimal(0)))

    uk_dividends = _sum(item.exact_gbp for item in source_facts
        if item.uk_category == TAXABLE_DIVIDEND and item.country_code == 'GB')
    foreign_dividends = _sum(item.exact_gbp for item in source_facts
        if item.uk_category == TAXABLE_DIVIDEND and item.country_code != 'GB')
    payment_in_lieu = _sum(item.exact_gbp for item in source_facts
                           if item.payment_in_lieu)
    issues.extend(AnnualIncomeIssue('treasury_bill_dds', q.message, q.source_refs, True)
                  for q in treasury_bill_issues)
    issues = tuple(sorted(issues,
        key=lambda item: (item.scope, item.sources, item.reason)))
    calculation_complete = not treasury_bill_issues
    classification_complete = not any(item.blocking for item in issues)
    cash_complete = cash_manifest.coverage_complete
    claim_resolved = claim.status in (FTCR_APPROVED, FTCR_NOT_CLAIMED)
    ordered_reconciliations = tuple(sorted(reconciliations, key=lambda item:
        (item.account_id, item.action_id, item.conid, item.currency)))
    ordered_ftcr = tuple(sorted(ftcr_items, key=lambda item: item.item_id))
    return AnnualInvestmentIncomeResult(tax_year_start, evidence_cutoff,
        source_facts, interest_facts, ordered_reconciliations, ordered_ftcr,
        hs263_schedule, interest_result, cash_manifest,
        tuple(country_subtotals), uk_dividends,
        foreign_dividends, payment_in_lieu, pid_net, pid_tax,
        pid_net + pid_tax, interest_result.ordinary_interest_gbp,
        interest_result.securities_lending_interest_gbp,
        interest_result.taxable_interest_gbp,
        _sum(item.gross_income_gbp for item in ftcr_items
             if item.country_code != 'GB') + dds_profit,
        _sum(item.net_foreign_tax_gbp for item in ftcr_items
             if item.country_code != 'GB'),
        _sum(item.qualifying_candidate_gbp for item in ftcr_items),
        hs263_schedule.permitted_credit_gbp if hs263_schedule else None,
        hs263_schedule.calculation_view if hs263_schedule else '',
        claim.status, claim.claimed_amount_gbp, len(cash_manifest.facts),
        cash_manifest.calculated_count, cash_manifest.excluded_count,
        cash_manifest.unresolved_count, issues, calculation_complete,
        classification_complete, cash_complete, claim_resolved,
        calculation_complete and classification_complete and cash_complete and
        claim_resolved, bills)
