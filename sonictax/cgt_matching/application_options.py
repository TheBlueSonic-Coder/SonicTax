"""Application database -> existing option replay/reporting, entirely in memory."""
import json
import re
from dataclasses import dataclass, fields, replace
from datetime import date, timedelta
from decimal import Context, Decimal, localcontext
from pathlib import Path
from typing import Optional, Tuple

from cgt_db.application import classification_at, investments
from cgt_db.repository import transaction
from .annual_inputs import pack, unpack
from .application_confirmations import (continuous_statement_frontier, load_share_confirmations, reviewed_history_request,
    statement_coverage_profile, verified_statement_frontier, ShareConfirmationRequired, ShareReviewRequirement as ReviewRequirement)
from .database import (AccountAssignment, DatabaseAdapterError, _check_schema, _readonly_connection,
    _select_versions, _verify_files, _verify_period_coverage,
    _option_share_bridges, _revalue_option_share_bridges, _reviewed_period_coverage)
from .preparation import reference_rates, decode_source_attributes
from .models import Coverage, SourceRef
from .option_classification_inputs import option_classification_source_evidence
from .option_events import OptionPosition, ReviewedOptionIdentity
from .option_audit import exception_affects_option_year
from .option_replay import (OptionReplayError, OptionReplayResult, _day as option_day,
                            _option_sources, replay_option_tax_year)
from .option_reporting import OptionReportingResult, adapt_option_schedule
from .runner import RunnerError, _hash, _object, _no_number
from .sa108_reporting import ReportingClassification, validate_calculation_year


@dataclass(frozen=True)
class OptionConfirmations:
    history_start: date
    zero_positions_confirmed: bool = False
    identity_reviews: Tuple[ReviewedOptionIdentity, ...] = ()
    evidence_cutoff: Optional[date] = None  # Default: verified statement coverage.
    zero_position_accounts: Tuple[str, ...] = ()  # Bound at initial save.


class OptionReviewRequired(ShareConfirmationRequired):
    """Existing structured review shape, reused for option prerequisites."""


@dataclass(frozen=True)
class PendingOptionDisposal:
    source: SourceRef
    disposal_date: date
    required_through: date


@dataclass(frozen=True)
class ProvisionalOptionCoverage:
    statement_through: date
    purchased_matching_through: date
    annual_required_through: date
    pending_disposals: Tuple[PendingOptionDisposal, ...]
    open_positions: Tuple[OptionPosition, ...]


@dataclass(frozen=True)
class ApplicationOptionResult:
    tax_year_start: int
    evidence_cutoff: date
    fx_method: str
    database_sha256: str
    replay: OptionReplayResult
    reporting: Optional[OptionReportingResult]
    requirements: tuple
    decision_uses: tuple
    qualifications: tuple = ()
    provisional: Optional[ProvisionalOptionCoverage] = None


def _shape(c):
    if not isinstance(c, OptionConfirmations) or type(c.history_start) is not date:
        raise ValueError('Supply OptionConfirmations with a calendar history start')
    if type(c.zero_positions_confirmed) is not bool:
        raise ValueError('Option starting positions need an explicit confirmation')
    if c.evidence_cutoff is not None and (type(c.evidence_cutoff) is not date or c.evidence_cutoff < c.history_start):
        raise ValueError('Option evidence cutoff must be a date at/after history start')
    if not isinstance(c.identity_reviews, tuple) or any(not isinstance(r, ReviewedOptionIdentity) for r in c.identity_reviews):
        raise ValueError('Use existing source-bound ReviewedOptionIdentity inputs')
    if (not isinstance(c.zero_position_accounts, tuple) or
            any(not isinstance(a, str) or not a.strip() for a in c.zero_position_accounts) or
            len(set(c.zero_position_accounts)) != len(c.zero_position_accounts)):
        raise ValueError('Option starting-position account scope must be a unique tuple')


def save_option_confirmations(db, confirmations, *, expected_revision=None):
    """Persist option-specific history/adjustment inputs without documents."""
    with transaction(db, expected_revision=expected_revision):
        write_option_confirmations(db, confirmations)


def write_option_confirmations(db, confirmations):
    """Stage option facts within an existing investor write transaction."""
    if not db.in_transaction:
        raise ValueError('Option confirmations require an active write transaction')
    _shape(confirmations)
    profile = load_share_confirmations(db)
    if profile is None:
        raise ValueError('Save the investor account scope before option confirmations')
    if confirmations.zero_positions_confirmed and not confirmations.zero_position_accounts:
        confirmations = replace(confirmations, zero_position_accounts=profile.taxable_accounts)
    payload = json.dumps({'format_version': 1, 'fields': {
        f.name: pack(getattr(confirmations, f.name)) for f in fields(OptionConfirmations)}}, sort_keys=True)
    updated = db.execute('UPDATE option_confirmations SET payload=? WHERE id=1', (payload,))
    if not updated.rowcount:
        db.execute('INSERT INTO option_confirmations(id,payload) VALUES(1,?)', (payload,))


def load_option_confirmations(db):
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='option_confirmations'").fetchone() is None:
        return None
    row = db.execute('SELECT payload FROM option_confirmations WHERE id=1').fetchone()
    if row is None:
        return None
    raw = json.loads(row[0], object_pairs_hook=_object, parse_float=_no_number, parse_constant=_no_number)
    if (not isinstance(raw, dict) or set(raw) != {'format_version', 'fields'} or
            type(raw['format_version']) is not int or raw['format_version'] != 1 or
            not isinstance(raw['fields'], dict) or set(raw['fields']) != {f.name for f in fields(OptionConfirmations)}):
        raise RunnerError('Unsupported saved option confirmations')
    c = OptionConfirmations(**{name: unpack(value) for name, value in raw['fields'].items()})
    _shape(c)
    return c


def _later_grant_resolution(db, selected, start, end, cutoff, latest, excluded_keys):
    """Bound a later replay to source that could resolve a known grant-year contract."""
    if latest <= cutoff:
        return cutoff
    records, _ = _option_sources(db, selected, latest, excluded_keys=excluded_keys)
    sources = [(option_day(row.attributes['tradeDate']), row.attributes) for row in records]
    grants = {(a.get('accountId'), a.get('conid')) for day, a in sources
              if start <= day <= end and a.get('openCloseIndicator') == 'O' and a.get('buySell') == 'SELL'}
    return max((day for day, a in sources if cutoff < day and a.get('openCloseIndicator') == 'C'
                and a.get('buySell') == 'BUY'
                and (a.get('accountId'), a.get('conid')) in grants), default=cutoff)


def _inputs(db, year, allow_short_coverage=False, *, excluded_keys=()):
    profile, options = load_share_confirmations(db), load_option_confirmations(db)
    needs = []
    if profile is None:
        needs.append(ReviewRequirement('investor_confirmations', 'Save investor account scope, UK residence and complete history'))
    if needs:
        raise OptionReviewRequired(needs)
    if options is None:
        # No saved declaration is not a zero-position answer. Reuse the existing
        # replay/initial-history qualification; missing openings still block.
        options = OptionConfirmations(profile.history_start)
    from .application_request import effective_share_confirmations, history_start_covers
    profile = effective_share_confirmations(db, profile)
    profile = statement_coverage_profile(db, profile, year, 30, coverage_start=options.history_start)
    if (year not in profile.reviewed_requests and options.evidence_cutoff is not None and any(
            old_year < year and options.evidence_cutoff == request.coverage.complete_through
            for old_year,request in profile.reviewed_requests.items())):
        options = replace(options,evidence_cutoff=max(options.evidence_cutoff,profile.complete_through))
    accounts = {row[0] for row in db.execute('SELECT broker_account_id FROM accounts')}
    if not accounts:
        needs.append(ReviewRequirement('import_history', 'Import the investor IBKR option history'))
    for account in sorted(accounts - set(profile.taxable_accounts)):
        needs.append(ReviewRequirement('account_taxability', 'Confirm saved investor/capacity and taxable scope for account ' + account, account))
    for account in sorted(set(profile.taxable_accounts) - accounts):
        needs.append(ReviewRequirement('account_history', 'Import confirmed account history for ' + account, account))
    if not profile.all_accounts_included or not profile.uk_resident_confirmed:
        needs.append(ReviewRequirement('investor_scope', 'Confirm complete investor account scope and UK residence'))
    opening_needs = []
    if not options.zero_positions_confirmed:
        opening_needs.append(ReviewRequirement('option_starting_positions', 'Import earlier option openings and confirm zero positions at the complete-history start; no synthetic option opening costs are assumed'))
    for account in sorted(accounts - set(options.zero_position_accounts)):
        opening_needs.append(ReviewRequirement('option_starting_positions', 'Confirm starting option positions for account ' + account, account))
    cutoff = options.evidence_cutoff or profile.complete_through
    if year not in profile.reviewed_requests:
        cutoff = min(cutoff, profile.complete_through)
    start, end = date(year, 4, 6), date(year + 1, 4, 5)
    required = end + timedelta(days=30)
    can_preview = allow_short_coverage and year not in profile.reviewed_requests
    provisional = can_preview and cutoff < required
    if provisional:
        cutoff = min(cutoff, date.today())
    if (not history_start_covers(db, replace(profile, history_start=options.history_start), start) or
            cutoff < max(start, options.history_start) or (cutoff < required and not provisional)):
        needs.append(ReviewRequirement('option_history', 'Confirm complete earlier option history and at least 30-day look-ahead; saved option interval {} to {}, investor coverage {} to {}'.format(
            options.history_start, cutoff, profile.history_start, profile.complete_through)))
    if needs:
        raise OptionReviewRequired(needs)
    try:
        selected, unused = _select_versions(db, profile.version_selections)
    except DatabaseAdapterError as error:
        if 'source-version selection' not in str(error) and not any(word in str(error) for word in ('source versions', 'Conflict selection', 'conflict choice')):
            raise
        raise OptionReviewRequired((ReviewRequirement('source_version_selection', str(error)),)) from error
    periods, unused_parsed, unused_hashes = _verify_files(db, accounts)
    observed_periods = periods
    if can_preview:
        try:
            if len(accounts) > 1 and not provisional:
                frontier = continuous_statement_frontier(db, profile, options.history_start, cutoff, periods)
                provisional = frontier < required
            if provisional:
                today = date.today()
                observed_periods = {account: tuple((left, right) for left, right in spans if right <= today)
                                    for account, spans in periods.items()}
                cutoff = continuous_statement_frontier(db, profile, options.history_start,
                                                       min(cutoff, today), observed_periods)
        except DatabaseAdapterError as error:
            raise OptionReviewRequired((ReviewRequirement('account_history', str(error)),)) from error
        if cutoff < max(start, options.history_start):
            raise OptionReviewRequired((ReviewRequirement('account_history',
                'Verified statements do not cover the start of this option calculation for every relevant account.'),))
    if can_preview and not provisional and options.evidence_cutoff is None:
        extended = verified_statement_frontier(db, profile, start=options.history_start, periods=periods)
        cutoff = _later_grant_resolution(db, selected, start, end, required, extended, excluded_keys)
    try:
        history_request = reviewed_history_request(profile, year, options.history_start, cutoff, db, allow_inactive=True)
    except DatabaseAdapterError as error:
        raise OptionReviewRequired((ReviewRequirement('account_history', str(error)),)) from error
    if provisional and not any(left <= cutoff <= right for spans in observed_periods.values() for left, right in spans):
        raise OptionReviewRequired((ReviewRequirement('option_history',
            'Confirm complete earlier option history and at least 30-day look-ahead; '
            'the proposed endpoint is outside verified statement evidence.'),))
    for account in sorted(accounts):
        if history_request is not None and account not in history_request.account_assignments:
            continue  # Broker-proven inactive throughout this category window.
        try:
            if history_request is None:
                _verify_period_coverage(periods, (account,), Coverage(options.history_start, cutoff, True, True))
            else:
                request = history_request
                if provisional and options.evidence_cutoff is None:
                    latest = max((right for _, right in observed_periods.get(account, ())), default=cutoff)
                    if latest > cutoff:
                        request = reviewed_history_request(profile, year, options.history_start, latest, db, allow_inactive=True)
                _reviewed_period_coverage(observed_periods, {account}, replace(request,
                    account_history_periods={account: request.account_history_periods[account]} if account in request.account_history_periods else {},
                    coverage_gap_reviews={account: request.coverage_gap_reviews[account]} if account in request.coverage_gap_reviews else {}))
        except DatabaseAdapterError as error:
            needs.append(ReviewRequirement('account_history', str(error), account))
    records, unused_attributes = _option_sources(db, selected, cutoff, excluded_keys=excluded_keys)
    for record in records:
        day = record.attributes['tradeDate']
        # Replay intentionally keeps ALL earlier evidence; never silently trim it.
        if option_day(day) < options.history_start:
            needs.append(ReviewRequirement('option_history', 'Option source predates the confirmed start; extend complete option history', source_refs=(record.source,)))
        for field in ('netCash', 'ibCommission'):
            if not record.attributes.get(field, '').strip():
                needs.append(ReviewRequirement('option_source_value', 'Contract {} ({}): supply the original option {}; no zero value is assumed'.format(record.attributes.get('conid', ''), record.attributes.get('symbol', ''), field), source_refs=(record.source,)))
    if needs:
        raise OptionReviewRequired(needs)
    return profile, options, cutoff, tuple(opening_needs), provisional


def _provisional_schedule(replay, cutoff):
    """Publish matched rows only, retaining the reconciliation and bridge audit."""
    schedule = replay.schedule
    pending = tuple(PendingOptionDisposal(event.source, event.event_date, event.event_date + timedelta(days=30))
                    for event in replay.reconciliation.events
                    if event.position_kind == 'purchased' and event.event_kind in ('closure', 'expiry')
                    and schedule.period_start <= event.event_date <= schedule.period_end
                    and cutoff < event.event_date + timedelta(days=30))
    refs = {row.source for row in pending}
    positions = tuple(position for position in replay.reconciliation.positions if position.remaining_quantity > 0)
    coverage = ProvisionalOptionCoverage(cutoff, min(schedule.period_end, cutoff - timedelta(days=30)),
        schedule.period_end + timedelta(days=30), pending, positions)
    rows = tuple(row for row in schedule.rows if row.category == 'written' or row.source_refs[-1] not in refs)
    with localcontext(Context(prec=200)):
        holder_gain = sum((row.gain_gbp for row in rows if row.category == 'purchased'), Decimal(0))
        schedule = replace(schedule, rows=rows, holder_gain_gbp=holder_gain,
            combined_gain_gbp=schedule.writer_gain_gbp + holder_gain,
            complete_and_reportable=False, status='provisional_statement_coverage')
    holder = replace(replay.holder_lifecycle, realisations=tuple(
        item for item in replay.holder_lifecycle.realisations if item.event_source not in refs))
    return replace(replay, schedule=schedule, holder_lifecycle=holder), coverage


def _standard_listed_option(item, evidence, attributes, equity_underlyings, bridged_events=(), automatic_identities=(), non_equity_underlyings=()):
    """Conservative IBKR equity-option default; never a stored investor answer.

    OPT alone does not establish the underlying asset type. Reuse STK evidence
    or consistent underlying ISIN/equity-listing metadata; FOP stays excluded.
    Require listing evidence and unadjusted 100-share call/put source metadata on
    every selected contract leg. Incomplete or exceptional identities stay reviewed.
    """
    listed_underlying = (bool(attributes) and
        len({(a.get('underlyingConid'), a.get('underlyingSecurityID'),
              a.get('underlyingListingExchange')) for a in attributes}) == 1 and
        all(a.get('underlyingConid') and a.get('underlyingSymbol') and
            re.fullmatch(r'[A-Z]{2}[A-Z0-9]{9}[0-9]', a.get('underlyingSecurityID', '')) and
            a.get('underlyingListingExchange') in ('NYSE', 'NASDAQ', 'ARCA', 'AMEX', 'BATS', 'IEX', 'LSE', 'IBIS')
            for a in attributes))
    return (item['asset_category'] == 'OPT' and (not evidence.identity_review_reason or
        (evidence.contract.account_id,evidence.contract.conid) in automatic_identities)
        and evidence.contract.multiplier == 100 and bool(attributes)
        and evidence.contract.underlying_conid not in non_equity_underlyings
        and (evidence.contract.underlying_conid in equity_underlyings or listed_underlying or
             all(a.get('underlyingCategory') == 'STK' for a in attributes))
        and all(a.get('assetCategory') == 'OPT'
            and a.get('subCategory') == evidence.contract.put_call
            and a.get('listingExchange', '').strip().upper() not in ('', 'OTC', 'PINK')
            and a.get('underlyingCategory', 'STK') == 'STK'
            and (a.get('notes', '') in ('', 'P', 'SL', 'Ep') or
                 (a.get('notes') in ('A', 'Ex') and (a.get('accountId'), a.get('transactionID')) in bridged_events))
            and a.get('transactionType') in ('ExchTrade', 'BookTrade')
            for a in attributes))


def calculate_application_options(data_directory, tax_year, fx_method='ibkr_trade_date', *,
                                  include_provisional=False, exclusions=(), allow_short_coverage=False):
    """Rebuild option results from imported history, bridges and saved decisions."""
    validate_calculation_year(tax_year)
    database = Path(data_directory) / 'application.sqlite'
    before = _hash(database)
    db = _readonly_connection(database)
    try:
        _check_schema(db)
        excluded_keys = {key for exclusion in exclusions for key in exclusion.option_keys}
        excluded_refs = {ref for exclusion in exclusions if exclusion.option_contracts
                         for ref in exclusion.source_refs}
        profile, options, cutoff, opening_needs, provisional = _inputs(
            db, tax_year, allow_short_coverage, excluded_keys=excluded_keys)
        bridge_audits = None
        from .application_bridges import reconstruct_option_bridges
        selected, unused = _select_versions(db, profile.version_selections)
        from .application_identities import source_option_identities
        identities, automatic_identities = source_option_identities(db, selected, cutoff, options.identity_reviews)
        options = replace(options, identity_reviews=identities)
        automatic, bridge_issues = reconstruct_option_bridges(db, selected, cutoff,
            profile.monthly_fx_rates, fx_method, options.identity_reviews)
        identities = tuple(review for review in identities
                           if (review.reconciliation_contract.account_id,
                               review.reconciliation_contract.conid) not in excluded_keys)
        options = replace(options, identity_reviews=identities)
        if fx_method == 'hmrc_monthly' or automatic:
            # The production share path values premiums with the selected method.
            # Use the same existing conversion helper for option consumption;
            # never alter the approved stored GBP bridge or revalue twice.
            selected, unused = _select_versions(db, profile.version_selections)
            unused_records, attributes = _option_sources(db, selected, cutoff, excluded_keys=excluded_keys)
            relevant = tuple(b for b in _option_share_bridges(db, selected, automatic)[2]
                             if b.assignment_source in attributes)
            if relevant:
                unused_periods, parsed, hashes = _verify_files(db, set(profile.taxable_accounts))
                try:
                    rates = reference_rates(parsed, hashes, fx_method,
                        profile.monthly_fx_rates, attributes.values(), include_trade_fx=True)
                    bridge_audits = _revalue_option_share_bridges(relevant, rates, fx_method=fx_method)
                except ValueError as error:
                    raise OptionReviewRequired((ReviewRequirement('option_fx_or_currency', str(error)),)) from error
    finally:
        db.close()
    try:
        # Pass () explicitly for a fresh investor; never use historical defaults.
        assignments = {account: AccountAssignment(profile.owner_id, profile.capacity, True)
                       for account in profile.taxable_accounts}
        replay = replay_option_tax_year(database, tax_year, cutoff,
            profile.version_selections, profile.monthly_fx_rates,
            identity_reviews=options.identity_reviews, fx_method=fx_method,
            bridge_audits=bridge_audits, monthly_representation='stored_representation',
            apply_commission_rebates=True, excluded_keys=excluded_keys,
            account_assignments=assignments)
    except OptionReplayError as error:
        if not any(text in str(error) for text in ('source lacks', 'currencies differ',
                'source currency is missing', 'FX rate must', 'Reviewed monthly FX',
                'Monthly FX input', 'Invalid option FX reference data')):
            raise
        raise OptionReviewRequired((ReviewRequirement('option_fx_or_currency', str(error)),)) from error
    db = _readonly_connection(database)
    try:
        prepared_catalogue = investments(db)
        catalogue = {SourceRef(str(tid), str(vid)): item for item in prepared_catalogue for tid, vid in item['sources']}
        selected, unused = _select_versions(db, profile.version_selections)
        contract_attributes, underlying_assets = {}, {}
        source_kinds = dict(db.execute('SELECT id,kind FROM broker_transactions'))
        for tid, (vid, raw, unused_action) in selected.items():
            attrs = decode_source_attributes(raw)
            if (provisional and source_kinds[tid] == 'trade' and attrs.get('tradeDate')
                    and option_day(attrs['tradeDate']) > cutoff):
                continue
            if attrs.get('conid'):
                underlying_assets.setdefault(attrs['conid'], set()).add(attrs.get('assetCategory'))
            if attrs.get('assetCategory') == 'OPT' and source_kinds[tid] == 'trade':
                contract_attributes.setdefault((attrs.get('accountId'), attrs.get('conid')), []).append(attrs)
        source_records, unused = _option_sources(db, selected, cutoff)
        def affects_year(issue):
            return exception_affects_option_year(issue, replay.reconciliation.events,
                date(tax_year + 1, 4, 5), source_records)
        annual_reconciliation_issues = tuple(q for q in replay.reconciliation.exceptions if affects_year(q))
        replay_issue_groups = (
            replay.reconciliation.exceptions, replay.writer_lifecycle.exceptions,
            replay.holder_lifecycle.exceptions, replay.schedule.exceptions)
        engine_complete = not any(affects_year(q) for group in replay_issue_groups for q in group)
        history_message = (
            'Source replay has complete recorded quantities, costs and premiums with no engine exceptions.'
            if not any(replay_issue_groups) else
            'Selected-year supported contracts have no blocking replay exceptions; unrelated later exceptions remain in the source audit.'
            if engine_complete else
            'Supported contracts replay without missing-opening exceptions; adjusted contracts retain their separate source-bound continuity requirements.')
        qualifications = ()
        identity_only = (bool(annual_reconciliation_issues) and all(
            q.reason == 'Broker contract identity has conflicting immutable attributes'
            for q in annual_reconciliation_issues))
        if opening_needs and (engine_complete or identity_only):
            qualifications = (ReviewRequirement('option_initial_history',
                'Initial option-history completeness at {} remains unconfirmed for the saved account scope. '
                '{} '
                'This does not independently verify the full historical record or confirm zero initial positions. '
                'Saved zero-position declaration: {}; confirmed accounts: {}; accounts with unconfirmed initial scope: {}.'.format(options.history_start,
                    history_message,
                    options.zero_positions_confirmed, ', '.join(options.zero_position_accounts) or 'none',
                    ', '.join(sorted({n.account_id for n in opening_needs if n.account_id})) or 'see initial declaration')),)
        requirements, classes, uses = ([] if qualifications else list(opening_needs)), [], []
        requirements.extend(ReviewRequirement('commission_rebate', reason) for reason in replay.commission_rebate_exceptions)
        source_attrs = {SourceRef(str(tid), str(row[0])): decode_source_attributes(row[1]) for tid, row in selected.items()}
        bridged_events = {(source_attrs[e.source].get('accountId'), source_attrs[e.source].get('transactionID'))
                          for e in replay.reconciliation.events if e.approved_bridge_ids}
        def event_requirement(code, issue):
            labels = sorted({'contract {} ({})'.format(source_attrs[r].get('conid', 'unknown'),
                source_attrs[r].get('symbol', '')) for r in issue.source_refs if r in source_attrs})
            message = (', '.join(labels) + ': ' if labels else '') + issue.reason
            if issue.reason == 'Broker contract identity has conflicting immutable attributes':
                variants = {}
                for r in issue.source_refs:
                    for field in ('underlyingConid', 'putCall', 'strike', 'expiry', 'multiplier', 'currency'):
                        variants.setdefault(field, set()).add(source_attrs.get(r, {}).get(field, 'missing'))
                message += '. Changed source fields: {}. Supply broker adjustment/deliverable evidence and exact source-bound continuity; otherwise retain as unresolved.'.format(
                    '; '.join('{}: {}'.format(f, ', '.join(sorted(v))) for f, v in variants.items() if len(v) > 1))
            return ReviewRequirement(code, message, source_refs=issue.source_refs)
        for issue in replay.reconciliation.exceptions:
            if affects_year(issue):
                requirements.append(event_requirement('option_event_history', issue))
        for issue in bridge_issues:
            if not (issue.source_refs and set(issue.source_refs) <= excluded_refs) and affects_year(issue):
                requirements.append(event_requirement('option_bridge_reconstruction', issue))
        for issue in replay.schedule.exceptions:
            requirement = event_requirement('option_lifecycle', issue)
            if issue.blocks_selected_year_completeness and not any(
                    r.source_refs == issue.source_refs and
                    (r.message == requirement.message or issue.reason.startswith('Stage 1 limitation: '))
                    for r in requirements):
                requirements.append(requirement)
        for evidence in option_classification_source_evidence(replay):
            item = catalogue[evidence.source_ref]
            if item['asset_category'] != 'OPT':
                raise RunnerError('Option reporting evidence references a non-option security')
            decision = classification_at(db, item['security_key'], evidence.reporting_date, prepared_catalogue)
            if decision is None and _standard_listed_option(item, evidence,
                    contract_attributes.get((evidence.contract.account_id, evidence.contract.conid), ()),
                    {conid for conid, assets in underlying_assets.items() if assets == {'STK'}}, bridged_events, automatic_identities,
                    {conid for conid, assets in underlying_assets.items() if assets - {'STK'}}):
                decision = dict(id=None, tax_treatment='capital',
                    sa108_category='other_property_assets_and_gains', offshore_fund_status='not_offshore_fund',
                    provenance='Supported standard listed equity-option capital treatment',
                    user_confirmed=False, independent_evidence_supplied=False)
            if decision is None or (decision['tax_treatment'], decision['sa108_category'], decision['offshore_fund_status']) != ('capital', 'other_property_assets_and_gains', 'not_offshore_fund'):
                requirements.append(ReviewRequirement('option_tax_treatment',
                    'Confirm supported option treatment for contract {} on {}; underlying treatment does not apply'.format(evidence.contract.conid, evidence.reporting_date),
                    evidence.contract.account_id, (evidence.source_ref,)))
                continue
            classes.append(ReportingClassification(evidence.instrument_id,
                evidence.reporting_date, evidence.reporting_date, decision['tax_treatment'],
                decision['sa108_category'], decision['offshore_fund_status'], decision['provenance'], True))
            uses.append(dict(source=evidence.source_ref, contract=evidence.contract,
                security_key=item['security_key'], decision_id=decision['id'],
                independent_evidence_supplied=decision['independent_evidence_supplied'],
                reporting_date=evidence.reporting_date, decision=decision))
    finally:
        db.close()
    coverage = None
    if provisional:
        replay, coverage = _provisional_schedule(replay, cutoff)
    with localcontext(Context(prec=200)):
        reporting = adapt_option_schedule(replay.schedule, tuple(classes)) if not (
            requirements or qualifications or coverage) else None
    if before != _hash(database):
        raise RunnerError('Application database changed during option calculation')
    return ApplicationOptionResult(tax_year, cutoff, fx_method, before, replay,
                                   reporting, tuple(requirements), tuple(uses), qualifications, coverage)
