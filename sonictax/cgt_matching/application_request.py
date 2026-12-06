"""Ordinary-share request preparation using existing backend input models."""
import json
import hashlib
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Mapping, Tuple

from cgt_db.application import classification_at, investments
from cgt_db.database import uses_prepared_flex_evidence
from .application_shares import calculate_application_shares
from .database import (AccountAssignment, CalculationRequest, DatabaseAdapterError,
    FeeAssessment, SecurityAssignment, VersionSelection, _day, _decimal,
    SourceReview, is_ipo_purchase, _readonly_connection, _select_versions, _selection_key, _option_share_bridges, _timestamp_day)
from .option_events import OptionSourceRecord, reconcile_option_events
from .models import Coverage, OpeningPoolPosition, SourceRef
from .preparation import (SourceFeeAssessment, HistoryPeriod, decode_source_attributes,
                          _source_snapshot_for)
from .runner import RunnerError, _hash
from .sa108_reporting import validate_calculation_year


@dataclass(frozen=True)
class ShareConfirmations:
    """Reusable investor facts; all accounts share this owner and capacity.

    No holdings at history_start requires zero_holdings_confirmed=True. Otherwise
    supply the complete reviewed opening set and explicitly confirm completeness.
    Routine source commissions/GBP transaction taxes use the established policy automatically.
    use_source_fees remains for compatibility with saved confirmations.
    pool_mappings maps conid to (company_id, share_class) for explicit aliases.
    Persist through the application confirmation API. Optional reviewed_requests
    carry existing exceptional backend decisions by year; ordinary portfolios
    continue to use automatic preparation. Nil fund adjustments bind to exact
    source versions and disposal dates, never all holdings of a security.
    """
    taxable_accounts: Tuple[str, ...]
    history_start: date
    complete_through: date
    all_accounts_included: bool = False
    uk_resident_confirmed: bool = False
    zero_holdings_confirmed: bool = False
    opening_positions: Tuple[OpeningPoolPosition, ...] = ()
    opening_positions_complete_confirmed: bool = False
    use_source_fees: bool = False
    owner_id: str = 'investor'
    capacity: str = 'personal'
    pool_mappings: Mapping[str, Tuple[str, str]] = field(default_factory=dict)
    version_selections: Mapping[int, VersionSelection] = field(default_factory=dict)
    monthly_fx_rates: Mapping = field(default_factory=dict)
    reviewed_requests: Mapping[int, CalculationRequest] = field(default_factory=dict)
    reporting_fund_nil_adjustments: Mapping = field(default_factory=dict)
    coverage_gap_reviews: Mapping = field(default_factory=dict)
    corporate_action_reviews: tuple = ()  # Existing exact split/transfer/distribution/cost models.
    starting_holdings_answer: str = ''  # UI intent only; numerical prerequisites remain unchanged.
    securities_transfer_reviews: tuple = ()  # Original acquisitions / explicit same-owner pair facts.
    ipo_execution_reviews: Mapping[int, SourceReview] = field(default_factory=dict)
    rights_terms: Mapping = field(default_factory=dict)
    eri_sale_periods: Mapping = field(default_factory=dict)


def effective_share_confirmations(db, profile):
    """Ephemeral choices for rtn-only duplicate execution metadata.

    Explicit choices and historical annual requests retain their existing path.
    All other attribute differences remain source conflicts. Every original
    version survives; the adapter audits the exact equivalence it used.
    """
    from .source_resolution import automatic_version_selections

    automatic = automatic_version_selections(db, profile)
    return replace(profile, version_selections=dict(profile.version_selections) | automatic) if automatic else profile


def _verify_inactive_category_accounts(db, profile, accounts, start, end):
    """A lifecycle cannot hide selected activity in the requested category window."""
    if not accounts:
        return
    from .source_resolution import excluded_source_ids
    excluded = excluded_source_ids(db)
    snapshot = _source_snapshot_for(db, pinned_only=True)
    choices = _selection_key(profile.version_selections) if snapshot is not None else None
    if choices is None:
        activity = _account_activity(db, profile, accounts, excluded)
    else:
        key = (choices, bool(profile.reviewed_requests), frozenset(accounts), excluded)
        cache = snapshot['inactive_activity']
        if key not in cache:
            cache[key] = _account_activity(db, profile, accounts, excluded)
        activity = cache[key]
    for tid, vid, account, kind, raw in activity:
        attrs = decode_source_attributes(raw, readonly=True)
        raw_day = attrs.get('tradeDate') if kind == 'trade' else attrs.get('dateTime')
        day = _day(raw_day, 'source date') if kind == 'trade' or len(raw_day or '') == 9 else _timestamp_day(raw_day, 'source date')
        if start <= day <= end:
            raise DatabaseAdapterError('Source {} version {} contradicts inactive broker account lifecycle for {}'.format(tid, vid, account))


def _account_activity(db, profile, accounts, excluded):
    from .source_resolution import application_versions
    (selected, _), pending = application_versions(db, profile, omit_pending=True)
    identities = {tid: (account, kind) for tid, account, kind in db.execute(
        'SELECT t.id,a.broker_account_id,t.kind FROM broker_transactions t '
        'JOIN accounts a ON a.id=t.account_id')}
    # Financial independence cannot hide dated activity in an inactive account.
    missing = pending.keys() | excluded
    activity = []
    for tid, (vid, raw, _) in selected.items():
        account, kind = identities[tid]
        if account in accounts:
            activity.append((tid, vid, account, kind, raw))
    for tid in missing:
        account, kind = identities[tid]
        if account in accounts:
            activity.extend((tid, vid, account, kind, raw) for vid, raw in db.execute(
                'SELECT id,attributes_json FROM source_versions WHERE transaction_id=?', (tid,)))
    return tuple(activity)


def _read_account_lifecycle(db):
    if uses_prepared_flex_evidence(db):
        from .database import _verify_files
        accounts = {row[0] for row in db.execute('SELECT broker_account_id FROM accounts')}
        return _lifecycle_facts(_verify_files(db, accounts)[1])
    facts = []
    for digest, xml in db.execute('SELECT sha256,xml FROM imported_files'):
        if hashlib.sha256(xml).hexdigest() != digest:
            raise DatabaseAdapterError('Imported XML hash differs from stored source')
        facts.extend((node.get('accountId', ''), node.get('dateOpened'), node.get('dateClosed'))
                     for node in ET.fromstring(xml).iter('AccountInformation'))
    return tuple(facts)


def _lifecycle_facts(documents):
    return tuple((info.get('accountId', ''), info.get('dateOpened'), info.get('dateClosed'))
                 for document in documents.values() for statement in document.statements
                 if (info := statement.section_attributes.get('AccountInformation')) is not None)


def _account_lifecycle(db):
    snapshot = _source_snapshot_for(db)
    if snapshot is None:
        return _read_account_lifecycle(db)
    if snapshot['account_lifecycle'] is None:
        verified = snapshot['verified']
        if verified is None:
            facts = _read_account_lifecycle(db)
        else:
            _, documents, _ = verified
            facts = _lifecycle_facts(documents)
        snapshot['account_lifecycle'] = facts
    return snapshot['account_lifecycle']


def application_history_evidence(db, profile, start, end, *, allow_inactive=False, statement_periods=None):
    """Use broker lifecycle evidence and reusable exact gap facts, not annual outputs.

    Interior weekend-only statement gaps use the investor-approved non-trading
    coverage convention. Conflicting lifecycle statements remain errors.
    Original XML and investor confirmations are never rewritten.
    """
    dates = {}
    for account, opened, closed in _account_lifecycle(db):
        if account not in profile.taxable_accounts:
            continue
        fields = dates.setdefault(account, {'dateOpened': set(), 'dateClosed': set()})
        for name, value in (('dateOpened', opened), ('dateClosed', closed)):
            if value:
                fields[name].add(_day(value, name))
    periods, inactive = {}, set()
    for account, fields in dates.items():
        if any(len(values) > 1 for values in fields.values()):
            raise DatabaseAdapterError('Conflicting broker account lifecycle for ' + account)
        opened = next(iter(fields['dateOpened']), date.min)
        closed = next(iter(fields['dateClosed']), date.max)
        if opened > closed:
            raise DatabaseAdapterError('Conflicting broker account lifecycle for ' + account)
        left, right = max(start, opened), min(end, closed)
        if left > right:
            if allow_inactive:
                inactive.add(account)
                continue
            raise DatabaseAdapterError('Broker account lifecycle does not overlap category history: ' + account)
        periods[account] = HistoryPeriod(left, right,
            'IBKR AccountInformation dateOpened/dateClosed; preserved XML SHA-256 verified')
    gaps = {account: tuple(replace(r, start=max(start, r.start), end=min(end, r.end))
                for r in reviews if max(start, r.start) <= min(end, r.end))
            for account, reviews in profile.coverage_gap_reviews.items() if account not in inactive}
    _verify_inactive_category_accounts(db, profile, inactive, start, end)
    if statement_periods is None:
        from .database import _verify_files
        imported_accounts = {r[0] for r in db.execute('SELECT broker_account_id FROM accounts')}
        statement_periods, _, _ = _verify_files(db, imported_accounts)
    for account in set(profile.taxable_accounts) - inactive:
        lifecycle = periods.get(account)
        left = lifecycle.start if lifecycle else start
        right = lifecycle.end if lifecycle else end
        frontier = None
        for first, last in sorted(statement_periods.get(account, ())):
            if frontier is not None and first > frontier + timedelta(days=1):
                a, b = frontier + timedelta(days=1), first - timedelta(days=1)
                if (first <= date.today() and (b-a).days < 2 and
                        all(date.fromordinal(n).weekday() >= 5
                            for n in range(a.toordinal(), b.toordinal()+1)) and
                        max(a,left) <= min(b,right) and not any(
                            r.start <= b and a <= r.end for r in gaps.get(account, ()))):
                    # A real weekend event contradicts the empty-gap convention.
                    # Preserve the existing selected-source contradiction gate.
                    _verify_inactive_category_accounts(db, profile, {account}, a, b)
                    gaps[account] = gaps.get(account, ()) + (HistoryPeriod(max(a,left), min(b,right),
                        'Investor-approved weekend-only gap between imported statement periods; '
                        'original XML verified and no selected source activity in the gap'),)
            frontier = max(frontier, last) if frontier is not None else last
    return periods, gaps, inactive


def application_history_request(db, profile, start, end, *, allow_inactive=False):
    periods, gaps, inactive = application_history_evidence(db, profile, start, end, allow_inactive=allow_inactive)
    return CalculationRequest(
        {a: AccountAssignment(profile.owner_id, profile.capacity, True) for a in profile.taxable_accounts if a not in inactive},
        {}, {}, Coverage(start, end, False, profile.uk_resident_confirmed), end,
        profile.all_accounts_included, dict(profile.version_selections),
        account_history_periods=periods, coverage_gap_reviews=gaps)


def history_start_covers(db, profile, required_start):
    """Reuse broker lifecycle proof for the interval before a declared start.

    Keep the actual opening date and costs intact. A missing lifecycle, an older
    active account or a contradictory selected source cannot prove this prefix.
    """
    if profile.history_start <= required_start:
        return True
    _, _, inactive = application_history_evidence(db, profile, required_start,
        profile.history_start - timedelta(days=1), allow_inactive=True)
    return not (set(profile.taxable_accounts) - inactive)


def prepare_share_request(data_directory, confirmations, tax_year,
                           fx_method='ibkr_trade_date', *, combined=False, provisional_cutoff=None,
                           allow_partial_pools=False, blocked_rights=None):
    """Derive the request; raise existing backend errors for missing decisions.

    Only ordinary STK executions are automatically prepared. Exceptional events
    remain review dependencies rather than automatic exclusions or invented facts.
    This does not create/open a writable application database or trim its history.
    """
    validate_calculation_year(tax_year)
    if not isinstance(confirmations, ShareConfirmations):
        raise TypeError('Supply ShareConfirmations, not a manual calculation request')
    c = confirmations
    if (not isinstance(c.taxable_accounts, tuple) or
            any(not isinstance(account, str) or not account for account in c.taxable_accounts) or
            len(set(c.taxable_accounts)) != len(c.taxable_accounts)):
        raise DatabaseAdapterError('Confirm the exact taxable account identifiers')
    if any(type(value) is not bool for value in (c.all_accounts_included,
            c.uk_resident_confirmed, c.zero_holdings_confirmed,
            c.opening_positions_complete_confirmed, c.use_source_fees)):
        raise DatabaseAdapterError('Portfolio confirmations must be explicit booleans')
    if type(c.history_start) is not date or type(c.complete_through) is not date:
        raise DatabaseAdapterError('Confirm the complete history start and end dates')
    database = Path(data_directory) / 'application.sqlite'
    year_end = date(tax_year + 1, 4, 5)
    cutoff = year_end if provisional_cutoff is None else provisional_cutoff
    before = _hash(database)
    db = _readonly_connection(database)
    try:
        accounts = tuple(db.execute('SELECT broker,broker_account_id FROM accounts ORDER BY id'))
        if not accounts or any(broker != 'IBKR' for broker, _ in accounts):
            raise DatabaseAdapterError('Import the investor IBKR account records first')
        if set(c.taxable_accounts) != {account for _, account in accounts} or not c.all_accounts_included:
            raise DatabaseAdapterError('Confirm every imported account is taxable and all relevant accounts are included')
        c = effective_share_confirmations(db, c)
        selected, unused = _select_versions(db, c.version_selections)
        if tax_year in c.reviewed_requests:
            if provisional_cutoff is not None:
                raise ValueError('Reviewed annual requests cannot be used for provisional matching')
            request = c.reviewed_requests[tax_year]
            if (not isinstance(request, CalculationRequest) or
                    request.disposals_through != date(tax_year + 1, 4, 5) or
                    set(request.account_assignments) != set(c.taxable_accounts) or
                    any((a.owner_id, a.capacity, a.taxable_account_confirmed) !=
                        (c.owner_id, c.capacity, True) for a in request.account_assignments.values())):
                raise DatabaseAdapterError('Reviewed annual request differs from confirmed investor scope')
            if dict(request.version_selections) != dict(c.version_selections):
                raise DatabaseAdapterError('Reviewed annual source choices differ from current source-version selections')
            # Existing backend validates source-bound reviews, fees, actions,
            # history and every new/conflicting record. Do not merge automatic
            # defaults into a previously reviewed exceptional request.
            if before != _hash(database):
                raise RunnerError('Application database changed during reviewed request preparation')
            from cgt_db.eri import period_rows
            return replace(request, fx_method=fx_method, apply_commission_rebates=True,
                           apply_fund_periods=bool(period_rows(db)))
        # Fresh annual share preparation needs the selected year and its full
        # matching look-ahead, not every later imported holding/action. Options
        # have a separate full-history replay for grant-year resolutions.
        c = replace(c, complete_through=min(c.complete_through,
            cutoff + timedelta(days=30)))
        from .transfer_history import review_status
        unused_pairs, incoming, transfer_problems = review_status(db, c, c.complete_through,
            incoming_through=cutoff, share_calculation=True)
        if transfer_problems:
            row, reason = transfer_problems[0]
            raise DatabaseAdapterError('Securities transfer history: {} {}: {}'.format(
                row.attributes.get('symbol', row.identity[2]), row.attributes['date'], reason))
        kinds = dict(db.execute('SELECT id,kind FROM broker_transactions'))
        automatic = ()
        if combined:
            from .application_bridges import reconstruct_option_bridges
            automatic, unused_issues = reconstruct_option_bridges(db, selected, c.complete_through,
                c.monthly_fx_rates, fx_method)
        bridge_shares, bridge_options, bridges = _option_share_bridges(db, selected, automatic) if combined else ({}, set(), ())
        from .application_actions import prepare_source_splits
        from .corporate_actions import ShareSplit
        from .preparation import HistoricalCostTransfer, ShareDistribution, PoolCostReduction
        splits, mappings, option_actions, action_issues = prepare_source_splits(db, selected, c)
        explicit_splits = tuple(f for f in c.corporate_action_reviews if isinstance(f, ShareSplit))
        splits = tuple(s for s in splits if s.action_id not in {f.action_id for f in explicit_splits}) + explicit_splits
        from .preparation import InPeriodCostTransfer
        transfers = tuple(f for f in c.corporate_action_reviews if isinstance(f, HistoricalCostTransfer) and
            (not (isinstance(f,InPeriodCostTransfer) or f.entire_parent_holding) or f.effective_date<=cutoff))
        from .preparation import TaxableShareDistribution
        distributions = tuple(f for f in c.corporate_action_reviews if isinstance(f, ShareDistribution) and
            (not isinstance(f,TaxableShareDistribution) or f.effective_date<=c.complete_through))
        later_distribution_dates = {}
        for fact in c.corporate_action_reviews:
            if (isinstance(fact, TaxableShareDistribution) and fact.reviewed is True
                    and fact.effective_date > c.complete_through):
                later_distribution_dates.setdefault(fact.source, set()).add(fact.effective_date)
        reductions = tuple(f for f in c.corporate_action_reviews if isinstance(f, PoolCostReduction))
        from .capital_event_reviews import CapitalEventReview,validate_reviews
        capital_reviews=validate_reviews(db,tuple(f for f in c.corporate_action_reviews if isinstance(f,CapitalEventReview)),
            c.owner_id,c.capacity,selected,c.complete_through)
        reviewed_actions = {}
        reviewed_actions.update({r.source:'Reviewed administrative broker removal; ownership rights and tax pool retained: '+r.evidence
            for r in capital_reviews if r.kind=='administrative_removal'})
        for fact in transfers + distributions:
            for ref in getattr(fact, 'source_refs', (getattr(fact, 'source', None),)):
                if ref is None:
                    continue
                chosen = selected.get(int(ref.canonical_id))
                if chosen is None or str(chosen[0]) != ref.version_id:
                    raise DatabaseAdapterError('Source {} version {} has a stale corporate-action fact'.format(ref.canonical_id, ref.version_id))
                reviewed_actions[ref] = fact.provenance
                if isinstance(fact, HistoricalCostTransfer):
                    attrs = decode_source_attributes(chosen[1])
                    if Decimal(attrs.get('quantity', '0')) == fact.child_quantity:
                        mappings[attrs['conid']] = (fact.child_key.company_id, fact.child_key.share_class)
        for split in explicit_splits:
            for ref in split.source_refs:
                chosen = selected.get(int(ref.canonical_id))
                if chosen is not None and str(chosen[0]) == ref.version_id:
                    mappings[decode_source_attributes(chosen[1])['conid']] = (split.key.company_id, split.key.share_class)
        c = replace(c, pool_mappings=mappings)
        split_refs = {ref for split in splits for ref in split.source_refs}
        nonposting, cash_exclusions, flag_reviews = {}, {}, {}
        prepared_catalogue = investments(db)
        catalogue = {SourceRef(str(tid), str(vid)): item
            for item in prepared_catalogue for tid, vid in item['sources']}
        rows, securities, isins = [], {}, {}
        from cgt_db.security_transfers import transfers as security_transfers
        from .transfer_history import isa_review
        for transfer in security_transfers(db):
            if isa_review(c,transfer) is not None and _day(transfer.attributes['date'],'ISA withdrawal')<=c.complete_through:
                conid=transfer.attributes['conid']
                key=json.dumps(['IBKR','STK','conid',conid],separators=(',',':'))
                treatment=classification_at(db,key,_day(transfer.attributes['date'],'ISA withdrawal'),prepared_catalogue)
                if treatment is None or treatment['tax_treatment'] not in ('capital','offshore_income_gain'):
                    raise DatabaseAdapterError('Confirm an effective investment treatment for ISA withdrawal conid '+conid)
                securities['STK',conid]=SecurityAssignment(True,*c.pool_mappings.get(conid,('IBKR:conid:'+conid,'ordinary')))
        for transfer in incoming:
            if _day(transfer.attributes['date'], 'transfer') > c.complete_through:
                continue
            conid = transfer.attributes['conid']
            key = json.dumps(['IBKR', 'STK', 'conid', conid], separators=(',', ':'))
            treatment = classification_at(db, key, _day(transfer.attributes['date'], 'transfer'), prepared_catalogue)
            if treatment is None or treatment['tax_treatment'] not in ('capital', 'offshore_income_gain'):
                raise DatabaseAdapterError('Confirm an effective investment treatment for incoming transfer conid ' + conid)
            securities['STK', conid] = SecurityAssignment(True,
                *c.pool_mappings.get(conid, ('IBKR:conid:' + conid, 'ordinary')))
        from .application_confirmations import ShareConfirmationRequired, ShareReviewRequirement
        from .rights_lifecycle import rights_lifecycles
        from .ordinary_lapse_evidence import ordinary_lapse_terms
        from .rights_treatment import broker_day, prepare_rights
        rights_events = rights_lifecycles(selected, kinds)
        rights_legs = {leg.ref: leg for event in rights_events for leg in event.legs}
        handled_rights, rights_pending, rights_movements = {}, {}, []
        for event in rights_events:
            if not c.history_start <= broker_day(event.allocation) <= c.complete_through:
                continue
            try:
                if blocked_rights and event.allocation.ref in blocked_rights:
                    raise ValueError(blocked_rights[event.allocation.ref])
                if any(broker_day(leg) > c.complete_through for leg in event.legs):
                    raise ValueError('Later broker postings complete this rights event.')
                verified = ordinary_lapse_terms(db, event, selected, kinds, broker_day)
                if verified is not None and verified['payment_through'] > c.complete_through:
                    raise ValueError('Import statements through the issuer’s payout window to confirm an unpaid lapse.')
                movements, note = prepare_rights(db, c, event, fx_method, cutoff, verified_terms=verified)
            except ValueError as error:
                refs = tuple(sorted(leg.ref for leg in event.legs if leg.kind != 'cash'
                                    and c.history_start <= broker_day(leg) <= c.complete_through))
                name = event.allocation.attrs.get('symbol') or 'Rights'
                requirement = ShareReviewRequirement('source_review', f'{name} rights issue · {error}',
                                                     source_refs=refs)
                rights_pending.update(dict.fromkeys(refs, requirement))
            else:
                rights_movements.extend(movements)
                handled_rights.update(dict.fromkeys(event.refs, 'Rights lifecycle: ' + note))
        source_requirements = []
        for tid, (vid, payload, action_id) in selected.items():
            attrs = decode_source_attributes(payload)
            ref = SourceRef(str(tid), str(vid))
            if ref in handled_rights:
                if kinds[tid] == 'trade':
                    securities[attrs['assetCategory'], attrs['conid']] = SecurityAssignment(
                        False, exclusion_reason=handled_rights[ref])
                else:
                    nonposting[tid] = SourceReview(vid, handled_rights[ref])
                continue
            if kinds[tid] == 'cash':
                continue  # The existing share backend retains/reviews all cash sources.
            if kinds[tid] == 'trade' and not c.history_start <= _day(attrs.get('tradeDate'), 'trade') <= c.complete_through:
                continue  # Original history retained; runner's explicit source window still applies.
            if ref in rights_pending:
                requirement = rights_pending[ref]
                if requirement not in source_requirements:
                    source_requirements.append(requirement)
                continue
            if ref in rights_legs and kinds[tid] == 'trade':
                source_requirements.append(ShareReviewRequirement('source_review',
                    f'{attrs.get("symbol") or "Rights"} source {tid} version {vid}: Rights treatment is pending.',
                    source_refs=(ref,)))
                continue
            if kinds[tid] == 'corporate_action':
                day = _timestamp_day(attrs.get('dateTime'), 'corporate action')
                if not c.history_start <= day <= c.complete_through:
                    continue
                if attrs.get('assetCategory') and attrs['assetCategory'] not in ('STK', 'OPT'):
                    category, conid = attrs['assetCategory'], attrs.get('conid', '')
                    securities[category, conid] = SecurityAssignment(False, exclusion_reason=
                        'Uncalculated non-share instrument: {} contract {} ({}). '
                        'Supply a supported separate calculation/treatment before including it in a complete return; '
                        'no tax classification or zero gain is inferred.'.format(category, conid, attrs.get('symbol', '')))
                    nonposting[tid] = SourceReview(vid, securities[category, conid].exclusion_reason)
                    continue
                if ref in split_refs:
                    securities['STK', attrs['conid']] = SecurityAssignment(True, *c.pool_mappings[attrs['conid']])
                    continue
                if ref in option_actions or ref in reviewed_actions:
                    if not any(isinstance(d,TaxableShareDistribution) and d.source==ref for d in distributions):
                        nonposting[tid] = SourceReview(vid, option_actions.get(ref) or reviewed_actions[ref])
                    if attrs.get('assetCategory') == 'STK':
                        securities['STK', attrs['conid']] = SecurityAssignment(True, *c.pool_mappings.get(attrs['conid'], ('IBKR:conid:'+attrs['conid'], 'ordinary')))
                    continue
                saved_dates = later_distribution_dates.get(ref, ())
                if attrs.get('type') == 'SO' and len(saved_dates) == 1:
                    saved_date, = saved_dates
                    year_label = f'{tax_year}/{(tax_year + 1) % 100:02d}'
                    message = (
                        f'Your saved distribution date is {saved_date.day} {saved_date:%B %Y}. '
                        f'The broker recorded this event on {day.day} {day:%B %Y}. '
                        f'The saved date is beyond the matching window ending '
                        f'{c.complete_through.day} {c.complete_through:%B %Y}, so the saved decision has not '
                        f'resolved the requirement for {year_label}. Review your saved decision and check the distribution date.'
                    )
                    source_requirements.append(ShareReviewRequirement('saved_distribution_date', message, source_refs=(ref,)))
                    continue
                message = ('Source {} version {} requires corporate-action review: {}. '
                    '{} (conid {}) on {}: supply supported source-bound action terms and any required '
                    'opening/cost-allocation evidence; no zero cost is assumed'.format(tid, vid,
                    action_issues.get(ref, 'Unsupported event; use an existing exact action decision'),
                    attrs.get('symbol', 'Unknown holding'), attrs.get('conid', 'unknown'), day))
                source_requirements.append(ShareReviewRequirement('source_review', message, source_refs=(ref,)))
                continue
            if (kinds[tid] == 'trade' and (attrs.get('assetCategory') == 'CASH' or
                    attrs.get('assetCategory') == 'FUT' and not date(tax_year, 4, 6) <=
                    _day(attrs.get('tradeDate'), 'non-share trade') <= date(tax_year + 1, 4, 5))):
                # FX executions cannot post share quantities/costs. Excluding
                # them here makes no claim about their separate tax treatment.
                securities[attrs['assetCategory'], attrs.get('conid', '')] = SecurityAssignment(
                    False, exclusion_reason='Non-share FX or outside-year futures execution; '
                    'outside this share/offshore calculation, no tax treatment or gain inferred')
                continue
            if combined and kinds[tid] == 'trade' and attrs.get('assetCategory') == 'OPT':
                conid = attrs.get('conid', '')
                securities['OPT', conid] = SecurityAssignment(False, exclusion_reason='Option calculated by the application option pathway')
                day = _day(attrs.get('tradeDate'), 'option trade')
                if day <= cutoff and tid not in bridge_options:
                    ref = SourceRef(str(tid), str(vid))
                    normal = reconcile_option_events((OptionSourceRecord(ref, attrs),), {}, ())
                    if not normal.events or normal.events[0].event_kind in ('assignment', 'exercise'):
                        raise DatabaseAdapterError('Source {} version {} requires a supported option event or approved share bridge review'.format(tid, vid))
                    nonposting[tid] = SourceReview(vid, 'Recognised standalone option event; no share posting, handled by option pathway')
                continue
            if (kinds[tid] == 'trade' and attrs.get('assetCategory') and
                    attrs['assetCategory'] not in ('STK', 'OPT')):
                category, conid = attrs['assetCategory'], attrs.get('conid', '')
                securities[category, conid] = SecurityAssignment(False, exclusion_reason=
                    'Uncalculated non-share instrument: {} contract {} ({}). '
                    'Supply a supported separate calculation/treatment before including it in a complete return; '
                    'no tax classification or zero gain is inferred.'.format(category, conid, attrs.get('symbol', '')))
                continue
            if kinds[tid] != 'trade' or attrs.get('assetCategory') != 'STK':
                raise DatabaseAdapterError('Source {} version {} requires exceptional-event/instrument review; '
                    'automatic preparation supports ordinary share executions only'.format(tid, vid))
            conid = attrs.get('conid', '')
            linked_share = combined and tid in bridge_shares
            routine_flags = set(attrs.get('notes', '').split(';')) - {''}
            routine_execution = (attrs.get('transactionType') == 'ExchTrade' and
                                 routine_flags <= {'P', 'IA', 'LI', 'FP', 'RP'})
            reinvestment = (attrs.get('transactionType') == 'ExchTrade' and
                            routine_flags <= {'P', 'R'} and 'R' in routine_flags and attrs.get('buySell') == 'BUY')
            liquidation = (attrs.get('transactionType') in ('ExchTrade', 'FracShare') and
                           routine_flags == {'LF'} and attrs.get('buySell') == 'SELL' and
                           -1 < _decimal(attrs, 'quantity', signed=True) < 0)
            routine_execution = routine_execution or reinvestment or liquidation
            ipo_purchase = is_ipo_purchase(attrs)
            if ipo_purchase:
                review = c.ipo_execution_reviews.get(tid)
                if review is None or review.version_id != vid:
                    message = ('Source {} version {} requires an IPO execution review: '
                        '{} on {}.'.format(tid, vid, attrs.get('symbol') or 'Unknown holding', attrs['tradeDate']))
                    source_requirements.append(ShareReviewRequirement('ipo_execution_review', message,
                                                                      source_refs=(ref,)))
                    continue
                flag_reviews[tid] = review
                routine_execution = True
            if not conid or (not linked_share and not routine_execution):
                if provisional_cutoff is not None:
                    raise DatabaseAdapterError('Source {} version {} requires an explicit instrument/event review: '
                        '{} on {} (IBKR notes: {}).'.format(tid, vid, attrs.get('symbol') or 'Unknown holding',
                            attrs.get('tradeDate'), attrs.get('notes') or 'none'))
                raise DatabaseAdapterError('Source {} version {} needs an explicit instrument/event review'.format(tid, vid))
            if not linked_share and routine_flags and not ipo_purchase:
                flag_reviews[tid] = SourceReview(vid,
                    'Source-bound IBKR ordinary execution/reinvestment/fractional sale; '
                    'original quantities, cash and fees retained; income treatment is separate')
            day = _day(attrs.get('tradeDate'), 'trade')
            pool = c.pool_mappings.get(conid, ('IBKR:conid:' + conid, 'ordinary'))
            if not isinstance(pool, tuple) or len(pool) != 2 or any(not isinstance(v, str) or not v.strip() for v in pool):
                raise DatabaseAdapterError('Pool mapping must contain company ID and share class for conid ' + conid)
            securities['STK', conid] = SecurityAssignment(True, *pool)
            if attrs.get('isin'):
                isins.setdefault(conid, set()).add(attrs['isin'])
            rows.append((tid, vid, attrs, day, conid))
        partial_scope = None
        if source_requirements:
            if allow_partial_pools and combined:
                from .partial_shares import independent_scope
                partial_scope = independent_scope(db, selected,
                    {tid: decode_source_attributes(v[1]) for tid, v in selected.items()}, kinds, c,
                    source_requirements, bridges, transfers, distributions, reductions, capital_reviews,
                    splits, incoming, date(tax_year, 4, 6), cutoff)
            if partial_scope is None:
                raise ShareConfirmationRequired(source_requirements)
        imported_conids = {decode_source_attributes(row[1]).get('conid') for row in selected.values()
                           if decode_source_attributes(row[1]).get('assetCategory') == 'STK'}
        if set(c.pool_mappings) - imported_conids:
            raise DatabaseAdapterError('Pool mapping names a missing instrument')
        for conid, identities in isins.items():
            if len(identities) > 1:
                raise DatabaseAdapterError('Conflicting ISIN identities for conid {}; review source identities'.format(conid))
            aliases = {other for other, values in isins.items() if values & identities}
            if len(aliases) > 1 and not aliases <= set(c.pool_mappings):
                raise DatabaseAdapterError('Multiple conids share an ISIN; provide explicit pool mappings for ' + ', '.join(sorted(aliases)))
        if partial_scope is not None:
            from .partial_shares import PARTIAL_EXCLUSION_REASON
            conids, pools, exclusions = partial_scope
            for tid, (vid, raw, _) in selected.items():
                attrs = decode_source_attributes(raw)
                conid = attrs.get('conid')
                if conid in conids and kinds[tid] != 'cash':
                    category = attrs.get('assetCategory') or 'STK'
                    securities[category, conid] = SecurityAssignment(False, exclusion_reason=
                        PARTIAL_EXCLUSION_REASON)
            rows = [row for row in rows if row[4] not in conids]
            flag_reviews = {tid: flag_reviews[tid] for tid, _, _, _, _ in rows if tid in flag_reviews}
            openings = tuple(p for p in c.opening_positions if (p.key.company_id, p.key.share_class) not in pools)
            if openings != c.opening_positions:
                c = replace(c, opening_positions=openings, zero_holdings_confirmed=not openings,
                            opening_positions_complete_confirmed=bool(openings))
            transfers = tuple(t for t in transfers if
                              not {(key.company_id, key.share_class) for key in (t.parent_key, t.child_key)} & pools)
            reductions = tuple(r for r in reductions if (r.key.company_id, r.key.share_class) not in pools)
        if combined:
            conids = {key[1] for key, value in securities.items() if value.ordinary_share_confirmed}
            for tid, (vid, payload, unused_action) in selected.items():
                if kinds[tid] != 'cash':
                    continue
                attrs = decode_source_attributes(payload)
                raw_day = attrs.get('dateTime', '')
                day = _day(raw_day, 'cash') if len(raw_day) == 9 else _timestamp_day(raw_day, 'cash')
                if not c.history_start <= day <= c.complete_through:
                    continue
                relevant = attrs.get('conid') in conids or (attrs.get('actionID') and not attrs.get('conid'))
                if relevant and attrs.get('type') in ('Dividends', 'Withholding Tax', 'Payment In Lieu Of Dividends'):
                    cash_exclusions[tid] = SourceReview(vid, 'Cash income routed to income pathway; no share cost/basis adjustment inferred')
        # Match the backend's temporal fee population: all pre-cutoff history,
        # plus later acquisitions in pools with earlier disposals. No tax maths.
        disposed = {(securities['STK', conid].company_id, securities['STK', conid].share_class)
            for _, _, attrs, day, conid in rows if attrs.get('buySell') == 'SELL'
            and c.history_start <= day <= cutoff}
        fees, source_fees = {}, {}
        use_source_fees = c.use_source_fees
        for tid, vid, attrs, day, conid in rows:
            security = securities['STK', conid]
            if not c.history_start <= day <= c.complete_through or (day > cutoff and
                    (security.company_id, security.share_class) not in disposed):
                flag_reviews.pop(tid, None)
                continue
            item = catalogue[SourceRef(str(tid), str(vid))]
            treatment = classification_at(db, item['security_key'], day, prepared_catalogue)
            provisional_etf = treatment is None and item['routine_etf']
            if not provisional_etf and (treatment is None or treatment['tax_treatment'] not in ('capital', 'offshore_income_gain')):
                raise DatabaseAdapterError('Confirm an effective investment treatment for conid {} on {}'.format(conid, day))
            commission = _decimal(attrs, 'ibCommission', signed=True)
            tax = -_decimal(attrs, 'taxes', signed=True, required=False)
            if tax < 0 or (tax and attrs.get('currency') != 'GBP'):
                raise DatabaseAdapterError('Source {} has transaction tax requiring a separate GBP fee review'.format(tid))
            if not c.use_source_fees and (commission or tax) and not (
                    item['default_treatment'] == 'ordinary_share' or item['routine_etf']):
                error = DatabaseAdapterError('Confirm use_source_fees for non-ordinary investment fees; source ' + str(tid))
                error.source_refs = (SourceRef(str(tid), str(vid)),)
                raise error
            for field in ('otherFees', 'transactionFees', 'exchangeFees', 'regulatoryFees'):
                if attrs.get(field) and _decimal(attrs, field, signed=True):
                    raise DatabaseAdapterError('Source {} has unsupported {} requiring a separate fee review'.format(tid, field))
            use_source_fees = use_source_fees or bool(commission or tax)
            fees[tid] = FeeAssessment(Decimal(0), True)
            # Reuse the established conversion, order allocation and audit policy.
            # Reviewed annual requests returned above are never changed.
            source_fees[tid] = SourceFeeAssessment(vid, tax,
                'Supported IBKR source commission/GBP transaction-tax policy for ordinary shares')
        if use_source_fees:
            fees = {}
        else:
            source_fees = {}
        request = CalculationRequest(
            {account: AccountAssignment(c.owner_id, c.capacity, True) for _, account in accounts},
            securities, fees, Coverage(c.history_start, c.complete_through,
                c.zero_holdings_confirmed, c.uk_resident_confirmed,
                c.opening_positions_complete_confirmed), cutoff,
            c.all_accounts_included, dict(c.version_selections),
            opening_positions=c.opening_positions, monthly_fx_rates=dict(c.monthly_fx_rates),
            source_fee_assessments=source_fees, fx_method=fx_method, apply_commission_rebates=True,
            securities_transfer_reviews=c.securities_transfer_reviews,capital_event_reviews=capital_reviews)
        history = application_history_request(db, c, c.history_start, c.complete_through, allow_inactive=True)
        request = replace(request, nonposting_reviews=nonposting, cash_exclusions=cash_exclusions,
            execution_flag_reviews=flag_reviews, account_history_periods=history.account_history_periods,
            coverage_gap_reviews=history.coverage_gap_reviews, option_bridge_inputs=automatic)
        from cgt_db.eri import period_rows
        request = replace(request, apply_fund_periods=bool(period_rows(db)), share_splits=splits, historical_cost_transfers=transfers,
                          share_distributions=distributions, pool_cost_reductions=reductions,
                          rights_movements=tuple(m for m in rights_movements if partial_scope is None
                                                 or (m.key.company_id, m.key.share_class) not in pools))
    finally:
        db.close()
    if before != _hash(database):
        raise RunnerError('Application database changed during request preparation')
    if partial_scope is not None:
        from .partial_shares import PartialSharePreparation
        return PartialSharePreparation(request, tuple(source_requirements), exclusions)
    return request


def calculate_share_portfolio(data_directory, confirmations, tax_year,
                              fx_method='ibkr_trade_date', *, combined=False, _prepared_request=None):
    """Import -> essential confirmations -> share result; no permanent packs."""
    database = Path(data_directory) / 'application.sqlite'
    before = _hash(database)
    request = (_prepared_request if _prepared_request is not None else
        prepare_share_request(data_directory, confirmations, tax_year, fx_method, combined=combined))
    try:
        result = calculate_application_shares(data_directory, request, tax_year, fx_method)
    except DatabaseAdapterError as error:
        if str(error).startswith(('Taxable share distribution:', 'In-period ', 'Supply supported treatment', 'Overlapping or combined in-period')):
            from .application_confirmations import ShareConfirmationRequired, ShareReviewRequirement
            raise ShareConfirmationRequired((ShareReviewRequirement('capital_event_review',str(error)),)) from error
        raise
    if before != _hash(database):
        raise RunnerError('Application database changed during portfolio calculation')
    return result
