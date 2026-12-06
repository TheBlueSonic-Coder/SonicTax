"""Source-linked futures lots and cash disposals. Futures never enter a share pool."""
from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import date, datetime
from decimal import Context, Decimal, localcontext
from hashlib import sha256
import json
from pathlib import Path

from cgt_db.database import uses_prepared_flex_evidence
from .application_confirmations import ShareReviewRequirement, load_share_confirmations
from .application_request import effective_share_confirmations
from .database import _day, _occurrence_context, _readonly_connection, _verify_files, _verify_period_coverage
from .models import Coverage, FxRate, SourceRef
from .preparation import reference_rates, decode_source_attributes
from .sa108_reporting import OTHER_ASSETS, ReportingDisposal
from .source_resolution import application_versions


ZERO = Decimal(0)
COUNT_POLICY = 'Futures disposal transaction (SonicTax policy, one count per evidenced disposal)'
# Only exact, reviewed broker venue aliases are automatic. Other venues can be reviewed.
CAPITAL_VENUES = frozenset({'CME', 'CBOT', 'NYMEX', 'COMEX', 'EUREX', 'EUREXDE'})
FUTURES_ASSETS = frozenset({'FUT', 'FOP'})


@dataclass(frozen=True)
class FuturesContract:
    account: str
    conid: str
    symbol: str
    venue: str
    expiry: date
    currency: str
    multiplier: Decimal

    @property
    def identity(self):
        return f'IBKR:{self.account}:FUT:{self.conid}'


@dataclass(frozen=True)
class FuturesSource:
    ref: SourceRef
    account: str
    kind: str
    attrs: dict


@dataclass(frozen=True)
class FuturesCash:
    currency: str
    day: date
    amount: Decimal
    rate: FxRate
    evidence: tuple = ()
    is_commission: bool = False

    @property
    def gbp(self):
        return self.amount * self.rate.gbp_per_unit


@dataclass(frozen=True)
class FuturesLot:
    contract: FuturesContract
    source: SourceRef
    day: date
    quantity: Decimal
    price: Decimal
    costs: tuple = ()
    settlements: tuple = ()
    links: tuple = ()


@dataclass(frozen=True)
class FuturesEvent:
    contract: FuturesContract
    kind: str
    day: date
    quantity: Decimal
    sources: tuple
    cash: tuple = ()
    cash_date: date | None = None
    evidence: tuple = ()
    disposal_key: str = ''
    exempt: bool = False


@dataclass(frozen=True)
class FuturesResult:
    rows: tuple = ()
    positions: tuple = ()
    events: tuple = ()
    requirements: tuple = ()
    managed_refs: tuple = ()
    file_hashes: tuple = ()
    review_sources: tuple = ()
    cash_sources: tuple = ()
    option_requirements: tuple = ()
    delivery_requirements: tuple = ()
    source_occurrences: tuple = ()

    @property
    def net_gain_gbp(self):
        with localcontext(Context(prec=200)):
            return sum((row.gain_gbp for row in self.rows), ZERO)


def _amount(value, name):
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError(f'Missing or invalid {name}')
    result = Decimal(value)
    if not result.is_finite() or abs(result.adjusted()) > 60:
        raise ValueError(f'Invalid {name}')
    return result


def _contract(source):
    attrs = source.attrs
    conid, symbol = attrs.get('conid'), attrs.get('symbol')
    venue, currency = attrs.get('listingExchange') or attrs.get('exchange'), attrs.get('currency')
    if not all((conid, symbol, venue, currency)):
        raise ValueError('Contract identity, listing venue or currency is missing')
    expiry = _day(attrs.get('expiry'), 'futures expiry')
    multiplier = _amount(attrs.get('multiplier'), 'contract multiplier')
    if multiplier <= ZERO:
        raise ValueError('The contract multiplier must be positive')
    return FuturesContract(source.account, conid, symbol, venue.upper(), expiry, currency, multiplier)


def _timestamp(attrs):
    raw = attrs.get('dateTime', '')
    for layout in ('%d-%b-%y%H:%M:%S', '%d-%b-%y %H:%M:%S', '%Y%m%d;%H%M%S', '%Y-%m-%dT%H:%M:%S'):
        try:
            return datetime.strptime(raw, layout)
        except ValueError:
            continue
    raise ValueError('The chronological execution timestamp is missing or unsupported')


def _trade_date(source):
    return _day(source.attrs.get('tradeDate') or source.attrs.get('reportDate') or source.attrs.get('date'),
                'futures event date')


def _event_timestamp(source):
    if source.kind == 'trade':
        stamp = _timestamp(source.attrs)
        if stamp.date() != _trade_date(source):
            raise ValueError('Execution timestamp and trade date disagree')
        return stamp
    if source.attrs.get('dateTime'):
        raw = source.attrs['dateTime']
        if len(raw) > 10:
            return _timestamp(source.attrs)
    return datetime.combine(_trade_date(source), datetime.max.time())


def _lifecycle_day(source, review):
    if review is not None and source.kind in ('cash', 'corporate_action') and review.kind in (
            'variation', 'cash_expiry', 'delivery'):
        return review.tax_date
    return _trade_date(source)


def _derived_ref(kind, account, identifier, attrs):
    payload = json.dumps(dict(attrs), sort_keys=True, separators=(',', ':')).encode('utf-8')
    return SourceRef(f'futures-{kind}:{account}:{identifier}', sha256(payload).hexdigest())


def _source_label(source):
    return source.attrs.get('symbol') or source.attrs.get('conid') or 'unknown instrument'


def _cash(rates, currency, day, amount, evidence=(), *, is_commission=False):
    if not amount:
        return ()
    rate = FxRate('GBP', day, Decimal(1), 'Sterling', True) if currency == 'GBP' else rates.get((currency, day))
    if rate is None:
        raise ValueError(f'Missing verified {currency or "commission currency"} to GBP rate for {day}')
    return (FuturesCash(currency, day, amount, rate, evidence, is_commission),)


def _split_cash(cash, part, whole):
    if part == whole:
        return cash, ()
    # Leave division residual with the remaining lot so the total is conserved.
    consumed = tuple(replace(row, amount=row.amount * part / whole) for row in cash)
    remaining = tuple(replace(row, amount=row.amount - used.amount) for row, used in zip(cash, consumed))
    return consumed, remaining


def _futures_rates(db, parsed, hashes, method, monthly, rows):
    if method == 'hmrc_monthly':
        from .hmrc_monthly import add_futures_references
        needed = {(currency, _day(attrs.get('tradeDate'), 'futures FX date').strftime('%Y-%m'))
                  for attrs in rows for currency in (attrs.get('currency'), attrs.get('ibCommissionCurrency'))
                  if currency and currency != 'GBP'}
        monthly = add_futures_references(db, monthly, needed)
    return reference_rates(parsed, hashes, method, monthly, rows)


def _commission(source):
    attrs = source.attrs
    amount = _amount(attrs.get('ibCommission'), 'commission')
    if amount > ZERO or any(_amount(attrs.get(key) or '0', key) != ZERO for key in ('taxes', 'tradeTax')):
        raise ValueError('A fee credit or additional execution tax needs reviewed allocation')
    return amount


def _match(source, quantity, opposite, sources, explicit):
    if explicit:
        if len(set(explicit)) != len(explicit):
            raise ValueError('Repeated opening-lot reference')
        found = {lot.source: lot for lot in opposite}
        if any(ref not in found for ref in explicit):
            raise ValueError('Opening-lot evidence does not name current opposite lots')
        ranked = [found[ref] for ref in explicit]
    else:
        original = source.attrs.get('origTradeID') or source.attrs.get('originalTradeID')
        if original:
            ranked = [lot for lot in opposite if sources[lot.source].attrs.get('tradeID') == original]
        elif len(opposite) == 1 or sum(abs(lot.quantity) for lot in opposite) == quantity:
            ranked = opposite
        else:
            # A single full-quantity opening with inverse broker basis is
            # independently distinguishable even when the broker omits its ID.
            cost = source.attrs.get('cost')
            ranked = [lot for lot in opposite if abs(lot.quantity) == quantity and cost and
                      sources[lot.source].attrs.get('cost') and
                      _amount(cost, 'close basis') == -_amount(sources[lot.source].attrs['cost'], 'opening basis')]
            if len(ranked) != 1:
                raise ValueError('Several opening lots are possible. Confirm the exact source links')
    sizes = [abs(lot.quantity) for lot in ranked]
    if not sizes or sum(sizes) < quantity or sum(sizes[:-1]) >= quantity:
        raise ValueError('Opening-lot evidence does not reconcile to the closing quantity')
    return ranked


def _trade(source, contract, lots, rates, sources, review, exempt, cash_evidence):
    attrs = source.attrs
    quantity = _amount(attrs.get('quantity'), 'quantity')
    price = _amount(attrs.get('tradePrice'), 'execution price')
    side = attrs.get('buySell')
    if not quantity or side not in ('BUY', 'SELL') or (quantity > ZERO) != (side == 'BUY'):
        raise ValueError('The broker side and signed quantity do not reconcile')
    if quantity != quantity.to_integral_value():
        raise ValueError('Fractional futures quantities require contract-specific review')
    day = _trade_date(source)
    if day > contract.expiry:
        raise ValueError('Execution is after the recorded expiry')
    flag = attrs.get('openCloseIndicator', '')
    if flag not in ('O', 'C', 'O;C', 'C;O'):
        raise ValueError('Unknown opening or closing indicator')
    opposite = [lot for lot in lots.values() if lot.quantity * quantity < ZERO]
    opposite_quantity = sum((abs(lot.quantity) for lot in opposite), ZERO)
    closing = min(abs(quantity), opposite_quantity) if flag != 'O' else ZERO
    if ((flag == 'O' and opposite_quantity) or (flag == 'C' and closing != abs(quantity)) or
            (flag in ('O;C', 'C;O') and not ZERO < closing < abs(quantity))):
        raise ValueError('Opening history or reversal quantity does not reconcile to the source indicator')
    commission = _commission(source)
    fees = _cash(rates, attrs.get('ibCommissionCurrency', ''), day, commission, is_commission=True)
    close_fees, open_fees = _split_cash(fees, closing, abs(quantity)) if closing else ((), fees)
    events = []
    if closing:
        if review and review.kind in ('match', 'close_cash_verified') and review.tax_date != day:
            raise ValueError('The reviewed close-out date differs from the execution date')
        pending = closing
        gross = ZERO
        settlements = ()
        basis_costs = ()
        refs = {source.ref}
        for lot in _match(source, closing, opposite, sources, review.openings if review else ()):
            part = min(pending, abs(lot.quantity))
            pending -= part
            gross += (price - lot.price) * part.copy_sign(lot.quantity) * contract.multiplier
            costs, remaining_costs = _split_cash(lot.costs, part, abs(lot.quantity))
            paid, remaining_settlements = _split_cash(lot.settlements, part, abs(lot.quantity))
            if lot.day != day and not paid and not (review and review.kind == 'close_cash_verified'):
                raise ValueError('An overnight close needs its settlement history or an evidenced residual-cash review')
            if any(item.currency != contract.currency for item in paid):
                raise ValueError('Variation and close-out require reconciliation in the same original currency')
            settlements += paid
            basis_costs += costs
            refs.update((lot.source, *lot.links))
            remaining = abs(lot.quantity) - part
            if remaining:
                lots[lot.source] = replace(lot, quantity=remaining.copy_sign(lot.quantity), costs=remaining_costs,
                                           settlements=remaining_settlements)
            else:
                del lots[lot.source]
        # FIFO is a reconciliation signal only. An explicit non-FIFO allocation
        # must have independent reviewed cash evidence before overriding it.
        opening_commission = sum((item.amount for item in basis_costs if not item.evidence and
                                  item.currency == contract.currency), ZERO)
        close_commission = sum((item.amount for item in close_fees if item.currency == contract.currency), ZERO)
        fifo = attrs.get('fifoPnlRealized')
        comparable = all(item.currency == contract.currency and not item.evidence for item in basis_costs + close_fees)
        if fifo not in (None, '') and comparable and gross + opening_commission + close_commission != _amount(fifo, 'realised P&L'):
            if not review or review.kind != 'close_cash_verified':
                raise ValueError('Reconstructed futures result differs from broker realised P&L')
        residual = gross - sum((item.amount for item in settlements), ZERO)
        if review and review.kind == 'close_cash_verified':
            approved = _review_cash(review, cash_evidence, contract)
            if approved != residual:
                raise ValueError('Reviewed close-out cash does not reconcile to the price and prior settlements')
        key = attrs.get('ibOrderID') or source.ref.canonical_id
        events.append(FuturesEvent(contract, 'close', day, closing, tuple(sorted(refs)),
            _cash(rates, contract.currency, day, residual) + basis_costs + close_fees,
            cash_date=review.cash_date if review and review.kind == 'close_cash_verified' else None,
            evidence=review.evidence if review else (),
            disposal_key=f'{contract.identity}:{day}:{side}:close:{key}', exempt=exempt))
    opened = abs(quantity) - closing
    if opened:
        costs, links = open_fees, ()
        if review and review.kind == 'option_link':
            options = [sources[ref] for ref in review.openings]
            if not options or any(option.account != source.account or option.attrs.get('assetCategory') != 'FOP'
                    or option.attrs.get('underlyingConid') != contract.conid for option in options):
                raise ValueError('The option evidence does not identify this futures contract and account')
            if len({option.attrs.get('conid') for option in options}) != 1:
                raise ValueError('A single option contract must support the futures opening')
            exercise = [option for option in options if option.attrs.get('transactionType') == 'BookTrade'
                        and set(option.attrs.get('notes', '').split(';')).intersection(('A', 'Ex'))]
            premiums = [option for option in options if option.attrs.get('openCloseIndicator') == 'O']
            if (len(exercise) != 1 or not premiums or len(options) != 1 + len(premiums)
                    or _trade_date(exercise[0]) != day or review.tax_date != day
                    or abs(sum((_amount(option.attrs.get('quantity'), 'option opening quantity')
                                for option in premiums), ZERO)) != opened
                    or abs(_amount(exercise[0].attrs.get('quantity'), 'exercised option quantity')) != opened):
                raise ValueError('Evidence must link option openings and an actual exercise or assignment to the futures quantity')
            premium_quantity = sum((_amount(option.attrs.get('quantity'), 'option opening quantity')
                                    for option in premiums), ZERO)
            exercise_quantity = _amount(exercise[0].attrs.get('quantity'), 'exercised option quantity')
            option_type = exercise[0].attrs.get('putCall')
            if (option_type not in ('C', 'P') or any(option.attrs.get('putCall') != option_type for option in premiums)
                    or exercise_quantity != -premium_quantity
                    or (quantity > ZERO) != ((premium_quantity > ZERO) == (option_type == 'C'))
                    or any(_trade_date(option) != review.cash_date for option in premiums)
                    or any(_amount(option.attrs.get('quantity'), 'option opening quantity') * premium_quantity <= ZERO
                           for option in premiums)):
                raise ValueError('Option side or dated premium evidence does not reconcile to the resulting futures lot')
            if any(cash_evidence[ref][1].get('conid') != options[0].attrs.get('conid') for ref in review.evidence):
                raise ValueError('Premium evidence must belong to the linked option contract')
            option_amount = _review_cash(review, cash_evidence, contract, allow_other_conid=True)
            opening_amount = sum((_amount(option.attrs.get('proceeds'), 'option premium') + _commission(option)
                                  for option in premiums), ZERO)
            if option_amount != opening_amount or any(option.attrs.get('ibCommissionCurrency') not in ('', contract.currency)
                                                       for option in premiums):
                raise ValueError('Option premium and fees do not reconcile to the reviewed statement cash')
            costs += _cash(rates, contract.currency, review.cash_date, option_amount, review.evidence)
            links = tuple(option.ref for option in options)
        lots[source.ref] = FuturesLot(contract, source.ref, day, opened.copy_sign(quantity), price, costs, links=links)
        events.append(FuturesEvent(contract, 'open', day, opened, (source.ref, *links), open_fees, exempt=exempt))
    return tuple(events)


def _review_cash(review, cash_evidence, contract, *, allow_other_conid=False):
    rows = [cash_evidence[ref] for ref in review.evidence]
    if not rows or any(account != contract.account or attrs.get('currency') != contract.currency or
            (not allow_other_conid and attrs.get('conid') != contract.conid) or
            _day(attrs.get('date'), 'cash date') != review.cash_date for account, attrs in rows):
        raise ValueError('Reviewed cash evidence must identify the same account, contract, currency and date')
    values = {}
    for _, attrs in rows:
        identifier = attrs.get('transactionID')
        if not identifier:
            raise ValueError('The reviewed cash row lacks a stable broker identifier')
        value = _amount(attrs.get('amount'), 'cash amount')
        if identifier in values and values[identifier] != value:
            raise ValueError('Conflicting versions of the reviewed cash transaction')
        values[identifier] = value
    return sum(values.values(), ZERO)


def _settle(source, contract, lots, rates, review, cash_evidence, exempt, sources):
    if review is None or review.kind not in ('variation', 'cash_expiry', 'delivery', 'collateral'):
        raise ValueError('Confirm whether this event is collateral, settlement, expiry or delivery')
    event = FuturesEvent(contract, review.kind, review.tax_date, ZERO, (source.ref,),
                         cash_date=review.cash_date, evidence=review.evidence, exempt=exempt)
    if review.kind == 'collateral':
        return event
    lot_refs = tuple(ref for ref in review.openings if ref in lots)
    linked_assets = tuple(ref for ref in review.openings if ref not in lots)
    if not lot_refs or (linked_assets and review.kind != 'delivery'):
        raise ValueError('Identify the exact open lots affected by the reviewed event')
    selected = [lots[ref] for ref in lot_refs]
    if review.tax_date < max(lot.day for lot in selected):
        raise ValueError('The settlement predates an affected opening lot')
    if review.tax_date > contract.expiry or (review.kind == 'cash_expiry' and review.tax_date != contract.expiry):
        raise ValueError('The date does not reconcile to the contract settlement window')
    quantity = sum(abs(lot.quantity) for lot in selected)
    refs = tuple(sorted({source.ref, *review.openings, *(ref for lot in selected for ref in lot.links)}))
    event = replace(event, quantity=quantity, sources=refs)
    if review.kind == 'delivery':
        if len(linked_assets) != 1:
            raise ValueError('Physical delivery needs one exact downstream asset execution')
        asset = sources[linked_assets[0]]
        signed = sum((lot.quantity for lot in selected), ZERO)
        units = signed * contract.multiplier
        if (asset.kind != 'trade' or asset.account != source.account or asset.attrs.get('assetCategory') != 'STK'
                or source.attrs.get('underlyingConid') != asset.attrs.get('conid') or _trade_date(asset) != review.tax_date
                or asset.attrs.get('currency') != contract.currency or _amount(asset.attrs.get('quantity'), 'delivered units') != units
                or any(lot.costs or lot.settlements for lot in selected)):
            raise ValueError('Delivery identity, units or costs need reconciled downstream asset treatment')
        price = sum((lot.price * lot.quantity * contract.multiplier for lot in selected), ZERO)
        if abs(_amount(asset.attrs.get('tradeMoney'), 'delivery consideration')) != abs(price):
            raise ValueError('Delivered asset consideration does not reconcile to the futures lots')
        for lot in selected:
            del lots[lot.source]
        return replace(event, sources=tuple(sorted({*event.sources, asset.ref})))
    payment = _review_cash(review, cash_evidence, contract)
    cash = _cash(rates, contract.currency, review.tax_date, payment, review.evidence)
    event = replace(event, cash=cash,
                    disposal_key=f'{contract.identity}:{review.kind}:{source.ref.canonical_id}')
    if review.kind == 'variation':
        if len({(lot.day, lot.price, lot.quantity > ZERO) for lot in selected}) > 1:
            raise ValueError('Variation covering different opening bases needs separately evidenced lot amounts')
        outstanding = quantity
        for lot in selected:
            allocated, cash = _split_cash(cash, abs(lot.quantity), outstanding)
            outstanding -= abs(lot.quantity)
            lots[lot.source] = replace(lot, settlements=lot.settlements + allocated, links=(*lot.links, source.ref))
    else:
        event = replace(event, cash=event.cash + tuple(cost for lot in selected for cost in lot.costs))
        for lot in selected:
            del lots[lot.source]
    return event


def _standalone_option(db, source, review, sources, cash_evidence, parsed, hashes, method, monthly, duplicate_claims):
    contract = _contract(source)
    attrs = source.attrs
    if source.ref in duplicate_claims or contract.venue not in CAPITAL_VENUES:
        raise ValueError('The option venue or its settlement evidence requires review')
    if review.tax_date != _trade_date(source) or not review.openings:
        raise ValueError('The reviewed option disposal needs its exact lifecycle date and opening lots')
    opening = [sources[ref] for ref in review.openings]
    if any(row.account != source.account or row.attrs.get('assetCategory') != 'FOP'
           or _contract(row) != contract or _trade_date(row) > review.tax_date
           or row.attrs.get('openCloseIndicator') != 'O' for row in opening):
        raise ValueError('The option opening sources do not identify a coherent contract lifecycle')
    quantities = [_amount(row.attrs.get('quantity'), 'option opening quantity') for row in opening]
    quantity = sum(quantities, ZERO)
    if not quantity or any(part * quantity <= ZERO for part in quantities):
        raise ValueError('The option closing event must resolve positions on a single side')
    if quantity != -_amount(attrs.get('quantity'), 'option closing quantity'):
        raise ValueError('The option opening and closing quantities differ')
    if source.kind == 'trade' and attrs.get('openCloseIndicator') != 'C':
        raise ValueError('The selected broker trade is not a closing execution')
    rates = _futures_rates(db, parsed, hashes, method, monthly, [row.attrs for row in (*opening, source)] +
        [dict(currency=contract.currency, tradeDate=review.tax_date.strftime('%d-%b-%y'))])
    if not review.evidence and attrs.get('transactionType') == 'BookTrade' and 'Ep' in attrs.get('notes', '').split(';'):
        if _amount(attrs.get('proceeds'), 'expiry proceeds') or _commission(source):
            raise ValueError('A nonzero option expiry needs linked settlement cash')
        payment = ZERO
    else:
        payment = _review_cash(review, cash_evidence, contract)
    if source.kind == 'trade':
        consideration = _amount(attrs.get('proceeds'), 'option proceeds')
        commission = _commission(source)
        if attrs.get('ibCommissionCurrency') not in ('', contract.currency) or payment != consideration + commission:
            raise ValueError('Closing option cash and execution do not reconcile')
        cash = (_cash(rates, contract.currency, review.tax_date, consideration, review.evidence) +
                _cash(rates, contract.currency, review.tax_date, commission, review.evidence, is_commission=True))
    else:
        cash = _cash(rates, contract.currency, review.tax_date, payment, review.evidence)
    for row in opening:
        paid = _amount(row.attrs.get('proceeds'), 'option premium')
        if not paid or paid * quantity >= ZERO:
            raise ValueError('The option premium sign and position do not reconcile')
        cash += _cash(rates, contract.currency, _trade_date(row), paid)
        cash += _cash(rates, row.attrs.get('ibCommissionCurrency'), _trade_date(row), _commission(row),
                      is_commission=True)
    day = review.tax_date
    if quantity < ZERO:
        grant_days = {_trade_date(row) for row in opening}
        if len(grant_days) != 1 or not (date(day.year if (day.month, day.day) >= (4, 6) else day.year - 1, 4, 6)
                                        <= min(grant_days) <= day):
            raise ValueError('The written option needs separate grant-year reporting and adjustment evidence')
        day = next(iter(grant_days))
    return FuturesEvent(contract, 'option_cash', day, abs(quantity),
                        (source.ref, *review.openings), cash, review.cash_date, review.evidence,
                        f'IBKR:{source.account}:FOP:{contract.conid}:{source.ref.canonical_id}')


def _disposals(events, year):
    groups = defaultdict(list)
    for event in events:
        if event.disposal_key and not event.exempt:
            groups[event.disposal_key].append(event)
    facts = []
    for key, group in groups.items():
        first = group[0]
        if any(event.day != first.day or event.kind != first.kind for event in group):
            raise ValueError('A futures disposal identifier spans different tax events')
        proceeds = sum((max(item.gbp, ZERO) for event in group for item in event.cash), ZERO)
        costs = sum((max(-item.gbp, ZERO) for event in group for item in event.cash), ZERO)
        refs = tuple(sorted({ref for event in group for ref in event.sources}))
        quantity = sum((event.quantity for event in group), ZERO)
        asset_kind = 'futures_option' if first.kind == 'option_cash' else 'future'
        facts.append(ReportingDisposal(key, year, first.day, asset_kind, first.contract.identity,
            first.kind, OTHER_ASSETS, key, quantity, proceeds, costs, ZERO, costs, proceeds - costs,
            (), refs, COUNT_POLICY, ('Evidenced futures obligation',)))
    return tuple(facts)


def _funds_index(parsed):
    linked, rows = defaultdict(dict), {}
    for document in parsed.values():
        for statement in document.statements:
            for row in statement.ancillary_records:
                if row.tag != 'StatementOfFundsLine':
                    continue
                account, attrs = statement.attributes['accountId'], row.attributes
                if attrs.get('accountId') != account or attrs.get('assetCategory') not in FUTURES_ASSETS:
                    continue
                ref = f'{document.sha256}:{row.locator}'
                rows[ref] = account, attrs
                trade_id = attrs.get('tradeID')
                if trade_id and attrs.get('activityCode') in ('BUY', 'SELL'):
                    identity = (attrs.get('transactionID'), attrs.get('currency'), attrs.get('levelOfDetail'))
                    versions = linked[account, trade_id].setdefault(identity, {})
                    versions.setdefault(tuple(sorted(attrs.items())), []).append(ref)
    return linked, rows


def _ancillary_sources(db, cash_evidence, taxable):
    from cgt_db.security_transfers import transfers

    sources = {}
    for account, attrs in cash_evidence.values():
        identifier = attrs.get('transactionID')
        if (account in taxable and identifier and attrs.get('activityCode') not in ('BUY', 'SELL')
                and attrs.get('assetCategory') == 'FUT'):
            ref = _derived_ref('cash', account, identifier, attrs)
            sources[ref] = FuturesSource(ref, account, 'cash', dict(attrs))
    for item in transfers(db):
        account = item.identity[1]
        if account in taxable and item.attributes.get('assetCategory') == 'FUT':
            ref = _derived_ref('transfer', account, item.identity[2], item.attributes)
            sources[ref] = FuturesSource(ref, account, 'transfer', dict(item.attributes))
    by_id = defaultdict(list)
    for ref in sources:
        by_id[ref.canonical_id].append(ref)
    conflicts = {ref for refs in by_id.values() if len(refs) > 1 for ref in refs}
    return sources, conflicts


def _transfer(source, reviews, sources, lots_by_account, contracts):
    review = reviews.get(source.ref)
    attrs = source.attrs
    if not review or review.kind != 'transfer' or attrs.get('direction') != 'OUT':
        raise ValueError('A futures transfer requires exact reciprocal same-owner confirmation')
    target, = (sources[ref] for ref in review.openings if sources[ref].kind == 'transfer')
    origin = lots_by_account[source.account]
    destination = lots_by_account[target.account]
    moved = [origin[ref] for ref in review.openings if ref != target.ref]
    outgoing = _amount(attrs.get('quantity'), 'outgoing transfer quantity')
    incoming = _amount(target.attrs.get('quantity'), 'incoming transfer quantity')
    if (not moved or abs(outgoing) != abs(incoming) or incoming != -outgoing or
            sum((lot.quantity for lot in moved), ZERO) != incoming or
            target.attrs.get('direction') != 'IN' or source.account == target.account or
            attrs.get('type') != 'INTERNAL' or target.attrs.get('type') != 'INTERNAL' or
            attrs.get('conid') != target.attrs.get('conid') or attrs.get('account') != target.account or
            target.attrs.get('account') != source.account or _trade_date(source) != _trade_date(target)):
        raise ValueError('Both internal transfer legs, direction and selected lot quantities must reconcile')
    contract = contracts.get(target.account) or replace(contracts[source.account], account=target.account)
    if replace(contract, account=source.account) != contracts[source.account]:
        raise ValueError('The incoming and outgoing futures contract terms differ')
    contracts[target.account] = contract
    refs = tuple(sorted({source.ref, target.ref, *(lot.source for lot in moved)}))
    for lot in moved:
        destination[lot.source] = replace(lot, contract=contract, links=(*lot.links, source.ref, target.ref))
        del origin[lot.source]
    return target.ref, FuturesEvent(contract, 'transfer', _trade_date(source), abs(incoming), refs)


def _reconcile_intraday(trades, events, linked):
    by_day = defaultdict(list)
    for row in trades:
        by_day[_trade_date(row)].append(row)
    for day, fills in by_day.items():
        ledger = [linked.get((row.account, row.attrs.get('tradeID')), {}) for row in fills]
        if not any(ledger) or any(row.attrs.get('mtmPnl') in ('', None) for row in fills):
            continue
        day_events = [event for event in events if event.day == day]
        if not day_events or any(event.kind not in ('open', 'close') or event.evidence for event in day_events):
            continue
        if sum((_amount(row.attrs['quantity'], 'quantity') for row in fills), ZERO):
            continue
        if not all(ledger):
            raise ValueError(f'Incomplete linked Statement of Funds evidence for {day}')
        executed = sum((_amount(row.attrs['mtmPnl'], 'execution MTM') for row in fills), ZERO)
        fees = sum((_commission(row) for row in fills), ZERO)
        actual = sum((entry.amount for event in day_events if event.kind == 'close'
                      for entry in event.cash if entry.currency == event.contract.currency), ZERO)
        if all(row.attrs.get('ibCommissionCurrency') == row.attrs.get('currency') for row in fills) and (
                actual != executed + fees):
            raise ValueError(f'Reconstructed intraday contract result does not reconcile to cash on {day}')
        for source, entries in zip(fills, ledger):
            for versions in entries.values():
                if len(versions) != 1:
                    raise ValueError(f'Conflicting Statement of Funds evidence for {day}')
                attrs = dict(next(iter(versions)))
                currency = attrs.get('currency')
                if currency == source.attrs.get('currency'):
                    fx = Decimal(1)
                elif currency == 'GBP' and attrs.get('levelOfDetail') == 'BaseCurrency':
                    fx = _amount(source.attrs.get('fxRateToBase'), 'broker account FX')
                else:
                    raise ValueError(f'Unsupported Statement of Funds currency on {day}')
                if source.attrs['ibCommissionCurrency'] != source.attrs['currency']:
                    raise ValueError(f'Mixed-currency commission needs cash reconciliation on {day}')
                expected = (_amount(source.attrs['mtmPnl'], 'execution MTM') + _commission(source)) * fx
                if expected != _amount(attrs.get('amount'), 'Statement of Funds amount'):
                    raise ValueError(f'Statement of Funds cash does not reconcile on {day}')


def _position_snapshots(parsed, taxable_accounts, end):
    evidence = defaultdict(list)
    for document in parsed.values():
        for statement in document.statements:
            account = statement.attributes['accountId']
            if account not in taxable_accounts:
                continue
            for row in statement.ancillary_records:
                attrs = row.attributes
                if row.tag != 'OpenPosition' or attrs.get('assetCategory') != 'FUT':
                    continue
                label = attrs.get('levelOfDetail', '')
                if label not in ('', 'SUMMARY'):
                    continue
                day = _day(attrs.get('reportDate') or statement.attributes['toDate'], 'futures snapshot date')
                if day <= end:
                    evidence[account, attrs.get('conid')].append((day, attrs, document.sha256, row.locator))
    return evidence


def calculate_futures(directory, year, method, *, period_end=None):
    from .futures_reviews import load_futures_reviews
    from .hmrc_monthly import reference_profile

    directory = Path(directory)
    start, end = date(year, 4, 6), date(year + 1, 4, 5)
    end = min(end, period_end) if period_end else end
    with localcontext(Context(prec=200)), closing(_readonly_connection(directory / 'application.sqlite')) as db:
        return _prepare(db, directory, year, start, end, method, load_futures_reviews, reference_profile)


def _prepare(db, directory, year, start, end, method, load_reviews, reference_profile):
    found = db.execute("SELECT 1 FROM source_versions WHERE json_extract(attributes_json, '$.assetCategory') IN ('FUT','FOP') LIMIT 1").fetchone()
    if not found:
        if uses_prepared_flex_evidence(db):
            found = db.execute("SELECT 1 FROM flex_supporting_rows WHERE "
                               "json_extract(attributes_json, '$.assetCategory')='FUT' LIMIT 1").fetchone()
        else:
            found = db.execute('SELECT 1 FROM imported_files WHERE instr(xml, ?) > 0 LIMIT 1',
                               ('assetCategory="FUT"',)).fetchone()
        if not found:
            return FuturesResult()
    profile = load_share_confirmations(db)
    if profile is None or not profile.all_accounts_included or not profile.uk_resident_confirmed:
        return FuturesResult(requirements=(ShareReviewRequirement('futures_scope', 'Confirm taxable account ownership and UK residence for futures.'),))
    profile = effective_share_confirmations(db, profile)
    accounts = {account for account, in db.execute('SELECT broker_account_id FROM accounts')}
    periods, parsed, hashes = _verify_files(db, accounts)
    (selected, _), conflicts = application_versions(db, profile, omit_pending=True)
    inventory = {tid: (account, kind) for tid, account, kind in db.execute('SELECT t.id, a.broker_account_id, t.kind '
        'FROM broker_transactions t JOIN accounts a ON a.id=t.account_id')}
    sources = {}
    for tid, (vid, raw, _) in selected.items():
        account, kind = inventory[tid]
        if account in profile.taxable_accounts:
            ref = SourceRef(str(tid), str(vid))
            sources[ref] = FuturesSource(ref, account, kind, decode_source_attributes(raw))
    reviews = load_reviews(directory)
    linked, cash_evidence = _funds_index(parsed)
    ancillary, ancillary_conflicts = _ancillary_sources(db, cash_evidence, profile.taxable_accounts)
    sources.update(ancillary)
    requirements, grouped, managed = [], defaultdict(list), set()
    option_sources, option_requirements, delivery_requirements = [], [], []
    blocked = set()
    for tid, versions in conflicts.items():
        account, _ = inventory[tid]
        if account not in profile.taxable_accounts:
            continue
        futures = [(vid, attrs) for vid, _, attrs in versions if attrs.get('assetCategory') in FUTURES_ASSETS]
        refs = []
        for vid, attrs in futures:
            day_raw = attrs.get('tradeDate') or attrs.get('reportDate')
            if day_raw and _day(day_raw, 'conflicting futures source date') > end:
                continue
            refs.append(SourceRef(str(tid), str(vid)))
            blocked.add((account, attrs.get('conid')))
        if refs:
            requirements.append(ShareReviewRequirement('futures_source_version',
                'IBKR statements disagree on this futures transaction.', account, tuple(refs)))
    cash_claims = defaultdict(set)
    for review in reviews.values():
        if review.source in sources and review.kind != 'collateral':
            for key in review.evidence:
                if key in cash_evidence:
                    account, attrs = cash_evidence[key]
                    cash_claims[account, attrs.get('transactionID'), attrs.get('currency')].add(review.source)
    duplicate_claims = {ref for refs in cash_claims.values() if len(refs) > 1 for ref in refs}
    option_claims = defaultdict(set)
    for review in reviews.values():
        if review.kind in ('option_link', 'option_cash') and review.source in sources:
            for ref in review.openings:
                option_claims[ref].add(review.source)
    duplicate_claims.update(ref for refs in option_claims.values() if len(refs) > 1 for ref in refs)
    for row in ancillary.values():
        if row.ref in ancillary_conflicts:
            blocked.add((row.account, row.attrs.get('conid')))
            requirements.append(ShareReviewRequirement('futures_source', 'Conflicting futures cash or transfer evidence.', row.account, (row.ref,)))
    # Connected transfer accounts replay together, while other exchanges,
    # contracts and unrelated accounts remain independently calculable.
    connections = {}
    for review in reviews.values():
        origin = sources.get(review.source)
        if review.kind != 'transfer' or origin is None or origin.kind != 'transfer':
            continue
        for ref in review.openings:
            target = sources.get(ref)
            if target is None or target.kind != 'transfer' or origin.attrs.get('conid') != target.attrs.get('conid'):
                continue
            left = origin.account, origin.attrs.get('conid')
            right = target.account, target.attrs.get('conid')
            group = connections.get(left, {left}) | connections.get(right, {right})
            for key in group:
                connections[key] = group
    for source in sources.values():
        category = source.attrs.get('assetCategory')
        if category not in FUTURES_ASSETS:
            continue
        try:
            day = _lifecycle_day(source, reviews.get(source.ref))
        except ValueError:
            requirements.append(ShareReviewRequirement('futures_source', 'Futures event lacks a verified broker date.', source.account, (source.ref,)))
            continue
        if day > end:
            continue
        if category == 'FOP':
            option_sources.append(source)
            managed.add(source.ref)
            continue
        if source.kind == 'cash':
            identity = source.account, source.attrs.get('transactionID'), source.attrs.get('currency')
            if cash_claims.get(identity, set()) - {source.ref}:
                continue  # Alternate representation of a reviewed transaction.
        managed.add(source.ref)
        key = source.account, source.attrs.get('conid')
        group = tuple(sorted(connections.get(key, {key})))
        grouped[group].append(source)
    all_events, positions = [], []
    monthly = reference_profile(db, profile).monthly_fx_rates if method == 'hmrc_monthly' else {}
    position_evidence = _position_snapshots(parsed, set(profile.taxable_accounts), end)
    replayed = {key for group in grouped for key in group} | blocked
    snapshot_occurrences = []
    for key in sorted(position_evidence.keys() - replayed, key=str):
        account, conid = key
        for day, attrs, digest, locator in position_evidence[key]:
            try:
                if not _amount(attrs.get('position') or attrs.get('quantity'), 'open futures quantity'):
                    continue
            except (ValueError, ArithmeticError):
                pass
            ref = _derived_ref('position', account, f'{digest}:{locator}', attrs)
            snapshot_occurrences.append((ref, ((account, locator, digest),)))
            requirements.append(ShareReviewRequirement('futures_opening',
                f'Futures {attrs.get("symbol") or conid}: the position snapshot on {day} needs opening history.',
                account, (ref,)))
    for group, entries in grouped.items():
        if blocked.intersection(group):
            continue
        source = entries[0]
        try:
            trade_rows = [row for row in entries if row.kind == 'trade']
            first_trade = next(iter(trade_rows), source)
            contract = _contract(first_trade)
            entries.sort(key=lambda row: (_lifecycle_day(row, reviews.get(row.ref)), _event_timestamp(row).time(),
                                          row.attrs.get('direction') == 'IN', row.ref))
            stamp_groups = defaultdict(list)
            for row in trade_rows:
                stamp_groups[row.account, _event_timestamp(row)].append(row.attrs)
            for fills in stamp_groups.values():
                signatures = {(row.get('ibOrderID'), row.get('buySell'), row.get('openCloseIndicator')) for row in fills}
                if len(fills) > 1 and (len(signatures) != 1 or not fills[0].get('ibOrderID') or
                                      fills[0].get('openCloseIndicator') not in ('O', 'C')):
                    raise ValueError('Futures events share a timestamp without an evidenced execution order')
            _verify_period_coverage(periods, tuple(account for account, _ in group), Coverage(
                min(profile.history_start, _lifecycle_day(entries[0], reviews.get(entries[0].ref))),
                max(*(max(_trade_date(row), _lifecycle_day(row, reviews.get(row.ref))) for row in entries),
                    min(end, contract.expiry)), True, True))
            approvals = [reviews[row.ref] for row in entries if row.ref in reviews]
            exempt = any(review.kind == 'exempt' for review in approvals)
            if contract.venue not in CAPITAL_VENUES and not any(r.kind in ('capital', 'exempt') for r in approvals):
                raise ValueError('Confirm the venue and applicable UK tax treatment')
            required_rates = [row.attrs for row in entries if row.kind == 'trade']
            fx_days = {review.tax_date for review in approvals if review.kind in ('variation', 'cash_expiry')}
            fx_days.update(review.cash_date for review in approvals if review.kind == 'option_link')
            required_rates.extend(dict(currency=contract.currency, tradeDate=day.strftime('%d-%b-%y')) for day in fx_days)
            rates = _futures_rates(db, parsed, hashes, method, monthly, required_rates)
            lots_by_account, events = defaultdict(dict), []
            snapshots = defaultdict(set)
            for key in group:
                for day, attrs, _, _ in position_evidence.get(key, ()):
                    snapshots[day, key[0]].add(_amount(attrs.get('position') or attrs.get('quantity'), 'open futures quantity'))
            pending_snapshots = iter(sorted(snapshots))
            snapshot = next(pending_snapshots, None)

            def verify_snapshots(through, *, inclusive):
                nonlocal snapshot
                while snapshot and (snapshot[0] < through or inclusive and snapshot[0] == through):
                    day, account = snapshot
                    declared = snapshots[snapshot]
                    actual = sum((lot.quantity for lot in lots_by_account[account].values()), ZERO)
                    if declared != {actual}:
                        raise ValueError(f'Futures opening history or position snapshot does not reconcile on {day}')
                    snapshot = next(pending_snapshots, None)

            contracts = {row.account: _contract(row) for row in reversed(trade_rows)}
            contracts.setdefault(first_trade.account, contract)
            transferred = set()
            for source in entries:
                verify_snapshots(_lifecycle_day(source, reviews.get(source.ref)), inclusive=False)
                review = reviews.get(source.ref)
                if source.ref in duplicate_claims:
                    raise ValueError('A cash evidence row is reused by two futures events')
                if source.ref in transferred:
                    continue
                if source.kind == 'transfer':
                    received, event = _transfer(source, reviews, sources, lots_by_account, contracts)
                    transferred.add(received)
                    events.append(event)
                    continue
                account_contract = contracts[source.account]
                lots = lots_by_account[source.account]
                if source.kind == 'trade':
                    if _contract(source) != account_contract:
                        raise ValueError('The futures contract terms changed across source records')
                    events.extend(_trade(source, account_contract, lots, rates, sources, review, exempt, cash_evidence))
                else:
                    events.append(_settle(source, account_contract, lots, rates, review, cash_evidence, exempt, sources))
            verify_snapshots(end, inclusive=True)
            for account, _ in group:
                _reconcile_intraday([row for row in trade_rows if row.account == account],
                                    [event for event in events if event.contract.account == account], linked)
            outstanding = [lot for lots in lots_by_account.values() for lot in lots.values()]
            if outstanding and contract.expiry <= end:
                raise ValueError('An expired position has no reconciled final settlement or delivery')
            positions.extend(outstanding)
            for event in events:
                evidence = tuple(dict.fromkeys((*event.evidence,
                    *(ref for source_ref in event.sources if source_ref in sources
                      for versions in linked.get((event.contract.account, sources[source_ref].attrs.get('tradeID')), {}).values()
                      for occurrences in versions.values() for ref in occurrences))))
                if event.day <= end:
                    all_events.append(replace(event, evidence=evidence))
        except (ValueError, ArithmeticError, KeyError, TypeError) as error:
            refs = tuple(row.ref for row in entries)
            issue = ShareReviewRequirement('futures_evidence', f'Futures {_source_label(source)}: {error}', source.account, refs)
            requirements.append(issue)
            if any(row.kind == 'corporate_action' or row.ref in reviews and reviews[row.ref].kind == 'delivery'
                   for row in entries):
                delivery_requirements.append(ShareReviewRequirement('futures_delivery', issue.message, issue.account_id, refs))
    used_options = {ref for event in all_events if event.kind == 'open' for ref in event.sources[1:]}
    covered_options = set(used_options)
    option_events = []
    for source in option_sources:
        review = reviews.get(source.ref)
        if source.ref in covered_options or not review or review.kind != 'option_cash' or not start <= review.tax_date <= end:
            continue
        try:
            option_events.append(_standalone_option(db, source, review, sources, cash_evidence, parsed, hashes,
                                                    method, monthly, duplicate_claims))
            covered_options.update((source.ref, *review.openings))
        except (ValueError, ArithmeticError, KeyError, TypeError) as error:
            option_requirements.append(ShareReviewRequirement('futures_option', str(error), source.account, (source.ref,)))
    all_events.extend(option_events)
    for source in option_sources:
        if source.ref not in covered_options and start <= _trade_date(source):
            option_requirements.append(ShareReviewRequirement('futures_option',
                'Review the futures option close, lapse, cash exercise or delivery to an opening lot.', source.account, (source.ref,)))
    events = tuple(event for event in all_events if start <= event.day <= end)
    rows = _disposals(events, year)
    review_sources = tuple(source for source in sources.values() if source.attrs.get('assetCategory') in FUTURES_ASSETS)
    needed = {source.ref for source in review_sources}
    needed.update(ref for event in events for ref in event.sources)
    occurrences = tuple((ref, tuple(items)) for (tid, vid), items in _occurrence_context(db).items()
                        if (ref := SourceRef(str(tid), str(vid))) in needed)
    return FuturesResult(rows, tuple(positions), events, tuple(dict.fromkeys(requirements + option_requirements)),
        tuple(sorted(managed)), hashes, review_sources, tuple(cash_evidence.items()),
        tuple(dict.fromkeys(option_requirements)), tuple(delivery_requirements), occurrences + tuple(snapshot_occurrences))
