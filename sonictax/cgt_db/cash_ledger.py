"""Read-only cash source ledger; no UK income classification or tax calculation.

Reuses the accepted adapter's source/schema/import and version-selection checks.
Broker event dates and reporting dates remain distinct. Linking an action does
not assign a tax year, allocate a credit or establish taxable account eligibility.
"""
import re
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Optional, Tuple

from cgt_matching.preparation import decode_source_attributes, _source_snapshot_for

from cgt_matching.database import (AccountAssignment, SourceOccurrence,
    VersionDecision, _readonly_connection, _check_schema, _verify_files,
    _select_versions, _selection_key, _occurrence_context, _timestamp_day, _day, _decimal,
    _identity, DatabaseAdapterError)
from cgt_matching.models import SourceRef
from cgt_matching.source_resolution import excluded_source_ids

DISTRIBUTION_TYPES = ('Dividends', 'Payment In Lieu Of Dividends')
INCOME_SOURCE_TYPES = DISTRIBUTION_TYPES + ('Withholding Tax',)


@dataclass(frozen=True)
class CashEvent:
    source: SourceRef
    account_id: str
    broker_transaction_id: str
    broker_type: str
    currency: str
    amount: Decimal
    event_date: date
    report_date: Optional[date]
    settlement_date: Optional[date]
    action_id: str
    conid: str
    broker_symbol: str
    attributes: Tuple[Tuple[str, str], ...]


@dataclass(frozen=True)
class FundIncomeEvent(CashEvent):
    """Noncash investor-reported amount projected into income, outside the broker cash ledger."""
    period_id: int


@dataclass(frozen=True)
class CashLedger:
    events: Tuple[CashEvent, ...]
    source_occurrences: Tuple[SourceOccurrence, ...]
    version_decisions: Tuple[VersionDecision, ...]
    statement_hashes: Tuple[str, ...]
    account_mappings: Tuple[Tuple[str, AccountAssignment], ...]
    # Observed statement ranges, not a claim of complete taxable history.
    statement_periods: tuple


@dataclass(frozen=True)
class WithholdingLink:
    withholding_source: SourceRef
    distribution_sources: Tuple[SourceRef, ...]
    status: str
    basis: str


def read_cash_ledger(path, account_assignments, version_selections):
    """Read each canonical cash event once with all selected-version occurrences.

    Account mappings are retained as supplied context. They do not automatically
    make every cash event taxable; period/instrument eligibility is a later review.
    """
    if not isinstance(account_assignments, Mapping) or not isinstance(version_selections, Mapping):
        raise DatabaseAdapterError('Explicit account mappings and source-version decisions are required')
    connection = _readonly_connection(path)
    try:
        _check_schema(connection)
        accounts = {row[0] for row in connection.execute('SELECT broker_account_id FROM accounts')}
        if set(account_assignments) != accounts:
            raise DatabaseAdapterError('Cash ledger requires mappings for every database account')
        for account, mapping in account_assignments.items():
            if not isinstance(mapping, AccountAssignment) or type(mapping.taxable_account_confirmed) is not bool:
                raise DatabaseAdapterError('Invalid account mapping')
            _identity(mapping.owner_id, 'Account owner')
            _identity(mapping.capacity, 'Account capacity')
        snapshot = _source_snapshot_for(connection, pinned_only=True)
        choices = _selection_key(version_selections) if snapshot is not None else None
        assignments = tuple(sorted(account_assignments.items()))
        if choices is None or any(type(value) is not AccountAssignment for _, value in assignments):
            return _build_cash_ledger(connection, accounts, assignments, version_selections)
        key = assignments, choices, excluded_source_ids(connection)
        ledgers = snapshot['cash_ledgers']
        if key not in ledgers:
            ledgers[key] = _build_cash_ledger(connection, accounts, assignments, version_selections)
        return ledgers[key]
    finally:
        if connection.in_transaction:
            connection.rollback()
        connection.close()


def _build_cash_ledger(connection, accounts, assignments, version_selections):
    periods, _parsed, hashes = _verify_files(connection, accounts)
    selected, decisions = _select_versions(connection, version_selections)
    occurrence_context = _occurrence_context(connection)
    events, occurrences, choices = [], [], []
    for tid, account, broker_id in connection.execute(
            'SELECT t.id,a.broker_account_id,t.broker_id FROM broker_transactions t '
            'JOIN accounts a ON a.id=t.account_id WHERE t.kind="cash" ORDER BY t.id'):
        if tid not in selected:
            raise DatabaseAdapterError('Cash transaction has no selected source version')
        vid, payload, _action = selected[tid]
        attributes = decode_source_attributes(payload, readonly=True)
        if attributes.get('accountId') != account or attributes.get('transactionID') != broker_id:
            raise DatabaseAdapterError('Cash source identity disagrees with its canonical identity')
        currency, kind = attributes.get('currency', ''), attributes.get('type', '')
        if not re.fullmatch('[A-Z]{3}', currency):
            raise DatabaseAdapterError('Cash source currency must have three uppercase letters')
        _identity(kind, 'Cash source type')
        raw = attributes.get('dateTime', '')
        event_date = _day(raw, 'cash event') if len(raw) == 9 else _timestamp_day(raw, 'cash event')
        report = attributes.get('reportDate', '')
        settle = attributes.get('settleDate', '')
        ref = SourceRef(str(tid), str(vid))
        events.append(CashEvent(ref, account, broker_id, kind, currency,
            _decimal(attributes, 'amount', signed=True), event_date,
            _day(report, 'cash reporting') if report else None,
            _day(settle, 'cash settlement') if settle else None,
            attributes.get('actionID', ''), attributes.get('conid', ''),
            attributes.get('symbol', ''), tuple(sorted(attributes.items()))))
        occurrences.extend(SourceOccurrence(ref, digest, locator)
            for _account, locator, digest in occurrence_context.get((tid, vid), ()))
        choices.append(decisions[tid])
    return CashLedger(tuple(events), tuple(sorted(occurrences,
        key=lambda o: (o.source, o.file_sha256, o.locator))), tuple(choices), hashes, assignments,
        tuple((account, tuple(sorted(ranges))) for account, ranges in sorted(periods.items())))


def link_withholding(ledger):
    """Retain exact broker action groups; never guess from date/amount/ticker.

    Multiple distribution legs remain a group, with no invented per-leg allocation.
    Delayed adjustments can link to earlier distributions without changing dates.
    """
    distributions = defaultdict(list)
    def key(event):
        return event.account_id, event.action_id, event.conid, event.currency
    for event in ledger.events:
        if event.broker_type in DISTRIBUTION_TYPES and event.action_id and event.conid:
            distributions[key(event)].append(event.source)
    links = []
    for event in ledger.events:
        if event.broker_type != 'Withholding Tax':
            continue
        refs = tuple(sorted(distributions.get(key(event), ()))) if event.action_id and event.conid else ()
        status = 'unlinked' if not refs else ('single_distribution' if len(refs) == 1 else 'distribution_group')
        basis = 'Exact account/actionID/conid/currency; no tax-year or credit decision' if refs else 'No exact complete broker-action link'
        links.append(WithholdingLink(event.source, refs, status, basis))
    return tuple(links)
