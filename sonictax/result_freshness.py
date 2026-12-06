# Copyright (C) 2026 TheBlueSonic-Coder
# SPDX-License-Identifier: GPL-3.0-only

"""Evidence for carrying a closed calculation across a verified store change."""
from dataclasses import dataclass, fields
from datetime import date, timedelta
from decimal import Decimal
import re

from cgt_db.cash_ledger import INCOME_SOURCE_TYPES
from cgt_db.repository import database_revision
from cgt_matching.application_calculate import TaxYearCalculation
from cgt_matching.application_confirmations import load_share_confirmations, verified_statement_frontier
from cgt_matching.database import _day, _timestamp_day, _verify_files
from cgt_matching.source_resolution import unresolved_versions


@dataclass(frozen=True)
class ReboundCalculation(TaxYearCalculation):
    """Keep the calculation and its provenance at the original replay revision."""

    verified_database_sha256: str = ''
    verified_from_sha256: str = ''
    option_replay_sha256: str = ''


def database_binding(result):
    if (isinstance(result, ReboundCalculation)
            and result.verified_database_sha256
            and result.verified_from_sha256 == result.database_sha256):
        return result.verified_database_sha256
    return result.database_sha256


def _stock_identity(attrs):
    return tuple(attrs.get(key, '') for key in (
        'conid', 'symbol', 'subCategory', 'isin', 'securityIDType', 'securityID', 'issuerCountryCode'))


def _plain_equity(attrs):
    return (attrs.get('assetCategory') == 'STK' and attrs.get('subCategory') == 'COMMON'
            and bool(attrs.get('conid')) and attrs.get('transactionType') == 'ExchTrade'
            and attrs.get('levelOfDetail') == 'EXECUTION' and attrs.get('notes', '') in ('', 'P')
            and not any(value for key, value in attrs.items()
                        if key.lower().endswith('id') and key not in (
                            'accountId', 'transactionID', 'conid', 'securityID', 'tradeID', 'ibExecID',
                            'ibOrderID', 'orderID', 'brokerageOrderID', 'extExecID', 'rtn'))
            and not any(attrs.get(key) for key in ('origTradeDate', 'underlyingConid', 'relatedTradeDate')))


def _trade_dates(attrs):
    return (_timestamp_day(attrs.get('dateTime'), 'execution'),
            *(_day(attrs[key], key) for key in ('tradeDate', 'reportDate', 'settleDateTarget', 'settleDate')
              if attrs.get(key)))


def _activity_date(record):
    attrs = record.attributes
    value = attrs.get('tradeDate') if record.kind == 'trade' else attrs.get('dateTime')
    return _day(value, 'activity') if len(value or '') == 9 else _timestamp_day(value, 'activity')


def _is_rebate(attrs):
    return any(re.search(r'commission\s*rebate', attrs.get(key, ''), re.IGNORECASE)
               for key in ('description', 'activityDescription'))


def _has_correction_reference(attrs):
    return any(value and any(cue in key.lower() for cue in
                             ('orig', 'related', 'correct', 'cancel', 'revers', 'adjust', 'prior'))
               for key, value in attrs.items())


def ipo_confirmation_earliest(attrs):
    """Bound a standalone IPO execution by its earliest supported broker date."""
    correction_fields = {key: value for key, value in attrs.items() if value != '0'}
    if not attrs.get('tradeDate') or attrs.get('positionActionID') or _has_correction_reference(correction_fields):
        return None
    try:
        return min(_trade_dates(attrs))
    except ValueError:
        return None


def _possible_cash_correction(attrs):
    return (_has_correction_reference(attrs)
            or re.search(r'\bcorr\b|correct|revers|cancel|adjust|restat',
                         attrs.get('description', ''), re.IGNORECASE) is not None)


def _new_distribution_group(records):
    amounts = [(attrs['type'], Decimal(attrs['amount'])) for attrs in records]
    return (sum(kind == 'Dividends' and amount > 0 for kind, amount in amounts) == 1
            and all((kind == 'Dividends' and amount > 0) or
                    (kind == 'Withholding Tax' and amount < 0) for kind, amount in amounts)
            and not any(_possible_cash_correction(attrs) for attrs in records))


@dataclass(frozen=True)
class AppendEvidence:
    earliest: date
    statements_from: date
    fx_from: date
    only_cash: bool

    def can_reuse_options(self, result):
        if not isinstance(result, TaxYearCalculation):
            return False
        option = result.option_calculation
        return (self.only_cash and option is not None and option.provisional is None
                and option.evidence_cutoff >= date(result.tax_year_start + 1, 5, 5)
                and self.statements_from > option.evidence_cutoff
                and not any(item.option_contracts for item in result.partial_exclusions)
                and not (result.written_options.technical_error or result.purchased_options.technical_error))


def _annual_evidence_end(result):
    option = result.option_calculation
    income = result.investment_income.result
    share = result.share_calculation
    if (share is None or option is None or income is None or option.provisional is not None
            or result.provisional_share_window or result.observed_through or result.partial_exclusions
            or any(category.technical_error for category in (
                result.shares, result.offshore_income_gains, result.written_options,
                result.purchased_options, result.futures, result.investment_income))):
        return None
    year_end = date(result.tax_year_start + 1, 4, 5)
    share_end = share.calculation.database_result.calculation.coverage.complete_through
    matching_end = year_end + timedelta(days=30)
    if min(share_end, option.evidence_cutoff) < matching_end or income.evidence_cutoff < year_end:
        return None
    return max(share_end, option.evidence_cutoff, year_end)


def append_evidence(db, after, file_ids):
    """Return the earliest new dependency date for a separable append.

    The caller has already established that only this batch changed SQLite.
    Unknown cross-year links, account changes, corrections and trading or
    valuation evidence we cannot safely date all retain normal invalidation.
    """
    if database_revision(db) != after:
        return None
    profile = load_share_confirmations(db)
    if profile is None or unresolved_versions(db, profile.version_selections):
        return None
    accounts = {row[0] for row in db.execute('SELECT broker_account_id FROM accounts')}
    _, parsed, _ = _verify_files(db, accounts)
    previous = {file_id: document for file_id, document in parsed.items() if file_id not in file_ids}
    earlier_periods = {account: [] for account in accounts}
    earlier_metadata = {account: set() for account in accounts}
    for document in previous.values():
        for statement in document.statements:
            attrs = statement.attributes
            account = attrs['accountId']
            earlier_periods[account].append((_day(attrs['fromDate'], 'statement start'),
                                             _day(attrs['toDate'], 'statement end')))
            info = statement.section_attributes.get('AccountInformation')
            if info is not None:
                earlier_metadata[account].add(tuple(info.get(key, '') for key in (
                    'dateOpened', 'dateClosed', 'currency')))
    old_frontier = verified_statement_frontier(db, profile, periods=earlier_periods)
    if any(right > old_frontier for spans in earlier_periods.values() for _, right in spans):
        # A later interval could close a gap and activate old evidence.
        return None
    known_stock, old_actions, corporate_actions, rebates = set(), {}, set(), set()
    for document in previous.values():
        for statement in document.statements:
            for record in statement.records + statement.ancillary_records:
                attrs = record.attributes
                if _is_rebate(attrs):
                    rebates.add((record.account_id, attrs.get('transactionID')))
                if record.kind not in ('cash', 'trade', 'corporate_action'):
                    continue
                event_date = _activity_date(record)
                # A statement extension could activate pre-existing later inputs.
                if event_date > old_frontier:
                    return None
                if attrs.get('assetCategory') == 'STK':
                    known_stock.add(_stock_identity(attrs))
                action = (record.account_id, attrs.get('actionID'))
                if action[1]:
                    old_actions[action] = min(event_date, old_actions.get(action, date.max))
                    if record.kind == 'corporate_action':
                        corporate_actions.add(action)
    earliest = date.max
    statements_from = date.max
    fx_from = date.max
    only_cash = True
    new_cash_groups = {}
    for file_id in file_ids:
        for statement in parsed[file_id].statements:
            start = _day(statement.attributes['fromDate'], 'statement start')
            end = _day(statement.attributes['toDate'], 'statement end')
            earliest = min(earliest, start)
            statements_from = min(statements_from, start)
            info = statement.section_attributes.get('AccountInformation')
            if (info is not None and tuple(info.get(key, '') for key in ('dateOpened', 'dateClosed', 'currency'))
                    not in earlier_metadata[statement.attributes['accountId']]):
                return None
            for record in statement.ancillary_records:
                # FX on an earlier event can be supplied in a later file.
                attrs = record.attributes
                if record.tag != 'ConversionRate':
                    return None
                fx_date = _day(attrs.get('reportDate'), 'FX')
                if not start <= fx_date <= end:
                    return None
                fx_from = min(fx_from, fx_date)
                only_cash = False
            for record in statement.records:
                attrs = record.attributes
                if _is_rebate(attrs):
                    return None
                if record.kind == 'trade':
                    if (not _plain_equity(attrs) or _stock_identity(attrs) not in known_stock
                            or not all(start <= day <= end for day in _trade_dates(attrs))):
                        return None
                    only_cash = False
                    continue
                if record.kind != 'cash' or (record.account_id, attrs.get('transactionID')) in rebates:
                    return None
                action = record.account_id, attrs.get('actionID')
                if (attrs.get('type') in INCOME_SOURCE_TYPES and action[1] and
                        action not in corporate_actions and attrs.get('assetCategory') == 'STK' and
                        _stock_identity(attrs) in known_stock and not attrs.get('positionActionID')):
                    cash_dates = (_activity_date(record), *(_day(attrs[key], key)
                        for key in ('reportDate', 'settleDate') if attrs.get(key)))
                    # Posting dates alone cannot establish independence. New or
                    # changed legs of an existing broker group reach its first event.
                    earliest = (date.min if _has_correction_reference(attrs)
                                else min(earliest, old_actions.get(action, date.max), *cash_dates))
                    if action not in old_actions:
                        group = (*action, attrs['conid'], attrs.get('currency'))
                        new_cash_groups.setdefault(group, []).append(attrs)
                elif (attrs.get('type') in ('Broker Interest Received', 'Broker Interest Paid')
                      and not (action[1] or attrs.get('conid') or attrs.get('positionActionID'))
                      and attrs.get('assetCategory', '') in ('', 'STK')):
                    # The interest engine scopes ordinary sources by event date.
                    # A source hint of another period retains conservative invalidation.
                    if _possible_cash_correction(attrs):
                        earliest = date.min
                    else:
                        earliest = min(earliest, _activity_date(record), *(
                            _day(attrs[key], key) for key in ('reportDate', 'settleDate') if attrs.get(key)))
                else:
                    return None
    if not all(_new_distribution_group(records) for records in new_cash_groups.values()):
        earliest = date.min
    return AppendEvidence(earliest, statements_from, fx_from, only_cash)


def _copy_publication(result, **binding):
    return ReboundCalculation(**{field.name: getattr(result, field.name) for field in fields(TaxYearCalculation)},
                              **binding)


def rebind_calculation(result, before, after, *, earliest, fx_from=None):
    if not isinstance(result, TaxYearCalculation) or database_binding(result) != before:
        return None
    end = _annual_evidence_end(result)
    if (end is None or earliest <= end
            or (fx_from is not None and fx_from <= result.investment_income.result.evidence_cutoff)):
        return None
    return _copy_publication(result, verified_database_sha256=after, verified_from_sha256=result.database_sha256,
                             option_replay_sha256=getattr(result, 'option_replay_sha256', ''))


def record_option_reuse(result, previous):
    if (result.option_calculation is not None and
            result.option_calculation.replay is previous.option_calculation.replay):
        return _copy_publication(result, option_replay_sha256=getattr(previous, 'option_replay_sha256', '')
                                 or previous.option_calculation.database_sha256)
    return result
