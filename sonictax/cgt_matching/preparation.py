"""Small, explicit input policies for the read-only database adapter.

No tax classifications are inferred here. Monetary results are still calculated
by the existing standalone share matcher.
"""
from dataclasses import dataclass, replace
from contextlib import closing, contextmanager
from contextvars import ContextVar
from pathlib import Path
from datetime import date, datetime, timedelta
from decimal import Context, Decimal, ROUND_HALF_UP, localcontext
from typing import Optional
from fractions import Fraction
from tempfile import TemporaryDirectory
from threading import Lock
from types import MappingProxyType
import json
import re
import sqlite3

from .models import Coverage, FxRate, OpeningPoolPosition, PoolKey, SourceRef, PoolMovement
from .engine import calculate, _number


_SOURCE_SNAPSHOT = ContextVar('calculation_source_snapshot', default=None)
_SOURCE_KEYS = ('verified', 'catalogue', 'fx_evidence', 'account_lifecycle',
                'conflicting_versions', 'rebate_evidence', 'security_transfers',
                'occurrence_context', 'ancillary_exclusions')


def _new_snapshot(database, digest, copy=None):
    return dict.fromkeys(_SOURCE_KEYS) | dict(database=database, copy=copy, sha256=digest,
        parsed_documents={}, source_dates={}, decoded_versions={}, dependency_digests={},
        source_selections={}, inactive_activity={}, rebate_executions=[], cash_ledgers={},
        option_lifecycles={}, share_executions={})


@contextmanager
def _activate_snapshot(state):
    token = _SOURCE_SNAPSHOT.set(state)
    try:
        yield
    finally:
        _SOURCE_SNAPSHOT.reset(token)


class CalculationSource:
    """One private SQLite snapshot and its prepared evidence for a store revision."""

    def __init__(self):
        self._lock = Lock()
        self._folder = self._state = None

    def close(self):
        with self._lock:
            self._clear()

    def _clear(self):
        if self._folder is not None:
            self._folder.cleanup()
        self._folder = self._state = None

    @contextmanager
    def read(self, database):
        from cgt_db.repository import database_revision
        from .database import _readonly_connection
        from .runner import _file_hash, RunnerError
        with self._lock:
            # Pin the live rollback-journal view during identity and backup.
            with closing(_readonly_connection(database, use_snapshot=False)) as source:
                source.execute('SELECT name FROM sqlite_master LIMIT 1').fetchone()
                digest = _file_hash(database)
                if self._state is None or (database, digest) != (self._state['database'], self._state['sha256']):
                    self._clear()
                    self._folder = TemporaryDirectory(prefix='sonictax-calculation-')
                    copy = Path(self._folder.name).resolve() / 'application.sqlite'
                    revision = database_revision(source)
                    with closing(sqlite3.connect(copy)) as target:
                        source.backup(target)
                    self._state = _new_snapshot(database, digest, copy)
                    self._state['source_revision'] = revision
            # The child carries year/method-specific evidence such as HMRC lookups.
            state = self._state.copy()
            with _activate_snapshot(state):
                yield
                if _file_hash(database) != digest:
                    self._clear()
                    raise RunnerError('Application database changed during combined Calculate')
                for key in _SOURCE_KEYS:
                    self._state[key] = state[key]

    @contextmanager
    def prepared_read(self, connection):
        """Reuse prepared sources for the exact live read transaction."""
        from cgt_db.repository import database_revision
        if not connection.in_transaction or connection.execute('PRAGMA query_only').fetchone() != (1,):
            raise ValueError('Source preparation requires a read-only transaction.')
        path = next(row[2] for row in connection.execute('PRAGMA database_list') if row[1] == 'main')
        database = Path(path).resolve()
        # Compare the original SQLite image, including its headers and committed
        # WAL pages. A backup can have a different header from its source.
        revision = database_revision(connection)
        # The read transaction is already open. A calculation may hold the
        # source lock while trying to open its own reader behind a writer.
        acquired = self._lock.acquire(blocking=False)
        try:
            cached = self._state if acquired else None
            shared = cached is not None and (cached['database'], cached['source_revision']) == (database, revision)
            state = cached.copy() if shared else _new_snapshot(database, None)
            state.update(copy=None, read_connection=connection)
            with _activate_snapshot(state):
                yield revision
                if shared:
                    for key in _SOURCE_KEYS:
                        cached[key] = state[key]
        finally:
            if acquired:
                self._lock.release()


@contextmanager
def source_snapshot(database, *, pinned=False, source=None):
    """Bind calculation readers to one verified database revision."""
    from .runner import _file_hash, RunnerError
    database = Path(database).resolve()
    if pinned:
        owner = source or CalculationSource()
        try:
            with owner.read(database):
                yield
        finally:
            if source is None:
                owner.close()
        return
    digest = _file_hash(database)
    with _activate_snapshot(_new_snapshot(database, digest)):
        yield
        if _file_hash(database) != digest:
            raise RunnerError('Application database changed during source snapshot')


def snapshot_path(path):
    state = _SOURCE_SNAPSHOT.get()
    return state['copy'] if state and state['copy'] and path == state['database'] else path


def database_path(connection):
    """Return the investor path for sidecar inputs, including on a private copy."""
    path = next(row[2] for row in connection.execute('PRAGMA database_list') if row[1] == 'main')
    state = _SOURCE_SNAPSHOT.get()
    return str(state['database']) if state and state['copy'] and Path(path) == state['copy'] else path


def _source_snapshot_for(connection, *, pinned_only=False):
    state = _SOURCE_SNAPSHOT.get()
    if state is None or (pinned_only and state['copy'] is None):
        return None
    if 'read_connection' in state:
        return state if connection is state['read_connection'] and connection.in_transaction else None
    path = next(row[2] for row in connection.execute('PRAGMA database_list') if row[1] == 'main')
    if not path or Path(path).resolve() != (state['copy'] or state['database']):
        return None
    if state['copy'] is None:
        from .runner import _file_hash, RunnerError
        if _file_hash(state['database']) != state['sha256']:
            raise RunnerError('Application database changed before source snapshot reuse')
    return state


def decode_source_attributes(payload, *, readonly=False):
    """Share exact source strings with readers and copy for callers that edit."""
    snapshot = _SOURCE_SNAPSHOT.get()
    if snapshot is None:
        return json.loads(payload)
    decoded = snapshot['decoded_versions']
    if payload in decoded:
        attrs, view = decoded[payload]
        return view if readonly else attrs.copy()
    attributes = json.loads(payload)
    if isinstance(attributes, dict) and all(isinstance(value, str) for value in attributes.values()):
        attrs = attributes if readonly else attributes.copy()
        view = MappingProxyType(attrs)
        decoded[payload] = attrs, view
        if readonly:
            return view
    return attributes


def parsed_source_document(snapshot, file_id, digest, raw, parser):
    """Reuse parsing only, after the caller has checked the original byte hash.

    Parsing is not occurrence/account/coverage verification. Those checks retain
    their own gates and only they may populate snapshot['verified']. Failed
    parses are never cached.
    """
    if snapshot is None:
        return parser(raw)
    key = file_id, digest
    documents = snapshot['parsed_documents']
    if key not in documents:
        documents[key] = parser(raw)
    return documents[key]


def _source_date(value, layout='%d-%b-%y', fallback=None):
    """Reuse successfully parsed dates for the caller's exact accepted formats."""
    snapshot = _SOURCE_SNAPSHOT.get()
    dates = snapshot['source_dates'] if snapshot is not None and type(value) is str else None
    key = value, layout, fallback
    if dates is not None and key in dates:
        return dates[key]
    try:
        day = datetime.strptime(value, layout).date()
    except ValueError:
        if fallback is None:
            raise
        day = datetime.strptime(value, fallback).date()
    if dates is not None:
        dates[key] = day
    return day


@dataclass(frozen=True)
class MonthlyFxRate:
    currency: str
    month: str
    units_per_gbp: Decimal
    provenance: str
    reviewed: bool
    reviewed_gbp_per_unit: Optional[Decimal] = None
    reviewed_rate_direction: str = ''
    precision_policy: str = ''
    hmrc_source: str = ''
    review_provenance: str = ''


@dataclass(frozen=True)
class SourceFeeAssessment:
    version_id: int
    transaction_tax_gbp: Decimal
    reason: str


REBATE_CONVENTION = ('Application-defined equal allocation across same-account share and listed-option '
    'executions on the referenced trading date; estimation convention, not verified broker '
    'trade-level attribution; embedded execution commission credits retained')


@dataclass(frozen=True)
class CommissionRebateAllocation:
    source: SourceRef
    account_id: str
    rebate_transaction_id: str
    trading_date: date
    posting_date: date
    rebate_gbp: Decimal
    execution_count: int
    allocated_gbp: Decimal
    evidence: tuple
    convention: str = REBATE_CONVENTION


@dataclass(frozen=True)
class _RebateEvidence:
    coverage: dict
    representations: dict
    candidates: dict
    funds_executions: tuple
    has_description: bool


def _rebate_snapshot(connection, parsed_files):
    snapshot = _source_snapshot_for(connection, pinned_only=True)
    if snapshot is not None and snapshot['verified'] is not None and parsed_files == snapshot['verified'][1]:
        return snapshot
    return None


def _rebate_description(record):
    attrs = record.attributes
    return (attrs.get('activityDescription', '').startswith('Commission Rebate for ') or
            attrs.get('description', '').startswith(('Commission Rebate for ', 'COMMISSIONREBATE - ')))


def has_commission_rebate(connection, parsed_files):
    snapshot = _rebate_snapshot(connection, parsed_files)
    if snapshot is None:
        return any(_rebate_description(row) for parsed in parsed_files.values()
                   for statement in parsed.statements for row in statement.records + statement.ancillary_records)
    return _rebate_statement_evidence(connection, parsed_files, snapshot).has_description


def _rebate_statement_evidence(connection, parsed_files, snapshot):
    from .database import _day
    if snapshot is not None and snapshot['rebate_evidence'] is not None:
        return snapshot['rebate_evidence']
    coverage, representations, candidates = {}, {}, {}
    funds_executions = []
    has_description = False
    for file_id, parsed in parsed_files.items():
        digest = connection.execute('SELECT sha256 FROM imported_files WHERE id=?', (file_id,)).fetchone()[0]
        for statement in parsed.statements:
            account = statement.attributes['accountId']
            coverage.setdefault(account, []).append((_day(statement.attributes['fromDate'], 'statement'),
                _day(statement.attributes['toDate'], 'statement')))
            for record in statement.records + statement.ancillary_records:
                a = record.attributes
                identity = account, a.get('transactionID', '')
                if record.tag in ('CashTransaction', 'StatementOfFundsLine') and identity[1]:
                    representations.setdefault(identity, []).append(record)
                has_description = has_description or _rebate_description(record)
                if record.tag == 'StatementOfFundsLine':
                    text = a.get('activityDescription', '')
                    if a.get('assetCategory') in ('STK', 'OPT') and a.get('tradeID'):
                        funds_executions.append((account, a))
                else:
                    text = a.get('description', '')
                if text.startswith('Commission Rebate for '):
                    match = re.fullmatch(r'Commission Rebate for (\d{4}-\d{2}-\d{2})', text)
                elif text.startswith('COMMISSIONREBATE - '):
                    match = re.fullmatch(r'COMMISSIONREBATE - (\d{4}-\d{2}-\d{2}) FOR [A-Z]{3} \d{4}', text)
                else:
                    continue
                if match:
                    try:
                        day = date.fromisoformat(match[1])
                    except ValueError:
                        day = None  # The caller's window binds the malformed evidence.
                    candidates.setdefault(identity, []).append((record.tag, day, a, digest + ':' + record.locator))
    evidence = _RebateEvidence(coverage, representations, candidates, tuple(funds_executions), has_description)
    if snapshot is not None:
        snapshot['rebate_evidence'] = evidence
    return evidence


def _rebate_execution_evidence(connection, selected, evidence, snapshot):
    from .database import _day
    if snapshot is not None:
        for previous, prepared in snapshot['rebate_executions']:
            if previous == selected:
                return prepared
    kinds = dict(connection.execute('SELECT id,kind FROM broker_transactions'))
    attrs = {tid: decode_source_attributes(row[1], readonly=True) for tid, row in selected.items()}
    eligible = {}
    cash_by_identity, trade_ids_by_account = {}, {}
    def execution(a):
        return (a.get('levelOfDetail') == 'EXECUTION' and
            a.get('transactionType') == 'ExchTrade' and
            a.get('buySell') in ('BUY', 'SELL') and
            not (set(a.get('notes', '').split(';')) & {'A', 'Ex', 'Ep'}) and
            (a.get('assetCategory') == 'STK' or
             a.get('assetCategory') == 'OPT' and bool(a.get('listingExchange')) and
             a.get('putCall') in ('P', 'C') and bool(a.get('expiry')) and
             bool(a.get('conid')) and bool(a.get('multiplier'))))
    for tid, a in attrs.items():
        account = a.get('accountId')
        if a.get('tradeID'):
            trade_ids_by_account.setdefault(account, set()).add(a['tradeID'])
        if kinds[tid] == 'cash':
            cash_by_identity.setdefault((account, a.get('transactionID')), []).append(tid)
        elif kinds[tid] == 'trade' and execution(a):
            key = a['accountId'], _day(a['tradeDate'], 'rebate execution')
            eligible.setdefault(key, []).append(tid)
    missing = frozenset((account, _day(row['date'], 'funds execution'))
                        for account, row in evidence.funds_executions
                        if row['tradeID'] not in trade_ids_by_account.get(account, ()))
    prepared = attrs, eligible, cash_by_identity, missing
    if snapshot is not None:
        snapshot['rebate_executions'].append((dict(selected), prepared))
    return prepared


def commission_rebates(connection, selected, parsed_files, *, start=date.min, end=date.max):
    """Validate and allocate exact rebate evidence for this scope and date window."""
    from .database import _day, _timestamp_day
    snapshot = _rebate_snapshot(connection, parsed_files)
    evidence = _rebate_statement_evidence(connection, parsed_files, snapshot)
    attrs, eligible, cash_by_identity, missing_executions = _rebate_execution_evidence(
        connection, selected, evidence, snapshot)
    missing = set(missing_executions)
    invalid_day = start if start != date.min else date(1900, 1, 1)
    allocations, exceptions, resolved = [], [], set()
    with localcontext(Context(prec=200)):
        for (account, identifier), candidates in sorted(evidence.candidates.items()):
            rows = [(tag, day or invalid_day, a, location) for tag, day, a, location in candidates
                    if start <= (day or invalid_day) <= end]
            if not rows:
                continue
            days = {r[1] for r in rows}
            day = min(days)
            reason = None
            for record in evidence.representations[account, identifier]:
                a = record.attributes
                description = a.get('activityDescription', '') if record.tag == 'StatementOfFundsLine' else a.get('description', '')
                if not any(description == r[2].get('activityDescription', r[2].get('description', '')) for r in rows):
                    reason = 'Conflicting commission rebate descriptions'
            values, postings = set(), set()
            try:
                for tag, unused, a, locator in rows:
                    text = a.get('activityDescription', a.get('description', ''))
                    if day.isoformat() not in text:
                        reason = 'Invalid commission rebate referenced trading date'
                    values.add(Decimal(a['amount']))
                    raw = a.get('date') if tag == 'StatementOfFundsLine' else a.get('dateTime')
                    postings.add(_day(raw, 'rebate posting') if len(raw) == 9 else _timestamp_day(raw, 'rebate posting'))
                    if (a.get('currency') != 'GBP' or
                            (tag == 'StatementOfFundsLine' and a.get('activityCode') != 'ADJ') or
                            (tag == 'CashTransaction' and a.get('type') != 'Commission Adjustments') or
                            a.get('tradeID') or a.get('conid') or a.get('assetCategory')):
                        reason = 'Conflicting or unsupported GBP commission rebate evidence'
                if len(values) != 1 or len(days) != 1 or len(postings) != 1 or not identifier:
                    reason = 'Conflicting commission rebate identities, dates or amounts'
                amount = next(iter(values))
                if not amount.is_finite() or amount <= 0:
                    reason = 'Commission rebate must be a positive finite GBP amount'
                if day == date(1900, 1, 1) or (postings and day > min(postings)):
                    reason = 'Invalid commission rebate referenced trading date'
            except (ValueError, KeyError, ArithmeticError):
                reason = 'Invalid commission rebate amount or date evidence'
            targets = sorted(eligible.get((account, day), ()),
                key=lambda tid: (attrs[tid].get('transactionID', ''), selected[tid][0]))
            for tid in targets:
                variants = [decode_source_attributes(v[0]) for v in connection.execute(
                    'SELECT attributes_json FROM source_versions WHERE transaction_id=?', (tid,))]
                original = {k:v for k,v in attrs[tid].items() if k != 'rtn'}
                if any({k:v for k,v in x.items() if k != 'rtn'} != original for x in variants):
                    missing.add((account, day))
            if not targets or (account, day) in missing or not any(a <= day <= b for a,b in evidence.coverage.get(account, ())):
                reason = 'Commission rebate has no eligible executions or incomplete execution coverage'
            # Non-financial source-version differences may be selected by the
            # application's existing equivalence rule; cash disagreement cannot.
            for tid in cash_by_identity.get((account, identifier), ()):
                versions = [decode_source_attributes(v[0]) for v in connection.execute(
                    'SELECT attributes_json FROM source_versions WHERE transaction_id=?', (tid,))]
                if any(v != attrs[tid] for v in versions):
                    reason = 'Conflicting commission rebate source versions'
            if reason:
                exceptions.append('{}: account {} rebate {} referenced {} (no allocation)'.format(reason, account, identifier, day))
                continue
            # At least 18 fractional places; retain finer broker input precision.
            quantum = Decimal(1).scaleb(min(-18, amount.as_tuple().exponent))
            each = (amount / len(targets)).quantize(quantum)
            remaining = amount
            for index, tid in enumerate(targets):
                value = remaining if index == len(targets)-1 else each
                remaining -= value
                allocations.append(CommissionRebateAllocation(SourceRef(str(tid), str(selected[tid][0])), account,
                    identifier, day, next(iter(postings)), amount, len(targets), value,
                    tuple(sorted({r[3] for r in rows}))))
            resolved.add((account, identifier))
    return tuple(allocations), tuple(exceptions), frozenset(resolved)


def rebate_totals(allocations):
    result = {}
    with localcontext(Context(prec=200)):
        for a in allocations:
            result[a.source] = result.get(a.source, Decimal(0)) + a.allocated_gbp
    return result


def rebate_bridges(bridges, allocations, attributes):
    """Revalue the existing premium bridge in memory; never edit stored GBP reviews."""
    totals = rebate_totals(allocations)
    result = []
    with localcontext(Context(prec=200)):
        for b in bridges:
            premiums = []
            for p in b.premium_allocations:
                credit = totals.get(p.source, Decimal(0))
                # Stored source allocation is signed net premium/cost. Its exact
                # source proportion already defines the consumed opening part.
                source_total = Decimal(attributes[int(p.source.canonical_id)]['netCash']).copy_abs()
                fraction = p.allocated_source_amount.copy_abs() / source_total
                adjustment = credit * fraction
                if b.adjustment_target == 'acquisition_cost':
                    adjustment = -adjustment
                premiums.append(replace(p, gbp_adjustment=p.gbp_adjustment + adjustment,
                    allocation_method=p.allocation_method + ('; ' + REBATE_CONVENTION if credit else '')))
            result.append(replace(b, premium_allocations=tuple(premiums),
                gbp_adjustment=sum((p.gbp_adjustment for p in premiums), Decimal(0))))
    return tuple(result)


@dataclass(frozen=True)
class HistoryPeriod:
    start: date
    end: date
    reason: str


@dataclass(frozen=True)
class HistoricalCostTransfer:
    """Reviewed fixed GBP transfer from source-derived, buy-only parent history.

    This supports only a historical opening reconstruction, not general
    corporate-action tax treatment. In the explicitly reviewed whole-holding
    mode, child_cost_gbp must be None: all cost is derived from the source buys.
    """
    parent_key: PoolKey
    child_key: PoolKey
    effective_date: date
    child_quantity: Decimal
    child_cost_gbp: Optional[Decimal]
    source_refs: tuple
    provenance: str
    entire_parent_holding: bool = False


@dataclass(frozen=True)
class InPeriodCostTransfer(HistoricalCostTransfer):
    """Supported reviewed carryover, with common-date market-value evidence.

    Values are per share in one currency, never broker costBasisMoney.
    """
    valuation_date: Optional[date] = None
    parent_value: Optional[Decimal] = None
    child_value: Optional[Decimal] = None
    valuation_currency: str = ''
    treatment_reference: str = ''
    valuation_reference: str = ''
    reviewed: bool = False
    ratio_new: int = 0
    ratio_old: int = 0


@dataclass(frozen=True)
class ShareDistribution:
    """Reviewed dividend-in-specie acquisition; never deducts parent pool cost.

    The original child source supplies quantity and identity. Acquisition,
    valuation and explicitly reviewed daily FX reference dates remain distinct.
    """
    source: SourceRef
    effective_date: date
    valuation_date: date
    source_currency: str
    value_per_share: Decimal
    daily_fx_reference_date: date
    provenance: str
    reviewed: bool


@dataclass(frozen=True)
class TaxableShareDistribution(ShareDistribution):
    """Explicit foreign dividend-in-shares decision; one value for both legs."""
    parent_conid: str = ''
    treatment_reference: str = ''
    date_reference: str = ''
    owner_id: str = ''
    capacity: str = ''
    uk_dividend_confirmed: bool = False


def taxable_distribution_value(db, decision, fx_method, monthly_rates, versions, owner_id, capacity):
    """Attach the affected source to input-review failures for direct editing."""
    try:
        return _taxable_distribution_value(db, decision, fx_method, monthly_rates, versions, owner_id, capacity)
    except ValueError as error:
        error.source_refs = (decision.source,) if isinstance(getattr(decision, 'source', None), SourceRef) else ()
        raise


def _taxable_distribution_value(db, decision, fx_method, monthly_rates, versions, owner_id, capacity):
    """Shared source/date/FX validation and valuation, never broker cost basis."""
    from .database import _select_versions, _verify_files, _gbp_amount
    if (not isinstance(decision,TaxableShareDistribution) or decision.reviewed is not True or
            (decision.owner_id,decision.capacity)!=(owner_id,capacity) or
            not decision.treatment_reference.strip() or not decision.date_reference.strip() or
            not decision.provenance.strip() or not decision.parent_conid):
        raise ValueError('Taxable share distribution: supply supported treatment, date evidence and investor scope')
    if any(type(d) is not date for d in (decision.effective_date,decision.valuation_date,decision.daily_fx_reference_date)):
        raise ValueError('Taxable share distribution: supply the distribution, valuation and FX dates')
    try:
        _number(decision.value_per_share,positive=True)
    except ValueError as error:
        raise ValueError('Taxable share distribution: enter a positive distribution-date market value per new share') from error
    if decision.valuation_date!=decision.effective_date or fx_method not in ('ibkr_trade_date','hmrc_monthly'):
        raise ValueError('Taxable share distribution: supply distribution-date market value and a supported FX method')
    if not re.fullmatch('[A-Z]{3}',decision.source_currency):raise ValueError('Taxable share distribution: supply the valuation currency')
    selected,unused=_select_versions(db,versions)
    chosen=selected.get(int(decision.source.canonical_id))
    if chosen is None or str(chosen[0])!=decision.source.version_id:raise ValueError('Taxable share distribution: selected source changed; review the current version')
    a=decode_source_attributes(chosen[1]);kind=db.execute('SELECT kind FROM broker_transactions WHERE id=?',(int(decision.source.canonical_id),)).fetchone()[0]
    if (kind!='corporate_action' or a.get('type')!='SO' or a.get('assetCategory')!='STK' or not a.get('actionID') or
            decision.parent_conid==a.get('conid') or any(Decimal(a.get(f,'0') or '0')!=0 for f in ('amount','proceeds','value'))):
        raise ValueError('Taxable share distribution: an identified zero-cash child spin-off leg is required')
    quantity=Decimal(a.get('quantity','0'));_number(quantity,positive=True)
    candidates = (decode_source_attributes(row[1], readonly=True) for row in selected.values())
    parents = [attrs for attrs in candidates if attrs.get('assetCategory') == 'STK'
               and attrs.get('conid') == decision.parent_conid]
    isins={r.get('isin') for r in parents if r.get('isin')}
    if len(isins)!=1 or next(iter(isins)) not in a.get('description',''):
        raise ValueError('Taxable share distribution: establish the parent security from consistent broker evidence')
    countries={r.get('issuerCountryCode') for r in parents if r.get('issuerCountryCode')}
    if len(countries)>1:raise ValueError('Taxable share distribution: contradictory parent issuer evidence requires review')
    if type(decision.uk_dividend_confirmed) is not bool:
        raise ValueError('Taxable share distribution: UK dividend confirmation must be explicit')
    if countries=={'GB'} and not decision.uk_dividend_confirmed:
        raise ValueError('Taxable share distribution: review and confirm UK dividend treatment, distribution date and valuation evidence')
    for tid,(vid,raw,unused) in selected.items():
        r=decode_source_attributes(raw, readonly=True)
        if r.get('accountId')==a.get('accountId') and r.get('actionID')==a['actionID'] and tid!=int(decision.source.canonical_id):
            if db.execute('SELECT kind FROM broker_transactions WHERE id=?',(tid,)).fetchone()[0] in ('cash','corporate_action'):
                raise ValueError('Taxable share distribution: linked cash or additional action legs require separate reconciliation')
    if decision.daily_fx_reference_date!=decision.effective_date and not (decision.effective_date.weekday()==5 and decision.daily_fx_reference_date==decision.effective_date-timedelta(days=1)):
        raise ValueError('Taxable share distribution: use exact distribution-date FX or the supported reviewed Friday-for-Saturday exception')
    lookup=decision.daily_fx_reference_date if fx_method=='ibkr_trade_date' else decision.effective_date
    accounts={r[0] for r in db.execute('SELECT broker_account_id FROM accounts')}
    unused,parsed,hashes=_verify_files(db,accounts)
    audits=[];used=set()
    try:
        rates=reference_rates(parsed,hashes,fx_method,monthly_rates,(dict(tradeDate=lookup.strftime('%d-%b-%y'),currency=decision.source_currency),))
        with localcontext(Context(prec=200)):
            gbp=_gbp_amount(quantity*decision.value_per_share,decision.source_currency,lookup,decision.source,'taxable_share_distribution',rates,used,audits).quantize(Decimal('1e-18'))
    except ValueError as error:
        raise ValueError('Taxable share distribution: supply supported GBP FX evidence or select the existing HMRC monthly method; '+str(error)) from error
    parent=dict(next(r for r in parents if r.get('issuerCountryCode')=='GB') if countries=={'GB'} else parents[0])
    from .database import _occurrence_context, SourceOccurrence
    occurrences=tuple(SourceOccurrence(decision.source,digest,locator) for account,locator,digest in
        _occurrence_context(db).get((int(decision.source.canonical_id),int(decision.source.version_id)),()))
    return dict(gbp=gbp,quantity=quantity,source_attributes=a,parent_attributes=parent,fx_audit=tuple(audits),
        rate_date=lookup,source_occurrences=occurrences)


@dataclass(frozen=True)
class PoolCostReduction:
    """Caller-reviewed fixed GBP capital-distribution input, not a closing cost."""
    key: PoolKey
    effective_date: date
    amount_gbp: Decimal
    provenance: str
    reviewed: bool


def exact_positive(value):
    if not isinstance(value, Decimal) or not value.is_finite() or value <= 0:
        raise ValueError('FX rate must be a positive exact Decimal')
    return value


def reviewed_monthly_fx_rate(supplied, event_date,
                             representation='reviewed_gbp_per_unit'):
    """Select one explicit HMRC-monthly representation without fallback."""
    if not isinstance(supplied, MonthlyFxRate) or type(event_date) is not date:
        raise ValueError('Monthly FX selection needs reviewed input and event date')
    month = event_date.strftime('%Y-%m')
    if supplied.month != month or supplied.reviewed is not True:
        raise ValueError('Monthly FX input does not match the effective month')
    if (not isinstance(supplied.currency, str) or not supplied.currency or
            not isinstance(supplied.provenance, str) or
            not supplied.provenance.strip()):
        raise ValueError('Monthly FX input lacks currency or provenance')
    units = exact_positive(supplied.units_per_gbp)
    if representation == 'stored_representation':
        # Application references may contain canonical units only. Never turn a
        # partial/invalid explicit reciprocal review into a reference-rate fallback.
        explicit = (supplied.reviewed_gbp_per_unit is not None or
            any(value != '' for value in (supplied.reviewed_rate_direction, supplied.precision_policy,
                 supplied.hmrc_source, supplied.review_provenance)))
        representation = 'reviewed_gbp_per_unit' if explicit else 'full_precision_reciprocal'
    with localcontext(Context(prec=70)):
        reciprocal = Decimal(1) / units
    if representation == 'full_precision_reciprocal':
        return FxRate(supplied.currency, event_date, reciprocal,
                      supplied.provenance + '; full-precision reciprocal', True)
    if representation != 'reviewed_gbp_per_unit':
        raise ValueError('Unsupported monthly FX representation')
    value = exact_positive(supplied.reviewed_gbp_per_unit)
    if supplied.reviewed_rate_direction != 'gbp_per_foreign_currency_unit':
        raise ValueError('Reviewed monthly FX direction is unsupported')
    prefix = 'decimal_places:'
    if not supplied.precision_policy.startswith(prefix):
        raise ValueError('Reviewed monthly FX precision policy is unsupported')
    try:
        places = int(supplied.precision_policy[len(prefix):])
    except ValueError:
        raise ValueError('Reviewed monthly FX precision policy is invalid')
    if places < 0 or places > 30:
        raise ValueError('Reviewed monthly FX precision policy is invalid')
    quantum = Decimal(1).scaleb(-places)
    with localcontext(Context(prec=70)):
        rounded_reciprocal = reciprocal.quantize(
            quantum, rounding=ROUND_HALF_UP)
    if value.as_tuple().exponent != -places or rounded_reciprocal != value:
        raise ValueError('Reviewed monthly FX value disagrees with rounding policy')
    if (not isinstance(supplied.hmrc_source, str) or
            not supplied.hmrc_source.strip() or
            not isinstance(supplied.review_provenance, str) or
            not supplied.review_provenance.strip()):
        raise ValueError('Reviewed monthly FX source provenance is incomplete')
    provenance = '{}; {}; {}'.format(
        supplied.hmrc_source, supplied.review_provenance,
        supplied.precision_policy)
    return FxRate(supplied.currency, event_date, value, provenance, True)


def _build_reference_evidence(parsed_files):
    """Prepare dated raw evidence once; validate amounts only for selected dates."""
    evidence = []
    for file_id, parsed in parsed_files.items():
        for statement in parsed.statements:
            for record in statement.ancillary_records:
                a = record.attributes
                if record.tag != 'ConversionRate' or a.get('toCurrency') != 'GBP':
                    continue
                currency = a.get('fromCurrency', '')
                if currency == 'GBP':
                    continue
                day = _source_date(a['reportDate'])
                evidence.append((currency, day, a, '{} {} {}'.format(parsed.sha256, file_id, record.locator)))
    return tuple(evidence)


def _trade_reference_rates(parsed_files, selected, missing):
    """Recover a same-day GBP rate from a verified, selected Flex execution."""
    trades = {(a['accountId'], a['transactionID']): a for a in selected
              if a.get('accountId') and a.get('transactionID') and a.get('tradeDate')}
    rates = {}
    for file_id, document in parsed_files.items():
        for statement in document.statements:
            info = statement.section_attributes.get('AccountInformation', {})
            if info.get('currency') != 'GBP' or 'ConversionRates' in statement.section_attributes:
                continue
            for record in statement.records:
                a = record.attributes
                if (record.kind != 'trade' or a.get('levelOfDetail') != 'EXECUTION' or
                        a.get('transactionType') not in ('ExchTrade', 'BookTrade') or
                        a.get('assetCategory') not in ('STK', 'OPT') or
                        a.get('accountId') != statement.attributes['accountId'] or
                        not a.get('tradeDate') or a['tradeDate'] != a.get('reportDate') or
                        a != trades.get((a['accountId'], a.get('transactionID')))):
                    continue
                day = _source_date(a['tradeDate'])
                currency = a.get('currency')
                key = currency, day
                raw = a.get('fxRateToBase')
                if key not in missing or not raw:
                    continue
                if raw != raw.strip():
                    raise ValueError('Invalid IBKR execution conversion rate')
                value = exact_positive(Decimal(raw))
                provenance = 'IBKR execution fxRateToBase {} to GBP on {}: {} {} {}'.format(
                    currency, day, document.sha256, file_id, record.locator)
                old = rates.get(key)
                if old is not None:
                    if old.gbp_per_unit != value:
                        raise ValueError('Conflicting IBKR execution FX rates for {} on {}'.format(currency, day))
                    provenance = old.source + '; ' + provenance
                rates[key] = FxRate(currency, day, value, provenance, True)
    return rates


def reference_rates(parsed_files, hashes, method, monthly, selected, *, include_trade_fx=False):
    rates = {}
    selected = tuple(selected)
    needed = {(currency, _source_date(a['tradeDate']))
              for a in selected if 'tradeDate' in a
              for currency in (a.get('currency'), a.get('ibCommissionCurrency'))
              if currency not in (None, '', 'GBP')}
    if method == 'ibkr_trade_date':
        state = _SOURCE_SNAPSHOT.get()
        verified = state['verified'] if state is not None else None
        # Only evidence checked against this exact store may share the index.
        shared = verified is not None and parsed_files == verified[1] and hashes == verified[2]
        evidence = state['fx_evidence'] if shared else None
        if evidence is None:
            evidence = _build_reference_evidence(parsed_files)
            if shared:
                state['fx_evidence'] = evidence
        for currency, day, attributes, provenance in evidence:
            if (currency, day) not in needed:
                continue
            raw = attributes['rate']
            if not isinstance(raw, str) or raw != raw.strip():
                raise ValueError('Invalid source conversion rate')
            value = exact_positive(Decimal(raw))
            key = currency, day
            if key in rates and rates[key].gbp_per_unit != value:
                raise ValueError('Conflicting IBKR daily reference rates')
            old = rates.get(key)
            if old is not None:
                provenance = old.source + '; ' + provenance
            rates[key] = FxRate(currency, day, value, provenance, True)
        missing = needed - rates.keys()
        if include_trade_fx and missing:
            rates.update(_trade_reference_rates(parsed_files, selected, missing))
    elif method == 'hmrc_monthly':
        for attrs in selected:
            if 'tradeDate' not in attrs:
                continue
            day = _source_date(attrs['tradeDate'])
            for currency in {attrs.get('currency'), attrs.get('ibCommissionCurrency')} - {None, '', 'GBP'}:
                month = day.strftime('%Y-%m')
                supplied = monthly.get((currency, month))
                if supplied is None:
                    continue  # Missing required rates fail when an amount needs them.
                if (not isinstance(supplied, MonthlyFxRate) or supplied.currency != currency or
                        supplied.month != month or supplied.reviewed is not True or
                        not isinstance(supplied.provenance, str) or not supplied.provenance.strip()):
                    raise ValueError('Monthly FX input needs matching reviewed provenance')
                with localcontext(Context(prec=70)):
                    value = Decimal(1) / exact_positive(supplied.units_per_gbp)
                rates[currency, day] = FxRate(currency, day, value, supplied.provenance, True)
    else:
        raise ValueError('Unsupported FX methodology')
    return rates


def reconstruct_openings(transactions, openings, transfers, coverage, cutoff):
    rows, positions = list(transactions), list(openings)
    used = set()
    for transfer in transfers:
        if not isinstance(transfer, HistoricalCostTransfer):
            raise ValueError('Historical opening reconstruction needs an explicit cost transfer')
        if (transfer.parent_key == transfer.child_key or
                {transfer.parent_key, transfer.child_key} & used or
                not coverage.history_start < transfer.effective_date <= cutoff or
                not isinstance(transfer.provenance, str) or not transfer.provenance.strip()):
            raise ValueError('Invalid or overlapping historical opening transfer')
        exact_positive(transfer.child_quantity)
        if type(transfer.entire_parent_holding) is not bool:
            raise ValueError('Whole-holding transfer must be an explicit boolean')
        if transfer.entire_parent_holding:
            if transfer.child_cost_gbp is not None:
                raise ValueError('Whole-holding cost must be derived, not supplied')
        else:
            exact_positive(transfer.child_cost_gbp)
        keys = {transfer.parent_key, transfer.child_key}
        if any(p.key in keys for p in positions):
            raise ValueError('Historical transfer cannot replace a reviewed GBP opening position')
        prior = [t for t in rows if t.key in keys and t.trade_date < transfer.effective_date]
        if not prior or any(t.key != transfer.parent_key or t.side != 'buy' for t in prior):
            raise ValueError('Historical transfer requires source-derived buy-only parent history')
        if transfer.entire_parent_holding and any(t.key == transfer.parent_key and
                t.trade_date >= transfer.effective_date for t in rows):
            raise ValueError('Whole-holding transfer cannot retain later parent trades')
        if any(t.trade_date + timedelta(days=30) >= transfer.effective_date and any(
                s.key == transfer.parent_key and s.side == 'sell' and
                transfer.effective_date <= s.trade_date <= t.trade_date + timedelta(days=30)
                for s in rows) for t in prior):
            raise ValueError('Historical opening reconstruction cannot discard acquisitions within a live 30-day window')
        with localcontext(Context(prec=200)):
            quantity = sum((t.quantity for t in prior), Decimal(0))
            cost = sum((t.gross + t.fees for t in prior), Decimal(0))
            child_cost = cost if transfer.entire_parent_holding else transfer.child_cost_gbp
            remaining = cost - child_cost
        if remaining < 0:
            raise ValueError('Historical transfer exceeds source-derived parent cost')
        if not transfer.entire_parent_holding:
            positions.append(OpeningPoolPosition(transfer.parent_key, transfer.effective_date,
                quantity, remaining, transfer.provenance, True))
        positions.append(OpeningPoolPosition(transfer.child_key, transfer.effective_date,
            transfer.child_quantity, child_cost, transfer.provenance, True))
        rows = [t for t in rows if t not in prior]
        used.update(keys)
    return tuple(rows), tuple(positions)


def _staged_pool(rows, cov, cutoff, positions, event, delivery, *, override=None,
                 later_sales_are_reservations=False):
    day = event.effective_date
    if not cov.history_start < day <= cutoff or any(t.trade_date == day for t in rows):
        raise ValueError('Staged adjustment needs an unambiguous date inside the calculation window')
    before = tuple(t for t in rows if t.trade_date < day)
    after = tuple(t for t in rows if t.trade_date >= day)
    if any(t.side == 'sell' and t.trade_date + timedelta(days=30) >= day for t in before):
        raise ValueError('Staged adjustment cannot cross a live 30-day matching window')
    pre_cov = replace(cov, complete_through=day-timedelta(days=1))
    pre = calculate(before, pre_cov, day-timedelta(days=1), positions)
    if override is not None and not pre.closing_pools:
        from .models import PoolSnapshot
        prior = PoolSnapshot(event.key, day-timedelta(days=1), Decimal(0), Decimal(0), ())
    elif len(pre.closing_pools) != 1 or (pre.closing_pools[0].quantity <= 0 and override is None):
        raise ValueError('Staged adjustment requires a positive source-derived prior pool')
    else:
        prior = pre.closing_pools[0]
    reason = event.delivery_provenance if delivery else event.provenance
    quantity = event.delivered_quantity if delivery else prior.quantity
    with localcontext(Context(prec=200)):
        cost = prior.cost if delivery else prior.cost-event.amount_gbp
    if override is not None:
        quantity, cost = override
    if cost < 0:
        raise ValueError('Reviewed pool cost reduction exceeds the derived pool cost')
    opening = OpeningPoolPosition(prior.key, day, quantity, cost, reason, True)
    post_cov = Coverage(day, cov.complete_through, False, cov.uk_resident_confirmed, True)
    post = calculate(after, post_cov, cutoff, (opening,), later_sales_are_reservations=later_sales_are_reservations)
    closing = PoolMovement(prior.key, day, 'reviewed_adjustment_out',
        event.source_refs if delivery else getattr(event,'source_refs',()), prior.quantity, prior.cost,
        -prior.quantity, -prior.cost, Decimal(0), Decimal(0), (reason,))
    offset = len(pre.pool_movements)+1
    post_disposals = tuple(replace(d, matches=tuple(replace(m, pool_movement_index=
        None if m.pool_movement_index is None else m.pool_movement_index+offset)
        for m in d.matches)) for d in post.disposals)
    merged = replace(post, inputs=pre.inputs+post.inputs,
        coverage=cov, disposals=pre.disposals+post_disposals,
        pool_movements=pre.pool_movements+(closing,)+post.pool_movements,
        acquisition_balances=pre.acquisition_balances+post.acquisition_balances,
        lookahead_reservations=pre.lookahead_reservations+post.lookahead_reservations,
        opening_positions=positions)
    return merged, (pre, post)


def spin_off_cost_split(parent_cost, parent_quantity, parent_value, child_quantity, child_value):
    """Split allowable cost using the parent holding and newly received shares."""
    with localcontext(Context(prec=200)):
        child_market_value = child_quantity * child_value
        child_cost = parent_cost * child_market_value / (parent_quantity * parent_value + child_market_value)
        child_cost = child_cost.quantize(Decimal('1e-40'))
        return parent_cost - child_cost, child_cost


def calculate_pools(transactions, coverage, cutoff, openings, deliveries=(), reductions=(), *,
                    history_starts=None, transfers=(), rights_movements=(), later_sales_are_reservations=False):
    """Use the same matcher per independent pool, allowing reviewed start dates."""
    overrides = {}; transfer_keys=set()
    from types import SimpleNamespace
    for transfer in transfers:
        if not isinstance(transfer,InPeriodCostTransfer) or transfer.reviewed is not True:
            raise ValueError('In-period allocation requires a reviewed supported carryover decision')
        if (transfer.entire_parent_holding or transfer.child_cost_gbp is not None or
                transfer.parent_key==transfer.child_key or not transfer.source_refs or
                type(transfer.valuation_date) is not date or transfer.valuation_date>coverage.complete_through or
                not transfer.provenance.strip() or not transfer.treatment_reference.strip() or
                not transfer.valuation_reference.strip() or not re.fullmatch('[A-Z]{3}',transfer.valuation_currency)):
            raise ValueError('Supply supported treatment, qualifying valuation date/values, currency and evidence; no fixed broker basis is accepted')
        _number(transfer.parent_value,positive=True);_number(transfer.child_value,positive=True);_number(transfer.child_quantity,positive=True)
        pair={transfer.parent_key,transfer.child_key}
        if pair & transfer_keys or any(e.key in pair for e in tuple(deliveries)+tuple(reductions)):
            raise ValueError('Overlapping or combined in-period actions require separate reconciliation')
        transfer_keys.update(pair)
        states={}
        for key in pair:
            positions=tuple(p for p in openings if p.key==key)
            start=positions[0].as_of if positions else (history_starts or {}).get(key,coverage.history_start)
            rows=tuple(t for t in transactions if t.key==key)
            if any(t.trade_date==transfer.effective_date for t in rows) or any(t.side=='sell' and
                    t.trade_date<transfer.effective_date<=t.trade_date+timedelta(days=30) for t in rows):
                raise ValueError('In-period allocation crosses an unresolved same-day or 30-day matching boundary')
            if not start<transfer.effective_date<=cutoff:
                raise ValueError('In-period action must follow the pool start and fall within the disposal cutoff')
            pre=calculate(tuple(t for t in rows if t.trade_date<transfer.effective_date),
                Coverage(start,transfer.effective_date-timedelta(days=1),not bool(positions),coverage.uk_resident_confirmed,bool(positions)),
                transfer.effective_date-timedelta(days=1),positions)
            states[key]=(pre.closing_pools[0].quantity,pre.closing_pools[0].cost) if pre.closing_pools else (Decimal(0),Decimal(0))
        pq,pc=states[transfer.parent_key];cq,cc=states[transfer.child_key]
        if pq<=0:raise ValueError('In-period allocation needs a positive source-derived parent pool')
        if type(transfer.ratio_new) is not int or type(transfer.ratio_old) is not int or transfer.ratio_new<=0 or transfer.ratio_old<=0 or Fraction(pq)*Fraction(transfer.ratio_new,transfer.ratio_old)!=Fraction(transfer.child_quantity):
            raise ValueError('In-period allocation quantities do not reconcile to the broker entitlement ratio')
        parent_cost, child_cost = spin_off_cost_split(pc, pq, transfer.parent_value,
                                                      transfer.child_quantity, transfer.child_value)
        with localcontext(Context(prec=200)):
            overrides[transfer.parent_key]=(transfer,pq,parent_cost)
            overrides[transfer.child_key]=(transfer,cq+transfer.child_quantity,cc+child_cost)
    keys = sorted({t.key for t in transactions} | {p.key for p in openings}
                  | {m.key for m in rights_movements} | transfer_keys)
    results, engine_results, movement_offset = [], [], 0
    for key in keys:
        positions = tuple(p for p in openings if p.key == key)
        start = positions[0].as_of if positions else (history_starts or {}).get(key, coverage.history_start)
        cov = Coverage(start, coverage.complete_through, not bool(positions),
                       coverage.uk_resident_confirmed, bool(positions))
        rows = tuple(t for t in transactions if t.key == key)
        events = [(e, True) for e in deliveries if e.key == key]+[(e, False) for e in reductions if e.key == key]
        if len(events) > 1:
            raise ValueError('Only one staged adjustment per pool is supported in this bounded adapter')
        if key in overrides:
            transfer,quantity,cost=overrides[key]
            event=SimpleNamespace(key=key,effective_date=transfer.effective_date,amount_gbp=Decimal(0),provenance=transfer.provenance,source_refs=transfer.source_refs)
            result,stages=_staged_pool(rows,cov,cutoff,positions,event,False,override=(quantity,cost),
                later_sales_are_reservations=later_sales_are_reservations)
            engine_results.extend(stages)
        elif events:
            result, stages = _staged_pool(rows, cov, cutoff, positions, *events[0],
                later_sales_are_reservations=later_sales_are_reservations)
            engine_results.extend(stages)
        else:
            result = calculate(rows, cov, cutoff, positions,
                               rights_movements=tuple(m for m in rights_movements if m.key == key),
                               later_sales_are_reservations=later_sales_are_reservations)
            engine_results.append(result)
        disposals = tuple(replace(d, matches=tuple(replace(m,
            pool_movement_index=None if m.pool_movement_index is None else
            m.pool_movement_index + movement_offset) for m in d.matches)) for d in result.disposals)
        results.append(replace(result, disposals=disposals))
        movement_offset += len(result.pool_movements)
    if not results:
        raise ValueError('No supported share pools selected')
    combined = replace(results[0], inputs=tuple(t for r in results for t in r.inputs),
        coverage=coverage, disposals=tuple(sorted((d for r in results for d in r.disposals),
                                                key=lambda d: (d.trade_date, d.key))),
        pool_movements=tuple(m for r in results for m in r.pool_movements),
        closing_pools=tuple(p for r in results for p in r.closing_pools),
        acquisition_balances=tuple(a for r in results for a in r.acquisition_balances),
        lookahead_reservations=tuple(a for r in results for a in r.lookahead_reservations),
        opening_positions=openings)
    return combined, tuple(engine_results)
