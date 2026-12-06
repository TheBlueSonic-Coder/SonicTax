"""Select existing application versions and bound independent calculations."""
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date
import re


from .preparation import decode_source_attributes, _source_snapshot_for
_excluded_sources = ContextVar('excluded_conflicting_sources', default=None)
_execution_amounts = frozenset({'netCash', 'proceeds', 'tradeMoney', 'tradePrice', 'ibCommission'})
_investment_cash = frozenset({'Dividends', 'Payment In Lieu Of Dividends', 'Withholding Tax'})
_interest_cash = frozenset({'Broker Interest Received', 'Broker Interest Paid'})


def _path(db):
    return next(row[2] for row in db.execute('PRAGMA database_list') if row[1] == 'main')


@contextmanager
def source_scope(db, ids):
    """Omit identified records in one consumer, without choosing a version."""
    if not ids:
        yield
        return
    token = _excluded_sources.set((_path(db), excluded_source_ids(db) | frozenset(ids)))
    try:
        yield
    finally:
        _excluded_sources.reset(token)


def excluded_source_ids(db):
    scope = _excluded_sources.get()
    return scope[1] if scope and scope[0] == _path(db) else frozenset()


def application_versions(db, profile, *, omit_pending=False):
    from .application_request import effective_share_confirmations
    from .database import _select_versions

    choices = (effective_share_confirmations(db, profile).version_selections if profile
               else automatic_version_selections(db))
    if omit_pending:
        pending = unresolved_versions(db, choices)
        with source_scope(db, pending):
            return _select_versions(db, choices), pending
    return _select_versions(db, choices)


def conflicting_versions(db):
    snapshot = _source_snapshot_for(db, pinned_only=True)
    if snapshot is not None and snapshot['conflicting_versions'] is not None:
        return snapshot['conflicting_versions']
    rows = tuple(db.execute(
            'SELECT t.id,v.id,t.kind,v.attributes_json FROM broker_transactions t '
            'JOIN source_versions v ON v.transaction_id=t.id WHERE t.id IN '
            '(SELECT transaction_id FROM source_versions GROUP BY transaction_id HAVING count(*)>1) '
            'ORDER BY t.id,v.id'))
    if snapshot is not None:
        snapshot['conflicting_versions'] = rows
    return rows


def automatic_version_selections(db, profile=None):
    """Use the earliest version when only the execution reference differs."""
    from .database import VersionSelection

    if profile is not None and profile.reviewed_requests:
        return {}
    saved = profile.version_selections if profile is not None else {}
    groups = {}
    for tid, vid, _, raw in conflicting_versions(db):
        if tid not in saved:
            attrs = decode_source_attributes(raw)
            attrs.pop('rtn', None)
            groups.setdefault(tid, []).append((vid, attrs))
    return {tid: VersionSelection(rows[0][0], tuple(vid for vid, _ in rows),
                'Application source equivalence: only rtn execution metadata differs; '
                'all other attributes identical; every version retained')
            for tid, rows in groups.items() if all(attrs == rows[0][1] for _, attrs in rows[1:])}


def unresolved_versions(db, choices):
    from .database import VersionSelection

    groups = {}
    for tid, vid, kind, raw in conflicting_versions(db):
        groups.setdefault(tid, []).append((vid, kind, decode_source_attributes(raw)))
    pending = {}
    for tid, rows in groups.items():
        choice = choices.get(tid)
        ids = tuple(row[0] for row in rows)
        if not (isinstance(choice, VersionSelection) and type(choice.version_id) is int
                and choice.version_id in ids and isinstance(choice.acknowledged_version_ids, tuple)
                and tuple(sorted(choice.acknowledged_version_ids)) == ids
                and isinstance(choice.reason, str) and choice.reason.strip()):
            pending[tid] = rows
    return pending


def independent_source_scopes(db, profile):
    """Exclude only evidenced, financially unrelated inputs from a component."""
    from .application_request import effective_share_confirmations
    from .database import _day, _verify_files
    from .preparation import TaxableShareDistribution

    scopes = {name: set() for name in ('shares', 'options', 'income')}
    if profile is None or profile.reviewed_requests:
        return scopes
    effective = effective_share_confirmations(db, profile)
    pending = unresolved_versions(db, effective.version_selections)
    if not pending:
        return scopes
    sources = [(kind, decode_source_attributes(raw)) for kind, raw in db.execute(
        'SELECT t.kind,v.attributes_json FROM broker_transactions t JOIN source_versions v ON v.transaction_id=t.id')]
    accounts = {row[0] for row in db.execute('SELECT broker_account_id FROM accounts')}
    _, parsed, _ = _verify_files(db, accounts)
    rebates = set()
    rebate_transactions = set()
    for document in parsed.values():
        for statement in document.statements:
            account = statement.attributes['accountId']
            for row in statement.records + statement.ancillary_records:
                attrs = row.attributes
                for description in (attrs.get('activityDescription', ''), attrs.get('description', '')):
                    if re.search(r'commission\s*rebate', description, re.IGNORECASE):
                        day = re.search(r'\d{4}-\d{2}-\d{2}', description)
                        rebates.add((account, day.group() if day else None))
                        rebate_transactions.add((account, attrs.get('transactionID')))
    action_ids = {a['actionID'] for kind, a in sources if kind == 'corporate_action' and a.get('actionID')}
    option_underlyings = {a.get('underlyingConid') for kind, a in sources
                          if kind == 'trade' and a.get('assetCategory') == 'OPT'}
    bridge_underlyings = {a.get('underlyingConid') for kind, a in sources if kind == 'trade'
                          and a.get('assetCategory') == 'OPT' and
                          ('A' in a.get('notes', '').split(';') or 'Ex' in a.get('notes', '').split(';'))}
    saved_bridge_sources = set()
    for table, columns in (
            ('option_share_bridges', ('assignment_transaction_id', 'share_transaction_id')),
            ('option_premium_allocations', ('premium_transaction_id',))):
        if db.execute('SELECT 1 FROM sqlite_master WHERE type="table" AND name=?', (table,)).fetchone():
            saved_bridge_sources.update(tid for row in db.execute(
                'SELECT ' + ','.join(columns) + ' FROM ' + table) for tid in row)
    distribution_parents = {item.parent_conid for item in profile.corporate_action_reviews
                            if isinstance(item, TaxableShareDistribution)}
    for tid, versions in pending.items():
        _, kind, attrs = versions[0]
        changed = {key for _, _, other in versions[1:] for key in attrs.keys() | other.keys()
                   if (key in attrs, attrs.get(key)) != (key in other, other.get(key))} - {'rtn'}
        account = attrs.get('accountId')
        if account not in profile.taxable_accounts or tid in saved_bridge_sources or not changed:
            continue
        # Futures executions have their own source-version review. Keep
        # standalone amount conflicts out of unrelated calculation branches.
        if (kind == 'trade' and attrs.get('assetCategory') in ('FUT', 'FOP')
                and changed <= _execution_amounts | {'cost', 'fifoPnlRealized', 'mtmPnl'}
                and attrs.get('transactionType') == 'ExchTrade' and not attrs.get('positionActionID')
                and (account, _day(attrs.get('tradeDate'), 'conflicting futures execution').isoformat()) not in rebates
                and (account, None) not in rebates):
            for scope in scopes.values():
                scope.add(tid)
            continue
        if (kind == 'trade' and changed <= _execution_amounts and attrs.get('transactionType') == 'ExchTrade'
                and attrs.get('levelOfDetail') == 'EXECUTION' and not attrs.get('positionActionID')
                and attrs.get('notes', '') in ('', 'P')):
            day = _day(attrs.get('tradeDate'), 'conflicting execution')
            if (account, day.isoformat()) in rebates or (account, None) in rebates:
                continue
            asset, conid = attrs.get('assetCategory'), attrs.get('conid')
            if asset == 'OPT':
                scopes['income'].add(tid)
                if attrs.get('underlyingConid') and attrs['underlyingConid'] not in bridge_underlyings:
                    scopes['shares'].add(tid)
            elif asset == 'STK' and conid:
                if not attrs.get('issuerCountryCode') and conid not in distribution_parents:
                    scopes['income'].add(tid)
                if conid not in option_underlyings:
                    scopes['options'].add(tid)
        elif (kind == 'cash' and changed == {'amount'} and
              (account, attrs.get('transactionID')) not in rebate_transactions and
              (attrs.get('type') in _investment_cash and attrs.get('actionID') not in action_ids
               or attrs.get('type') in _interest_cash and not attrs.get('actionID') and not attrs.get('conid'))):
            scopes['shares'].add(tid)
            scopes['options'].add(tid)
    return scopes
