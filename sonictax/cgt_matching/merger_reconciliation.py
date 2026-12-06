"""Read-only merger consideration evidence over verified selected IBKR sources.

Current Flex imports retain cash rows but do not establish query cash-type scope
or final settlement. Exact shares alone therefore cannot certify no cash.
"""
import re
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal, InvalidOperation, localcontext, Context
from fractions import Fraction

from .preparation import decode_source_attributes
from .database import _timestamp_day, _day, _verify_files
from .models import SourceRef


@dataclass(frozen=True)
class MergerReconciliation:
    status: str
    reasons: tuple
    surrendered: tuple = ()
    received: tuple = ()
    ratio: tuple | None = None
    expected_quantity: Decimal | None = None
    shares_agree: bool = False
    cash_records: tuple = ()
    ancillary_cash: tuple = ()
    statement_periods: tuple = ()
    coverage_through: object = None
    coverage_complete: bool = False
    save_blockers: tuple = ()

    @property
    def automatically_confirmed(self):
        return self.status == 'Reconciled'


def _number(a, field):
    value = Decimal(a[field])
    if not value.is_finite():
        raise ValueError('Merger quantities and cash fields must be finite')
    return value


def _covered(intervals, start, end):
    cursor = start
    for left, right in sorted(intervals):
        if right < cursor:
            continue
        if left > cursor:
            return False
        cursor = max(cursor, right + timedelta(days=1))
        if cursor > end:
            return True
    return False


def reconcile_merger(db, profile, ref):
    """No ticker/date proximity links, new decisions, tax treatment or calculation."""
    from .source_resolution import application_versions
    selected, unused = application_versions(db, profile)
    kinds = dict(db.execute('SELECT id,kind FROM broker_transactions'))
    chosen = selected.get(int(ref.canonical_id))
    if not chosen or str(chosen[0]) != ref.version_id:
        raise ValueError('The selected merger source version is stale or unresolved')
    original = decode_source_attributes(chosen[1])
    if kinds[int(ref.canonical_id)] != 'corporate_action' or original.get('type') != 'TC' or not original.get('actionID'):
        raise ValueError('This source is not an identified share merger')
    day = _timestamp_day(original['dateTime'], 'merger')
    account, action = original.get('accountId'), original['actionID']
    if account not in profile.taxable_accounts:
        raise ValueError('Merger account is outside the confirmed taxable scope')
    raw = [(SourceRef(str(t), str(v)), kinds[t], decode_source_attributes(a)) for t, (v, a, unused) in selected.items()]
    legs = [(r, a) for r, kind, a in raw if kind == 'corporate_action' and a.get('type') == 'TC'
        and a.get('actionID') == action and a.get('accountId') == account
        and _timestamp_day(a['dateTime'], 'merger') == day]
    old, new, reasons, blockers = [], [], [], []
    try:
        for r, a in legs:
            q = _number(a, 'quantity')
            (old if q < 0 else new if q > 0 else []).append((r, a))
        if any(a.get('assetCategory') != 'STK' for r, a in legs):
            return MergerReconciliation('Unsupported', ('Non-share or unusual merger deliverables are not supported.',), tuple(old), tuple(new))
        if len(new) > 1 or len(old) > 1 or len(legs) > 2:
            return MergerReconciliation('Unsupported', ('Multiple surrendered or replacement share legs are not supported by the existing cost-transfer calculation.',), tuple(old), tuple(new))
        if len(old) != 1 or len(new) != 1:
            return MergerReconciliation('Needs evidence', ('Import the missing surrendered or received share leg for this account, action and date.',), tuple(old), tuple(new))
        if not old[0][1].get('conid') or not new[0][1].get('conid') or old[0][1]['conid'] == new[0][1]['conid']:
            return MergerReconciliation('Needs evidence', ('Distinct original and replacement security identities are missing.',), tuple(old), tuple(new), save_blockers=('Resolve original and replacement security identities before saving.',))
        ratios = {tuple(map(int, m)) for r, a in legs for text in {a.get('description', ''), a.get('actionDescription', '')}
            for m in re.findall(r'\b(\d+)\s+FOR\s+(\d+)\b', text.upper())}
        ratio = next(iter(ratios)) if len(ratios) == 1 and all(n > 0 and d > 0 for n, d in ratios) else None
        if len(ratios) > 1 or any(n <= 0 or d <= 0 for n, d in ratios):
            blockers.append('Broker exchange ratios conflict or are invalid; resolve the source terms before saving.')
        if ratio is None:
            reasons.append('Supply the documented exchange ratio; broker terms are missing, conflicting or invalid.')
        expected, agree = None, False
        if ratio:
            exact = Fraction(_number(old[0][1], 'quantity').copy_negate()) * Fraction(*ratio)
            denominator = exact.denominator
            for factor in (2, 5):
                while denominator % factor == 0:
                    denominator //= factor
            if denominator == 1:
                with localcontext(Context(prec=max(200, len(str(abs(exact.numerator))) + len(str(exact.denominator)) + 10))):
                    expected = Decimal(exact.numerator) / Decimal(exact.denominator)
            agree = exact == Fraction(_number(new[0][1], 'quantity'))
            if not agree:
                reasons.append('Received shares do not equal the documented entitlement; fractional settlement or a quantity correction needs evidence.')
        explicit_cash = any(_number(a, f) != 0 for r, a in legs for f in ('amount', 'proceeds'))
    except (KeyError, InvalidOperation) as error:
        return MergerReconciliation('Needs evidence', ('Merger quantities or cash amount/proceeds fields are missing or invalid.',), tuple(old), tuple(new), save_blockers=('Import valid merger quantities and cash amount/proceeds fields before saving.',))
    # value is a broker market-value field, not cash consideration.
    conids = {a['conid'] for r, a in legs}
    txn_ids = {a['transactionID'] for r, a in legs}
    cash = tuple((r, a) for r, kind, a in raw if kind == 'cash' and a.get('accountId') == account
        and (a.get('actionID') == action and a.get('conid') in conids or
             a.get('relatedTransactionID') in txn_ids and (not a.get('conid') or a.get('conid') in conids)))
    ambiguous = [(r, a) for r, kind, a in raw if kind == 'cash' and a.get('accountId') == account
        and a.get('actionID') == action and not a.get('conid') and a.get('relatedTransactionID') not in txn_ids]
    if ambiguous:
        blockers.append('Resolve cash records with an action identifier but no security identity before saving this merger.')
        reasons.append('Cash shares this action identifier but lacks a security identity; establish its merger linkage before saving.')
    # Verify every stored occurrence and use original ancillary rows as evidence only.
    accounts = {a for a, in db.execute('SELECT broker_account_id FROM accounts')}
    periods, parsed, unused = _verify_files(db, accounts)
    ancillary = []
    for file_id, document in parsed.items():
        for statement in document.statements:
            if statement.attributes['accountId'] != account:
                continue
            for record in statement.ancillary_records:
                a = dict(record.attributes)
                if record.tag == 'StatementOfFundsLine' and (a.get('actionID') == action or a.get('relatedTransactionID') in txn_ids):
                    ancillary.append((file_id, record.locator, a))
    dates = [day]
    settled = True
    for r, a in legs:
        if a.get('reportDate'):
            dates.append(_day(a['reportDate'], 'merger report date'))
        if a.get('settleDate'):
            dates.append(_day(a['settleDate'], 'merger settlement date'))
        else:
            settled = False
    for r, a in cash:
        for field in ('reportDate', 'settleDate'):
            if a.get(field):
                dates.append(_day(a[field], 'merger cash ' + field))
    through = max(dates)
    covered = _covered(periods.get(account, ()), day, through)
    if not covered:
        reasons.append('Import continuous statements for this merger account from {} through {}.'.format(day, through))
    if not settled:
        reasons.append('Supply final settlement evidence: the merger share legs have no settlement date.')
    if ancillary and not cash:
        reasons.append('Related Statement-of-Funds evidence has no linked CashTransaction; it is retained evidence, not an imported cash posting.')
    if explicit_cash or any(_number(a, 'amount') != 0 for r, a in cash):
        status = 'Unsupported'
        reasons.insert(0, 'Cash consideration or cash in lieu is present. This merger editor cannot calculate mixed share/cash or fractional disposals.')
    else:
        status = 'Needs evidence'
        # REQUIRED_SECTIONS/counts establish faithful ingestion of the export, not
        # whether the Flex query included every cash type or final settlement.
        reasons.append('Confirm the final share-only settlement from broker evidence. Flex statement dates and CashTransactions rows do not establish the query cash-type scope or a final no-cash outcome.')
    return MergerReconciliation(status, tuple(reasons), tuple(old), tuple(new), ratio, expected, agree,
        cash, tuple(ancillary), tuple(sorted(periods.get(account, ()))), through, covered, tuple(blockers))
