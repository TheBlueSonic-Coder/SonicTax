"""Bounded UK treatment of reconciled, source-bound ordinary rights."""
from datetime import timedelta
from decimal import Context, Decimal, localcontext
from fractions import Fraction

from .database import _day, _decimal, _gbp_amount, _timestamp_day, _verify_files
from .engine import RightsPoolMovement
from .models import PoolKey
from .preparation import reference_rates


def broker_day(leg):
    day = leg.attrs.get('tradeDate') or leg.attrs.get('dateTime') or leg.attrs.get('reportDate')
    return _day(day, 'rights event') if day and len(day) == 9 else _timestamp_day(day, 'rights event')


def _zero(leg):
    return all(leg.attrs.get(key) not in (None, '') and Decimal(leg.attrs[key]) == 0
               for key in ('amount', 'proceeds', 'value'))


def _groups(sales):
    groups = {}
    for leg in sales:
        a = leg.attrs
        order = a.get('ibOrderID') or a.get('orderID')
        if len(sales) > 1 and not order:
            raise ValueError('Identify which rights sale fills belong to the same order.')
        groups.setdefault((order, broker_day(leg)), []).append(leg)
    if len({order for order, _ in groups}) != len(groups):
        raise ValueError('A rights sale order spans trading dates. Confirm the event boundaries.')
    return groups


def prepare_rights(db, profile, event, method, cutoff, *, verified_terms=None):
    """Return exact pool inputs and an audit note when all treatment gates pass."""
    with localcontext(Context(prec=200)):
        return _prepare_rights(db, profile, event, method, cutoff, verified_terms)


def _prepare_rights(db, profile, event, method, cutoff, verified_terms):
    if any(leg.role == 'warrant' for leg in event.legs):
        raise ValueError('Shares and warrants were delivered. UK treatment and cost allocation remain pending.')
    terms = profile.rights_terms.get(event.allocation.ref)
    if not terms or terms['refs'] != tuple(sorted(event.refs)):
        terms = verified_terms
    if not terms or terms['refs'] != tuple(sorted(event.refs)):
        raise ValueError('Issuer terms and allowable cost of the original allocation are unverified.')
    if terms['part_disposal']:
        raise ValueError('Investor requested part-disposal treatment. Calculation remains pending.')
    if event.issues:
        raise ValueError(' '.join(event.issues))
    allocation = event.allocation
    if allocation.attrs.get('subCategory') != 'RIGHT' or not terms['ordinary'] or not _zero(allocation):
        raise ValueError('The ordinary nil-paid allocation and absence of attributable cost are unverified.')
    parent = {(profile.pool_mappings.get(conid, ('IBKR:conid:' + conid, 'ordinary')))
              for conid in event.parent_conids}
    if len(parent) != 1:
        raise ValueError('Identify the single parent share pool from the broker and issuer evidence.')
    key = PoolKey(profile.owner_id, profile.capacity, *next(iter(parent)))
    by_role = {role: [leg for leg in event.legs if leg.role == role]
               for role in ('sale', 'lapse', 'exercise', 'delivery', 'warrant', 'cash')}
    sale, lapse, exercise, delivery, cash = (by_role[role] for role in
                                             ('sale', 'lapse', 'exercise', 'delivery', 'cash'))
    if any(not _zero(leg) for leg in lapse):
        raise ValueError('The rights removal includes unverified cash amounts.')
    if lapse and (not terms['expiry'] or not broker_day(allocation) <= terms['expiry']
                  <= min(broker_day(leg) for leg in lapse)):
        raise ValueError('Confirm the issuer expiry separately from the broker removal.')
    if bool(exercise) != bool(delivery) or any(leg.attrs.get('conid') not in event.parent_conids
                                              for leg in delivery):
        raise ValueError('Reconcile exercise with delivery of the same share class.')
    if not sale and not exercise and not cash:
        # The application coverage checks still run for every retained pool.
        last_posting = max(broker_day(leg) for leg in lapse)
        _require_event_coverage(db, event, max(last_posting, terms.get('payment_through', last_posting)))
        return (), 'Verified nil-paid entitlement lapsed without payment or attributable allowable cost. ' + terms['evidence']

    _require_event_coverage(db, event, max(broker_day(leg) for leg in event.legs))
    sale_groups = _groups(sale)
    cash_debits = [leg for leg in cash if _decimal(leg.attrs, 'amount', signed=True) < 0]
    cash_credits = [leg for leg in cash if leg not in cash_debits]
    if bool(exercise) != bool(cash_debits):
        raise ValueError('Reconcile the subscription payment to the exercise and delivery.')
    if any(leg.attrs.get('type') not in ('Rights Subscription', 'Subscribe Rights') for leg in cash_debits):
        raise ValueError('Verify which cash debit paid the rights subscription.')
    if sale and cash_credits:
        # Without a settlement type and exact reference, an apparent duplicate
        # may be a separate issuer payment.
        if any(leg.attrs.get('type') != 'Trade Settlement' for leg in cash_credits):
            raise ValueError('Separate the sale settlement from any additional issuer payout.')
    if not sale and any(leg.attrs.get('type') not in ('Payment In Lieu of Rights', 'Rights Proceeds')
                        for leg in cash_credits):
        raise ValueError('Verify the gross issuer rights distribution and its date.')

    _, documents, hashes = _verify_files(db, set(profile.taxable_accounts))
    rates = reference_rates(documents, hashes, method, profile.monthly_fx_rates, tuple(
        dict(leg.attrs, tradeDate=broker_day(leg).strftime('%d-%b-%y')) for leg in sale + cash))
    audit = []
    movements = []

    def gbp(leg, field, currency_field='currency'):
        amount = _decimal(leg.attrs, field)
        converted = _gbp_amount(amount, leg.attrs.get(currency_field), broker_day(leg), leg.ref,
                                field, rates, set(), audit)
        return converted.quantize(Decimal('1e-18'))

    refs = tuple(sorted(event.refs))
    for (_, day), fills in sale_groups.items():
        amount = sum((gbp(leg, 'tradeMoney') for leg in fills), Decimal(0))
        for leg in fills:
            if _decimal(leg.attrs, 'ibCommission', required=False):
                gbp(leg, 'ibCommission', 'ibCommissionCurrency')
        movements.append(_reduction(key, day, refs, amount, terms))
    if sale and cash_credits:
        if (len(sale_groups) != 1 or len({leg.attrs.get('currency') for leg in sale + cash_credits}) != 1
                or any(leg.attrs.get('ibCommissionCurrency') not in (None, '', leg.attrs.get('currency')) for leg in sale)
                or sum((_decimal(leg.attrs, 'tradeMoney') + _decimal(leg.attrs, 'ibCommission',
                        signed=True, required=False) for leg in sale), Decimal(0))
                != sum((_decimal(leg.attrs, 'amount', signed=True) for leg in cash_credits), Decimal(0))):
            raise ValueError('The cash settlement does not reconcile to sell fills and commissions.')
    if not sale and cash_credits:
        if len(cash_credits) != 1:
            raise ValueError('Identify the gross amount for each issuer distribution.')
        leg, = cash_credits
        movements.append(_reduction(key, broker_day(leg), refs, gbp(leg, 'amount'), terms))
    if exercise:
        day = terms['effective']
        new, old = terms['ratio']
        delivered = sum((_decimal(leg.attrs, 'quantity', signed=True) for leg in delivery), Decimal(0))
        if (not day or not min(broker_day(leg) for leg in exercise) <= day <= max(broker_day(leg) for leg in delivery)
                or min(new, old) <= 0 or Fraction(delivered) != Fraction(event.exercised) * Fraction(new, old)
                or len(cash_debits) != 1 or any(not _zero(leg) for leg in exercise + delivery)):
            raise ValueError('Reconcile the subscription ratio, terms, effective date and payment.')
        cost = gbp(cash_debits[0], 'amount')
        movements.append(RightsPoolMovement(key, day, refs, delivered, cost, terms['evidence']))
    if any(movement.day > cutoff for movement in movements):
        raise ValueError('Rights treatment requires an effective date within the calculation period.')
    conversion = '; '.join(f'{item.currency} {item.source_amount} × {item.gbp_per_unit} GBP'
                           for item in audit)
    note = terms['evidence'] + ('. FX: ' + conversion if conversion else '')
    return tuple(movements), note


def _reduction(key, day, refs, amount, terms):
    if amount <= 0:
        raise ValueError('Verify positive gross rights proceeds.')
    test = 'GBP 3,000 test'
    if amount > 3000:
        value = terms['valuation'] if terms['valuation_date'] == day else None
        if not value:
            raise ValueError(f'Enter the GBP market value of the holding immediately before the event on {day}.')
        if amount * 20 > value:
            raise ValueError('Gross rights proceeds exceed 5% of the evidenced holding value. Part disposal remains pending.')
        test = '5% market value test'
    return RightsPoolMovement(key, day, refs, Decimal(0), -amount, test + '. ' + terms['evidence'])


def _require_event_coverage(db, event, end):
    """Check continuous statement coverage from allocation through the last posting."""
    from .database import _verify_files
    account = event.allocation.attrs.get('accountId')
    start = broker_day(event.allocation)
    report_dates = [_day(leg.attrs['reportDate'], 'rights report date')
                    for leg in event.legs if leg.attrs.get('reportDate')]
    end = max([end, *report_dates])
    periods = []
    accounts = {row[0] for row in db.execute('SELECT broker_account_id FROM accounts')}
    _, documents, _ = _verify_files(db, accounts)
    for document in documents.values():
        for statement in document.statements:
            if (statement.attributes.get('accountId') == account
                    and all(name in statement.section_attributes for name in ('Trades', 'CashTransactions', 'CorporateActions'))):
                periods.append((_day(statement.attributes.get('fromDate'), 'statement start'),
                                _day(statement.attributes.get('toDate'), 'statement end')))
    needed = start
    for left, right in sorted(periods):
        if left > needed:
            break
        if right >= end:
            return
        if right >= needed:
            needed = right + timedelta(days=1)
    raise ValueError('Import a statement covering the rights lifecycle and cash, trades and corporate actions.')
