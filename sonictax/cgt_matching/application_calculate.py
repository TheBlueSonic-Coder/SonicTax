"""One in-memory application Calculate operation over a stable primary store."""
from contextlib import closing
from dataclasses import dataclass, replace
from decimal import Context, Decimal, localcontext
from pathlib import Path
from sqlite3 import Error as SQLiteError
from datetime import date, timedelta
from typing import Optional

from .application_confirmations import (ShareConfirmationRequired,
    ShareReviewRequirement as ReviewRequirement, calculate_saved_share_portfolio,
    provisional_share_window)
from .application_options import calculate_application_options
from .application_income import calculate_application_income
from .annual_runner import _code_hashes
from .reporting_precision import reconcile
from .runner import RunnerError, _hash
from .sa108_reporting import validate_calculation_year
from .futures import FuturesResult, calculate_futures
from .futures_reviews import reviews_revision


# Accepted fixed historical inputs: qualifications, not missing financial values.
# Keep this exact allowlist narrow; unknown history/fee exceptions still block.
REVIEWED_HISTORY_CAVEAT = 'The 2023 outside-IBKR history gap remains open'
RETAINED_CAVEATS = {
    'Historical MMM/SOLV GBP cost apportionment is a reviewed workbook input; independent allocation evidence remains unavailable',
    '7974.T broker tradeDate retained; workbook execution-date difference remains visible',
}


@dataclass(frozen=True)
class CapitalCategory:
    rows: tuple
    net_gain_gbp: Decimal


@dataclass(frozen=True)
class CategoryCalculation:
    result: Optional[object] = None
    requirements: tuple = ()
    technical_error: str = ''
    qualifications: tuple = ()

    @property
    def status(self):
        if self.technical_error:
            return 'technical_failure'
        if self.result is None:
            if not self.requirements and any(q.code in ('statement_coverage_waiting',
                    'provisional_option_matching') for q in self.qualifications):
                return 'awaiting_statements'
            return 'needs_review' if self.requirements else 'unavailable'
        return 'needs_review' if self.requirements else 'qualified' if self.qualifications else 'calculated'


@dataclass(frozen=True)
class TaxYearCalculation:
    tax_year_start: int
    fx_method: str
    database_sha256: str
    code_hashes: dict
    shares: CategoryCalculation
    written_options: CategoryCalculation
    purchased_options: CategoryCalculation
    offshore_income_gains: CategoryCalculation
    investment_income: CategoryCalculation
    share_calculation: Optional[object]
    option_calculation: Optional[object]
    bridge_reconciliation_residuals: tuple
    observed_through: Optional[date] = None
    calculation_dependencies: Optional[str] = None
    hmrc_monthly_files: tuple = ()
    component_inputs: Optional[tuple] = None
    provisional_share_window: Optional[tuple] = None
    partial_share_pools: bool = False
    partial_exclusions: tuple = ()
    partial_coverage: Optional[tuple] = None
    rights_movements: tuple = ()
    rights_source_reviews: tuple = ()
    independent_share_calculation: Optional[object] = None
    dissolution_reviews: tuple = ()
    provisional_options_enabled: bool = False
    futures: CategoryCalculation = CategoryCalculation(FuturesResult())
    futures_reviews_revision: Optional[str] = None
    share_disposals_awaiting_matching: int = 0

    @property
    def has_technical_errors(self):
        return any(category.technical_error for category in (self.shares, self.written_options,
            self.purchased_options, self.offshore_income_gains, self.investment_income, self.futures))


def _capital(rows, total=None):
    rows = tuple(rows)
    # Presentation sums of already-calculated facts only; no tax rules here.
    return CapitalCategory(rows, sum((r.gain_gbp for r in rows), Decimal(0)) if total is None else total)


def _historical_closed_bill_refs(database, tax_year, pending):
    """Keep prior-year DDS questions outside the current capital review."""
    from .application_confirmations import load_share_confirmations
    from .application_request import effective_share_confirmations
    from .database import _readonly_connection
    from .treasury_bills import prepare_treasury_bills

    closed = set()
    try:
        with closing(_readonly_connection(database)) as db:
            profile = load_share_confirmations(db)
            if profile is None or not profile.all_accounts_included or not profile.uk_resident_confirmed:
                return closed
            profile = effective_share_confirmations(db, profile)
            prepare_treasury_bills(db, profile, tax_year, date(tax_year + 1, 4, 5), (),
                                   historical_closed_refs=closed)
    except (OSError, SQLiteError, ValueError, TypeError, KeyError):
        # Unavailable closure evidence leaves the capital qualification in place.
        pass
    return closed & pending


def _share_categories(result, dds_refs=()):
    facts, oig = result.reporting.disposals, tuple(r for r in result.reporting.exclusions
        if r.tax_treatment == 'offshore_income_gain')
    share_refs = {ref for row in facts for ref in row.source_refs}
    oig_refs = {ref for row in oig for ref in row.source_refs}
    share_needs, oig_needs, qualifications = [], [], []
    assumed_funds = tuple(dict.fromkeys(use['source'] for use in result.decision_uses
        if use.get('application_assumption') == 'etf_non_reporting'))
    if assumed_funds:
        qualifications.append(ReviewRequirement('etf_assumption',
            'Some fund disposals use assumed status under the enabled automatic offshore ETF policy. '
            'The figures include those assumptions, with independent status verification outstanding.',
            source_refs=assumed_funds))
    unsupported = {}
    for exclusion in result.calculation.database_result.exclusions:
        reason = exclusion.reason.removeprefix('Reviewed nonposting source: ')
        if reason.startswith('Uncalculated non-share instrument:') and exclusion.source not in dds_refs:
            unsupported.setdefault(reason, set()).add(exclusion.source)
    for message, refs in sorted(unsupported.items()):
        qualifications.append(ReviewRequirement('unsupported_instrument', message,
            source_refs=tuple(sorted(r for r in refs if r is not None))))
    for issue in result.reporting.completeness.issues:
        requirement = ReviewRequirement(issue.scope, issue.reason, source_refs=issue.source_refs)
        if issue.scope == 'reporting_policy':
            qualifications.append(requirement)
            continue
        if (issue.scope == 'share_calculation' and not issue.source_refs and
                'commission rebates' in issue.reason.lower() and 'unallocated fee exception' in issue.reason.lower()):
            # Matching returned numerical results using the existing reviewed
            # fee inputs. Disclose the unallocated credit without allocating it.
            qualifications.append(ReviewRequirement('commission_rebate_qualification', issue.reason))
            continue
        if issue.scope == 'share_calculation' and issue.reason == REVIEWED_HISTORY_CAVEAT:
            # This adapter has already completed source matching for the reviewed
            # scope. Retain the original caveat; do not invent a deficient pool.
            qualifications.append(ReviewRequirement('historical_completeness', issue.reason, source_refs=issue.source_refs))
            continue
        if issue.scope == 'share_calculation' and issue.reason in RETAINED_CAVEATS:
            qualifications.append(requirement)
            continue
        refs = set(issue.source_refs)
        if refs and refs <= oig_refs:
            oig_needs.append(requirement)
        elif refs and refs <= share_refs:
            share_needs.append(requirement)
        else:
            share_needs.append(requirement)
            oig_needs.append(requirement)
    return (CategoryCalculation(_capital(facts) if facts or not share_needs else None, tuple(share_needs), qualifications=tuple(qualifications)),
            CategoryCalculation(_capital(oig) if oig or not oig_needs else None, tuple(oig_needs), qualifications=tuple(qualifications)))


def income_component_status(category, component):
    """Availability of existing income facts, independently of a final FTCR claim."""
    if getattr(category,'status',None) == 'awaiting_statements':
        return 'awaiting_statements'
    if category.technical_error:
        return 'technical_failure'
    income = category.result
    if income is not None and component in ('taxable_dividends_gbp', 'interest'):
        from .fund_periods import pending_income_components
        affected = 'dividends' if component == 'taxable_dividends_gbp' else 'interest'
        if any(kind == affected for kind, _ in pending_income_components(income)):
            return 'needs_review'
    if income is not None and component in ('taxable_dividends_gbp', 'foreign_withholding_reporting_gbp', 'pid_gross_gbp', 'pid_tax_gbp'):
        if income.reporting_totals is not None:
            return 'needs_review' if any(r.code == 'cash_treatment' for r in category.requirements) else 'calculated'
        if income.provisional_reporting_totals is None:
            return 'unavailable'
        by_source = {e.source:e for e in income.ledger.events}
        is_tax = component in ('foreign_withholding_reporting_gbp', 'pid_tax_gbp')
        affected = any((by_source[ref].broker_type == 'Withholding Tax') == is_tax for ref in income.reporting_exclusions)
        return 'needs_review' if affected or any(r.code == 'cash_treatment' for r in category.requirements) else 'qualified'
    if income is not None and component == 'interest' and income.interest is None and income.provisional_interest is not None:
        return 'needs_review'
    available = income is not None and getattr(income, component) is not None
    if not available:
        return 'unavailable'
    if component == 'interest':
        # Distribution classifications/FX and FTCR do not invalidate interest.
        needs = tuple(r for r in category.requirements if r.code.startswith('interest_') or
                      r.code in ('cash_treatment', 'income_source_review'))
    elif component == 'dds_profit_gbp':
        needs = tuple(r for r in category.requirements if r.code == 'treasury_bill_dds')
    else:
        needs = tuple(r for r in category.requirements if not r.code.startswith('interest_')
                      and r.code != 'treasury_bill_dds')
    qualifications = tuple(q for q in category.qualifications
                           if component == 'dds_profit_gbp' or q.code != 'treasury_bill_acquisition_date')
    return 'needs_review' if needs else 'qualified' if qualifications else 'calculated'


def _option_categories(result):
    kinds = {event.source: event.position_kind for event in result.replay.reconciliation.events}
    needs = {'written': [], 'purchased': []}
    for requirement in result.requirements:
        affected = {kinds.get(source) for source in requirement.source_refs}
        targets = affected if affected and None not in affected else set(needs)
        for category in targets:
            needs[category].append(requirement)
    schedule = result.replay.schedule
    categories = []
    coverage = result.provisional
    for category, total in (('written', schedule.writer_gain_gbp), ('purchased', schedule.holder_gain_gbp)):
        rows = tuple(row for row in schedule.rows if row.category == category)
        # Empty unresolved categories are unavailable, never a fabricated nil.
        value = _capital(rows, total) if rows or not needs[category] else None
        qualifications = result.qualifications
        if coverage is not None:
            qualifications += (ReviewRequirement('provisional_option_period',
                f'IBKR statement evidence through {coverage.statement_through:%d %B %Y}. '
                f'Annual option figures require statements through {coverage.annual_required_through:%d %B %Y}.'),)
            if category == 'purchased' and coverage.pending_disposals and not any(
                    row.treatment != 'exercise_bridge_transfer' for row in rows):
                value = None
                qualifications += (ReviewRequirement('provisional_option_matching',
                    'Purchased disposals await statements covering their 30-day matching windows.'),)
            for position in coverage.open_positions:
                if position.position_kind == category and position.contract.expiry <= coverage.statement_through:
                    qualifications += (ReviewRequirement('option_unresolved_expiry',
                        f'Contract {position.contract.conid} has a remaining balance after its expiry date. '
                        'Review the broker resolution evidence.', source_refs=position.source_refs),)
        categories.append(CategoryCalculation(value, tuple(needs[category]), qualifications=qualifications))
    return tuple(categories)


def _bridge_consistency(shares, options):
    """Check the shared premium source amounts without changing either result."""
    expected = {}
    for bridge in shares.calculation.database_result.option_share_bridge_adjustments:
        amounts = expected.setdefault(bridge.assignment_source, {})
        for item in bridge.premium_allocations:
            amounts[item.source] = amounts.get(item.source, Decimal(0)) + abs(item.gbp_adjustment)
    actual = {}
    for event in options.replay.writer_lifecycle.realisations:
        if event.event_kind == 'assignment':
            actual[event.event_source] = {a.opening_source: a.opening_premium_gbp for a in event.grant_adjustments}
    for event in options.replay.holder_lifecycle.exercise_transfers:
        actual[event.event_source] = {a.opening_source: a.transferred_cost_gbp for a in event.allocations}
    residuals = []
    for source in sorted(set(expected) & set(actual)):
        if set(expected[source]) != set(actual[source]):
            raise RunnerError('Share/option bridge premium source identities disagree')
        for premium in sorted(expected[source]):
            reconcile(actual[source][premium], expected[source][premium],
                'Share/option bridge {} premium {}'.format(source, premium), residuals)
    return tuple(residuals)


def _statement_date_status(database, year, categories):
    """Missing future/window records are import status, not investor answers.

    Move only the narrow forward-date gate. Earlier history, missing starting
    facts, account gaps and all other exceptions remain actual requirements.
    No provisional annual values or future coverage are invented.
    """
    if not any(q.code in ('history_coverage','income_history','option_history') for c in categories for q in c.requirements):
        return categories
    from .database import _readonly_connection, _verify_files
    from .application_confirmations import load_share_confirmations
    from .application_options import load_option_confirmations
    db = _readonly_connection(database)
    try:
        profile = load_share_confirmations(db)
        if profile is None:
            return categories
        options = load_option_confirmations(db)
        # Match _inputs' unconfirmed no-form history start; this supplies no
        # zero-position answer and does not persist an option declaration.
        option_history_start = options.history_start if options is not None else profile.history_start
        periods, unused, hashes = _verify_files(db,set(profile.taxable_accounts))
    finally:
        db.close()
    ends = [end for account in profile.taxable_accounts for start,end in periods.get(account,()) if end<=date.today()]
    if not ends:
        return categories
    observed = max(ends)
    start, year_end = date(year,4,6),date(year+1,4,5)
    result = []
    for index, category in enumerate(categories):
        required = year_end if index==4 else year_end+timedelta(days=30)
        forward = []
        for issue in category.requirements:
            if (observed < required and profile.history_start <= start and
                    (issue.code=='history_coverage' or
                     issue.code=='income_history' and issue.message.startswith('Confirm complete income coverage') or
                     issue.code=='option_history' and option_history_start <= start
                     and not issue.source_refs and issue.message.startswith(
                         'Confirm complete earlier option history and at least 30-day look-ahead;'))):
                forward.append(issue)
        if forward:
            message = ('Latest imported IBKR statement date: {}. {} require statements through {}. '
                'Dates come from the Flex files; no investor date confirmation is required.').format(
                    observed,'Annual income totals' if index==4 else 'Annual matching and its 30-day look-ahead',required)
            category = replace(category,requirements=tuple(q for q in category.requirements if q not in forward),
                qualifications=category.qualifications+(ReviewRequirement('statement_coverage_waiting',message),))
        result.append(category)
    return tuple(result)


def _observed_window(database, year):
    """Select an available window; category engines still verify full history.

    Closed reviewed annual requests keep their original inputs. A shorter
    observation window never stands in for a missing account or history gap.
    """
    from .database import _readonly_connection
    from .application_confirmations import load_share_confirmations, statement_coverage_profile
    db = _readonly_connection(database)
    try:
        profile = load_share_confirmations(db)
        if profile is None or year in profile.reviewed_requests:
            return None
        start, end = date(year,4,6), date(year+1,4,5)
        profile = statement_coverage_profile(db, profile, year, coverage_start=max(start, profile.history_start))
        if profile.complete_through >= end:
            return None
        observed = min(profile.complete_through, date.today())
        if observed < start or observed >= end:
            return None
        return observed
    finally:
        db.close()


def calculate_tax_year(data_directory, tax_year, fx_method, *, previous=None, provisional_shares=False,
                       partial_share_pools=False, provisional_options=False, source=None):
    # Preserve input-validation precedence before opening a source snapshot.
    validate_calculation_year(tax_year)
    if fx_method not in ('ibkr_trade_date', 'hmrc_monthly'):
        raise ValueError('Select one implemented FX method for all categories')
    from .preparation import source_snapshot
    with source_snapshot(Path(data_directory) / 'application.sqlite', pinned=True, source=source):
        if fx_method == 'hmrc_monthly':
            from .database import _readonly_connection
            from .application_confirmations import load_share_confirmations, statement_coverage_profile
            from .hmrc_monthly import prepare_application_references
            db = _readonly_connection(Path(data_directory) / 'application.sqlite')
            try:
                profile = statement_coverage_profile(db, load_share_confirmations(db), tax_year, 30)
                prepare_application_references(db, profile, tax_year)
            finally:
                db.close()
        return _calculate_tax_year(data_directory, tax_year, fx_method, previous=previous,
                                   provisional_shares=provisional_shares, partial_share_pools=partial_share_pools,
                                   provisional_options=provisional_options)


def _calculate_tax_year(data_directory, tax_year, fx_method, *, previous=None, provisional_shares=False,
                        partial_share_pools=False, provisional_options=False):
    """Call all application pathways; preserve independently available categories.

    A changed database/code snapshot rejects the whole join. Ordinary component
    decisions and technical failures remain category-specific. Nothing is saved,
    filed, exported or used to calculate personal liability/approve FTCR.
    """
    validate_calculation_year(tax_year)
    if fx_method not in ('ibkr_trade_date', 'hmrc_monthly'):
        raise ValueError('Select one implemented FX method for all categories')
    database = Path(data_directory) / 'application.sqlite'
    before, code_hashes = _hash(database), _code_hashes()
    futures_revision = reviews_revision(data_directory)
    from .database import _readonly_connection
    from .application_confirmations import load_share_confirmations
    from .source_resolution import independent_source_scopes, source_scope
    with closing(_readonly_connection(database)) as db:
        scopes = independent_source_scopes(db, load_share_confirmations(db))
    from .reporting_reuse import calculation_dependencies
    dependencies = calculation_dependencies(database)
    from .calculation_reuse import component_inputs, reusable_components
    inputs = component_inputs(data_directory, tax_year, fx_method)
    reused_option, reused_income = reusable_components(previous, inputs, code_hashes)
    observed = _observed_window(database, tax_year)
    year_end = date(tax_year+1,4,5)
    income_window = {'period_end': observed} if observed is not None and observed < year_end else {}
    share_window = None
    awaiting_shares = 0

    def calculate_shares(directory, year, method):
        nonlocal share_window, awaiting_shares
        if provisional_shares:
            share_window = provisional_share_window(database, year)
        settings = {'provisional_window': share_window} if share_window else {}
        if partial_share_pools:
            settings['allow_partial_pools'] = True
        try:
            result = calculate_saved_share_portfolio(directory, year, method, combined=True, **settings)
        except ShareConfirmationRequired as error:
            awaiting_shares = error.disposals_awaiting_matching
            raise
        awaiting_shares = result.disposals_awaiting_matching
        return result

    def call(component, function, **kwargs):
        if _hash(database) != before:
            raise RunnerError('Application database changed between Calculate components')
        value, failure = None, None
        try:
            if scopes.get(component):
                with closing(_readonly_connection(database)) as db, source_scope(db, scopes[component]):
                    value = function(data_directory, tax_year, fx_method, **kwargs)
            else:
                value = function(data_directory, tax_year, fx_method, **kwargs)
        except ShareConfirmationRequired as error:
            failure = CategoryCalculation(requirements=error.requirements)
        except Exception as error:
            failure = CategoryCalculation(technical_error='{}: {}'.format(type(error).__name__, error))
        if _hash(database) != before:
            raise RunnerError('Application database changed during combined Calculate')
        return value, failure

    with localcontext(Context(prec=200)):
        futures_result, futures_failure = call('futures', calculate_futures, **income_window)
        futures = futures_failure or CategoryCalculation(futures_result, futures_result.requirements)
        share, share_failure = call('shares', calculate_shares)
        partial_exclusions = getattr(share, 'partial_exclusions', ())
        option_exclusions = tuple(item for item in partial_exclusions if item.option_contracts)
        if (option_exclusions or any(item.option_contracts for item in getattr(previous, 'partial_exclusions', ()))
                or provisional_options != getattr(previous, 'provisional_options_enabled', False)):
            reused_option = None
        option_settings = {'exclusions': option_exclusions} if option_exclusions else {}
        if provisional_options:
            option_settings['allow_short_coverage'] = True
        option, option_failure = ((replace(reused_option, database_sha256=before), None)
            if reused_option is not None else call('options', calculate_application_options, include_provisional=True, **option_settings))
        income, income_failure = ((replace(reused_income, database_sha256=before), None)
            if reused_income is not None else call('income', calculate_application_income, **income_window))
        routed_bills = {ref for item in getattr(income, 'treasury_bill_redemptions', ()) for ref in item.source_refs}
        routed_bills.update(ref for candidate in getattr(income, 'treasury_bill_candidates', ())
                            for ref in (candidate.purchase, candidate.redemption))
        if share is not None:
            pending_bills = {exclusion.source for exclusion in share.calculation.database_result.exclusions
                if exclusion.source is not None and exclusion.source not in routed_bills
                and exclusion.reason.removeprefix('Reviewed nonposting source: ').startswith(
                    'Uncalculated non-share instrument: BILL contract ')}
            if pending_bills:
                routed_bills.update(_historical_closed_bill_refs(database, tax_year, pending_bills))
        routed = routed_bills | set(getattr(futures_result, 'managed_refs', ()))
        shares, oig = (share_failure, share_failure) if share_failure else _share_categories(share, routed)
        delivery_needs = getattr(futures_result, 'delivery_requirements', ())
        if delivery_needs:
            shares, oig = (replace(category, requirements=category.requirements + delivery_needs)
                           for category in (shares, oig))
        partial_requirements = getattr(share, 'partial_pool_requirements', ())
        if share_window:
            cutoff, evidence = share_window
            qualification = ReviewRequirement('provisional_share_period',
                f'Provisional disposals through {cutoff:%d %B %Y}. '
                f'IBKR statement evidence through {evidence:%d %B %Y}.')
            shares, oig = (replace(category, result=None if category.requirements else category.result,
                qualifications=category.qualifications + (qualification,)) for category in (shares, oig))
        year_affected = any(item.affects_current_year_capital for item in partial_exclusions)
        if partial_requirements and year_affected:
            shares, oig = (replace(category, requirements=category.requirements + partial_requirements)
                           for category in (shares, oig))
        elif partial_requirements:
            qualification = ReviewRequirement('historical_pool_pending',
                'Historical holdings remain under review. No affected disposals or corporate actions fall in this calculation period.',
                source_refs=tuple(sorted({ref for req in partial_requirements for ref in req.source_refs})))
            shares, oig = (replace(category, qualifications=category.qualifications + (qualification,))
                           for category in (shares, oig))
        written, purchased = (option_failure, option_failure) if option_failure else _option_categories(option)
        def qualify_options(kind, category):
            affected = tuple(item for item in option_exclusions if kind in item.affected_option_categories)
            if not affected:
                return category
            requirement = ReviewRequirement('source_review',
                'This subtotal excludes contracts whose assignment or exercise depends on an excluded share pool.',
                source_refs=tuple(sorted({ref for item in affected for ref in item.source_refs})))
            result = category.result
            return replace(category, result=result if result and result.rows else None,
                           requirements=category.requirements + (requirement,))

        written = qualify_options('written', written)
        purchased = qualify_options('purchased', purchased)
        futures_option_needs = getattr(futures_result, 'option_requirements', ())
        if futures_option_needs:
            written, purchased = (replace(category, requirements=category.requirements + futures_option_needs)
                                   for category in (written, purchased))
        investment = income_failure or CategoryCalculation(income,
            tuple(r for r in income.requirements if r.code not in ('income_ftcr_attribution', 'income_prior_period')),
            qualifications=income.fund_income_assumptions
            + tuple(r for r in income.requirements if r.code in ('income_ftcr_attribution', 'income_prior_period'))
            + tuple(ReviewRequirement('treasury_bill_acquisition_date', bill.qualification,
                                      bill.account, bill.source_refs)
                    for bill in income.treasury_bill_redemptions if bill.qualification))
        residuals = ()
        if share is not None and option is not None and (share_window is None or provisional_options):
            try:
                residuals = _bridge_consistency(share, option)
            except (RunnerError, ValueError) as error:
                # A contradictory bridge invalidates the dependent figures,
                # while unrelated investment income remains accessible.
                failure = CategoryCalculation(technical_error='Bridge consistency: ' + str(error))
                shares, oig, written, purchased = failure, failure, failure, failure
    shares,written,purchased,oig,investment = _statement_date_status(database,tax_year,(shares,written,purchased,oig,investment))
    if observed is not None:
        def qualify(category, message):
            return replace(category, qualifications=category.qualifications+(
                ReviewRequirement('observed_period', message),))
        if income_window:
            investment = qualify(investment, 'Income received through {}. Later statements will extend these figures automatically; this is not a completed annual return.'.format(observed))
    if (before != _hash(database) or code_hashes != _code_hashes()
            or futures_revision != reviews_revision(data_directory)):
        raise RunnerError('Database or calculation code changed during combined Calculate')
    if inputs != component_inputs(data_directory, tax_year, fx_method):
        raise RunnerError('Calculation dependencies changed during combined Calculate')
    from .preparation import _SOURCE_SNAPSHOT
    from .hmrc_monthly import reference_files_current
    state = _SOURCE_SNAPSHOT.get() or {}
    audit = share.calculation.database_result if share is not None else None
    dissolved_sources = {ref for row in getattr(shares.result, 'rows', ())
                         if row.treatment == 'dissolution' for ref in row.source_refs}
    result = TaxYearCalculation(tax_year, fx_method, before, code_hashes,
        shares, written, purchased, oig, investment, share if share_window is None and not partial_requirements else None,
        option, residuals, observed, dependencies, state.get('hmrc_monthly_files', ()), inputs, share_window,
        bool(partial_requirements), partial_exclusions,
        (share.calculation.database_result.calculation.disposals_through,
         share.calculation.database_result.calculation.coverage.complete_through)
        if partial_requirements else None,
        tuple(m for m in audit.calculation.pool_movements if m.kind.startswith('rights_')) if audit else (),
        tuple(row for row in audit.source_reviews if row[2].startswith('Rights lifecycle: ')) if audit else (),
        share if partial_requirements and not year_affected and share_window is None else None,
        tuple(r for r in audit.capital_event_reviews if r.source in dissolved_sources)
        if audit and dissolved_sources else (), provisional_options_enabled=provisional_options,
        futures=futures, futures_reviews_revision=futures_revision,
        share_disposals_awaiting_matching=awaiting_shares)
    if not reference_files_current(result):
        raise RunnerError('HMRC monthly reference files changed during Calculate')
    return result
