"""Read-only adapter from the imported IBKR source database to the matcher.

All eligibility, owner/security mappings, fee assessments, conflict choices and
history declarations are supplied by the caller. This module stores none of
those decisions and never writes to the source database.
"""
import hashlib
import re
import sqlite3
from collections.abc import Mapping as ABCMapping
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from decimal import Context, Decimal, InvalidOperation, localcontext
from fractions import Fraction
from pathlib import Path
from types import MappingProxyType
from typing import Mapping, Optional, Tuple

from cgt_db.database import SCHEMA_VERSION
from ibkr_flex.parser import parse_bytes

from .engine import MatchingError, calculate
from .corporate_actions import (CorporateActionError, ShareSplit,
                                OpeningPositionAdjustment, SplitQuantityAdjustment,
                                apply_share_splits,
                                classify_broker_action, quantity_in_source_units, _validate_split)
from .models import (Calculation, Coverage, Disposal, FxConversion, FxRate,
                     OpeningPoolPosition, PoolKey, PoolSnapshot, SourceRef,
                     Transaction)
from .preparation import (decode_source_attributes, MonthlyFxRate, SourceFeeAssessment, HistoryPeriod,
                          HistoricalCostTransfer, ShareDistribution, PoolCostReduction, reference_rates, _source_snapshot_for,
                          reconstruct_openings, calculate_pools, parsed_source_document, _source_date, snapshot_path)
from .source_resolution import excluded_source_ids


class DatabaseAdapterError(ValueError):
    """Source data, explicit decisions or history are not calculation-ready."""


@dataclass(frozen=True)
class AccountAssignment:
    owner_id: str
    capacity: str
    taxable_account_confirmed: bool


@dataclass(frozen=True)
class SecurityAssignment:
    ordinary_share_confirmed: bool
    company_id: str = ''
    share_class: str = ''
    exclusion_reason: str = ''


@dataclass(frozen=True)
class FeeAssessment:
    allowable_gbp: Decimal
    explicitly_assessed: bool


@dataclass(frozen=True)
class VersionSelection:
    version_id: int
    acknowledged_version_ids: Tuple[int, ...]
    reason: str


@dataclass(frozen=True)
class SourceReview:
    """Caller confirmation bound to one selected immutable source version."""
    version_id: int
    reason: str


def is_ipo_purchase(attributes):
    """Recognise the exact broker execution shape eligible for an IPO review."""
    flags = attributes.get('notes', '').split(';')
    return (len(flags) == 2 and set(flags) == {'IPO', 'M'}
            and attributes.get('assetCategory') == 'STK'
            and bool(attributes.get('conid'))
            and attributes.get('levelOfDetail') == 'EXECUTION'
            and attributes.get('transactionType') == 'ExchTrade'
            and attributes.get('buySell') == 'BUY')


@dataclass(frozen=True)
class CalculationRequest:
    """Explicit caller decisions keyed by broker account, instrument and ID.

    ``security_assignments`` keys are (assetCategory, conid). A confirmed
    ordinary share requires company_id/share_class; every other seen instrument
    needs a reason explaining why it is excluded. Account mappings must cover
    every broker account present in the database. Fee values are caller-assessed
    GBP Decimal amounts, never inferred from broker commission fields.
    """
    account_assignments: Mapping[str, AccountAssignment]
    security_assignments: Mapping[Tuple[str, str], SecurityAssignment]
    fee_assessments: Mapping[int, FeeAssessment]
    coverage: Coverage
    disposals_through: date
    account_universe_confirmed: bool
    version_selections: Mapping[int, VersionSelection]
    # Explicit caller-confirmed splits only; broker action text is not interpreted.
    share_splits: Tuple[ShareSplit, ...] = ()
    # Explicit opening balances are caller-reviewed and remain outside SQLite.
    opening_positions: Tuple[OpeningPoolPosition, ...] = ()
    limit_to_coverage: bool = False
    execution_flag_reviews: Mapping[int, SourceReview] = field(default_factory=dict)
    cash_exclusions: Mapping[int, SourceReview] = field(default_factory=dict)
    # Keyed by (three-letter currency, exact event date); no rate is inferred.
    fx_rates: Mapping[Tuple[str, date], FxRate] = field(default_factory=dict)
    # Legacy callers retain supplied GBP rates/fees and stored approved premiums.
    # The tax-year entry point explicitly selects a reference-rate methodology.
    fx_method: str = 'reviewed_rates'
    include_opening_only_pools: bool = False
    monthly_fx_rates: Mapping = field(default_factory=dict)
    source_fee_assessments: Mapping[int, SourceFeeAssessment] = field(default_factory=dict)
    nonposting_reviews: Mapping[int, SourceReview] = field(default_factory=dict)
    account_history_periods: Mapping[str, HistoryPeriod] = field(default_factory=dict)
    coverage_gap_reviews: Mapping[str, Tuple[HistoryPeriod, ...]] = field(default_factory=dict)
    historical_cost_transfers: Tuple[HistoricalCostTransfer, ...] = ()
    unresolved_exceptions: Tuple[str, ...] = ()
    share_distributions: Tuple[ShareDistribution, ...] = ()
    pool_cost_reductions: Tuple[PoolCostReduction, ...] = ()
    option_bridge_inputs: tuple = ()  # Derived source facts; validated by existing bridge API.
    securities_transfer_reviews: tuple = ()
    capital_event_reviews: tuple = ()
    apply_commission_rebates: bool = False  # Application convention; legacy replay stays fixed.
    rights_movements: tuple = ()
    apply_fund_periods: bool = False


@dataclass(frozen=True)
class Exclusion:
    source: Optional[SourceRef]
    account_id: str
    locator: str
    kind: str
    reason: str


@dataclass(frozen=True)
class SourceOccurrence:
    source: SourceRef
    file_sha256: str
    locator: str


@dataclass(frozen=True)
class OptionPremiumAllocationAudit:
    source: SourceRef
    source_currency: str
    source_amount: Decimal
    allocated_source_amount: Decimal
    fx_rate: Decimal
    fx_rate_date: date
    fx_rate_source: str
    gbp_adjustment: Decimal
    allocation_method: str


@dataclass(frozen=True)
class OptionShareBridgeAdjustment:
    bridge_id: int
    assignment_source: SourceRef
    share_source: SourceRef
    linked_share_quantity: Decimal
    adjustment_target: str
    gbp_adjustment: Decimal
    review_reason: str
    premium_allocations: Tuple[OptionPremiumAllocationAudit, ...]


@dataclass(frozen=True)
class VersionDecision:
    source: SourceRef
    acknowledged_version_ids: Tuple[int, ...]
    reason: str
    automatic_single_version: bool


@dataclass(frozen=True)
class DatabaseCalculation:
    """Matching audit plus separate original/date-native quantity presentation."""
    calculation: Calculation
    selected_versions: Tuple[SourceRef, ...]
    source_occurrences: Tuple[SourceOccurrence, ...]
    version_decisions: Tuple[VersionDecision, ...]
    statement_hashes: Tuple[str, ...]
    exclusions: Tuple[Exclusion, ...]
    share_split_adjustments: Tuple[SplitQuantityAdjustment, ...] = ()
    opening_split_adjustments: Tuple[OpeningPositionAdjustment, ...] = ()
    source_transactions: Tuple[Transaction, ...] = ()
    source_opening_positions: Tuple[OpeningPoolPosition, ...] = ()
    quantity_basis_splits: Tuple[ShareSplit, ...] = ()
    disposals_in_source_units: Tuple[Disposal, ...] = ()
    closing_pools_in_cutoff_units: Tuple[PoolSnapshot, ...] = ()
    source_reviews: Tuple[Tuple[str, SourceRef, str], ...] = ()
    fx_conversions: Tuple[FxConversion, ...] = ()
    option_share_bridge_adjustments: Tuple[OptionShareBridgeAdjustment, ...] = ()
    fx_method: str = 'reviewed_rates'
    unresolved_exceptions: Tuple[str, ...] = ()
    history_reviews: Tuple[Tuple[str, HistoryPeriod], ...] = ()
    historical_cost_transfers: Tuple[HistoricalCostTransfer, ...] = ()
    engine_calculations: Tuple[Calculation, ...] = ()
    share_distributions: Tuple[ShareDistribution, ...] = ()
    pool_cost_reductions: Tuple[PoolCostReduction, ...] = ()
    delivered_share_splits: Tuple[ShareSplit, ...] = ()
    transfer_acquisition_audit: tuple = ()  # Reviewed purchases/pool balances, distinct from broker versions.
    capital_event_reviews: tuple = ()
    commission_rebate_allocations: tuple = ()
    eri_periods: tuple = ()


@dataclass(frozen=True)
class TaxYearCalculation:
    tax_year_start: int
    database_result: DatabaseCalculation
    disposals: Tuple[Disposal, ...]


def _history_start_covers(path, request, start):
    if request.coverage.history_start <= start:
        return True
    # Apply the original-XML lifecycle proof without moving opening costs.
    from .application_request import ShareConfirmations, history_start_covers
    profile = ShareConfirmations(tuple(request.account_assignments),
        request.coverage.history_start, request.coverage.complete_through,
        version_selections=request.version_selections)
    connection = _readonly_connection(path)
    try:
        return history_start_covers(connection, profile, start)
    finally:
        connection.close()


def calculate_tax_year_from_database(path, request, tax_year_start,
                                     fx_method=None):
    """Calculate the requested year and reserve later claims in supplied history.

    Reviewed GBP openings remain fixed. Premium source-currency allocations are
    valued for this run; approved stored GBP bridge reviews are never updated.
    """
    _validate_request(request)
    if fx_method is None:
        fx_method = 'ibkr_trade_date' if request.fx_method == 'reviewed_rates' else request.fx_method
    elif request.fx_method not in ('reviewed_rates', fx_method):
        _fail('Conflicting FX methodology selections')
    if type(tax_year_start) is not int or not 2008 <= tax_year_start <= 9998:
        _fail('Tax year start must be a supported integer year')
    if fx_method not in ('ibkr_trade_date', 'hmrc_monthly'):
        _fail('Select IBKR trade-date daily or HMRC monthly FX explicitly')
    start, end = date(tax_year_start, 4, 6), date(tax_year_start + 1, 4, 5)
    if not _history_start_covers(path, request, start) or request.coverage.complete_through < end + timedelta(days=30):
        _fail('Tax year requires earlier complete history and at least 30 days of look-ahead')
    result = calculate_from_database(path, replace(request, disposals_through=end,
        fx_method=fx_method, limit_to_coverage=True, include_opening_only_pools=True),
        later_sales_are_reservations=True)
    return TaxYearCalculation(tax_year_start, result,
        tuple(d for d in result.calculation.disposals if start <= d.trade_date <= end))


def _fail(message):
    raise DatabaseAdapterError(message)


def _identity(value, name):
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        _fail(name + ' must be a nonempty string without surrounding whitespace')
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        _fail(name + ' must not contain control characters')
    return value


def _decimal(attributes, field, *, signed=False, required=True):
    raw = attributes.get(field)
    if raw is None or raw == '':
        if required:
            _fail('Missing required financial field: ' + field)
        return Decimal('0')
    if not isinstance(raw, str) or not re.fullmatch(r'[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[Ee][+-]?\d+)?', raw):
        _fail('Invalid exact decimal source field: ' + field)
    try:
        value = Decimal(raw)
    except InvalidOperation:
        _fail('Invalid exact decimal source field: ' + field)
    if not value.is_finite():
        _fail('Non-finite source value: ' + field)
    return value if signed else value.copy_abs()


def _day(value, label):
    try:
        result = _source_date(value)
    except (TypeError, ValueError):
        _fail('Unsupported ' + label + ' date: ' + repr(value))
    return result


def _timestamp_day(value, label):
    """Parse observed Flex colon-time and space-separated compact-time forms."""
    if not isinstance(value, str):
        _fail('Unsupported ' + label + ' timestamp: ' + repr(value))
    match = re.fullmatch(
        r'(\d{2}-[A-Za-z]{3}-\d{2})(?: ?(\d{2}:\d{2}:\d{2})| (\d{6}))', value)
    if not match:
        _fail('Unsupported ' + label + ' timestamp: ' + repr(value))
    clock = match.group(2) or ':'.join((match.group(3)[:2], match.group(3)[2:4],
                                        match.group(3)[4:]))
    try:
        datetime.strptime(clock, '%H:%M:%S')
    except ValueError:
        _fail('Unsupported ' + label + ' timestamp: ' + repr(value))
    return _day(match.group(1), label)


def _review(review, version_id):
    if not isinstance(review, SourceReview) or type(review.version_id) is not int or review.version_id != version_id:
        _fail('Source review must identify the currently selected immutable version')
    _identity(review.reason, 'Source review reason')


def _gbp_amount(amount, currency, rate_date, source_ref, component,
                rates, used_rates, conversion_audit):
    if not isinstance(currency, str) or not re.fullmatch(r'[A-Z]{3}', currency):
        _fail('Selected execution has an invalid three-letter currency code')
    if currency == 'GBP':
        return amount
    key = (currency, rate_date)
    rate = rates.get(key)
    if not isinstance(rate, FxRate):
        _fail('Missing caller-supplied dated FX rate for ' + currency + ' on ' + rate_date.isoformat())
    if (rate.currency != currency or type(rate.rate_date) is not date or
            rate.rate_date != rate_date or rate.reviewed is not True or
            not isinstance(rate.gbp_per_unit, Decimal) or
            not rate.gbp_per_unit.is_finite() or rate.gbp_per_unit <= 0):
        _fail('FX rate must be positive, exact, date-matched and explicitly reviewed')
    _identity(rate.source, 'FX rate source')
    try:
        precision = max(200, len(amount.as_tuple().digits) +
                        len(rate.gbp_per_unit.as_tuple().digits) + 2)
        with localcontext(Context(prec=precision)):
            gbp_amount = amount * rate.gbp_per_unit
    except Exception as exc:
        _fail('Could not convert source amount using the supplied FX rate: ' + str(exc))
    if not gbp_amount.is_finite():
        _fail('Converted GBP amount is not finite')
    used_rates.add(key)
    conversion_audit.append(FxConversion(
        source_ref, component, currency, amount, rate_date,
        rate.gbp_per_unit, gbp_amount, rate.source))
    return gbp_amount


def _normalise_share_execution(attributes, ref, trade_date, rates):
    used_rates, audit = set(), []
    currency = attributes.get('currency', '')
    gross_source = _decimal(attributes, 'tradeMoney')
    gross = _gbp_amount(gross_source, currency, trade_date, ref,
                        'trade_consideration', rates, used_rates, audit)
    commission_currency = attributes.get('ibCommissionCurrency', '')
    commission = _decimal(attributes, 'ibCommission', signed=True, required=False)
    if commission:
        if not commission_currency:
            _fail('A nonzero broker commission needs an explicit currency')
        _gbp_amount(commission.copy_abs(), commission_currency, trade_date, ref,
                    'broker_commission', rates, used_rates, audit)
    side = attributes.get('buySell')
    if side not in ('BUY', 'SELL'):
        _fail('Selected share execution has an unsupported direction')
    quantity = _decimal(attributes, 'quantity', signed=True)
    if quantity == 0 or (side == 'BUY' and quantity < 0) or (side == 'SELL' and quantity > 0):
        _fail('Broker quantity sign does not agree with buy/sell direction')
    if gross <= 0:
        _fail('Selected share execution has zero gross consideration')
    amounts = currency, commission_currency, gross, side, quantity, commission
    return amounts, tuple(audit), frozenset(used_rates)


def _share_execution(snapshot, method, attributes, ref, trade_date, rates):
    if snapshot is None or method == 'reviewed_rates':
        return _normalise_share_execution(attributes, ref, trade_date, rates)
    # Reference-rate methods construct exact FxRate values from verified source
    # evidence. Include the rate's precision and provenance in the match.
    selected_rates = (rates.get((attributes.get('currency'), trade_date)),
                      rates.get((attributes.get('ibCommissionCurrency'), trade_date)))
    rate_key = tuple((rate, rate.gbp_per_unit.as_tuple()) if rate is not None else None
                     for rate in selected_rates)
    cache = snapshot['share_executions']
    key = ref, method
    prepared = cache.get(key)
    if prepared is None or prepared[0] != rate_key:
        prepared = rate_key, _normalise_share_execution(attributes, ref, trade_date, rates)
        cache[key] = prepared
    return prepared[1]


def _readonly_connection(path, *, use_snapshot=True):
    target = Path(path).resolve()
    if use_snapshot:
        target = snapshot_path(target)
    if not target.is_file():
        _fail('Database file does not exist: ' + str(target))
    uri = target.as_uri() + '?mode=ro'
    connection = None
    try:
        connection = sqlite3.connect(uri, uri=True, isolation_level=None)
        connection.execute('PRAGMA query_only=ON')
        connection.execute('BEGIN')
        return connection
    except sqlite3.Error as exc:
        if connection is not None:
            connection.close()
        _fail('Could not open database read-only: ' + str(exc))


def _check_schema(connection):
    if not 3 <= connection.execute('PRAGMA user_version').fetchone()[0] <= SCHEMA_VERSION:
        _fail(f'Expected a reviewed SQLite schema version from 3 through {SCHEMA_VERSION}')
    tables = {row[0] for row in connection.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    required = {'accounts', 'imported_files', 'broker_transactions', 'source_versions',
                'statement_occurrences', 'broker_trades', 'cash_transactions',
                'corporate_actions', 'option_share_bridges',
                'option_premium_allocations'}
    if not required <= tables:
        _fail('Database is missing required source tables')
    inconsistent = connection.execute(
        "SELECT count(*) FROM broker_transactions t "
        "WHERE (t.kind='trade' AND (NOT EXISTS(SELECT 1 FROM broker_trades s WHERE s.transaction_id=t.id) "
        "OR EXISTS(SELECT 1 FROM cash_transactions s WHERE s.transaction_id=t.id) "
        "OR EXISTS(SELECT 1 FROM corporate_actions s WHERE s.transaction_id=t.id))) "
        "OR (t.kind='cash' AND (NOT EXISTS(SELECT 1 FROM cash_transactions s WHERE s.transaction_id=t.id) "
        "OR EXISTS(SELECT 1 FROM broker_trades s WHERE s.transaction_id=t.id) "
        "OR EXISTS(SELECT 1 FROM corporate_actions s WHERE s.transaction_id=t.id))) "
        "OR (t.kind='corporate_action' AND (NOT EXISTS(SELECT 1 FROM corporate_actions s WHERE s.transaction_id=t.id) "
        "OR EXISTS(SELECT 1 FROM broker_trades s WHERE s.transaction_id=t.id) "
        "OR EXISTS(SELECT 1 FROM cash_transactions s WHERE s.transaction_id=t.id)))").fetchone()[0]
    if inconsistent:
        _fail('Canonical transactions and subtype tables are inconsistent')


def _stored_occurrences(connection, file_id):
    result = {}
    rows = connection.execute(
        'SELECT o.source_locator,a.broker,a.broker_account_id,t.kind,t.identity_namespace,'
        't.broker_id,t.leg_key,v.action_id,v.attributes_json '
        'FROM statement_occurrences o JOIN broker_transactions t ON t.id=o.transaction_id '
        'JOIN accounts a ON a.id=t.account_id JOIN source_versions v ON v.id=o.version_id '
        'WHERE o.file_id=?', (file_id,))
    for locator, broker, account, kind, namespace, broker_id, leg, action, payload in rows:
        try:
            attributes = decode_source_attributes(payload)
        except (TypeError, ValueError):
            _fail('Stored source attributes are invalid JSON')
        if locator in result:
            _fail('Duplicate source locator in stored occurrences')
        result[locator] = (broker, account, kind, namespace, broker_id, leg, action, attributes)
    return result


def _occurrence_context(connection):
    snapshot = _source_snapshot_for(connection, pinned_only=True)
    if snapshot is not None and snapshot['occurrence_context'] is not None:
        return snapshot['occurrence_context']
    result = {}
    rows = connection.execute(
        'SELECT o.transaction_id,o.version_id,a.broker_account_id,o.source_locator,f.sha256 '
        'FROM statement_occurrences o JOIN broker_transactions t ON t.id=o.transaction_id '
        'JOIN accounts a ON a.id=t.account_id JOIN imported_files f ON f.id=o.file_id ORDER BY o.id')
    for transaction_id, version_id, account, locator, digest in rows:
        result.setdefault((transaction_id, version_id), []).append((account, locator, digest))
    if snapshot is not None:
        result = MappingProxyType({key: tuple(values) for key, values in result.items()})
        snapshot['occurrence_context'] = result
    return result


def _ancillary_exclusions(connection, documents):
    snapshot = _source_snapshot_for(connection, pinned_only=True)
    shared = snapshot is not None and snapshot['verified'] is not None and documents == snapshot['verified'][1]
    if shared and snapshot['ancillary_exclusions'] is not None:
        return snapshot['ancillary_exclusions']
    reasons = {
        'StatementOfFundsLine': 'Statement of Funds rows are not share transactions',
        'ConversionRate': 'Conversion-rate rows are reference data, not share transactions',
        'Transfer': 'Custody-transfer evidence is reviewed separately; no broker execution or UK cost is inferred',
    }
    exclusions = []
    for document in documents.values():
        for statement in document.statements:
            account = statement.attributes['accountId']
            exclusions.extend(Exclusion(None, account, row.locator, 'ancillary:' + row.tag,
                reasons.get(row.tag, 'Account-information rows are not share transactions'))
                for row in statement.ancillary_records)
            exclusions.extend(Exclusion(None, account, row.locator, 'order',
                'Order-level records are not execution transactions')
                for row in statement.records if row.kind == 'order')
    result = tuple(exclusions)
    if shared:
        snapshot['ancillary_exclusions'] = result
    return result


def _verify_files(connection, account_ids):
    """Verify exact ingestion once per request, retaining every original check."""
    snapshot = _source_snapshot_for(connection)
    if snapshot is not None and snapshot['verified'] is not None:
        periods, parsed, hashes = snapshot['verified']
        if any(account not in account_ids for account, rows in periods.items() if rows):
            _fail('Statement account has no database account assignment')
        return ({account: list(periods.get(account, ())) for account in account_ids}, dict(parsed), hashes)
    periods = {account: [] for account in account_ids}
    parsed_records = {}
    hashes = []
    legacy = connection.execute('PRAGMA user_version').fetchone() == (3,)
    if legacy:
        records = _legacy_documents(connection, snapshot)
    else:
        from cgt_db.flex_evidence import documents
        try:
            records = tuple(documents(connection))
        except (KeyError, TypeError, ValueError, sqlite3.Error) as error:
            raise DatabaseAdapterError(str(error)) from error
    for file_id, parsed in records:
        hashes.append(parsed.sha256)
        for statement in parsed.statements:
            account = statement.attributes['accountId']
            if account not in account_ids:
                _fail('Statement account has no database account assignment')
            start = _day(statement.attributes['fromDate'], 'statement start')
            end = _day(statement.attributes['toDate'], 'statement end')
            if end < start:
                _fail('Statement period ends before it starts')
            periods[account].append((start, end))
        parsed_records[file_id] = parsed
    hashes = tuple(sorted(hashes))
    if snapshot is not None:
        snapshot['verified'] = ({account: list(rows) for account, rows in periods.items()}, dict(parsed_records), hashes)
    return periods, parsed_records, hashes


def _legacy_documents(connection, snapshot):
    """Standalone read-only replay of a v3 archive before explicit migration."""
    for file_id, digest, raw in connection.execute('SELECT id,sha256,xml FROM imported_files ORDER BY id'):
        if not isinstance(raw, bytes) or hashlib.sha256(raw).hexdigest() != digest:
            _fail('Stored original XML does not match its SHA-256 hash')
        try:
            parsed = parsed_source_document(snapshot, file_id, digest, raw, parse_bytes)
        except Exception as exc:
            _fail('Stored XML cannot be reparsed completely: ' + str(exc))
        expected = {}
        for statement in parsed.statements:
            account = statement.attributes['accountId']
            for record in statement.records:
                if record.kind == 'order':
                    continue
                attributes = dict(record.attributes)
                identifier = attributes.get('transactionID')
                if not identifier:
                    _fail('Imported transaction has no broker transaction identifier')
                action = attributes.get('actionID', '') if record.kind == 'corporate_action' else ''
                expected[record.locator] = (
                    'IBKR', account, record.kind, 'transactionID', identifier,
                    identifier if record.kind == 'corporate_action' else '', action, attributes)
        actual = _stored_occurrences(connection, file_id)
        if expected != actual:
            _fail('Imported file has missing, extra or changed source occurrences')
        yield file_id, parsed


def _verify_period_coverage(periods, accounts, coverage):
    required_start, required_end = coverage.history_start, coverage.complete_through
    for account in accounts:
        intervals = sorted(periods[account])
        cursor = required_start
        for start, end in intervals:
            if end < cursor:
                continue
            if start > cursor:
                _fail('Statement history gap for account ' + account + ' beginning ' + cursor.isoformat())
            cursor = max(cursor, end + timedelta(days=1))
            if cursor > required_end:
                break
        if cursor <= required_end:
            _fail('Statement history is incomplete for account ' + account + ' after ' +
                  (cursor - timedelta(days=1)).isoformat())


def _reviewed_period_coverage(periods, accounts, request):
    if set(request.account_history_periods) - accounts or set(request.coverage_gap_reviews) - accounts:
        _fail('History review refers to an unknown account')
    audit = []
    for account in sorted(accounts):
        period = request.account_history_periods.get(account)
        start, end = request.coverage.history_start, request.coverage.complete_through
        if period is not None:
            if (not isinstance(period, HistoryPeriod) or type(period.start) is not date or
                    type(period.end) is not date or not start <= period.start <= period.end <= end):
                _fail('Reviewed account lifecycle must lie inside the calculation history')
            _identity(period.reason, 'Account lifecycle review')
            start, end = period.start, period.end
            audit.append((account, period))
        gaps, cursor = [], start
        for left, right in sorted(periods[account]):
            if right < cursor or left > end:
                continue
            if left > cursor:
                gaps.append((cursor, min(end, left - timedelta(days=1))))
            cursor = max(cursor, right + timedelta(days=1))
        if cursor <= end:
            gaps.append((cursor, end))
        reviews = request.coverage_gap_reviews.get(account, ())
        if not isinstance(reviews, tuple) or any(not isinstance(r, HistoryPeriod) or
                type(r.start) is not date or type(r.end) is not date or r.start > r.end
                for r in reviews):
            _fail('Coverage gaps need explicit reviewed intervals')
        if sorted((r.start, r.end) for r in reviews) != sorted(gaps):
            if not reviews:
                _verify_period_coverage(periods, (account,), replace(request.coverage,
                                        history_start=start, complete_through=end))
            _fail('Coverage reviews must identify every exact statement history gap')
        for review in reviews:
            _identity(review.reason, 'Coverage gap review')
            audit.append((account, review))
    return tuple(audit)


def _selection_key(selections):
    # Keep unusual or invalid inputs on the ordinary validation path. In
    # particular, Python treats bool and int as equal in dictionary keys.
    if all(type(tid) is int and type(choice) is VersionSelection
           and type(choice.version_id) is int and type(choice.reason) is str
           and type(choice.acknowledged_version_ids) is tuple
           and all(type(vid) is int for vid in choice.acknowledged_version_ids)
           for tid, choice in selections.items()):
        return frozenset(selections.items())
    return None


def _select_versions(connection, selections):
    excluded = excluded_source_ids(connection)
    snapshot = _source_snapshot_for(connection, pinned_only=True)
    key = _selection_key(selections) if snapshot is not None else None
    if key is None:
        return _prepare_version_selection(connection, selections, excluded)
    cache = snapshot['source_selections']
    key = key, excluded
    if key not in cache:
        cache[key] = _prepare_version_selection(connection, selections, excluded)
    selected, decisions = cache[key]
    return dict(selected), dict(decisions)


def _prepare_version_selection(connection, selections, excluded):
    versions = {}
    rows = connection.execute(
        'SELECT t.id,v.id,v.attributes_json,v.action_id FROM broker_transactions t '
        'JOIN source_versions v ON v.transaction_id=t.id ORDER BY t.id,v.id')
    for transaction_id, version_id, payload, action_id in rows:
        versions.setdefault(transaction_id, []).append((version_id, payload, action_id))
    if set(selections) - set(versions):
        _fail('A source-version selection refers to a missing or stale transaction')
    selected = {}
    decisions = {}
    for transaction_id, candidates in versions.items():
        if transaction_id in excluded:
            continue
        if not candidates:
            _fail('Canonical transaction has no source version')
        ids = tuple(row[0] for row in candidates)
        choice = selections.get(transaction_id)
        if len(candidates) == 1:
            if choice is not None:
                _fail('Do not supply a conflict choice for a single-version transaction')
            selected[transaction_id] = candidates[0]
            decisions[transaction_id] = VersionDecision(
                SourceRef(str(transaction_id), str(ids[0])), ids, 'Single known source version', True)
            continue
        if choice is None:
            _fail('Conflicting source versions require an explicit selection')
        if (not isinstance(choice, VersionSelection) or type(choice.version_id) is not int or
                choice.version_id not in ids or
                not isinstance(choice.acknowledged_version_ids, tuple) or
                tuple(sorted(choice.acknowledged_version_ids)) != ids):
            _fail('Conflict selection must choose a known version and acknowledge every known version')
        _identity(choice.reason, 'Conflict selection reason')
        selected[transaction_id] = next(row for row in candidates if row[0] == choice.version_id)
        decisions[transaction_id] = VersionDecision(
            SourceRef(str(transaction_id), str(choice.version_id)), ids, choice.reason, False)
    return selected, decisions


def _bridge_decimal(value, field):
    if not isinstance(value, str) or not value or value != value.strip():
        _fail('Invalid exact decimal in option/share bridge: ' + field)
    try:
        result = Decimal(value)
    except InvalidOperation:
        _fail('Invalid exact decimal in option/share bridge: ' + field)
    if not result.is_finite():
        _fail('Non-finite decimal in option/share bridge: ' + field)
    return result


def _bridge_sum(values):
    with localcontext(Context(prec=200)):
        return sum(values, Decimal(0))


def _option_share_bridges(connection, selected, automatic=()):
    """Load approved links pinned to the currently selected immutable versions."""
    if automatic:
        # Validate derived facts with the SAME source/quantity/allocation gates
        # as persisted bridges, in memory only. Never add approvals to the source DB.
        from cgt_db.option_share_bridge import add_option_share_bridge
        memory = sqlite3.connect(':memory:')
        try:
            connection.backup(memory)
            memory.execute('BEGIN')
            for bridge in automatic:
                allocations = []
                for a in bridge.premium_allocations:
                    raw = decode_source_attributes(selected[int(a.source.canonical_id)][1])
                    allocations.append(dict(premium_transaction_id=int(a.source.canonical_id),
                        premium_version_id=int(a.source.version_id), source_currency=a.source_currency,
                        source_amount=raw['netCash'], allocated_source_amount=str(a.allocated_source_amount),
                        fx_rate=str(a.fx_rate), fx_rate_date=a.fx_rate_date.isoformat(),
                        fx_rate_source=a.fx_rate_source, gbp_adjustment=str(a.gbp_adjustment),
                        allocation_method=a.allocation_method))
                add_option_share_bridge(memory,
                    assignment_transaction_id=int(bridge.assignment_source.canonical_id),
                    assignment_version_id=int(bridge.assignment_source.version_id),
                    share_transaction_id=int(bridge.share_source.canonical_id),
                    share_version_id=int(bridge.share_source.version_id),
                    linked_share_quantity=str(bridge.linked_share_quantity),
                    adjustment_target=bridge.adjustment_target, review_status='approved',
                    review_reason=bridge.review_reason, premium_allocations=allocations)
            return _option_share_bridges(memory, selected)
        finally:
            memory.close()
    bridges = connection.execute(
        "SELECT id,assignment_transaction_id,assignment_version_id,share_transaction_id,"
        "share_version_id,linked_share_quantity,adjustment_target,review_status,review_reason "
        "FROM option_share_bridges WHERE review_status='approved' ORDER BY id").fetchall()
    by_share, option_sources, audits = {}, set(), []
    assignment_quantities, share_quantities, source_allocations = {}, {}, set()
    for (bridge_id, assignment_id, assignment_version, share_id, share_version,
         linked_quantity_text, target, status, reason) in bridges:
        for transaction_id, version_id in (
                (assignment_id, assignment_version), (share_id, share_version)):
            chosen = selected.get(transaction_id)
            if chosen is None or chosen[0] != version_id:
                _fail('Approved option/share bridge source version is not the selected version')
        assignment_attrs = decode_source_attributes(selected[assignment_id][1])
        share_attrs = decode_source_attributes(selected[share_id][1])
        event_notes = set(assignment_attrs.get('notes', '').split(';'))
        exercise = 'Ex' in event_notes and 'A' not in event_notes
        event_code = 'Ex' if exercise else 'A'
        if (assignment_attrs.get('assetCategory') != 'OPT' or
                assignment_attrs.get('transactionType') != 'BookTrade' or
                event_code not in event_notes or {'A', 'Ex'} <= event_notes or
                share_attrs.get('assetCategory') != 'STK' or
                not (share_attrs.get('transactionType') == 'ExchTrade' or
                     (share_attrs.get('transactionType') == 'BookTrade' and
                      event_code in share_attrs.get('notes', '').split(';'))) or
                share_attrs.get('levelOfDetail') != 'EXECUTION' or
                assignment_attrs.get('accountId') != share_attrs.get('accountId') or
                not assignment_attrs.get('positionActionID') or
                assignment_attrs.get('positionActionID') != share_attrs.get('positionActionID') or
                assignment_attrs.get('underlyingConid') != share_attrs.get('conid') or
                assignment_attrs.get('tradeDate') != share_attrs.get('tradeDate')):
            _fail('Approved option/share bridge no longer has a valid source link')
        if exercise and (assignment_attrs.get('putCall') != 'C' or
                assignment_attrs.get('buySell') != 'SELL' or
                _bridge_decimal(assignment_attrs.get('quantity'), 'exercise quantity') >= 0 or
                share_attrs.get('buySell') != 'BUY' or
                _bridge_decimal(share_attrs.get('quantity'), 'share quantity') <= 0 or
                target != 'acquisition_cost' or not event_notes <= {'Ex', 'C'}):
            _fail('Approved exercise bridge must acquire shares from a purchased call')
        linked_quantity = _bridge_decimal(linked_quantity_text, 'linked share quantity')
        if linked_quantity <= 0:
            _fail('Approved option/share bridge quantity must be positive')
        assignment_quantities[assignment_id] = _bridge_sum((
            assignment_quantities.get(assignment_id, Decimal(0)), linked_quantity))
        share_quantities[share_id] = _bridge_sum((
            share_quantities.get(share_id, Decimal(0)), linked_quantity))
        allocations = connection.execute(
            'SELECT premium_transaction_id,premium_version_id,source_currency,source_amount,'
            'allocated_source_amount,fx_rate,fx_rate_date,fx_rate_source,gbp_adjustment,'
            'allocation_method FROM option_premium_allocations WHERE bridge_id=? ORDER BY id',
            (bridge_id,)).fetchall()
        if not allocations:
            _fail('Approved option/share bridge has no premium allocation provenance')
        allocation_audits, adjustment_total = [], Decimal(0)
        for (premium_id, premium_version, currency, source_amount_text,
             allocated_text, rate_text, rate_date_text, rate_source, adjustment_text,
             method) in allocations:
            premium_choice = selected.get(premium_id)
            if premium_choice is None or premium_choice[0] != premium_version:
                _fail('Approved premium allocation source version is not selected')
            premium_attrs = decode_source_attributes(premium_choice[1])
            if (premium_attrs.get('assetCategory') != 'OPT' or
                    premium_attrs.get('transactionType') != 'ExchTrade' or
                    premium_attrs.get('openCloseIndicator') != 'O' or
                    premium_attrs.get('conid') != assignment_attrs.get('conid') or
                premium_attrs.get('accountId') != assignment_attrs.get('accountId') or
                    premium_attrs.get('currency') != currency or
                    premium_attrs.get('netCash') != source_amount_text):
                _fail('Approved premium allocation differs from its immutable source')
            source_amount = _bridge_decimal(source_amount_text, 'premium source amount')
            if exercise and (premium_attrs.get('buySell') != 'BUY' or source_amount >= 0 or
                    _bridge_decimal(premium_attrs.get('quantity'), 'purchased option quantity') <= 0):
                _fail('Approved exercise bridge needs a paid opening premium')
            allocated = _bridge_decimal(allocated_text, 'allocated premium amount')
            rate = _bridge_decimal(rate_text, 'FX rate')
            adjustment = _bridge_decimal(adjustment_text, 'GBP adjustment')
            if (source_amount == 0 or allocated == 0 or rate <= 0 or
                    (source_amount > 0) != (allocated > 0) or
                    allocated.copy_abs() > source_amount.copy_abs()):
                _fail('Invalid premium allocation quantity or rate')
            try:
                rate_day = date.fromisoformat(rate_date_text)
                source_day = _day(premium_attrs.get('tradeDate'), 'option premium')
                assignment_day = _day(assignment_attrs.get('tradeDate'), 'option assignment')
            except (TypeError, ValueError):
                _fail('Invalid option premium FX date')
            if rate_day != source_day or source_day > assignment_day or not rate_source or not method:
                _fail('Option premium allocation lacks matching FX or method provenance')
            allocation_key = (premium_id, premium_version)
            source_allocations.add(allocation_key)
            adjustment_total = _bridge_sum((adjustment_total, adjustment))
            allocation_audits.append(OptionPremiumAllocationAudit(
                SourceRef(str(premium_id), str(premium_version)), currency,
                source_amount, allocated, rate, rate_day, rate_source,
                adjustment, method))
            option_sources.add(premium_id)
        if status != 'approved' or not reason.strip():
            _fail('Approved option/share bridge has invalid review evidence')
        option_sources.add(assignment_id)
        by_share.setdefault(share_id, []).append((target, adjustment_total))
        audits.append(OptionShareBridgeAdjustment(
            bridge_id, SourceRef(str(assignment_id), str(assignment_version)),
            SourceRef(str(share_id), str(share_version)), linked_quantity,
            target, adjustment_total, reason, tuple(allocation_audits)))

    for premium_id, premium_version in source_allocations:
        attrs = decode_source_attributes(selected[premium_id][1])
        source_total = _bridge_decimal(attrs.get('netCash', ''), 'premium source amount').copy_abs()
        all_allocated = connection.execute(
            'SELECT allocated_source_amount FROM option_premium_allocations '
            'WHERE premium_transaction_id=? AND premium_version_id=?',
            (premium_id, premium_version)).fetchall()
        total = _bridge_sum(_bridge_decimal(row[0], 'existing premium allocation').copy_abs()
                            for row in all_allocated)
        if total > source_total:
            _fail('Premium source is allocated more than once or beyond its source value')
    for assignment_id, linked in assignment_quantities.items():
        attrs = decode_source_attributes(selected[assignment_id][1])
        with localcontext(Context(prec=200)):
            required = (_bridge_decimal(attrs.get('quantity', ''), 'assignment quantity').copy_abs() *
                        _bridge_decimal(attrs.get('multiplier', ''), 'contract multiplier'))
        if linked != required:
            _fail('Approved bridge does not cover the full assigned share quantity')
    for share_id, linked in share_quantities.items():
        attrs = decode_source_attributes(selected[share_id][1])
        required = _bridge_decimal(attrs.get('quantity', ''), 'share quantity').copy_abs()
        if linked != required:
            _fail('Approved bridge does not cover the full linked share execution quantity')
    return by_share, option_sources, tuple(audits)


def _revalue_option_share_bridges(bridge_audits, rates,
                                   used_fx_rates=None, fx_conversion_audit=None, *, fx_method=None):
    """Return methodology-valued copies of immutable source allocations."""
    used = set() if used_fx_rates is None else used_fx_rates
    conversions = [] if fx_conversion_audit is None else fx_conversion_audit
    # Published monthly acquisition bridges use the annual runner's 70-digit
    # boundary. In-year share matching must use it even under a different context.
    acquisition_context = Context(prec=70) if fx_method == 'hmrc_monthly' else None
    refreshed = []
    for bridge in bridge_audits:
        allocations = []
        for item in bridge.premium_allocations:
            amount = _gbp_amount(
                item.allocated_source_amount, item.source_currency,
                item.fx_rate_date, item.source, 'option_premium', rates,
                used, conversions)
            if bridge.adjustment_target == 'acquisition_cost':
                with localcontext(acquisition_context):
                    amount = -amount
            rate = rates.get((item.source_currency, item.fx_rate_date))
            allocations.append(replace(
                item, gbp_adjustment=amount,
                fx_rate=rate.gbp_per_unit if rate else Decimal(1),
                fx_rate_source=rate.source if rate else 'GBP source amount'))
        refreshed.append(replace(
            bridge,
            gbp_adjustment=_bridge_sum(
                item.gbp_adjustment for item in allocations),
            premium_allocations=tuple(allocations)))
    return tuple(refreshed)


def _validate_request(request):
    if not isinstance(request, CalculationRequest):
        _fail('An explicit CalculationRequest is required')
    from .capital_event_reviews import CapitalEventReview
    if not isinstance(request.capital_event_reviews,tuple) or any(not isinstance(r,CapitalEventReview) for r in request.capital_event_reviews):
        _fail('Capital event review: supply supported source-bound decisions')
    if not isinstance(request.securities_transfer_reviews, tuple) or any(
            not isinstance(r, ABCMapping) for r in request.securities_transfer_reviews):
        _fail('Securities transfer history: supply source-bound review mappings')
    if not isinstance(request.option_bridge_inputs, tuple) or any(
            not isinstance(b, OptionShareBridgeAdjustment) for b in request.option_bridge_inputs):
        _fail('Automatic bridges require exact source-bound bridge facts')
    if not all(isinstance(value, ABCMapping) for value in (
            request.account_assignments, request.security_assignments,
            request.fee_assessments, request.version_selections,
            request.execution_flag_reviews, request.cash_exclusions,
            request.fx_rates, request.monthly_fx_rates, request.source_fee_assessments,
            request.nonposting_reviews, request.account_history_periods,
            request.coverage_gap_reviews)):
        _fail('Account, security, fee and source-version decisions must be mappings')
    if request.fx_method not in ('reviewed_rates', 'ibkr_trade_date', 'hmrc_monthly'):
        _fail('Unsupported FX methodology')
    if request.fx_method != 'reviewed_rates' and request.fx_rates:
        _fail('Reference FX methods cannot also accept overriding dated rates')
    if request.source_fee_assessments and request.fee_assessments:
        _fail('Select either source fee assessments or fixed reviewed GBP fees')
    if type(request.apply_commission_rebates) is not bool:
        _fail("Commission rebate convention flag must be boolean")
    if not isinstance(request.unresolved_exceptions, tuple):
        _fail('Unresolved exceptions must be an explicit tuple of reasons')
    if not isinstance(request.share_distributions, tuple) or any(
            not isinstance(d, ShareDistribution) or not isinstance(d.source, SourceRef) or
            not isinstance(d.source.canonical_id, str) or not isinstance(d.source.version_id, str)
            for d in request.share_distributions):
        _fail('Distribution acquisitions require explicit source-bound decisions')
    if not isinstance(request.pool_cost_reductions, tuple):
        _fail('Pool cost reductions must be explicit reviewed inputs')
    for reduction in request.pool_cost_reductions:
        if (not isinstance(reduction, PoolCostReduction) or not isinstance(reduction.key, PoolKey) or
                type(reduction.effective_date) is not date or reduction.reviewed is not True or
                not isinstance(reduction.amount_gbp, Decimal) or not reduction.amount_gbp.is_finite() or
                reduction.amount_gbp <= 0):
            _fail('Pool cost reduction requires reviewed exact positive GBP amount and date')
        _identity(reduction.provenance, 'Pool cost reduction provenance')
    if not isinstance(request.historical_cost_transfers, tuple) or any(
            not isinstance(t, HistoricalCostTransfer) or type(t.effective_date) is not date or
            not isinstance(t.source_refs, tuple) or any(not isinstance(r, SourceRef) for r in t.source_refs)
            for t in request.historical_cost_transfers):
        _fail('Historical transfers require exact dated source references')
    for reason in request.unresolved_exceptions:
        _identity(reason, 'Unresolved exception')
    if type(request.limit_to_coverage) is not bool:
        _fail('Calculation-window selection must be an explicit boolean')
    if type(request.include_opening_only_pools) is not bool:
        _fail('Opening-only pool selection must be an explicit boolean')
    if not isinstance(request.share_splits, tuple) or any(
            not isinstance(value, ShareSplit) for value in request.share_splits):
        _fail('Confirmed share splits must be supplied as a tuple of ShareSplit values')
    if not isinstance(request.opening_positions, tuple) or any(
            not isinstance(value, OpeningPoolPosition) for value in request.opening_positions):
        _fail('Opening balances must be supplied as a tuple of OpeningPoolPosition values')
    if request.account_universe_confirmed is not True:
        _fail('Confirm that every relevant broker account is included')
    if not isinstance(request.coverage, Coverage):
        _fail('Explicit complete-history declarations are required')
    if request.opening_positions:
        if (request.coverage.zero_position_confirmed is not False or
                request.coverage.opening_positions_complete_confirmed is not True):
            _fail('Confirm the supplied opening balances are the complete starting position set')
    elif (request.coverage.zero_position_confirmed is not True or
          request.coverage.opening_positions_complete_confirmed is not False):
        _fail('Confirm zero holdings or provide a complete reviewed opening-position set')
    if request.coverage.uk_resident_confirmed is not True:
        _fail('Confirm UK residence throughout the declared history')
    if any(type(value) is not date for value in (
            request.coverage.history_start, request.coverage.complete_through,
            request.disposals_through)):
        _fail('History and disposal boundaries must be explicit calendar dates')
    if not (request.coverage.history_start <= request.disposals_through <=
            request.coverage.complete_through):
        _fail('Calculation cutoff lies outside the declared history')
    for position in request.opening_positions:
        if not isinstance(position.key, PoolKey):
            _fail('Opening balance needs an explicit normalised share identity')
        if type(position.as_of) is not date:
            _fail('Opening balance date must be an explicit calendar date')
        if position.as_of != request.coverage.history_start:
            _fail('Every opening balance must be dated at the declared history start')
        if position.confirmed is not True:
            _fail('Every opening balance needs explicit quantity and cost confirmation')
        _identity(position.provenance, 'Opening balance provenance')


def calculate_from_database(path, request, *, later_sales_are_reservations=False):
    """Build an audited calculation from schema-v3 IBKR data in read-only mode.

    The database transaction gives a consistent snapshot. No selection,
    classification, eligibility decision, result or pool is written to SQLite.
    Annual callers establish coverage through the reporting cutoff plus 30 days
    before treating later sales as acquisition reservations for that calculation.
    """
    _validate_request(request)
    connection = _readonly_connection(path)
    try:
        _check_schema(connection)
        account_rows = connection.execute(
            'SELECT id,broker,broker_account_id FROM accounts ORDER BY id').fetchall()
        if not account_rows:
            _fail('Database contains no broker accounts')
        accounts = {row[2] for row in account_rows}
        if any(row[1] != 'IBKR' for row in account_rows):
            _fail('This adapter currently supports IBKR accounts only')
        if set(request.account_assignments) != accounts:
            _fail('Account assignments must cover every database account exactly')
        account_db_ids = {}
        for account_id, broker, broker_account_id in account_rows:
            assignment = request.account_assignments[broker_account_id]
            if not isinstance(assignment, AccountAssignment):
                _fail('Invalid account assignment for account ' + broker_account_id)
            _identity(assignment.owner_id, 'Owner ID')
            _identity(assignment.capacity, 'Ownership capacity')
            if assignment.taxable_account_confirmed is not True:
                _fail('Confirm this account is within the requested taxable scope')
            account_db_ids[account_id] = broker_account_id

        periods, parsed_files, statement_hashes = _verify_files(connection, accounts)
        coverage_accounts = accounts
        if request.limit_to_coverage:
            from .application_request import ShareConfirmations, application_history_request
            profile = ShareConfirmations(tuple(accounts), request.coverage.history_start,
                request.coverage.complete_through, version_selections=request.version_selections)
            active = application_history_request(connection, profile, request.coverage.history_start,
                request.coverage.complete_through, allow_inactive=True)
            coverage_accounts = set(active.account_assignments)
        history_reviews = _reviewed_period_coverage(periods, coverage_accounts, replace(request,
            account_history_periods={a:p for a,p in request.account_history_periods.items() if a not in accounts - coverage_accounts},
            coverage_gap_reviews={a:r for a,r in request.coverage_gap_reviews.items() if a not in accounts - coverage_accounts}))
        selected, decisions = _select_versions(connection, request.version_selections)
        from .engine import RightsPoolMovement, RightsPoolReview
        for movement in request.rights_movements:
            if (not isinstance(movement, RightsPoolMovement) or not movement.source_refs
                    or any(int(ref.canonical_id) not in selected or
                           str(selected[int(ref.canonical_id)][0]) != ref.version_id
                           for ref in movement.source_refs)):
                _fail('Rights movement lacks the selected broker evidence.')
        bridge_by_share, bridged_option_sources, bridge_audits = _option_share_bridges(
            connection, selected, request.option_bridge_inputs)
        source_attributes = {t: decode_source_attributes(v[1]) for t, v in selected.items()}
        from .preparation import InPeriodCostTransfer
        if any(d.source in t.source_refs for t in request.historical_cost_transfers if isinstance(t,InPeriodCostTransfer) for d in request.share_distributions):
            _fail('In-period allocation overlaps a share-distribution acquisition review; resolve the treatment before calculating')
        distributions, distribution_rate_rows = {}, []
        for d in request.share_distributions:
            if (not d.source.canonical_id.isdigit() or not d.source.version_id.isdigit() or
                    d.source != SourceRef(str(int(d.source.canonical_id)), str(int(d.source.version_id)))):
                _fail('Distribution source identity must be canonical')
            tid = int(d.source.canonical_id)
            chosen = selected.get(tid)
            if chosen is None or str(chosen[0]) != d.source.version_id or tid in distributions:
                _fail('Distribution source is missing, stale or duplicated')
            attrs = source_attributes[tid]
            if (d.reviewed is not True or any(type(day) is not date for day in (
                    d.effective_date, d.valuation_date, d.daily_fx_reference_date)) or
                    not isinstance(d.source_currency, str) or not re.fullmatch('[A-Z]{3}', d.source_currency) or
                    not isinstance(d.value_per_share, Decimal) or not d.value_per_share.is_finite() or
                    d.value_per_share <= 0):
                _fail('Distribution needs reviewed exact market value and explicit dates')
            _identity(d.provenance, 'Distribution provenance')
            if (attrs.get('type') != 'SO' or attrs.get('assetCategory') != 'STK' or
                    _decimal(attrs, 'quantity', signed=True) <= 0 or
                    not request.coverage.history_start <= d.effective_date <= request.coverage.complete_through or
                    d.valuation_date > d.effective_date):
                _fail('Distribution decision requires a positive child source inside the calculation history')
            broker_day = _timestamp_day(attrs.get('dateTime'), 'distribution')
            from .preparation import TaxableShareDistribution
            if not isinstance(d,TaxableShareDistribution) and not (d.effective_date == broker_day or (d.effective_date.weekday() == 5 and
                    broker_day == d.effective_date - timedelta(days=1))):
                _fail('Distribution effective date disagrees with the reviewed broker booking')
            if not (d.daily_fx_reference_date == d.effective_date or (
                    d.effective_date.weekday() == 5 and
                    d.daily_fx_reference_date == d.effective_date - timedelta(days=1))):
                _fail('Distribution daily FX date must be exact or explicitly reviewed Friday for Saturday')
            lookup = d.daily_fx_reference_date if request.fx_method == 'ibkr_trade_date' else d.effective_date
            distributions[tid] = (d, lookup)
            if not isinstance(d,TaxableShareDistribution):
                distribution_rate_rows.append(dict(tradeDate=lookup.strftime('%d-%b-%y'), currency=d.source_currency))
        def pool_identity(attributes):
            security = request.security_assignments.get((attributes.get('assetCategory'), attributes.get('conid')))
            account = request.account_assignments.get(attributes.get('accountId'))
            if (not isinstance(security, SecurityAssignment) or
                    security.ordinary_share_confirmed is not True or account is None):
                return None
            return PoolKey(account.owner_id, account.capacity, security.company_id, security.share_class)
        disposal_keys = {pool_identity(a) for a in source_attributes.values()
                         if a.get('assetCategory') == 'STK' and a.get('buySell') == 'SELL' and
                         request.coverage.history_start <= _day(a.get('tradeDate'), 'trade') <= request.disposals_through}
        disposal_keys.discard(None)
        active_share_ids = {t for t,a in source_attributes.items()
                            if a.get('assetCategory') == 'STK' and 'tradeDate' in a and
                            request.coverage.history_start <= _day(a['tradeDate'], 'trade') <= request.coverage.complete_through and
                            (_day(a['tradeDate'], 'trade') <= request.disposals_through or pool_identity(a) in disposal_keys)}
        if request.limit_to_coverage:
            from .partial_shares import PARTIAL_EXCLUSION_REASON
            withheld = {key for key, security in request.security_assignments.items()
                        if security.exclusion_reason == PARTIAL_EXCLUSION_REASON}
            active_bridge_ids = {tid for tid in active_share_ids if
                                 (source_attributes[tid].get('assetCategory'),
                                  source_attributes[tid].get('conid')) not in withheld}
            bridge_audits = tuple(b for b in bridge_audits if int(b.share_source.canonical_id) in active_bridge_ids)
            bridge_by_share = {t: rows for t,rows in bridge_by_share.items() if t in active_bridge_ids}
        rate_source_ids = active_share_ids | {int(a.source.canonical_id)
                            for b in bridge_audits for a in b.premium_allocations}
        used_fx_rates, fx_conversion_audit = set(), []
        rates = request.fx_rates
        if request.fx_method != 'reviewed_rates':
            try:
                rates = reference_rates(parsed_files, statement_hashes, request.fx_method,
                    request.monthly_fx_rates, tuple(source_attributes[t] for t in rate_source_ids) + tuple(distribution_rate_rows),
                    include_trade_fx=True)
            except (ValueError, KeyError, TypeError, InvalidOperation) as exc:
                _fail('Invalid FX reference data: ' + str(exc))
            bridge_audits = _revalue_option_share_bridges(
                bridge_audits, rates, used_fx_rates, fx_conversion_audit, fx_method=request.fx_method)
            bridge_by_share = {}
            for bridge in bridge_audits:
                amount = bridge.gbp_adjustment
                bridge_by_share.setdefault(int(bridge.share_source.canonical_id), []).append(
                    (bridge.adjustment_target, amount))
        rebate_allocations, rebate_exceptions = (), ()
        if request.apply_commission_rebates:
            from .preparation import commission_rebates, rebate_totals, rebate_bridges
            rebate_allocations, rebate_exceptions, unused_resolved = commission_rebates(
                connection, selected, parsed_files, start=request.coverage.history_start,
                end=request.coverage.complete_through)
            bridge_audits = rebate_bridges(bridge_audits, rebate_allocations, source_attributes)
            bridge_by_share = {}
            for b in bridge_audits:
                bridge_by_share.setdefault(int(b.share_source.canonical_id), []).append((b.adjustment_target, b.gbp_adjustment))
        bridged_share_sources = set(bridge_by_share)
        occurrence_context = _occurrence_context(connection)
        # Each decision records the complete version set read from this view.
        if any((transaction_id, version_id) not in occurrence_context
               for transaction_id, decision in decisions.items()
               for version_id in decision.acknowledged_version_ids):
            _fail('A stored source version has no statement occurrence')
        occurrences = connection.execute(
            'SELECT DISTINCT t.id,t.account_id,t.kind,t.identity_namespace,t.broker_id,t.leg_key '
            'FROM broker_transactions t JOIN statement_occurrences o ON o.transaction_id=t.id '
            'ORDER BY t.id').fetchall()
        transaction_rows = {row[0]: row for row in occurrences}
        excluded_sources = excluded_source_ids(connection)
        if set(transaction_rows) != set(selected) | excluded_sources:
            _fail('Canonical transactions and sourced versions are inconsistent')
        for transaction_id in excluded_sources:
            del transaction_rows[transaction_id]

        action_groups = {}
        for transaction_id, row in transaction_rows.items():
            if row[2] != 'corporate_action':
                continue
            version_id, payload, action_id = selected[transaction_id]
            if not action_id:
                _fail('Corporate-action source version has no broker action ID')
            try:
                attributes = decode_source_attributes(payload)
            except (TypeError, ValueError):
                _fail('Corporate-action source version has invalid attributes JSON')
            action_groups.setdefault(action_id, []).append((
                transaction_id, row[1], SourceRef(str(transaction_id), str(version_id)),
                attributes))
        split_by_id = {}
        for split in request.share_splits:
            try:
                _validate_split(split)
            except ValueError as exc:
                _fail(str(exc))
            if split.action_id in split_by_id:
                _fail('A corporate-action ID has more than one split decision')
            legs = action_groups.get(split.action_id)
            if not legs:
                _fail('A split decision refers to a missing or stale broker action ID')
            actual_refs = tuple(sorted(row[2] for row in legs))
            if tuple(sorted(split.source_refs)) != actual_refs:
                _fail('Split decision must reference every currently selected source leg')
            if any(classify_broker_action(row[3]) != 'simple_split_candidate'
                   for row in legs):
                _fail('Broker labels do not identify every supplied split leg as a split candidate')
            action_dates = set()
            for _tid, account_pk, _ref, attributes in legs:
                action_dates.add(_timestamp_day(attributes.get('dateTime'), 'corporate-action'))
                account_id = account_db_ids[account_pk]
                assignment = request.account_assignments[account_id]
                if (assignment.owner_id != split.key.owner_id or
                        assignment.capacity != split.key.capacity):
                    _fail('Split owner/capacity does not match every corporate-action leg account')
                security_key = (attributes.get('assetCategory', ''),
                                attributes.get('conid', ''))
                security = request.security_assignments.get(security_key)
                if (security_key[0] != 'STK' or
                        not isinstance(security, SecurityAssignment) or
                        security.ordinary_share_confirmed is not True or
                        security.company_id != split.key.company_id or
                        security.share_class != split.key.share_class):
                    _fail('Every split leg needs an explicit matching ordinary-share identity')
            if len(action_dates) != 1:
                _fail('Broker corporate-action source legs have inconsistent dates')
            if request.limit_to_coverage and not (
                    request.coverage.history_start <= split.effective_date <= request.coverage.complete_through):
                _fail('Split decision lies outside the explicit calculation window')
            split_by_id[split.action_id] = split

        security_map = request.security_assignments
        for key, assignment in security_map.items():
            if (not isinstance(key, tuple) or len(key) != 2 or
                    not all(isinstance(part, str) and part for part in key) or
                    not isinstance(assignment, SecurityAssignment)):
                _fail('Invalid security assignment')
            if assignment.ordinary_share_confirmed is True:
                _identity(assignment.company_id, 'Company ID')
                _identity(assignment.share_class, 'Share class')
                if assignment.exclusion_reason:
                    _fail('Eligible ordinary-share assignments cannot also have an exclusion reason')
            elif assignment.ordinary_share_confirmed is False:
                _identity(assignment.exclusion_reason, 'Security exclusion reason')
                if assignment.company_id or assignment.share_class:
                    _fail('Excluded instruments cannot carry a pool identity')
            else:
                _fail('Security eligibility must be explicitly True or False')

        transactions = []
        snapshot = _source_snapshot_for(connection, pinned_only=True)
        distribution_transactions, used_distributions = [], set()
        exclusions = []
        used_fees = set()
        source_fee_groups = {}
        used_nonposting_reviews = set()
        selected_sources = []
        selected_conids = set()
        from cgt_db.security_transfers import transfers as security_transfers
        transfer_evidence = security_transfers(connection)
        all_security_keys = {(r.attributes['assetCategory'], r.attributes.get('conid', '')) for r in transfer_evidence}
        selected_cash = []
        used_flag_reviews, used_cash_reviews, review_audit = set(), set(), []
        for transaction_id, row in transaction_rows.items():
            _, account_pk, kind, namespace, broker_id, leg_key = row
            account_id = account_db_ids[account_pk]
            version_id, payload, action_id = selected[transaction_id]
            try:
                attributes = decode_source_attributes(payload)
            except (TypeError, ValueError):
                _fail('Selected source version has invalid attributes JSON')
            ref = SourceRef(str(transaction_id), str(version_id))
            selected_sources.append(ref)

            def exclude(kind_name, reason):
                contexts = occurrence_context.get((transaction_id, version_id), ())
                if not contexts:
                    _fail('Selected source version has no statement occurrence')
                for occurrence_account, locator, _digest in contexts:
                    exclusions.append(Exclusion(ref, occurrence_account, locator,
                                                kind_name, reason))

            if kind in ('trade', 'corporate_action'):
                all_security_keys.add((attributes.get('assetCategory', ''), attributes.get('conid', '')))
            if request.limit_to_coverage:
                raw_day = attributes.get('dateTime')
                if kind == 'trade':
                    record_day = _day(attributes.get('tradeDate'), 'trade')
                elif kind == 'cash' and isinstance(raw_day, str) and re.fullmatch(r'\d{2}-[A-Za-z]{3}-\d{2}', raw_day):
                    record_day = _day(raw_day, 'cash')
                else:
                    record_day = _timestamp_day(raw_day, kind)
                if not request.coverage.history_start <= record_day <= request.coverage.complete_through:
                    exclude(kind, 'Outside explicit calculation window; original source retained')
                    continue
                lifecycle = request.account_history_periods.get(account_id)
                if lifecycle is not None and not lifecycle.start <= record_day <= lifecycle.end:
                    _fail('Source event falls outside the reviewed account lifecycle')
                if (kind == 'trade' and record_day > request.disposals_through and
                        pool_identity(attributes) not in disposal_keys):
                    exclude(kind, 'No pre-cutoff disposal requires look-ahead for this instrument')
                    continue
            if transaction_id in request.nonposting_reviews:
                review = request.nonposting_reviews[transaction_id]
                _review(review, version_id)
                if kind == 'trade' and attributes.get('assetCategory') == 'STK':
                    _fail('Ordinary share executions cannot be bypassed by a nonposting review')
                if transaction_id in bridged_option_sources or (
                        kind == 'trade' and attributes.get('assetCategory') == 'OPT' and
                        attributes.get('transactionType') == 'BookTrade' and
                        'A' in attributes.get('notes', '').split(';') and
                        _day(attributes.get('tradeDate'), 'trade') <= request.disposals_through):
                    _fail('Share-affecting assignments require a reviewed bridge, not a nonposting exclusion')
                used_nonposting_reviews.add(transaction_id)
                review_audit.append(('nonposting', ref, review.reason))
                exclude(kind, 'Reviewed nonposting source: ' + review.reason)
                continue
            if namespace != 'transactionID' or not broker_id:
                _fail('Unsupported broker identity for transaction ' + str(transaction_id))
            if kind == 'cash':
                selected_cash.append((transaction_id, version_id, attributes, account_id, ref))
                continue
            if kind == 'corporate_action':
                security_key = (attributes.get('assetCategory', ''), attributes.get('conid', ''))
                security = security_map.get(security_key)
                if security is None:
                    _fail('Missing explicit security decision for corporate action ' + repr(security_key))
                if transaction_id in distributions:
                    d, lookup = distributions[transaction_id]
                    if (not security.ordinary_share_confirmed or
                            tuple(leg[2] for leg in action_groups[action_id]) != (ref,)):
                        _fail('Distribution requires one selected child leg and an eligible share identity')
                    account = request.account_assignments[account_id]
                    q = _decimal(attributes, 'quantity', signed=True)
                    with localcontext(Context(prec=200)):
                        value = q * d.value_per_share
                    if isinstance(d,TaxableShareDistribution):
                        from .preparation import taxable_distribution_value
                        valued=taxable_distribution_value(connection,d,request.fx_method,request.monthly_fx_rates,request.version_selections,account.owner_id,account.capacity)
                        gross=valued['gbp'];fx_conversion_audit.extend(valued['fx_audit'])
                    else:
                        gross = _gbp_amount(value, d.source_currency, lookup, ref,
                            'distribution_acquisition', rates, used_fx_rates, fx_conversion_audit)
                    distribution_transactions.append(Transaction(ref, PoolKey(account.owner_id, account.capacity,
                        security.company_id, security.share_class), d.effective_date, 'buy', q,
                        gross, Decimal(0), account_id))
                    used_distributions.add(transaction_id)
                    selected_conids.add(security_key[1])
                    review_audit.append(('distribution_acquisition', ref, d.provenance))
                    continue
                if security.ordinary_share_confirmed:
                    if action_id not in split_by_id:
                        category = classify_broker_action(attributes)
                        label = attributes.get('actionDescription', '') or attributes.get('description', '')
                        _fail('Corporate action affects a selected share identity; manual treatment is required (' +
                              category + ', broker type ' + attributes.get('type', '') +
                              ', broker label ' + repr(label) + ')')
                    source_refs = tuple(sorted(ref for _tid, _account, ref, _attrs
                                               in action_groups[action_id]))
                    if not set(split_by_id[action_id].source_refs) <= set(source_refs):
                        _fail('Selected split version does not retain all required action legs')
                    exclude(kind, 'Caller-confirmed simple split quantity normalisation')
                    continue
                exclude(kind, 'Corporate action is excluded from ordinary-trade matching')
                continue
            if kind != 'trade':
                _fail('Unsupported canonical transaction kind: ' + str(kind))
            category = attributes.get('assetCategory', '')
            conid = attributes.get('conid', '')
            security_key = (category, conid)
            assignment = security_map.get(security_key)
            if assignment is None:
                _fail('Missing explicit security decision for ' + repr(security_key))
            if transaction_id in bridged_option_sources:
                if assignment.ordinary_share_confirmed is not False:
                    _fail('Bridged option records must remain explicitly excluded from standalone matching')
                exclude(kind, 'Reviewed premium allocated through option/share bridge')
                continue
            underlying = attributes.get('underlyingConid', '')
            if underlying and any(k[1] == underlying and v.ordinary_share_confirmed
                                  for k, v in security_map.items()):
                _fail('Option trade relates to a selected share identity; manual review is required')
            if assignment.ordinary_share_confirmed is False:
                exclude(kind, assignment.exclusion_reason)
                continue
            selected_conids.add(conid)
            transaction_type = attributes.get('transactionType')
            assignment_share = transaction_id in bridged_share_sources
            fractional_sale = (transaction_type == 'FracShare' and attributes.get('buySell') == 'SELL'
                               and attributes.get('notes') == 'LF')
            if (category != 'STK' or attributes.get('levelOfDetail') != 'EXECUTION' or
                    not (transaction_type == 'ExchTrade' or fractional_sale or
                         (transaction_type == 'BookTrade' and assignment_share and
                          bool({'A', 'Ex'} & set(attributes.get('notes', '').split(';')))))):
                _fail('Selected security has a non-ordinary execution or unsupported broker event flag')
            notes = attributes.get('notes', '')
            if notes:
                if assignment_share and transaction_type == 'BookTrade':
                    if (any(token not in ('A', 'Ex', 'C') for token in notes.split(';')) or
                            {'A', 'Ex'} <= set(notes.split(';'))):
                        _fail('Bridged assignment share has an unsupported broker event flag')
                    review_audit.append(('option_share_bridge_share', ref,
                        'Explicitly linked and reviewed in option/share bridge'))
                else:
                    # Narrow caller-reviewed execution metadata only. No event/tax-code inference.
                    if not is_ipo_purchase(attributes) and any(
                            token not in ('IA', 'P', 'LI', 'FP', 'RP', 'R', 'LF') for token in notes.split(';')):
                        _fail('Selected security has an unsupported broker event flag')
                    if 'LF' in notes.split(';') and (attributes.get('buySell') != 'SELL' or
                            not Decimal(-1) < _decimal(attributes, 'quantity', signed=True) < 0):
                        _fail('Reviewed fractional liquidation must sell less than one share')
                    if 'R' in notes.split(';') and attributes.get('buySell') != 'BUY':
                        _fail('Reviewed dividend reinvestment must be a share acquisition')
                    review = request.execution_flag_reviews.get(transaction_id)
                    if review is None:
                        _fail('Flagged ordinary execution requires an explicit source-version review')
                    _review(review, version_id)
                    used_flag_reviews.add(transaction_id)
                    review_audit.append(('ordinary_execution', ref, review.reason))
            trade_date = _day(attributes.get('tradeDate'), 'trade')
            amounts, conversions, conversion_rates = _share_execution(
                snapshot, request.fx_method, attributes, ref, trade_date, rates)
            currency, commission_currency, gross, side_value, quantity_signed, signed_commission = amounts
            used_fx_rates.update(conversion_rates)
            fx_conversion_audit.extend(conversions)
            fee = request.fee_assessments.get(transaction_id)
            if request.source_fee_assessments:
                assessed = request.source_fee_assessments.get(transaction_id)
                if not isinstance(assessed, SourceFeeAssessment):
                    _fail('Every selected execution requires a source fee assessment')
                _review(SourceReview(assessed.version_id, assessed.reason), version_id)
                tax = assessed.transaction_tax_gbp
                if not isinstance(tax, Decimal) or not tax.is_finite() or tax < 0:
                    _fail('Reviewed transaction tax must be a nonnegative exact GBP amount')
                if tax and (currency != 'GBP' or -_decimal(attributes, 'taxes', signed=True) != tax):
                    _fail('Reviewed transaction tax disagrees with GBP source evidence')
                commission_gbp = _gbp_amount(signed_commission, commission_currency or currency,
                    trade_date, ref, 'assessed_order_commission', rates, used_fx_rates, fx_conversion_audit)
                group = (account_id, conid, trade_date, side_value,
                         attributes.get('ibOrderID') or broker_id, commission_currency)
                source_fee_groups.setdefault(group, []).append((transaction_id, commission_gbp, tax))
                fee = FeeAssessment(Decimal(0), True)
                review_audit.append(('source_fee', ref, assessed.reason))
            if not isinstance(fee, FeeAssessment) or fee.explicitly_assessed is not True:
                _fail('Every selected execution requires an explicit allowable GBP fee assessment')
            if not isinstance(fee.allowable_gbp, Decimal) or not fee.allowable_gbp.is_finite() or fee.allowable_gbp < 0:
                _fail('Allowable GBP fees must be a finite nonnegative Decimal')
            used_fees.add(transaction_id)
            key = PoolKey(request.account_assignments[account_id].owner_id,
                          request.account_assignments[account_id].capacity,
                          assignment.company_id, assignment.share_class)
            transactions.append(Transaction(ref, key, trade_date,
                'buy' if side_value == 'BUY' else 'sell', quantity_signed.copy_abs(),
                gross, fee.allowable_gbp, account_id, currency='GBP',
                instrument='ordinary_share', event='ordinary_trade', unresolved_conflict=False))
        if request.source_fee_assessments:
            computed_fees = {}
            by_id = {int(t.source.canonical_id): t for t in transactions}
            with localcontext(Context(prec=200)):
                for group in source_fee_groups.values():
                    total = -sum((r[1] for r in group), Decimal(0))
                    if total < 0 and not request.apply_commission_rebates:
                        _fail('Net order commission credit requires a separate allocation decision')
                    quantity = sum((by_id[r[0]].quantity for r in group), Decimal(0))
                    remaining = total.quantize(Decimal('1e-18'))
                    for index, (tid, _, tax) in enumerate(group):
                        amount = remaining if index == len(group)-1 else (total * by_id[tid].quantity / quantity).quantize(Decimal('1e-18'))
                        remaining -= amount
                        computed_fees[tid] = amount + tax
            transactions = [replace(t, fees=computed_fees[int(t.source.canonical_id)]) for t in transactions]
        if set(request.source_fee_assessments or request.fee_assessments) != used_fees:
            _fail('A fee assessment refers to an excluded, missing or stale transaction')
        if set(distributions) != used_distributions:
            _fail('Distribution decision refers to an excluded or unprocessed source')
        if request.apply_commission_rebates:
            credits = rebate_totals(rebate_allocations)
            adjusted = []
            for t in transactions:
                with localcontext(Context(prec=200)):
                    credit = credits.get(t.source, Decimal(0))
                    fee = t.fees - credit
                    # Matcher inputs remain nonnegative. A net fee credit reduces
                    # buy consideration / increases sell consideration exactly.
                    excess = max(-fee, Decimal(0))
                    gross = t.gross + (excess if t.side == 'sell' else -excess)
                if gross < 0:
                    _fail('Commission rebate exceeds acquisition consideration; explicit exception')
                if credit or excess:
                    review_audit.append(('commission_rebate', t.source,
                        'Application-defined equal-allocation commission adjustment GBP {}; net fee GBP {}; '
                        'excess credit in consideration GBP {}; estimation, not verified broker trade-level attribution'.format(credit, fee, excess)))
                adjusted.append(replace(t, gross=gross, fees=max(fee, Decimal(0))))
            transactions = adjusted
        transactions.extend(distribution_transactions)
        if request.fx_method == 'reviewed_rates' and set(request.fx_rates) != used_fx_rates:
            _fail('An FX rate is unused, stale, or does not match a selected execution date')
        if set(security_map) - all_security_keys:
            _fail('A security assignment refers to an instrument absent from the imported history')
        if set(split_by_id) - set(action_groups):
            _fail('A split decision refers to an action that is absent from selected source versions')
        incoming_history = any(r.attributes['type'] == 'FOP' and r.attributes['direction'] == 'IN'
            and r.attributes['assetCategory'] == 'STK' and
            _day(r.attributes['date'], 'transfer') <= request.coverage.complete_through for r in transfer_evidence)
        if not selected_conids and not incoming_history and not (request.include_opening_only_pools and
                (request.opening_positions or request.coverage.zero_position_confirmed)):
            _fail('No explicitly eligible ordinary-share trades were found')

        matching_transactions = []
        bridge_by_share_id = {}
        for share_id, rows in bridge_by_share.items():
            targets = {row[0] for row in rows}
            if len(targets) != 1:
                _fail('A share execution has incompatible option/share adjustment targets')
            bridge_by_share_id[share_id] = (next(iter(targets)),
                _bridge_sum(row[1] for row in rows))
        for source_transaction in transactions:
            transaction_id = int(source_transaction.source.canonical_id)
            adjustment = bridge_by_share_id.get(transaction_id)
            if adjustment is None:
                matching_transactions.append(source_transaction)
                continue
            target, amount = adjustment
            if ((target == 'acquisition_cost' and source_transaction.side != 'buy') or
                    (target == 'disposal_proceeds' and source_transaction.side != 'sell')):
                _fail('Option/share adjustment target does not match the linked share event')
            with localcontext(Context(prec=200)):
                adjusted_gross = source_transaction.gross + amount
            if adjusted_gross <= 0:
                _fail('Option/share adjustment would make share consideration nonpositive')
            matching_transactions.append(replace(source_transaction, gross=adjusted_gross))

        if request.opening_positions:
            eligible_pool_keys = {transaction.key for transaction in transactions}
            assigned_owners = {(value.owner_id, value.capacity)
                               for value in request.account_assignments.values()}
            for position in request.opening_positions:
                if (position.key.owner_id, position.key.capacity) not in assigned_owners:
                    _fail('Opening balance owner/capacity is absent from the reviewed account assignments')
                if not request.include_opening_only_pools and position.key not in eligible_pool_keys:
                    _fail('Opening balance does not match an explicitly selected ordinary-share pool')
            if len({position.key for position in request.opening_positions}) != len(request.opening_positions):
                _fail('Combine duplicate opening balances for each normalised share-pool identity')

        relevant_conids = {key[1] for key, assignment in security_map.items()
                           if assignment.ordinary_share_confirmed}
        for transaction_id, version_id, attributes, account_id, ref in selected_cash:
            conid, action = attributes.get('conid', ''), attributes.get('actionID', '')
            relevant = (conid in relevant_conids or action in split_by_id or (action and not conid))
            reason = 'Cash rows are retained as source but are not share trades'
            if relevant:
                review = request.cash_exclusions.get(transaction_id)
                if (action in action_groups or attributes.get('type') not in (
                        'Dividends', 'Withholding Tax', 'Payment In Lieu Of Dividends') or review is None):
                    _fail('Cash adjustment may affect selected holdings; manual review is required')
                _review(review, version_id)
                used_cash_reviews.add(transaction_id)
                reason = 'Caller-reviewed cash exclusion from share matching: ' + review.reason
                review_audit.append(('cash_exclusion', ref, review.reason))
            for occurrence_account, locator, _digest in occurrence_context[(transaction_id, version_id)]:
                exclusions.append(Exclusion(ref, occurrence_account, locator, 'cash', reason))
        if set(request.nonposting_reviews) != used_nonposting_reviews:
            _fail('Nonposting review refers to an excluded, missing or stale transaction')
        if set(request.execution_flag_reviews) != used_flag_reviews or set(request.cash_exclusions) != used_cash_reviews:
            _fail('Source review refers to an unnecessary, excluded, missing or stale transaction')

        exclusions.extend(_ancillary_exclusions(connection, parsed_files))

        try:
            from .transfer_history import acquisition_inputs
            historical_buys, historical_starts, transfer_audit, transfer_openings = acquisition_inputs(connection, request, matching_transactions)
            prepared_openings = request.opening_positions + transfer_openings
            matching_transactions = tuple(matching_transactions) + historical_buys
            from .capital_event_reviews import disposal_inputs
            legal_disposals, capital_reviews = disposal_inputs(connection,request,selected,matching_transactions,prepared_openings)
            matching_transactions += legal_disposals
            delivered = tuple(s for s in split_by_id.values() if s.delivered_quantity is not None)
            exact_splits = tuple(s for s in split_by_id.values() if s.delivered_quantity is None)
            staged_keys = [s.key for s in delivered]+[r.key for r in request.pool_cost_reductions]
            if len(set(staged_keys)) != len(staged_keys):
                _fail('Only one staged adjustment per pool is supported')
            known_keys = {t.key for t in matching_transactions} | {p.key for p in prepared_openings}
            if not set(staged_keys) <= known_keys:
                _fail('Staged adjustment refers to a missing or excluded pool')
            if set(staged_keys) & {s.key for s in exact_splits}:
                _fail('Staged adjustments with other same-pool split normalisation require separate review')
            if set(staged_keys) & {k for t in request.historical_cost_transfers for k in (t.parent_key, t.child_key)}:
                _fail('Combining a staged adjustment and historical transfer in one pool needs separate review')
            for s in delivered:
                legs = action_groups[s.action_id]
                quantities = [_decimal(a, 'quantity', signed=True) for _, _, _, a in legs]
                if len(quantities) != 2 or sum(q < 0 for q in quantities) != 1 or sum(q > 0 for q in quantities) != 1:
                    _fail('Delivered split requires one removal leg and one delivery leg')
                old = -next(q for q in quantities if q < 0)
                received = next(q for q in quantities if q > 0)
                physical = _bridge_sum(tuple(t.quantity if t.side == 'buy' else -t.quantity
                    for t in matching_transactions if t.key == s.key and t.trade_date < s.effective_date)+
                    tuple(p.quantity for p in prepared_openings if p.key == s.key))
                if old != physical or received != s.delivered_quantity:
                    _fail('Delivered split quantities disagree with the source-derived holding or broker legs')
                quantum = Decimal(1).scaleb(received.as_tuple().exponent)
                if abs(Fraction(received)-Fraction(old)*Fraction(s.new_shares, s.old_shares)) > Fraction(quantum)/2:
                    _fail('Delivered split exceeds the source decimal rounding precision')
            from .preparation import InPeriodCostTransfer
            inperiod=tuple(t for t in request.historical_cost_transfers if isinstance(t,InPeriodCostTransfer))
            if any(s.key in {k for t in inperiod for k in (t.parent_key,t.child_key)} for s in request.share_splits):
                _fail('In-period allocation combined with splits requires separate reconciliation')
            for transfer in request.historical_cost_transfers:
                if (not isinstance(transfer, HistoricalCostTransfer) or not transfer.source_refs or
                        not set(transfer.source_refs) <= {SourceRef(str(t), str(v[0])) for t,v in selected.items()}):
                    _fail('Historical cost transfer needs currently selected source evidence')
                if any(int(ref.canonical_id) not in used_nonposting_reviews for ref in transfer.source_refs):
                    _fail('Historical cost-transfer evidence requires an explicit nonposting review')
                if (not isinstance(transfer.parent_key, PoolKey) or not isinstance(transfer.child_key, PoolKey) or
                        (transfer.parent_key.owner_id, transfer.parent_key.capacity) !=
                        (transfer.child_key.owner_id, transfer.child_key.capacity)):
                    _fail('Historical cost transfer must retain owner and taxable capacity')
                if any(s.key in (transfer.parent_key, transfer.child_key) and
                       s.effective_date <= transfer.effective_date for s in request.share_splits):
                    _fail('Historical opening reconstruction with earlier splits needs separate review')
                source_quantity = Decimal(0)
                parent_quantity = Decimal(0)
                exchange_ids = set()
                for ref in transfer.source_refs:
                    attrs = decode_source_attributes(selected[int(ref.canonical_id)][1])
                    security = security_map.get((attrs.get('assetCategory'), attrs.get('conid')))
                    if transfer.entire_parent_holding:
                        if (transaction_rows[int(ref.canonical_id)][2] != 'corporate_action' or
                                attrs.get('type') != 'TC' or attrs.get('assetCategory') != 'STK' or security is None or
                                security.ordinary_share_confirmed is not True or
                                (security.company_id, security.share_class) not in (
                                    (transfer.parent_key.company_id, transfer.parent_key.share_class),
                                    (transfer.child_key.company_id, transfer.child_key.share_class)) or
                                _timestamp_day(attrs.get('dateTime'), 'share exchange') != transfer.effective_date):
                            _fail('Whole-holding transfer requires dated merger legs for both share identities')
                        exchange_ids.add(attrs.get('actionID'))
                        q = _decimal(attrs, 'quantity', signed=True)
                        if (security.company_id, security.share_class) == (
                                transfer.parent_key.company_id, transfer.parent_key.share_class):
                            if q >= 0:
                                _fail('Merger parent leg must remove the original shares')
                            parent_quantity = _bridge_sum((parent_quantity, -q))
                        else:
                            if q <= 0:
                                _fail('Merger child leg must deliver the new shares')
                            source_quantity = _bridge_sum((source_quantity, q))
                    elif (transaction_rows[int(ref.canonical_id)][2] != 'corporate_action' or
                            attrs.get('type') != 'SO' or security is None or
                            security.company_id != transfer.child_key.company_id or
                            _timestamp_day(attrs.get('dateTime'), 'historical transfer') > transfer.effective_date):
                        _fail('Historical transfer requires dated child spin-off source evidence')
                    else:
                        source_quantity = _bridge_sum((source_quantity, _decimal(attrs, 'quantity', signed=True)))
                    account = request.account_assignments.get(attrs.get('accountId'))
                    if account is None or (account.owner_id, account.capacity) != (
                            transfer.child_key.owner_id, transfer.child_key.capacity):
                        _fail('Historical child source belongs to a different owner or taxable capacity')
                if isinstance(transfer,InPeriodCostTransfer):
                    if any(any(Decimal(decode_source_attributes(selected[int(ref.canonical_id)][1]).get(f,'0') or '0')!=0 for f in ('amount','proceeds','value')) for ref in transfer.source_refs):
                        _fail('In-period allocation with cash consideration requires separate supported treatment')
                    ratios={tuple(map(int,m)) for ref in transfer.source_refs for m in re.findall(r'\bSPINOFF\s+(\d+)\s+FOR\s+(\d+)\b',decode_source_attributes(selected[int(ref.canonical_id)][1]).get('description','').upper())}
                    if ratios!={(transfer.ratio_new,transfer.ratio_old)} or transfer.ratio_new<=0 or transfer.ratio_old<=0:
                        _fail('In-period allocation requires one unambiguous broker entitlement ratio')
                    parent_isins={decode_source_attributes(v[1]).get('isin') for v in selected.values()
                        if security_map.get((decode_source_attributes(v[1]).get('assetCategory'),decode_source_attributes(v[1]).get('conid'))) is not None and
                        (security_map[decode_source_attributes(v[1]).get('assetCategory'),decode_source_attributes(v[1]).get('conid')].company_id,
                         security_map[decode_source_attributes(v[1]).get('assetCategory'),decode_source_attributes(v[1]).get('conid')].share_class)==
                        (transfer.parent_key.company_id,transfer.parent_key.share_class) and decode_source_attributes(v[1]).get('isin')}
                    if len(parent_isins)!=1 or any(next(iter(parent_isins)) not in decode_source_attributes(selected[int(ref.canonical_id)][1]).get('description','') or
                        _timestamp_day(decode_source_attributes(selected[int(ref.canonical_id)][1]).get('dateTime'),'spin-off')!=transfer.effective_date for ref in transfer.source_refs):
                        _fail('In-period allocation parent identity/date must agree with the broker spin-off evidence')
                if transfer.entire_parent_holding:
                    if len(exchange_ids) != 1 or not next(iter(exchange_ids)):
                        _fail('Whole-holding transfer must identify one broker merger action')
                    action_refs = {leg[2] for leg in action_groups[next(iter(exchange_ids))]}
                    if set(transfer.source_refs) != action_refs or len(transfer.source_refs) != len(action_refs):
                        _fail('Whole-holding transfer must retain all selected merger legs exactly once')
                    expected_parent = _bridge_sum(t.quantity for t in matching_transactions
                        if t.key == transfer.parent_key and t.trade_date < transfer.effective_date)
                    if parent_quantity <= 0 or parent_quantity != expected_parent:
                        _fail('Merger parent quantity disagrees with the source-derived holding')
                if source_quantity != transfer.child_quantity:
                    _fail('Historical child opening quantity disagrees with the source action')
            if request.fx_method != 'reviewed_rates':
                with localcontext(Context(prec=200)):
                    matching_transactions = tuple(replace(t, gross=t.gross.quantize(Decimal('1e-18')))
                                                  for t in matching_transactions)
            matching_transactions, effective_openings = reconstruct_openings(
                matching_transactions, prepared_openings, tuple(t for t in request.historical_cost_transfers if not isinstance(t,InPeriodCostTransfer)),
                request.coverage, request.disposals_through)
            split_result = apply_share_splits(
                tuple(matching_transactions), exact_splits, effective_openings)
            staged = ({s.key for s in tuple(exact_splits) + tuple(delivered)}
                      | {r.key for r in request.pool_cost_reductions}
                      | {key for t in request.historical_cost_transfers for key in (t.parent_key, t.child_key)})
            for movement in request.rights_movements:
                if movement.key in staged:
                    raise RightsPoolReview(movement, 'Reconcile overlapping rights and corporate-action pool movements.')
            if request.historical_cost_transfers or delivered or request.pool_cost_reductions or historical_buys or transfer_openings:
                result, engine_calculations = calculate_pools(split_result.transactions, request.coverage,
                    request.disposals_through, split_result.opening_positions, delivered, request.pool_cost_reductions,
                    history_starts=historical_starts, transfers=inperiod, rights_movements=request.rights_movements,
                    later_sales_are_reservations=later_sales_are_reservations)
            else:
                result = calculate(split_result.transactions, request.coverage,
                    request.disposals_through, split_result.opening_positions, rights_movements=request.rights_movements,
                    later_sales_are_reservations=later_sales_are_reservations)
                engine_calculations = (result,)
            basis_splits = tuple(sorted(exact_splits, key=lambda s: (s.effective_date, s.action_id)))
            if legal_disposals and any(p.quantity != 0 for p in result.closing_pools
                    if p.key in {t.key for t in legal_disposals}):
                _fail('Capital event review: dissolution must reconcile the entire remaining tax holding')
            if basis_splits:
                result = replace(result, quantity_basis='confirmed_split_units')
                engine_calculations = tuple(replace(c, quantity_basis='confirmed_split_units')
                                            for c in engine_calculations)
            if delivered:
                result = replace(result, quantity_basis='reviewed_record_date_units')
            fund_facts = ()
            if request.apply_fund_periods:
                from .fund_periods import apply_basis, value_periods
                complex_keys = staged | {m.key for m in request.rights_movements}
                fund_facts = value_periods(connection, request, result, parsed_files, statement_hashes, complex_keys)
                if any(f.gbp for f in fund_facts):
                    before_eri = result
                    result = apply_basis(result, fund_facts)
                    engine_calculations = tuple(result if c is before_eri else apply_basis(c, fund_facts)
                                                for c in engine_calculations)
            historical_disposals = []
            for disposal in result.disposals:
                historical_disposals.append(replace(disposal,
                    quantity=quantity_in_source_units(disposal.quantity, disposal.key, disposal.trade_date, basis_splits),
                    matches=tuple(replace(match, quantity=quantity_in_source_units(
                        match.quantity, disposal.key, disposal.trade_date, basis_splits)) for match in disposal.matches)))
            historical_pools = tuple(replace(pool, quantity=quantity_in_source_units(
                pool.quantity, pool.key, pool.as_of, basis_splits)) for pool in result.closing_pools)
        except RightsPoolReview:
            raise
        except (ValueError, InvalidOperation) as exc:
            _fail(str(exc))
        selected_occurrences = []
        for transaction_id, (version_id, _payload, _action_id) in selected.items():
            ref = SourceRef(str(transaction_id), str(version_id))
            for _account, locator, digest in occurrence_context.get((transaction_id, version_id), ()):
                selected_occurrences.append(SourceOccurrence(ref, digest, locator))
        return DatabaseCalculation(
            result, tuple(sorted(selected_sources)), tuple(sorted(selected_occurrences,
                key=lambda occurrence: (occurrence.source, occurrence.file_sha256, occurrence.locator))),
            tuple(decisions[tid] for tid in sorted(decisions)), statement_hashes,
            tuple(exclusions), split_result.adjustments, split_result.opening_adjustments,
            tuple(t for t in transactions if int(t.source.canonical_id) not in distributions),
            request.opening_positions, basis_splits,
            tuple(historical_disposals), historical_pools, tuple(review_audit),
            tuple(fx_conversion_audit), bridge_audits, request.fx_method,
            request.unresolved_exceptions + rebate_exceptions, history_reviews, request.historical_cost_transfers,
            engine_calculations, request.share_distributions, request.pool_cost_reductions, delivered, transfer_audit,
            capital_reviews, rebate_allocations, fund_facts)
    finally:
        if connection.in_transaction:
            connection.rollback()
        connection.close()
