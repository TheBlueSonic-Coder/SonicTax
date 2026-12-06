"""Read-only adaptation of calculated ordinary-share disposals for SA108."""
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Tuple

from .database import TaxYearCalculation
from .models import Disposal, Match, PoolKey, SourceRef
from .sa108_reporting import (
    CAPITAL, EXCLUDED, LISTED_SHARES, NON_REPORTING_FUND,
    NOT_OFFSHORE_FUND, OFFSHORE_INCOME_GAIN, OFFSHORE_STATUS_UNRESOLVED,
    REPORTING_FUND, UNLISTED_SHARES, UNRESOLVED,
    ReportingClassification, ReportingCompleteness,
    ReportingCompletenessIssue, ReportingDisposal, ReportingExclusion,
    Sa108ReportingError, validate_calculation_year)


@dataclass(frozen=True)
class ShareReportingResult:
    tax_year_start: int
    disposals: Tuple[ReportingDisposal, ...]
    completeness: ReportingCompleteness
    exclusions: Tuple[ReportingExclusion, ...] = ()


def _component(value):
    if not isinstance(value, str) or not value:
        raise Sa108ReportingError('Share pool identity is incomplete')
    return str(len(value)) + ':' + value


def share_instrument_id(key):
    """Stable owner/capacity/company/class identity used by review decisions."""
    if not isinstance(key, PoolKey):
        raise Sa108ReportingError('Share instrument requires a pool key')
    return 'share|' + '|'.join(_component(value) for value in (
        key.owner_id, key.capacity, key.company_id, key.share_class))


def _disposal_id(key, trade_date):
    if type(trade_date) is not date:
        raise Sa108ReportingError('Share disposal date must be a date')
    return share_instrument_id(key) + '|day:' + trade_date.isoformat()


def _classification(disposal, decisions):
    instrument_id = share_instrument_id(disposal.key)
    candidates = [item for item in decisions
                  if item.instrument_id == instrument_id and
                  item.effective_from <= disposal.trade_date and
                  (item.effective_to is None or
                   disposal.trade_date <= item.effective_to)]
    if len(candidates) > 1:
        raise Sa108ReportingError(
            'Share disposal requires exactly one effective reviewed classification')
    if not candidates:
        return None
    decision = candidates[0]
    return decision


def _route(disposal, decision):
    """Validate one reviewed outcome without inferring it from instrument labels."""
    if decision is None or decision.tax_treatment == UNRESOLVED or (
            decision.offshore_fund_status == OFFSHORE_STATUS_UNRESOLVED):
        return 'unresolved'
    if decision.tax_treatment == CAPITAL:
        if decision.sa108_category not in (LISTED_SHARES, UNLISTED_SHARES):
            raise Sa108ReportingError('Capital share classification lacks SA108 category')
        if decision.offshore_fund_status in (NOT_OFFSHORE_FUND, REPORTING_FUND):
            return 'sa108'
        if (decision.offshore_fund_status == NON_REPORTING_FUND and
                disposal.gain < 0):
            return 'sa108'
        raise Sa108ReportingError(
            'Non-reporting-fund capital treatment requires an explicit loss outcome')
    if decision.tax_treatment == OFFSHORE_INCOME_GAIN:
        if (decision.offshore_fund_status != NON_REPORTING_FUND or
                decision.sa108_category is not None or disposal.gain <= 0):
            raise Sa108ReportingError('Invalid offshore-income-gain classification')
        return 'exclude'
    if decision.tax_treatment == EXCLUDED:
        if decision.sa108_category is not None:
            raise Sa108ReportingError('Excluded disposal cannot select an SA108 category')
        return 'exclude'
    raise Sa108ReportingError('Unsupported share reporting classification')


def _unique_refs(refs, name, allow_empty=False):
    if (not isinstance(refs, tuple) or (not allow_empty and not refs) or
            any(not isinstance(item, SourceRef) for item in refs)):
        raise Sa108ReportingError(name + ' must be a source-reference tuple')
    if len(set(refs)) != len(refs):
        raise Sa108ReportingError(name + ' contains duplicate source references')


def _amount(value, name, positive=False):
    if not isinstance(value, Decimal) or not value.is_finite():
        raise Sa108ReportingError(name + ' must be a finite Decimal')
    if (positive and value <= 0) or (not positive and value < 0):
        raise Sa108ReportingError(name + ' has an invalid sign')


def _validate_match(item):
    if not isinstance(item, Match):
        raise Sa108ReportingError('Disposal has an invalid matching allocation')
    _amount(item.quantity, 'Match quantity', positive=True)
    _amount(item.cost, 'Match cost')
    _unique_refs(item.source_refs, 'Match provenance', allow_empty=True)
    if not item.source_refs and not item.opening_provenance:
        raise Sa108ReportingError('Match lacks source or reviewed opening provenance')
    if any(not isinstance(value, str) or not value.strip()
           for value in item.opening_provenance):
        raise Sa108ReportingError('Match has invalid opening provenance')


def _validate_disposal(disposal):
    if not isinstance(disposal, Disposal):
        raise Sa108ReportingError('Tax-year result contains an invalid disposal')
    _unique_refs(disposal.source_refs, 'Disposal provenance')
    _amount(disposal.quantity, 'Disposal quantity', positive=True)
    _amount(disposal.gross_proceeds, 'Gross proceeds')
    _amount(disposal.disposal_fees, 'Disposal fees')
    _amount(disposal.allowable_cost, 'Allowable acquisition cost')
    if not isinstance(disposal.gain, Decimal) or not disposal.gain.is_finite():
        raise Sa108ReportingError('Gain must be a finite Decimal')
    if not isinstance(disposal.matches, tuple) or not disposal.matches:
        raise Sa108ReportingError('Disposal requires matching allocations')
    for item in disposal.matches:
        _validate_match(item)
    if sum((item.quantity for item in disposal.matches), Decimal(0)) != disposal.quantity:
        raise Sa108ReportingError('Matching quantities do not reconcile')
    if sum((item.cost for item in disposal.matches), Decimal(0)) != disposal.allowable_cost:
        raise Sa108ReportingError('Matching costs do not reconcile')
    if disposal.gain != (disposal.gross_proceeds - disposal.disposal_fees -
                         disposal.allowable_cost):
        raise Sa108ReportingError('Share disposal gain does not reconcile')


def _source_audit(calculation, used_refs):
    database = calculation.database_result
    from .transfer_history import TransferAcquisitionAudit, TransferPoolOpeningAudit
    reviewed = set()
    for audit in database.transfer_acquisition_audit:
        if isinstance(audit, TransferPoolOpeningAudit):
            if (not audit.transfer_occurrences or not audit.provenance.strip() or
                    any(digest not in database.statement_hashes or '/Transfers/Transfer[' not in locator
                        for unused, digest, locator in audit.transfer_occurrences) or
                    not any(p.key == audit.opening.key and p.as_of == audit.opening.as_of and
                        p.cost == audit.opening.cost and p.provenance == audit.opening.provenance
                        for p in database.calculation.opening_positions)):
                raise Sa108ReportingError('Invalid reviewed transfer pool-opening provenance')
            continue
        if (not isinstance(audit, TransferAcquisitionAudit) or
                not audit.transaction.source.canonical_id.startswith('transfer-history:') or
                not audit.transfer_occurrences or not audit.provenance.strip() or
                audit.transaction.source in reviewed or
                any(digest not in database.statement_hashes or '/Transfers/Transfer[' not in locator
                    for unused, digest, locator in audit.transfer_occurrences) or
                (audit.transaction.source in used_refs and not any(t.source == audit.transaction.source and t.key == audit.transaction.key
                    and t.trade_date == audit.transaction.trade_date and t.side == 'buy'
                    and t.gross == audit.transaction.gross and t.fees == audit.transaction.fees
                    for t in database.calculation.inputs))):
            raise Sa108ReportingError('Invalid reviewed transfer acquisition provenance')
        reviewed.add(audit.transaction.source)
    # Original-acquisition reviews have their own source-version/occurrence audit;
    # they must never masquerade as canonical broker executions.
    used_refs = used_refs - reviewed
    selected = set(database.selected_versions)
    if len(selected) != len(database.selected_versions):
        raise Sa108ReportingError('Selected source versions contain duplicates')
    occurrences = {item.source for item in database.source_occurrences}
    decisions = {item.source for item in database.version_decisions}
    if len(decisions) != len(database.version_decisions):
        raise Sa108ReportingError('Source-version decisions contain duplicates')
    missing_selected = used_refs - selected
    missing_occurrences = used_refs - occurrences
    missing_decisions = used_refs - decisions
    if missing_selected or missing_occurrences or missing_decisions:
        raise Sa108ReportingError('Share reporting source/version provenance is incomplete')


def _validate_tax_year_slice(calculation):
    start = date(calculation.tax_year_start, 4, 6)
    end = date(calculation.tax_year_start + 1, 4, 5)
    grouped = calculation.database_result.calculation.disposals
    if not isinstance(grouped, tuple):
        raise Sa108ReportingError('Engine disposal output must be a tuple')
    expected = tuple(item for item in grouped
                     if start <= item.trade_date <= end)
    if calculation.disposals != expected:
        raise Sa108ReportingError(
            'Tax-year disposals are not the complete grouped engine slice')


def adapt_share_disposals(calculation, classifications, *, calculation_only=False):
    """Convert a tax-year share result without changing or regrouping it."""
    if not isinstance(calculation, TaxYearCalculation):
        raise Sa108ReportingError('Share adapter requires TaxYearCalculation')
    validate_calculation_year(calculation.tax_year_start)
    if (not isinstance(calculation.disposals, tuple) or
            not isinstance(classifications, tuple) or
            any(not isinstance(item, ReportingClassification)
                for item in classifications)):
        raise Sa108ReportingError('Invalid share reporting adapter inputs')
    _validate_tax_year_slice(calculation)

    facts, exclusions, identities, used_refs, classification_issues = (
        [], [], set(), set(), [])
    for disposal in calculation.disposals:
        _validate_disposal(disposal)
        identity = _disposal_id(disposal.key, disposal.trade_date)
        if identity in identities:
            raise Sa108ReportingError('Duplicate canonical share disposal identity')
        identities.add(identity)
        used_refs.update(disposal.source_refs)
        for match in disposal.matches:
            used_refs.update(match.source_refs)
        decision = _classification(disposal, classifications)
        route = _route(disposal, decision)
        if route == 'unresolved':
            reason = ('No effective reviewed disposal classification' if decision is None
                      else 'Reviewed disposal classification remains unresolved')
            classification_issues.append(ReportingCompletenessIssue(
                'share_classification', reason, disposal.source_refs, True))
            continue
        total_costs = disposal.disposal_fees + disposal.allowable_cost
        if route == 'sa108':
            event=next((r.kind for r in calculation.database_result.capital_event_reviews
                if r.kind=='dissolution' and r.source in disposal.source_refs and r.effective_date==disposal.trade_date),'sale')
            facts.append(ReportingDisposal(
                identity, calculation.tax_year_start, disposal.trade_date,
                'ordinary_share', decision.instrument_id, event,
                decision.sa108_category, identity, disposal.quantity,
                disposal.gross_proceeds, disposal.disposal_fees,
                disposal.allowable_cost, total_costs, disposal.gain,
                disposal.matches, disposal.source_refs, decision.evidence))
        else:
            exclusions.append(ReportingExclusion(
                identity, calculation.tax_year_start, disposal.trade_date,
                'ordinary_share', decision.instrument_id,
                decision.tax_treatment, decision.offshore_fund_status,
                disposal.quantity, disposal.gross_proceeds,
                disposal.disposal_fees, disposal.allowable_cost, total_costs,
                disposal.gain, disposal.matches, disposal.source_refs,
                decision.evidence))

    _source_audit(calculation, used_refs)
    calculation_issues = tuple(ReportingCompletenessIssue(
        'share_calculation', reason, (), True)
        for reason in calculation.database_result.unresolved_exceptions)
    policy_issues = (ReportingCompletenessIssue('reporting_policy',
        'Investment figures only: a provisional period cannot support annual filing outputs.',
        (), True),) if calculation_only else ()
    issues = calculation_issues + tuple(classification_issues) + policy_issues
    calculation_complete = not calculation_issues
    classification_complete = not classification_issues
    completeness = ReportingCompleteness(
        calculation_complete, classification_complete,
        calculation_complete and classification_complete and not calculation_only, issues)
    return ShareReportingResult(
        calculation.tax_year_start, tuple(facts), completeness,
        tuple(exclusions))
