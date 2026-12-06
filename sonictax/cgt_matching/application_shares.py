"""First application-to-annual-backend branch; no permanent output files."""
from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import date
from decimal import Context, localcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Tuple

from cgt_db.application import classification_at, investments
from .classification_inputs import merge_classification_issues
from .database import TaxYearCalculation, _day, _readonly_connection, _select_versions, calculate_from_database
from .models import SourceRef
from .preparation import decode_source_attributes
from .runner import RunnerError, _hash, run_calculation, save_reviewed_inputs
from .sa108_reporting import (NON_REPORTING_FUND, REPORTING_FUND, ReportingClassification,
    ReportingCompletenessIssue, validate_calculation_year)
from .share_reporting import ShareReportingResult, adapt_share_disposals, share_instrument_id


@dataclass(frozen=True)
class ApplicationShareResult:
    summary: dict
    calculation: TaxYearCalculation
    classifications: Tuple[ReportingClassification, ...]
    reporting: ShareReportingResult
    decision_uses: tuple
    partial_pool_requirements: tuple = ()
    partial_exclusions: tuple = ()
    disposals_awaiting_matching: int = 0


def _acquisition_history(calculation, disposal):
    matched_refs = {ref for match in disposal.matches for ref in match.source_refs}
    acquisitions = {tx.source: tx.trade_date for tx in calculation.database_result.calculation.inputs
                    if tx.source in matched_refs and tx.side == 'buy'}
    acquisition_days = set(acquisitions.values())
    unproved = (not acquisition_days or matched_refs != set(acquisitions)
        or any(value != 'Fund period cost allocated'
               for match in disposal.matches for value in match.opening_provenance))
    return acquisition_days, unproved


def _classifications(db, calculation, prepared_catalogue):
    from .application_confirmations import load_share_confirmations
    profile = load_share_confirmations(db)
    nil_reviews = profile.reporting_fund_nil_adjustments if profile is not None else {}
    catalogue = {SourceRef(str(tid), str(vid)): item
        for item in prepared_catalogue for tid, vid in item['sources']}
    classifications, issues, uses = [], [], []
    for disposal in calculation.disposals:
        first_use = len(uses)
        decisions = []
        for source in disposal.source_refs:
            item = catalogue.get(source)
            if item is None or item['asset_category'] != 'STK' or item['security_key'] is None:
                decisions.append(None)
                continue
            decision = classification_at(db, item['security_key'], disposal.trade_date, prepared_catalogue)
            decisions.append(decision)
            fund_candidate = item['fund_candidate'] or (decision or {}).get('offshore_fund_status') in (
                REPORTING_FUND, NON_REPORTING_FUND)
            if decision is not None or fund_candidate:
                audit = decision or {}
                uses.append(dict(source=source, tax_date=disposal.trade_date,
                    instrument_id=share_instrument_id(disposal.key),
                    security_key=item['security_key'], decision_id=audit.get('id'),
                    fund_candidate=fund_candidate, classification_state=audit.get('classification_state', 'unresolved'),
                    user_confirmed=audit.get('user_confirmed', False),
                    application_assumption=audit.get('application_assumption'),
                    provenance=audit.get('provenance', 'No applicable fund classification'),
                    independent_evidence=audit.get('independent_evidence', ''),
                    reporting_fund_nil_adjustment_review=nil_reviews.get((source, disposal.trade_date)),
                    independent_evidence_supplied=audit.get('independent_evidence_supplied', False)))
                if item.get('hmrc_edition'):
                    uses[-1].update(hmrc_list_published=item['hmrc_edition'], hmrc_list_sha256=item['hmrc_digest'])
        # A grouped pool/day cannot silently use one constituent's treatment.
        if not decisions or any(item is None for item in decisions):
            if any(catalogue.get(ref, {}).get('fund_candidate') for ref in disposal.source_refs):
                issues.append(ReportingCompletenessIssue('share_classification',
                    'Confirm the legal form and UK tax status of the exact fund share class for this disposal date. '
                    'A missing reporting-list match does not establish non-reporting status.',
                    disposal.source_refs, True))
            continue  # Existing reporting adapter emits the missing-classification issue.
        treatments = {(item['tax_treatment'], item['sa108_category'],
                       item['offshore_fund_status']) for item in decisions}
        if len(treatments) != 1:
            issues.append(ReportingCompletenessIssue('share_classification',
                'Conflicting investment treatments within one disposal pool/day; '
                'review the investment decisions or pool mapping', disposal.source_refs, True))
            continue
        treatment, category, offshore = next(iter(treatments))
        if offshore == NON_REPORTING_FUND:
            earlier_period_ends = [end for source, decision in zip(disposal.source_refs, decisions)
                                   if decision.get('application_assumption') == 'etf_non_reporting'
                                   for _, end, _, _ in catalogue[source].get('hmrc_rows', ())
                                   if end and end <= disposal.trade_date.isoformat()]
            if earlier_period_ends:
                days, unproved = _acquisition_history(calculation, disposal)
                if unproved or min(days).isoformat() < max(earlier_period_ends):
                    issues.append(ReportingCompletenessIssue('fund_status_history',
                        'An earlier reporting-fund period may overlap this holding. Check the dates and '
                        'any election before applying non-reporting treatment.', disposal.source_refs, True))
                    for use in uses[first_use:]:
                        use.update(classification_state='unresolved', application_assumption=None)
                    continue
        # Existing non-reporting-fund rules distinguish gains and losses. Resolve
        # the reusable fund status against this engine outcome, never alter it.
        if offshore == NON_REPORTING_FUND and treatment in ('capital', 'offshore_income_gain'):
            treatment, category = (('offshore_income_gain', None) if disposal.gain > 0 else
                ('capital', category if category in ('listed_shares_and_securities', 'unlisted_shares') else 'listed_shares_and_securities')
                if disposal.gain < 0 else ('excluded', None))
        # Bind the stable-security decision to this actual engine pool/date only.
        # Application defaults stay labelled as defaults in decision_uses.
        provenance = '; '.join(dict.fromkeys(item['provenance'] for item in decisions))
        classifications.append(ReportingClassification(share_instrument_id(disposal.key),
            disposal.trade_date, disposal.trade_date, treatment, category, offshore,
            provenance, True))
        if offshore == REPORTING_FUND:
            # A current HMRC match alone does not establish treatment for a
            # holding acquired before the share class entered the regime.
            acquisition_days, unproved_acquisitions = _acquisition_history(calculation, disposal)
            for source, decision in zip(disposal.source_refs, decisions):
                if decision.get('user_confirmed'):
                    continue
                item = catalogue[source]
                check_days = set(acquisition_days)
                check_days.update(date.fromisoformat(end) for _, end, _, _ in item.get('hmrc_rows', ())
                                  if acquisition_days and end and end != '?'
                                  and min(acquisition_days).isoformat() <= end < disposal.trade_date.isoformat())
                if unproved_acquisitions or any((classification_at(db, item['security_key'], day, prepared_catalogue) or {}).get(
                        'offshore_fund_status') != REPORTING_FUND for day in check_days):
                    issues.append(ReportingCompletenessIssue('fund_status_history',
                        'Reporting status is not established throughout this holding. Check the acquisition and effective dates and any election before using the gain.',
                        disposal.source_refs, True))
                    break
            isins = {isin for ref in disposal.source_refs for isin in catalogue[ref]['isins']}
            prior_closure = max((m.trade_date for m in calculation.database_result.calculation.pool_movements
                if m.key == disposal.key and m.trade_date < disposal.trade_date
                and m.quantity_before > 0 and m.quantity_after == 0), default=date.min)
            periods = [f for f in calculation.database_result.eri_periods
                       if f.isin in isins and prior_closure < f.end < disposal.trade_date
                       and (f.units is None or f.units > 0)]
            nil = [(ref, disposal.trade_date) in nil_reviews for ref in disposal.source_refs]
            period_ids = tuple(sorted(f.id for f in periods if f.gbp))
            unreviewed = any((ref, disposal.trade_date) in nil_reviews and
                profile.eri_sale_periods.get((ref, disposal.trade_date)) != period_ids for ref in disposal.source_refs)
            if unreviewed and any('Fund period cost allocated' in m.opening_provenance for m in disposal.matches):
                message = 'You confirmed zero for this sale. A saved fund period adds income to the holding cost. Check both entries.'
                scope = 'fund_eri_conflict'
            elif any(f.issue for f in periods):
                message = 'Check the open fund period before using the gain for this sale.'
                scope = 'fund_eri_period'
            elif not periods and not all(nil):
                message = 'Did the fund report excess income for any units you sold? Enter the amount per unit for each period, or confirm zero for this sale.'
                scope = 'share_eri_basis'
            else:
                continue
            issues.append(ReportingCompletenessIssue(scope, message, disposal.source_refs, True))
    return tuple(classifications), tuple(issues), tuple(uses)


def count_disposals_awaiting_matching(db, request, tax_year, prepared_catalogue):
    """Count recognised capital share sales outside the matching cutoff."""
    cutoff = request.disposals_through
    end = min(request.coverage.complete_through, date(tax_year + 1, 4, 5))
    if cutoff >= end:
        return 0
    selected, _ = _select_versions(db, request.version_selections)
    selected_versions = {version for version, _, _ in selected.values()}
    securities = {version: item['security_key'] for item in prepared_catalogue
                  if item['asset_category'] == 'STK' and item['security_key'] is not None
                  for _, version in item['sources']}
    groups = defaultdict(set)
    for version, raw in db.execute("""
            SELECT v.id,v.attributes_json FROM broker_trades t
            JOIN source_versions v ON v.transaction_id=t.transaction_id
            WHERE json_extract(v.attributes_json,'$.assetCategory')='STK'
              AND json_extract(v.attributes_json,'$.buySell')='SELL'
            """):
        if version not in selected_versions:
            continue
        attrs = decode_source_attributes(raw, readonly=True)
        security = request.security_assignments.get(('STK', attrs.get('conid')))
        if security is None or not security.ordinary_share_confirmed:
            continue
        day = _day(attrs.get('tradeDate'), 'share sale')
        if not cutoff < day <= end:
            continue
        decision = classification_at(db, securities[version], day, prepared_catalogue) if version in securities else None
        treatment = (decision['tax_treatment'], decision['sa108_category'],
                     decision['offshore_fund_status']) if decision else (None, None, None)
        # The share matcher groups all executions for the same pool and day.
        groups[security.company_id, security.share_class, day].add(treatment)
    resolved = (next(iter(treatments)) for treatments in groups.values() if len(treatments) == 1)
    return sum(tax == 'capital' and fund != NON_REPORTING_FUND for tax, _, fund in resolved)


def calculate_application_shares(data_directory, request, tax_year,
                                 fx_method='ibkr_trade_date',
                                 allow_partial_history=False):
    """Run the existing share branch with stored application classifications.

    ``request`` is the existing CalculationRequest: coverage, ownership/pools,
    fee policies, conflicts and exceptional events remain explicit caller inputs.
    Close write connections first. No initialisation, database copying, output
    pack, annual manifest or persistent JSON is performed here.
    """
    validate_calculation_year(tax_year)
    database = Path(data_directory) / 'application.sqlite'
    before = _hash(database)
    with TemporaryDirectory(prefix='cgt-share-inputs-') as directory:
        inputs = Path(directory) / 'share-inputs.json'
        save_reviewed_inputs(inputs, database, request)
        summary, calculation = run_calculation(database, inputs, tax_year,
                                               fx_method, allow_partial_history)
        db = _readonly_connection(database)
        try:
            classifications, issues, uses = _classifications(db, calculation, investments(db))
        finally:
            db.close()
        with localcontext(Context(prec=200)):
            reporting = merge_classification_issues(adapt_share_disposals(calculation, classifications), issues)
        if _hash(database) != before:
            raise RunnerError('Application database or investment decisions changed during calculation')
        return ApplicationShareResult(summary, calculation, classifications, reporting, uses)


def calculate_provisional_shares(database, request, tax_year):
    """Use the existing database matcher, without running the annual runner."""
    result = calculate_from_database(database, replace(request,
        limit_to_coverage=True, include_opening_only_pools=True), later_sales_are_reservations=True)
    start = date(tax_year, 4, 6)
    calculation = TaxYearCalculation(tax_year, result, tuple(
        row for row in result.calculation.disposals if start <= row.trade_date <= request.disposals_through))
    with closing(_readonly_connection(database)) as db:
        catalogue = investments(db)
        classifications, issues, uses = _classifications(db, calculation, catalogue)
        awaiting = count_disposals_awaiting_matching(db, request, tax_year, catalogue)
    reporting = merge_classification_issues(
        adapt_share_disposals(calculation, classifications, calculation_only=True), issues)
    # The observed-period qualification is supplied by the caller.
    completeness = reporting.completeness
    reporting = replace(reporting, completeness=replace(completeness, issues=tuple(
        issue for issue in completeness.issues if issue.scope != 'reporting_policy')))
    return ApplicationShareResult({}, calculation, classifications, reporting, uses,
                                  disposals_awaiting_matching=awaiting)
