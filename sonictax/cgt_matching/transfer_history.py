"""Source-bound transfer reviews feeding the existing share input adapter.

The primary path carries one reviewed pool balance at the broker transfer date.
Legacy original-acquisition reviews remain supported. Overlapping earlier activity
requires reconciliation; broker opening facts are never changed.
"""
import hashlib
import json
from dataclasses import dataclass, replace
from datetime import date
from decimal import Context, Decimal, localcontext

from .preparation import decode_source_attributes
from cgt_db.security_transfers import transfers, reconcile
from .models import PoolKey, SourceRef, Transaction, OpeningPoolPosition


@dataclass(frozen=True)
class TransferAcquisitionAudit:
    transaction: Transaction
    transfer_token: tuple
    transfer_occurrences: tuple
    provenance: str


@dataclass(frozen=True)
class TransferPoolOpeningAudit:
    opening: OpeningPoolPosition
    transfer_token: tuple
    transfer_occurrences: tuple
    provenance: str


def _scope(profile):
    return profile.owner_id, profile.capacity, tuple(sorted(profile.taxable_accounts))


def _day(row):
    from .database import _day as parse_day
    return parse_day(row.attributes['date'], 'transfer')


def _key(profile, row):
    conid = row.attributes['conid']
    return PoolKey(profile.owner_id, profile.capacity,
        *profile.pool_mappings.get(conid, ('IBKR:conid:' + conid, 'ordinary')))


def _review(profile, kind, tokens):
    return next((r for r in profile.securities_transfer_reviews if
        r.get('kind') == kind and r.get('tokens') == tokens and r.get('scope') == _scope(profile)), None)


def internal_pair_supported(profile, pair):
    """Reuse saved account ownership/capacity, not a per-movement approval.

    ShareConfirmations maps its explicitly included taxable accounts to one
    investor/capacity. Broker reconciliation supplies the movement evidence.
    A broker INTERNAL label alone, or an account outside that scope, cannot.
    """
    return (profile is not None and getattr(profile, 'all_accounts_included', False) is True
        and bool(profile.owner_id.strip()) and bool(profile.capacity.strip())
        and all(r.identity[1] in profile.taxable_accounts for r in pair))


def _lots(row, lots, reason, confirmed):
    from .engine import _number
    if confirmed is not True or not isinstance(reason, str) or not reason.strip():
        raise ValueError('Confirm complete original buy-only history and provide acquisition evidence provenance')
    if not isinstance(lots, tuple) or not lots:
        raise ValueError('Supply original acquisition date, quantity and allowable GBP cost for every lot')
    for lot in lots:
        if not isinstance(lot, tuple) or len(lot) != 3:
            raise ValueError('Each acquisition needs date, exact quantity and total allowable GBP cost')
        day, quantity, cost = lot
        if type(day) is not date or not date(2008, 4, 6) <= day <= _day(row):
            raise ValueError('Original acquisition dates must be supported dates on/before arrival; pre-2008 history needs separate review')
        _number(quantity, positive=True)
        _number(cost)
    with localcontext(Context(prec=200)):
        total = sum((lot[1] for lot in lots), Decimal(0))
    if total != Decimal(row.attributes['quantity']):
        raise ValueError('Original acquisition quantities must exactly equal the incoming transfer quantity')


def _pool_cost(review):
    from .engine import _number
    if review.get('confirmed') is not True:
        raise ValueError('Save a reviewed UK cost carried into this holding')
    if not isinstance(review['cost'], Decimal) or not review['cost'].is_finite() or review['cost'] < 0:
        raise ValueError('Enter a non-negative total UK cost in GBP')
    _number(review['cost'], fractional_places=40)


def transfer_cost_review(profile, token):
    return _review(profile, 'pool_cost', (token,)) or _review(profile, 'acquisitions', (token,))


def isa_review(profile, row):
    return _review(profile,'isa_withdrawal',(row.token,)) if profile else None


def isa_withdrawal_candidate(profile, row):
    attrs = row.attributes
    return (attrs['assetCategory'] == 'STK' and attrs['direction'] == 'IN' and bool(attrs.get('conid'))
            and attrs['type'] in ('INTERNAL', 'FOP') and row.identity[1] in profile.taxable_accounts
            and bool(attrs.get('account')) and attrs['account'] not in profile.taxable_accounts)


def _validate_isa(profile,row,review):
    from .engine import _number
    if (not isa_withdrawal_candidate(profile, row)
            or review.get('origin_is_isa') is not True or review.get('confirmed') is not True
            or not isinstance(review.get('evidence'),str) or not review['evidence'].strip()):
        raise ValueError('Confirm the separate ISA origin and withdrawal-date market valuation with supporting evidence')
    _number(review['quantity'],positive=True);_number(review['value_gbp'])
    if review['quantity'] != Decimal(row.attributes['quantity']):
        raise ValueError('Reviewed ISA quantity must reconcile exactly to the broker arrival')
    if type(review['effective_date']) is not date or review['effective_date']!=_day(row):
        raise ValueError('Reviewed ISA withdrawal date must reconcile to the dated broker arrival')


def save_isa_withdrawal(db,token,quantity,effective_date,value_gbp,evidence,confirmed,expected_scope, *,
                        expected_revision=None):
    from .application_confirmations import load_share_confirmations
    profile=load_share_confirmations(db)
    if profile is None or _scope(profile)!=expected_scope:
        raise ValueError('Investor/account scope changed; reopen the ISA withdrawal review')
    rows=transfers(db)
    row=next((r for r in rows if r.token==token),None)
    if row is None or len([r for r in rows if r.identity==row.identity])!=1:
        raise ValueError('ISA withdrawal source changed; review the current broker transfer version')
    review=dict(kind='isa_withdrawal',tokens=(token,),scope=_scope(profile),quantity=quantity,
        effective_date=effective_date,value_gbp=value_gbp,evidence=evidence,
        origin_is_isa=confirmed,confirmed=confirmed)
    _validate_isa(profile,row,review)
    _save(db,profile,review,expected_revision=expected_revision)


def _isolated_bill_transfers(db, profile, rows):
    """Prove these custody records cannot change the share/option pools."""
    bills = [row for row in rows if row.attributes.get('assetCategory') == 'BILL']
    if not bills or profile is None or not profile.all_accounts_included:
        return set()
    from .treasury_bills import bill_identity
    events = [(kind, decode_source_attributes(raw)) for kind, raw in db.execute(
        """SELECT t.kind,v.attributes_json FROM source_versions v JOIN broker_transactions t
           ON t.id=v.transaction_id WHERE t.kind IN ('trade','corporate_action')""")]
    events.extend(('transfer', row.attributes) for row in rows)
    isolated = set()
    for row in bills:
        attrs = row.attributes
        identity = bill_identity(attrs)
        quantity = Decimal(attrs['quantity'])
        if (identity is None or row.identity[1] not in profile.taxable_accounts
                or attrs.get('type') != 'FOP'
                or attrs.get('direction') not in ('IN', 'OUT')
                or not quantity.is_finite() or not quantity
                or (quantity > 0) != (attrs['direction'] == 'IN')
                or sum(other.identity == row.identity for other in rows) != 1
                or attrs['conid'] in profile.pool_mappings):
            continue
        related = [(kind, item) for kind, item in events if any(
            item.get(key) == attrs.get(key) for key in ('conid', 'cusip', 'isin') if attrs.get(key))]
        action_ids = {item['actionID'] for _, item in related if item.get('actionID')}
        if not any(item.get('underlyingConid') == attrs['conid'] for _, item in events) and all(
                bill_identity(item) == identity and (kind != 'corporate_action' or item.get('type') == 'TM')
                for kind, item in related) and all(
                bill_identity(item) == identity for _, item in events
                if item.get('actionID') in action_ids):
            isolated.add(row.token)
    return isolated


def review_status(db, profile, through=None, *, incoming_through=None, share_calculation=False):
    """Global editor inventory, with date scoping only for calculation consumers."""
    rows = transfers(db)
    pairs, external, exceptions = reconcile(rows)
    isolated = _isolated_bill_transfers(db, profile, rows) if share_calculation else set()
    problems = []
    relevant = lambda row: through is None or _day(row) <= through
    for row, reason in exceptions:
        if relevant(row) and row.token not in isolated:
            review=isa_review(profile,row)
            if review is not None and sum(r.identity==row.identity for r in rows)==1:
                try:
                    _validate_isa(profile,row,review)
                    continue
                except (ValueError,KeyError) as error:
                    reason='Correct saved ISA withdrawal review: '+str(error)
            problems.append((row, reason))
    for pair in pairs:
        review = _review(profile, 'same_owner', tuple(r.token for r in pair)) if profile else None
        valid = (review is not None and review.get('confirmed') is True and
            isinstance(review.get('reason'), str) and bool(review['reason'].strip()) and
            all(r.identity[1] in profile.taxable_accounts for r in pair))
        if relevant(pair[0]) and not (valid or internal_pair_supported(profile, pair)):
            problems.append((pair[0], 'Save both accounts in the same investor/taxable-capacity scope under Account and share history; the broker OUT/IN records already reconcile'))
    selected_external = []
    for row in external:
        if not relevant(row):
            continue
        if isa_review(profile,row) is not None:
            try:
                _validate_isa(profile,row,isa_review(profile,row))
            except (ValueError,KeyError) as error:
                problems.append((row,'Correct saved ISA withdrawal review: '+str(error)))
            continue
        review = transfer_cost_review(profile, row.token) if profile and row.identity[1] in profile.taxable_accounts else None
        if (incoming_through is not None and _day(row) > incoming_through and
                (review is None or review.get('kind') != 'acquisitions')):
            continue  # Custody arrivals are not 30-day look-ahead acquisitions.
        selected_external.append(row)
        if review is None:
            problems.append((row, 'Enter the total reviewed UK cost carried in for {} units on {}; broker transfer values are not verified UK costs'.format(row.attributes['quantity'], row.attributes['date'])))
        else:
            try:
                if review['kind'] == 'pool_cost':
                    _pool_cost(review)
                else:
                    _lots(row, review['lots'], review['reason'], review['confirmed'])
            except (ValueError, KeyError) as error:
                problems.append((row, 'Correct saved acquisition review: ' + str(error)))
    return pairs, tuple(selected_external), tuple(problems)


def _save(db, profile, review, *, expected_revision=None):
    from .application_confirmations import save_share_confirmations
    # Replacing the same exact source scope allows corrections. Older source
    # versions/ownership scopes remain retained and cannot apply accidentally.
    prior = tuple(r for r in profile.securities_transfer_reviews if not
        (r.get('kind') == review['kind'] and r.get('tokens') == review['tokens'] and r.get('scope') == review['scope']))
    save_share_confirmations(db, replace(profile, securities_transfer_reviews=prior + (review,)),
        expected_revision=expected_revision)


def save_acquisitions(db, token, lots, reason, confirmed, expected_scope):
    from .application_confirmations import load_share_confirmations
    profile = load_share_confirmations(db)
    if profile is None or _scope(profile) != expected_scope:
        raise ValueError('Investor/account scope changed; reopen the transfer review')
    rows = reconcile(transfers(db))[1]
    row = next((r for r in rows if r.token == token), None)
    if row is None or row.identity[1] not in profile.taxable_accounts:
        raise ValueError('Incoming transfer source changed or account is outside the saved taxable scope')
    _lots(row, lots, reason, confirmed)
    _save(db, profile, dict(kind='acquisitions', tokens=(token,), scope=_scope(profile),
        lots=lots, reason=reason, confirmed=True))


def save_transfer_cost(db, token, cost, expected_scope, *, expected_revision=None):
    """One reviewed pool balance at the evidenced arrival date, never a buy."""
    from .application_confirmations import load_share_confirmations
    profile = load_share_confirmations(db)
    if profile is None or _scope(profile) != expected_scope:
        raise ValueError('Investor/account scope changed; reopen the transfer review')
    row = next((r for r in reconcile(transfers(db))[1] if r.token == token), None)
    if row is None or row.identity[1] not in profile.taxable_accounts:
        raise ValueError('Incoming transfer source changed or account is outside the saved taxable scope')
    review = dict(kind='pool_cost', tokens=(token,), scope=_scope(profile), cost=cost,
        reason='Investor-entered reviewed UK cost carried in at the broker transfer date', confirmed=True)
    _pool_cost(review)
    _save(db, profile, review, expected_revision=expected_revision)


def confirm_same_owner(db, tokens, reason, confirmed, expected_scope, *, expected_revision=None):
    from .application_confirmations import load_share_confirmations
    profile = load_share_confirmations(db)
    if profile is None or _scope(profile) != expected_scope:
        raise ValueError('Investor/account scope changed; reopen the internal transfer review')
    pair = next((pair for pair in reconcile(transfers(db))[0] if tuple(r.token for r in pair) == tokens), None)
    if (pair is None or any(r.identity[1] not in profile.taxable_accounts for r in pair)
            or confirmed is not True or not isinstance(reason, str) or not reason.strip()):
        raise ValueError('Confirm both exact transfer legs belong to this investor in the same taxable capacity, with no beneficial ownership change')
    _save(db, profile, dict(kind='same_owner', tokens=tokens, scope=_scope(profile), reason=reason, confirmed=True),
          expected_revision=expected_revision)


def acquisition_inputs(db, request, transactions):
    """Validate source-bound pool balances or legacy original acquisitions.

    Synthetic references identify investor evidence, never broker executions.
    Pool balances use their transfer date; legacy purchases retain original dates.
    The existing coverage/lifecycle/fees/FX gates still apply to broker history.
    """
    from types import SimpleNamespace
    from .database import DatabaseAdapterError
    from .partial_shares import PARTIAL_EXCLUSION_REASON
    assignments = [a for a in request.account_assignments.values() if a.taxable_account_confirmed]
    if not assignments:
        return (), {}, (), ()
    owners = {(a.owner_id, a.capacity) for a in assignments}
    rows = transfers(db)
    if not rows:
        return (), {}, (), ()
    if len(owners) != 1:
        raise DatabaseAdapterError('Securities transfer history: multiple owners/capacities require separate ownership review')
    owner, capacity = next(iter(owners))
    mappings = {conid: (s.company_id, s.share_class) for (category, conid), s in
        request.security_assignments.items() if category == 'STK' and s.ordinary_share_confirmed}
    profile = SimpleNamespace(owner_id=owner, capacity=capacity,
        all_accounts_included=request.account_universe_confirmed,
        taxable_accounts=tuple(k for k, a in request.account_assignments.items() if a.taxable_account_confirmed),
        securities_transfer_reviews=request.securities_transfer_reviews, pool_mappings=mappings)
    unused, external, problems = review_status(db, profile, request.coverage.complete_through,
        incoming_through=request.disposals_through, share_calculation=True)
    if problems:
        row, reason = problems[0]
        raise DatabaseAdapterError('Securities transfer history: {} {} {}: {}'.format(
            row.attributes.get('symbol', row.attributes.get('conid', '')), _day(row), row.identity[1], reason))
    additions, starts, used, audits, openings = [], {}, set(), [], []
    source_history = None
    for row in external:
        if _day(row) > request.coverage.complete_through:
            continue
        key = _key(profile, row)
        conid = row.attributes['conid']
        security = request.security_assignments.get(('STK', conid))
        excluded = request.limit_to_coverage and security is not None and (
            security.exclusion_reason == PARTIAL_EXCLUSION_REASON)
        if not excluded and (security is None or not security.ordinary_share_confirmed):
            raise DatabaseAdapterError('Securities transfer history: confirm supported investment treatment for ' + row.attributes.get('symbol', conid))
        review = transfer_cost_review(profile, row.token)
        # Check all retained versions, including activity outside the broker
        # calculation window: reviewed history must not duplicate imported buys
        # or silently ignore a pre-arrival disposal/action.
        prior_source = False
        from .database import _day as parse_day, _timestamp_day
        if source_history is None:
            source_history = {}
            for kind, raw in db.execute(
                    "SELECT t.kind,v.attributes_json FROM source_versions v JOIN broker_transactions t "
                    "ON t.id=v.transaction_id WHERE t.kind IN ('trade','corporate_action')"):
                attrs = decode_source_attributes(raw, readonly=True)
                if attrs.get('assetCategory') == 'STK':
                    source_history.setdefault(attrs.get('conid'), []).append((kind, attrs))
        for kind, attrs in source_history.get(conid, ()):
            day = parse_day(attrs.get('tradeDate'), 'trade') if kind == 'trade' else _timestamp_day(attrs.get('dateTime'), 'corporate action')
            if day <= _day(row):
                prior_source = True
        if (key in used or any(p.key == key for p in request.opening_positions)
                or prior_source or any(t.key == key and t.trade_date <= _day(row) for t in transactions)):
            raise DatabaseAdapterError('Securities transfer history: overlapping original acquisitions/openings or repeated incoming holding require separate reconciliation for ' + conid)
        used.add(key)
        if excluded:
            # Ownership, version, cost and overlap checks still apply. The
            # retained review is evidence only for this excluded pool.
            continue
        if review['kind'] == 'pool_cost':
            opening = OpeningPoolPosition(key, _day(row), Decimal(row.attributes['quantity']),
                review['cost'], review['reason'] + '; transfer ' + repr(row.token), True)
            openings.append(opening)
            audits.append(TransferPoolOpeningAudit(opening, row.token, row.occurrences, review['reason']))
            continue
        digest = hashlib.sha256(json.dumps([row.token, str(review)], ensure_ascii=False).encode('utf8')).hexdigest()
        identifier = hashlib.sha256(json.dumps(row.identity).encode('utf8')).hexdigest()
        starts[key] = min(request.coverage.history_start, min(lot[0] for lot in review['lots']))
        for index, (day, quantity, cost) in enumerate(review['lots']):
            additions.append(Transaction(SourceRef('transfer-history:' + identifier + ':' + str(index), digest),
                key, day, 'buy', quantity, cost, Decimal(0), 'reviewed-history:' + row.identity[1]))
            audits.append(TransferAcquisitionAudit(additions[-1], row.token, row.occurrences, review['reason']))
    for row in rows:
        review=isa_review(profile,row)
        if review is None or review['effective_date']>request.coverage.complete_through:
            continue
        _validate_isa(profile,row,review)
        key=_key(profile,row)
        security=request.security_assignments.get(('STK',row.attributes['conid']))
        if security is None or not security.ordinary_share_confirmed:
            raise DatabaseAdapterError('Securities transfer history: confirm supported investment treatment for the ISA withdrawal')
        identifier=hashlib.sha256(json.dumps(row.identity).encode('utf8')).hexdigest()
        digest=hashlib.sha256(str(review).encode('utf8')).hexdigest()
        transaction=Transaction(SourceRef('transfer-history:isa:'+identifier,digest),key,
            review['effective_date'],'buy',review['quantity'],review['value_gbp'],Decimal(0),
            'reviewed-isa-withdrawal:'+row.identity[1])
        additions.append(transaction)
        audits.append(TransferAcquisitionAudit(transaction,row.token,row.occurrences,
            'Reviewed ISA withdrawal market valuation: '+review['evidence']))
    return tuple(additions), starts, tuple(audits), tuple(openings)


def save_transfer_costs(db, amounts, expected_scope, *, expected_revision=None):
    """Validate every entered row before one atomic profile save."""
    from .application_confirmations import load_share_confirmations, save_share_confirmations
    profile = load_share_confirmations(db)
    if profile is None or _scope(profile) != expected_scope:
        raise ValueError('Investor/account scope changed; reopen the transfer review')
    rows = {r.token: r for r in reconcile(transfers(db))[1]}
    reviews = list(profile.securities_transfer_reviews)
    for token, cost in amounts.items():
        row = rows.get(token)
        if row is None or row.identity[1] not in profile.taxable_accounts:
            raise ValueError('Incoming transfer source changed; reopen the review')
        prior = transfer_cost_review(profile, token)
        if prior is not None:
            with localcontext(Context(prec=200)):
                old = prior['cost'] if prior['kind']=='pool_cost' else sum((lot[2] for lot in prior['lots']), Decimal(0))
            if old == cost:
                continue  # Preserve legacy evidence and unchanged saved costs.
        review = dict(kind='pool_cost', tokens=(token,), scope=_scope(profile), cost=cost,
            reason='Investor-entered reviewed UK cost carried in at the broker transfer date', confirmed=True)
        _pool_cost(review)
        reviews = [r for r in reviews if not (r.get('kind')=='pool_cost' and
            r.get('tokens')==(token,) and r.get('scope')==expected_scope)]
        reviews.append(review)
    if tuple(reviews) != profile.securities_transfer_reviews:
        save_share_confirmations(db, replace(profile, securities_transfer_reviews=tuple(reviews)),
                                 expected_revision=expected_revision)
