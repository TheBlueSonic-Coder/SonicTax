"""Corroborating Flex cash evidence; never additional cash transactions."""
from collections import defaultdict
from decimal import Decimal, InvalidOperation, localcontext, Context

from cgt_matching.database import _readonly_connection, _verify_files, _day


def read_cash_broker_evidence(database):
    db = _readonly_connection(database)
    try:
        accounts = {r[0] for r in db.execute('SELECT broker_account_id FROM accounts')}
        unused, parsed, hashes = _verify_files(db, accounts)
    finally:
        db.close()
    return parsed, hashes, cash_broker_evidence(parsed)


def cash_broker_evidence(parsed):
    bases, funds = defaultdict(set), defaultdict(list)
    for file_id, document in parsed.items():
        for statement in document.statements:
            account = statement.attributes['accountId']
            info = statement.section_attributes.get('AccountInformation', {})
            if info.get('currency'):
                bases[account].add(info['currency'])
            for record in statement.ancillary_records:
                if record.tag == 'StatementOfFundsLine':
                    a = record.attributes
                    if a.get('transactionID'):
                        funds[account, a['transactionID']].append(
                            (a, '{} {} {}'.format(document.sha256, file_id, record.locator)))
    return bases, funds


def matching_funds(event, evidence):
    unused, funds = evidence
    result = []
    activity = {'Dividends': 'DIV', 'Payment In Lieu Of Dividends': 'PIL',
                'Withholding Tax': 'FRTAX', 'Broker Interest Received': 'CINT',
                'Broker Interest Paid': 'DINT'}.get(event.broker_type)
    for a, provenance in funds.get((event.account_id, event.broker_transaction_id), ()):
        if (a.get('accountId') != event.account_id or not a.get('date') or
                _day(a['date'], 'funds date') != event.event_date or
                a.get('actionID', '') != event.action_id or
                a.get('conid', '') != event.conid):
            continue
        if activity and a.get('activityCode') != activity:
            continue
        if event.report_date is not None and a.get('reportDate') and _day(a['reportDate'], 'funds report date') != event.report_date:
            continue
        result.append((a, provenance))
    return result


def transaction_gbp_rate(event, evidence):
    """Only positive GBP-directed rates with exact corroborating base cash."""
    bases, unused = evidence
    if event.currency == 'GBP' or bases.get(event.account_id) != {'GBP'} or not event.amount:
        return None
    try:
        value = Decimal(dict(event.attributes).get('fxRateToBase', ''))
    except InvalidOperation:
        return None
    if not value.is_finite() or value <= 0:
        return None
    matches = [(a, ref) for a, ref in matching_funds(event, evidence) if a.get('currency') == 'GBP']
    if not matches:
        return None
    try:
        amounts = {Decimal(a['amount']) for a, unused in matches}
    except (InvalidOperation, KeyError):
        return None
    with localcontext(Context(prec=200)):
        if amounts != {event.amount * value}:
            return None
    provenance = ('IBKR transaction fxRateToBase {}; verified {} to GBP; effective cash conversion date {}; '
        'broker report date {}; fallback reason: no exact-date ConversionRate; '
        'exact GBP Statement of Funds corroboration: {}').format(value, event.currency,
        event.event_date, event.report_date or event.event_date, '; '.join(ref for unused, ref in matches))
    return value, provenance


def funding_movement(event, evidence):
    """Only identified funding movements, never fees, income or deductions."""
    if event.broker_type != 'Deposits/Withdrawals' or event.conid or not event.amount:
        return None
    code = 'WITH' if event.amount < 0 else 'DEP'
    rows = matching_funds(event, evidence)
    if not rows or any(a.get('activityCode') != code for a, unused in rows):
        return None
    try:
        same_currency = [(a, ref) for a, ref in rows if a.get('currency') == event.currency]
        if same_currency and {Decimal(a['amount']) for a, unused in same_currency} == {event.amount}:
            return 'IBKR funding movement {} corroborated by {}'.format(code, '; '.join(ref for unused, ref in same_currency))
    except (InvalidOperation, KeyError):
        return None
    rate = transaction_gbp_rate(event, evidence)
    return 'IBKR funding movement {}; {}'.format(code, rate[1]) if rate else None
