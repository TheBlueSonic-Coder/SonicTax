"""Persist Stage 2B investor facts and expose share-workflow review requirements."""
import json
import re
from collections.abc import Mapping
from contextlib import closing, contextmanager
from dataclasses import dataclass, fields, replace
from datetime import date, timedelta
from pathlib import Path

from .preparation import decode_source_attributes
from cgt_db.repository import transaction, _text
from .annual_inputs import pack, unpack
from .application_request import (ShareConfirmations, calculate_share_portfolio,
                                  prepare_share_request)
from .database import (CalculationRequest, DatabaseAdapterError, SourceReview, VersionSelection, _readonly_connection,
    _validate_request, _verify_files, _reviewed_period_coverage)
from .engine import MatchingError
from .models import Coverage, OpeningPoolPosition, SourceRef
from .partial_shares import PartialSharePreparation
from .runner import RunnerError, _hash, _object, _no_number
from .sa108_reporting import validate_calculation_year


@dataclass(frozen=True)
class ShareReviewRequirement:
    code: str
    message: str
    account_id: str = ''
    source_refs: tuple = ()


@dataclass(frozen=True)
class TransferReviewRequirement(ShareReviewRequirement):
    transfer_tokens: tuple = ()


class ShareConfirmationRequired(DatabaseAdapterError):
    def __init__(self, requirements, *, disposals_awaiting_matching=0):
        self.requirements = tuple(requirements)
        self.disposals_awaiting_matching = disposals_awaiting_matching
        super().__init__('; '.join(item.message for item in self.requirements))


def _check_shape(c):
    if not isinstance(c, ShareConfirmations):
        raise TypeError('Supply ShareConfirmations')
    if (type(c.history_start) is not date or type(c.complete_through) is not date or
            c.history_start > c.complete_through):
        raise ValueError('Share history needs ordered calendar dates')
    if any(type(getattr(c, name)) is not bool for name in (
            'all_accounts_included', 'uk_resident_confirmed', 'zero_holdings_confirmed',
            'opening_positions_complete_confirmed', 'use_source_fees')):
        raise ValueError('Share confirmations must be explicit booleans')
    if not isinstance(c.taxable_accounts, tuple) or len(set(c.taxable_accounts)) != len(c.taxable_accounts):
        raise ValueError('Taxable account identifiers must be a unique tuple')
    for value in c.taxable_accounts:
        _text(value, 'Taxable account identifier')
    _text(c.owner_id, 'Investor identity')
    _text(c.capacity, 'Investor capacity')
    if c.starting_holdings_answer not in ('', 'unconfirmed', 'none', 'held'):
        raise ValueError('Choose a supported starting-holdings answer')
    if not isinstance(c.securities_transfer_reviews, tuple) or any(not isinstance(r, Mapping)
            for r in c.securities_transfer_reviews):
        raise ValueError('Securities transfer reviews must be source-bound input mappings')
    if not isinstance(c.opening_positions, tuple) or any(
            not isinstance(value, OpeningPoolPosition) for value in c.opening_positions):
        raise ValueError('Use existing exact OpeningPoolPosition inputs')
    if any(not isinstance(getattr(c, name), Mapping) for name in (
            'pool_mappings', 'version_selections', 'monthly_fx_rates', 'reviewed_requests', 'reporting_fund_nil_adjustments', 'coverage_gap_reviews')):
        raise ValueError('Pool, version and monthly-rate inputs must be mappings')
    for year, request in c.reviewed_requests.items():
        if type(year) is not int or not isinstance(request, CalculationRequest) or request.disposals_through != date(year + 1, 4, 5):
            raise ValueError('Reviewed annual request must identify its tax year')
        _validate_request(request)
    if not isinstance(c.ipo_execution_reviews, Mapping):
        raise ValueError('IPO execution reviews must be keyed by broker source')
    for tid, review in c.ipo_execution_reviews.items():
        if (type(tid) is not int or tid <= 0 or not isinstance(review, SourceReview)
                or type(review.version_id) is not int or review.version_id <= 0):
            raise ValueError('IPO execution reviews need an exact source and version')
        _text(review.reason, 'IPO execution evidence')
    if not isinstance(c.rights_terms, Mapping):
        raise ValueError('Rights terms must be keyed by selected allocations.')
    for ref, terms in c.rights_terms.items():
        if (not isinstance(ref, SourceRef) or not isinstance(terms, Mapping)
                or set(terms) != {'refs', 'ordinary', 'part_disposal', 'expiry', 'effective',
                                  'valuation_date', 'valuation', 'ratio', 'evidence'}
                or not isinstance(terms['refs'], tuple) or ref not in terms['refs']
                or any(not isinstance(item, SourceRef) for item in terms['refs'])
                or any(type(terms[name]) is not bool for name in ('ordinary', 'part_disposal'))
                or any(terms[name] is not None and type(terms[name]) is not date
                       for name in ('expiry', 'effective', 'valuation_date'))
                or not isinstance(terms['ratio'], tuple) or len(terms['ratio']) != 2
                or any(type(value) is not int or value < 0 for value in terms['ratio'])):
            raise ValueError('Supply source-bound issuer terms for the rights issue.')
        if terms['valuation'] is not None:
            from .engine import _number
            _number(terms['valuation'], positive=True)
        _text(terms['evidence'], 'Rights issuer evidence')
    from .preparation import HistoryPeriod
    from .preparation import HistoricalCostTransfer, ShareDistribution, PoolCostReduction
    from .corporate_actions import ShareSplit
    from .capital_event_reviews import CapitalEventReview
    if not isinstance(c.corporate_action_reviews, tuple) or any(not isinstance(f,
            (ShareSplit, HistoricalCostTransfer, ShareDistribution, PoolCostReduction, CapitalEventReview)) for f in c.corporate_action_reviews):
        raise ValueError('Use existing exact corporate-action input models')
    if set(c.coverage_gap_reviews) - set(c.taxable_accounts):
        raise ValueError('Coverage gap fact refers to an unconfirmed account')
    for reviews in c.coverage_gap_reviews.values():
        if not isinstance(reviews, tuple) or any(not isinstance(r, HistoryPeriod) or
                type(r.start) is not date or type(r.end) is not date or r.start > r.end or
                not isinstance(r.reason, str) or not r.reason.strip() for r in reviews):
            raise ValueError('Coverage gaps need exact dates and an investor explanation')
    for key, reason in c.reporting_fund_nil_adjustments.items():
        if not isinstance(key, tuple) or len(key) != 2 or not isinstance(key[0], SourceRef) or type(key[1]) is not date:
            raise ValueError('Nil fund basis review requires exact source version and disposal date')
        if not isinstance(reason, str):
            raise ValueError('The optional note for a zero fund adjustment must be text')
    if not isinstance(c.eri_sale_periods, Mapping) or any(
            key not in c.reporting_fund_nil_adjustments or not isinstance(ids, tuple) or not ids or
            any(type(i) is not int or i <= 0 for i in ids) for key, ids in c.eri_sale_periods.items()):
        raise ValueError('A fund-period choice must identify the original sale and saved period revisions.')


def save_share_confirmations(db, confirmations, *, expected_revision=None, source_version_review=None):
    """Save current investor facts atomically, separately from broker records.

    Incomplete confirmations may be saved; review/calculation never assumes that
    an unconfirmed flag is true. Existing exact tagged serialization is reused.
    """
    with updating_share_confirmations(db, confirmations, expected_revision=expected_revision,
                                     source_version_review=source_version_review):
        pass


@contextmanager
def updating_share_confirmations(db, confirmations, *, expected_revision=None, source_version_review=None):
    """Stage the same profile update before committing the SQLite transaction."""
    _check_shape(confirmations)
    payload = json.dumps({'format_version': 1, 'fields': {
        field.name: pack(getattr(confirmations, field.name))
        for field in fields(ShareConfirmations)
        if field.name not in ('ipo_execution_reviews', 'rights_terms', 'eri_sale_periods') or getattr(confirmations, field.name)}}, sort_keys=True)
    with transaction(db):
        if expected_revision is not None:
            from cgt_db.repository import database_revision, StaleRevision
            if database_revision(db) != expected_revision:
                raise StaleRevision('Saved records changed. Reopen the editor before saving.')
        # Preserve reusable investor settings when historical/account facts change.
        from cgt_db.investor_policies import POLICY_KEY, _payload, load_policy_settings
        old = _payload(db)
        value = json.loads(payload)
        if old and POLICY_KEY in old:
            value[POLICY_KEY] = load_policy_settings(db)
        history = old.get('source_version_history', []) if old else []
        if source_version_review is not None:
            transaction_id, note = source_version_review
            previous = unpack(old['fields']['version_selections']).get(transaction_id)
            selected = confirmations.version_selections[transaction_id]
            if previous is not None and not any(entry['transaction_id'] == transaction_id for entry in history):
                history.append(dict(transaction_id=transaction_id, version_id=previous.version_id,
                    source_versions=list(previous.acknowledged_version_ids), note=previous.reason))
            history.append(dict(transaction_id=transaction_id, version_id=selected.version_id,
                source_versions=list(selected.acknowledged_version_ids), note=note))
        if history:
            value['source_version_history'] = history
        payload = json.dumps(value, sort_keys=True)
        updated = db.execute('UPDATE share_confirmations SET payload=? WHERE id=1', (payload,))
        if not updated.rowcount:
            db.execute('INSERT INTO share_confirmations(id,payload) VALUES(1,?)', (payload,))
        yield


def load_share_confirmations(db):
    """Load saved facts only; never add newly imported accounts to their scope."""
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='share_confirmations'").fetchone() is None:
        return None  # Existing Stage 1/2B databases have no saved profile yet.
    row = db.execute('SELECT payload FROM share_confirmations WHERE id=1').fetchone()
    if row is None:
        return None
    payload = json.loads(row[0], object_pairs_hook=_object, parse_float=_no_number,
                         parse_constant=_no_number)
    names = {field.name for field in fields(ShareConfirmations)}
    # Existing saved Stage 2C/3A profiles predate this optional adapter field.
    optional = {'reviewed_requests', 'reporting_fund_nil_adjustments', 'coverage_gap_reviews',
                'corporate_action_reviews', 'starting_holdings_answer', 'securities_transfer_reviews',
                'ipo_execution_reviews', 'rights_terms', 'eri_sale_periods'}
    if (isinstance(payload, dict) and isinstance(payload.get('fields'), dict) and
            names - optional <= set(payload['fields']) <= names):
        for name in optional - set(payload['fields']):
            payload['fields'][name] = pack('' if name == 'starting_holdings_answer' else () if name in ('corporate_action_reviews', 'securities_transfer_reviews') else {})
    if (not isinstance(payload, dict) or not {'format_version', 'fields'} <= set(payload)
            or set(payload) - {'format_version', 'fields', 'investor_policies', 'source_version_history'} or
            type(payload['format_version']) is not int or payload['format_version'] != 1 or
            not isinstance(payload['fields'], dict) or set(payload['fields']) != names):
        raise RunnerError('Unsupported saved share confirmations')
    c = ShareConfirmations(**{name: unpack(value) for name, value in payload['fields'].items()})
    _check_shape(c)
    from cgt_db.investor_policies import load_policy_settings
    load_policy_settings(db)
    from .hmrc_monthly import reference_profile
    return reference_profile(db, c)


def save_reviewed_share_request(db, tax_year, request):
    """Persist an existing reviewed backend request, not calculated outputs."""
    validate_calculation_year(tax_year)
    profile = load_share_confirmations(db)
    if profile is None:
        raise ValueError('Save investor account scope before reviewed annual inputs')
    requests = dict(profile.reviewed_requests)
    requests[tax_year] = request
    save_share_confirmations(db, replace(profile, reviewed_requests=requests))


def save_corporate_action_review(db, fact):
    """Reuse an existing exact action model across years, outside annual requests."""
    profile = load_share_confirmations(db)
    if profile is None:
        raise ValueError('Save investor scope before corporate-action facts')
    if fact not in profile.corporate_action_reviews:
        save_share_confirmations(db, replace(profile,
            corporate_action_reviews=profile.corporate_action_reviews + (fact,)))


def save_reporting_fund_nil_adjustment(db, source, tax_date, reason, *, expected_revision=None):
    """Save a confirmed nil numerical adjustment for one source/version/date."""
    profile = load_share_confirmations(db)
    if profile is None:
        raise ValueError('Save investor scope before fund basis reviews')
    from .database import _day
    from .source_resolution import application_versions
    selected, unused = application_versions(db, profile)
    row = selected.get(int(source.canonical_id))
    if row is None or str(row[0]) != source.version_id or _day(decode_source_attributes(row[1]).get('tradeDate'), 'reviewed disposal') != tax_date:
        raise ValueError('Nil basis review must identify the selected source version and disposal date')
    reviews = dict(profile.reporting_fund_nil_adjustments)
    reviews[source, tax_date] = reason
    save_share_confirmations(db, replace(profile, reporting_fund_nil_adjustments=reviews),
                             expected_revision=expected_revision)


def reviewed_history_request(profile, tax_year, start, end, db=None, *, allow_inactive=False):
    """Project existing lifecycle/gap reviews to one category's actual interval.

    Projection never declares a new interval complete. Without covering reviewed
    inputs, callers retain their original uninterrupted-coverage checks.
    """
    candidates = list(profile.reviewed_requests.values())
    preferred = profile.reviewed_requests.get(tax_year)
    if preferred is not None:
        candidates.insert(0, preferred)
    for request in candidates:
        if request.coverage.history_start <= start and end <= request.coverage.complete_through:
            if (set(request.account_assignments) != set(profile.taxable_accounts) or
                    any((a.owner_id, a.capacity, a.taxable_account_confirmed) !=
                        (profile.owner_id, profile.capacity, True) for a in request.account_assignments.values())):
                raise DatabaseAdapterError('Reviewed history differs from confirmed investor scope')
            periods, gaps, inactive = {}, {}, set()
            for account, period in request.account_history_periods.items():
                left, right = max(start, period.start), min(end, period.end)
                if left > right:
                    if allow_inactive and db is not None:
                        from .application_request import application_history_request
                        # A bounded annual review alone cannot establish when an
                        # account really opened/closed. Require original broker
                        # evidence and the same selected-source contradiction check.
                        broker = application_history_request(db, replace(profile, taxable_accounts=(account,)),
                            start, end, allow_inactive=True)
                        if account not in broker.account_assignments:
                            inactive.add(account)
                            continue
                    raise DatabaseAdapterError('Reviewed account lifecycle does not overlap category history: ' + account)
                periods[account] = replace(period, start=left, end=right)
            if allow_inactive and db is not None:
                for account in set(request.account_assignments) - set(periods) - inactive:
                    from .application_request import application_history_request
                    broker = application_history_request(db, replace(profile, taxable_accounts=(account,)),
                        start, end, allow_inactive=True)
                    if account not in broker.account_assignments:
                        inactive.add(account)
            for account, reviews in request.coverage_gap_reviews.items():
                if account in inactive:
                    continue
                gaps[account] = tuple(replace(r, start=max(start, r.start), end=min(end, r.end))
                    for r in reviews if max(start, r.start) <= min(end, r.end))
            return replace(request, coverage=Coverage(start, end, False, profile.uk_resident_confirmed),
                           account_assignments={a: value for a, value in request.account_assignments.items() if a not in inactive},
                           account_history_periods=periods, coverage_gap_reviews=gaps)
    if db is not None:
        from .application_request import application_history_request
        return application_history_request(db, profile, start, end, allow_inactive=allow_inactive)
    return None


def unconfirmed_statement_gaps(db, profile, tax_year, periods):
    """Review gaps bounded by imported history. A missing tail needs statements."""
    latest = max((right for account in profile.taxable_accounts
                  for _, right in periods.get(account, ())), default=profile.history_start)
    if latest < profile.history_start:
        return {}
    request = reviewed_history_request(profile, tax_year, profile.history_start, latest, db, allow_inactive=True)
    result = {}
    for account in request.account_assignments:
        lifecycle = request.account_history_periods.get(account)
        start = lifecycle.start if lifecycle else profile.history_start
        end = min(lifecycle.end if lifecycle else latest,
                  max((right for _, right in periods.get(account, ())), default=date.min))
        gaps = []
        cursor = start
        for left, right in sorted(periods.get(account, ())):
            if right < cursor or left > end:
                continue
            if left > cursor:
                gaps.append((cursor, min(end, left - timedelta(days=1))))
            cursor = max(cursor, right + timedelta(days=1))
        if cursor <= end:
            gaps.append((cursor, end))
        confirmed = {(r.start, r.end) for r in request.coverage_gap_reviews.get(account, ())}
        pending = tuple(pair for pair in gaps if pair not in confirmed)
        if pending:
            result[account] = pending
    return result


def save_empty_statement_gaps(db, tax_year, periods, reason, *, expected_revision=None):
    """Persist investor-confirmed empty exact intervals using existing HistoryPeriod facts."""
    from .preparation import HistoryPeriod
    _text(reason, 'Explain why these statement gaps contain no omitted activity')
    profile = load_share_confirmations(db)
    if profile is None:
        raise ValueError('Save investor scope first')
    pending = unconfirmed_statement_gaps(db, profile, tax_year, periods)
    reviews = dict(profile.coverage_gap_reviews)
    for account, gaps in pending.items():
        reviews[account] = reviews.get(account, ()) + tuple(HistoryPeriod(a,b,reason) for a,b in gaps)
    save_share_confirmations(db, replace(profile, coverage_gap_reviews=reviews),
                             expected_revision=expected_revision)


def _known_requirement(error):
    """Map existing expected input gates; unknown/technical failures propagate."""
    message = str(error)
    prefixes = (
        ('Taxable share distribution:', 'capital_event_review'),
        ('In-period allocation','capital_event_review'),
        ('Capital event review:', 'capital_event_review'),
        ('Securities transfer history:', 'securities_transfer_history'),
        ('Reviewed annual source choices', 'source_version_selection'),
        ('Reviewed annual request', 'investor_scope'),
        ('Conflicting broker account lifecycle', 'account_history'),
        ('Broker account lifecycle does not overlap', 'account_history'),
        ('Confirm an effective investment treatment', 'investment_classification'),
        ('Confirm use_source_fees', 'share_fee_policy'),
        ('Multiple conids share an ISIN', 'pool_mapping'),
        ('Conflicting ISIN identities', 'security_identity'),
        ('Pool mapping', 'pool_mapping'),
        ('Missing caller-supplied dated FX', 'missing_fx_rate'),
        ('Missing required financial field', 'missing_source_value'),
        ('Cash adjustment may affect', 'share_cash_review'),
        ('Insufficient Section 104 holding', 'missing_acquisition_history'),
        ('Negative final holding: declared history', 'missing_acquisition_history'),
        ('Confirm the supplied opening balances', 'opening_positions'),
        ('Confirm zero holdings', 'opening_positions'),
        ('Opening balance', 'opening_positions'),
        ('Every opening balance', 'opening_positions'),
    )
    for prefix, code in prefixes:
        if message.startswith(prefix):
            if code == 'missing_acquisition_history':
                message += '; import missing acquisitions or supply complete exact opening quantities and costs'
            return ShareReviewRequirement(code, message, source_refs=getattr(error, 'source_refs', ()))
    if message.startswith('Source ') and ('review' in message or 'Confirm' in message):
        match = re.match(r'^Source (\d+) version (\d+) requires ', message)
        refs = (SourceRef(*match.groups()),) if match else ()
        code = 'ipo_execution_review' if ' requires an IPO execution review:' in message else 'source_review'
        return ShareReviewRequirement(code, message, source_refs=refs)
    return None


def _inspect(db, c, tax_year, *, provisional_cutoff=None):
    needs = []
    accounts = {row[0] for row in db.execute('SELECT broker_account_id FROM accounts')}
    if not accounts:
        needs.append(ShareReviewRequirement('import_history', 'Import the investor IBKR share history'))
    if c is None:
        return tuple(needs) + (ShareReviewRequirement('investor_confirmations',
            'Save investor account taxability/ownership, complete history and starting-holding confirmations'),)
    from .application_request import effective_share_confirmations
    c = effective_share_confirmations(db, c)
    from .transfer_history import review_status
    unused_pairs, unused_incoming, pending_transfers = review_status(db, c,
        min(c.complete_through, date(tax_year + 1, 4, 5) + timedelta(days=30)),
        incoming_through=date(tax_year + 1, 4, 5), share_calculation=True)
    for row, reason in pending_transfers:
        needs.append(ShareReviewRequirement('securities_transfer_history',
            '{} · {} · {}: {}'.format(row.attributes.get('symbol', row.identity[2]),
                row.attributes['date'], row.attributes['quantity'], reason), row.identity[1]))
    for account in sorted(accounts - set(c.taxable_accounts)):
        needs.append(ShareReviewRequirement('account_taxability',
            'Confirm taxable status and the saved investor/capacity for newly imported account ' + account, account))
    for account in sorted(set(c.taxable_accounts) - accounts):
        needs.append(ShareReviewRequirement('account_history',
            'Import the source history for confirmed account ' + account, account))
    if not c.all_accounts_included:
        needs.append(ShareReviewRequirement('account_universe', 'Confirm all relevant investor accounts are included'))
    if not c.uk_resident_confirmed:
        needs.append(ShareReviewRequirement('residence', 'Confirm UK residence throughout the declared history'))
    if c.opening_positions:
        if c.zero_holdings_confirmed or not c.opening_positions_complete_confirmed:
            needs.append(ShareReviewRequirement('opening_positions',
                'Confirm the supplied exact opening positions are the complete starting set, rather than zero holdings'))
        for position in c.opening_positions:
            if position.quantity is None or position.cost is None:
                needs.append(ShareReviewRequirement('opening_positions',
                    'Supply exact opening quantity and GBP cost for pool ' + str(position.key)))
    elif not c.zero_holdings_confirmed or c.opening_positions_complete_confirmed:
        needs.append(ShareReviewRequirement('opening_positions',
            'Confirm zero starting holdings or supply a complete exact opening-position set'))
    minimum_end = (provisional_cutoff or date(tax_year + 1, 4, 5)) + timedelta(days=30)
    from .application_request import history_start_covers
    covered_start = history_start_covers(db, c, date(tax_year, 4, 6))
    if c.complete_through < c.history_start and accounts == set(c.taxable_accounts):
        periods, _, _ = _verify_files(db, accounts)
        for account, gaps in unconfirmed_statement_gaps(db, c, tax_year, periods).items():
            if gaps[0][0] == c.history_start:
                needs.append(ShareReviewRequirement('account_history',
                    'Statement history gap for account {} beginning {}'.format(account, gaps[0][0]), account))
    if not covered_start or (c.complete_through < minimum_end and not any(q.code == 'account_history' for q in needs)):
        needs.append(ShareReviewRequirement('history_coverage',
            'Import complete history through at least {}; history starts {} and verified coverage ends {}'.format(
                minimum_end, c.history_start, c.complete_through)))
    versions = {}
    for tid, vid in db.execute('SELECT transaction_id,id FROM source_versions ORDER BY transaction_id,id'):
        versions.setdefault(tid, []).append(vid)
    from .source_resolution import excluded_source_ids
    excluded = excluded_source_ids(db)
    for tid, ids in versions.items():
        if len(ids) < 2 or tid in excluded:
            continue
        choice = c.version_selections.get(tid)
        if (not isinstance(choice, VersionSelection) or choice.version_id not in ids or
                tuple(sorted(choice.acknowledged_version_ids)) != tuple(ids) or not choice.reason.strip()):
            needs.append(ShareReviewRequirement('source_version_selection',
                'Select the correct source version for transaction {} and acknowledge versions {}'.format(tid, ids),
                source_refs=tuple(SourceRef(str(tid), str(vid)) for vid in ids)))
    return tuple(needs)


def verified_statement_frontier(db, profile, *, start=None, periods=None):
    """Derive the common continuous end of the requested history from verified files."""
    start = profile.history_start if start is None else start
    if periods is None:
        accounts = {row[0] for row in db.execute('SELECT broker_account_id FROM accounts')}
        periods, _, _ = _verify_files(db, accounts)
    latest = max((right for account in profile.taxable_accounts
                  for _, right in periods.get(account, ())), default=date.min)
    if latest < start:
        return start - timedelta(days=1) if start > date.min else date.min
    return continuous_statement_frontier(db, profile, start, latest, periods)


def statement_coverage_profile(db, profile, year, lookahead_days=0, *, coverage_start=None):
    """Project saved investor facts onto verified coverage for this category."""
    if profile is None:
        return None
    reviewed = profile.reviewed_requests.get(year)
    if reviewed is not None:
        return replace(profile, complete_through=reviewed.coverage.complete_through)
    observed = verified_statement_frontier(db, profile, start=coverage_start)
    start, end = date(year, 4, 6), date(year + 1, 4, 5)
    if start < profile.history_start <= end:
        from .application_request import history_start_covers
        if history_start_covers(db, profile, start):
            # Broker-proven first years need only their own annual window.
            observed = min(observed, end + timedelta(days=lookahead_days))
    return replace(profile, complete_through=observed)


def continuous_statement_frontier(db, profile, start, latest, periods):
    """Find the end covered continuously by all active accounts in the window."""
    from .application_request import application_history_evidence
    lifecycles, gap_reviews, inactive = application_history_evidence(
        db, profile, start, latest, allow_inactive=True, statement_periods=periods)
    limits = []
    for account in set(profile.taxable_accounts) - inactive:
        lifecycle = lifecycles.get(account)
        left_bound = lifecycle.start if lifecycle else start
        end = lifecycle.end if lifecycle else latest
        frontier = left_bound - timedelta(days=1)
        covered = list(periods.get(account, ())) + [
            (r.start,r.end) for r in gap_reviews.get(account, ())]
        for left,right in sorted(covered):
            if right < left_bound:
                continue
            if left > frontier+timedelta(days=1):
                break
            frontier = max(frontier,right)
        if frontier < end or end == latest:
            limits.append(min(frontier,latest))
    return min(limits) if limits else latest


def review_share_confirmations(data_directory, tax_year, fx_method='ibkr_trade_date', *, combined=False):
    return _review_share_preparation(data_directory, tax_year, fx_method, combined=combined)[0]


def _review_share_preparation(data_directory, tax_year, fx_method, *, combined=False,
                              provisional_window=None, allow_partial_pools=False, blocked_rights=None):
    """Return structured missing decisions; calculation may reveal missing costs.

    Uses existing request/coverage checks. Corrupt storage, invalid calculation years
    and unrecognised technical errors remain errors, not tax-review questions.
    """
    validate_calculation_year(tax_year)
    database = Path(data_directory) / 'application.sqlite'
    before = _hash(database)
    request = None
    db = _readonly_connection(database)
    try:
        c = statement_coverage_profile(db,load_share_confirmations(db),tax_year,30)
        cutoff = None
        if provisional_window is not None:
            cutoff, evidence = provisional_window
            c = replace(c, complete_through=evidence)
        needs = _inspect(db, c, tax_year, provisional_cutoff=cutoff)
        if not needs:
            try:
                request = prepare_share_request(data_directory, c, tax_year, fx_method,
                    combined=combined, provisional_cutoff=cutoff, allow_partial_pools=allow_partial_pools,
                    blocked_rights=blocked_rights)
                underlying = request.request if isinstance(request, PartialSharePreparation) else request
                _validate_request(underlying)
                accounts = set(c.taxable_accounts)
                periods, unused_files, unused_hashes = _verify_files(db, accounts)
                from .application_request import application_history_request
                active = application_history_request(db, c, c.history_start, c.complete_through, allow_inactive=True)
                # Preserve the account context of existing history-gap checks.
                for account in sorted(active.account_assignments):
                    validation = underlying
                    if provisional_window is not None:
                        # A later statement for this account may expose an
                        # internal gap beyond the common continuous endpoint.
                        latest = max((right for _, right in periods.get(account, ())
                                      if right <= date.today()), default=c.complete_through)
                        if latest > c.complete_through:
                            validation = application_history_request(db, c, c.history_start, latest,
                                                                      allow_inactive=True)
                    try:
                        _reviewed_period_coverage(periods, {account}, replace(validation,
                            account_history_periods={account: validation.account_history_periods[account]} if account in validation.account_history_periods else {},
                            coverage_gap_reviews={account: validation.coverage_gap_reviews.get(account, ())}))
                    except DatabaseAdapterError as error:
                        if not str(error).startswith(('Statement history', 'Coverage reviews', 'Reviewed account lifecycle')):
                            raise
                        needs += (ShareReviewRequirement('account_history', str(error), account),)
            except ShareConfirmationRequired as error:
                needs += error.requirements
            except DatabaseAdapterError as error:
                requirement = _known_requirement(error)
                if requirement is None:
                    raise
                needs += (requirement,)
    finally:
        db.close()
    if before != _hash(database):
        raise RunnerError('Application database changed during confirmation review')
    if needs and isinstance(request, PartialSharePreparation):
        needs = request.requirements + needs
    return needs, request


def provisional_share_window(database, tax_year):
    """Select an evidenced short endpoint before any share calculation runs."""
    with closing(_readonly_connection(database)) as db:
        profile = statement_coverage_profile(db, load_share_confirmations(db), tax_year, 30)
        if (profile is None or tax_year in profile.reviewed_requests or
                set(profile.taxable_accounts) != {row[0] for row in db.execute(
                    'SELECT broker_account_id FROM accounts')}):
            return None
        start, end = date(tax_year, 4, 6), date(tax_year + 1, 4, 5)
        evidence = min(profile.complete_through, date.today())
        cutoff = evidence - timedelta(days=30)
        if not start <= cutoff < end or profile.complete_through >= end + timedelta(days=30):
            return None
        periods, _, _ = _verify_files(db, set(profile.taxable_accounts))
        if not any(left <= evidence <= right for spans in periods.values() for left, right in spans):
            return None
        return cutoff, evidence


def _matching_deficiencies(error):
    """Expose existing matcher failure context without changing or rerunning it.

    The engine's computed deficit and exact sell sources are diagnostic only.
    If that context is unavailable, retain the original blocking requirement.
    No guessed opening quantity or cost is supplied to the calculation.
    """
    from . import engine
    seen = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        trace = error.__traceback__
        while trace:
            frame, code = trace.tb_frame, trace.tb_frame.f_code
            if code is engine._days.__code__:
                values = frame.f_locals
                facts = []
                for key, quantity in values.get('physical', {}).items():
                    if quantity < 0:
                        refs = tuple(sorted({t.source for (pool, day), group in values['groups'].items()
                            if pool == key for t in group['sell']}))
                        facts.append(ShareReviewRequirement('missing_acquisition_history',
                            'Share pool {}: acquisition history is short by {} units in the engine quantity basis; '
                            'the corresponding acquisition cost is unknown. Import original acquisitions or supply '
                            'reviewed exact opening quantities/costs at the original history start; no zero cost is assumed.'.format(key.company_id, quantity.copy_abs()),
                            source_refs=refs))
                if facts:
                    return tuple(facts)
            elif code is engine.calculate.__code__:
                facts = tuple(ShareReviewRequirement('missing_acquisition_history',
                    'Share pool {}: {} disposal units remain unmatched in the engine quantity basis; acquisition '
                    'cost is unknown. Import the missing acquisition records; no zero cost is assumed.'.format(key.company_id, group['remaining']),
                    source_refs=group['refs']) for key, groups in frame.f_locals.get('pending', {}).items()
                    for group in groups if group['remaining'])
                if facts:
                    return facts
            trace = trace.tb_next
        error = error.__cause__ or error.__context__
    return ()


def calculate_saved_share_portfolio(data_directory, tax_year, fx_method='ibkr_trade_date', *, combined=False,
                                    provisional_window=None, allow_partial_pools=False, _blocked_rights=None):
    """Reuse persisted Stage 2B inputs, without another confirmation object."""
    database = Path(data_directory) / 'application.sqlite'
    before = _hash(database)
    needs, request = _review_share_preparation(data_directory, tax_year, fx_method, combined=combined,
        provisional_window=provisional_window, allow_partial_pools=allow_partial_pools, blocked_rights=_blocked_rights)
    if needs:
        raise ShareConfirmationRequired(needs)
    partial_requirements = ()
    partial_exclusions = ()
    if isinstance(request, PartialSharePreparation):
        partial_requirements = request.requirements
        partial_exclusions = request.exclusions
        request = request.request
    try:
        # Reuse exactly the request just prepared and reviewed above. The runner
        # still validates source, fees, FX, coverage and matching independently.
        if provisional_window is None and not partial_requirements:
            result = calculate_share_portfolio(data_directory, None, tax_year, fx_method,
                combined=combined, _prepared_request=request)
        else:
            from .application_shares import calculate_provisional_shares
            result = calculate_provisional_shares(database, request, tax_year)
    except (DatabaseAdapterError, MatchingError, ValueError) as error:
        from .engine import RightsPoolReview
        cause = error
        while cause and not isinstance(cause, RightsPoolReview):
            cause = cause.__cause__
        if cause:
            blocked = dict(_blocked_rights or {})
            with closing(_readonly_connection(database)) as db:
                profile = load_share_confirmations(db)
                allocation = next((ref for ref, terms in profile.rights_terms.items()
                                   if terms['refs'] == cause.movement.source_refs), None)
            if allocation and allocation not in blocked:
                blocked[allocation] = str(cause)
                return calculate_saved_share_portfolio(data_directory, tax_year, fx_method, combined=combined,
                    provisional_window=provisional_window, allow_partial_pools=allow_partial_pools,
                    _blocked_rights=blocked)
        requirement = _known_requirement(error)
        if requirement is None:
            raise
        details = _matching_deficiencies(error) if requirement.code == 'missing_acquisition_history' else ()
        raise ShareConfirmationRequired(partial_requirements + (details or (requirement,))) from error
    if before != _hash(database):
        raise RunnerError('Application database changed during saved share calculation')
    return replace(result, partial_pool_requirements=partial_requirements,
                   partial_exclusions=partial_exclusions) if partial_requirements else result
