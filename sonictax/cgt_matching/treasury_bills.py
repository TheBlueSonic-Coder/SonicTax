"""Evidence-bound USD Treasury bill redemptions for the application."""
import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Context, Decimal, Inexact, localcontext
from urllib.parse import urlsplit

from .database import (_day, _decimal, _timestamp_day,
                       _verify_files, _verify_period_coverage)
from .models import Coverage, FxRate, SourceRef
from .preparation import reference_rates, decode_source_attributes


ZERO = Decimal(0)


def bill_identity(attrs):
    """The common identifiers on BILL executions, actions and transfers."""
    cusip, conid = attrs.get('cusip', ''), attrs.get('conid', '')
    if (attrs.get('assetCategory') == 'BILL' and attrs.get('currency') == 'USD'
            and re.fullmatch(r'[A-Z0-9]{9}', cusip)
            and re.fullmatch(r'[0-9]+', conid) and int(conid)
            and (not attrs.get('isin') or re.fullmatch(r'US' + cusip + r'[0-9]', attrs['isin']))):
        return conid, cusip
    return None


@dataclass(frozen=True)
class TreasuryBillReview:
    purchase: SourceRef
    redemption: SourceRef
    cusip: str
    issue_date: date
    maturity_date: date
    price_per_100: Decimal
    auction_source: str
    acquisition_date: date
    entitlement_evidence: str
    reviewed: bool


@dataclass(frozen=True)
class TreasuryBillAcquisition:
    acquisition_date: date
    rate: FxRate
    cost_gbp: Decimal
    difference_gbp: Decimal
    taxable_profit_gbp: Decimal


@dataclass(frozen=True)
class TreasuryBillRedemption:
    review: TreasuryBillReview | None
    purchase: SourceRef
    redemption: SourceRef
    cusip: str
    account: str
    face_usd: Decimal
    acquisition_usd: Decimal
    redemption_usd: Decimal
    commission: Decimal
    commission_currency: str
    trade_date: date
    settlement_date: date | None
    broker_action_date: date
    broker_report_date: date
    issue_date: date
    maturity_date: date
    price_per_100: Decimal
    auction_source: str
    redemption_rate: FxRate
    redemption_gbp: Decimal
    taxable_profit_gbp: Decimal
    acquisition_scenarios: tuple[TreasuryBillAcquisition, ...]
    offering_source: str = ''
    settlement_evidence: tuple[str, ...] = ()

    @property
    def source_refs(self):
        return self.purchase, self.redemption

    @property
    def acquisition_gbp(self):
        return self.acquisition_scenarios[0].cost_gbp if self.review else None

    @property
    def acquisition_rate(self):
        return self.acquisition_scenarios[0].rate if self.review else None

    @property
    def difference_gbp(self):
        return self.acquisition_scenarios[0].difference_gbp if self.review else None

    @property
    def qualification(self):
        if self.review is None:
            return (f'Treasury bill {self.cusip}: The acquisition date remains unresolved. '
                    'The trade and settlement dates give the same reportable taxable profit. '
                    'No investor action is required.')
        return ''


@dataclass(frozen=True)
class TreasuryBillCandidate:
    account: str
    cusip: str
    purchase: SourceRef
    redemption: SourceRef
    trade_date: date
    settlement_date: date | None
    broker_action_date: date
    broker_report_date: date
    saved_review: TreasuryBillReview | None


def validate_review(review, year):
    if (review.reviewed is not True or not re.fullmatch(r'[A-Z0-9]{9}', review.cusip)
            or not all(isinstance(ref, SourceRef) for ref in (review.purchase, review.redemption))
            or review.purchase == review.redemption
            or type(review.acquisition_date) is not date
            or not isinstance(review.entitlement_evidence, str)):
        raise ValueError('Provide confirmed purchase entitlement and original Treasury auction terms for this tax year.')
    _validate_terms(review.issue_date, review.maturity_date, review.price_per_100, review.auction_source, year,
                    review.cusip)
    if not review.issue_date <= review.acquisition_date < review.maturity_date:
        raise ValueError('Provide confirmed purchase entitlement and original Treasury auction terms for this tax year.')


def _validate_terms(issue, maturity, price, source, year, cusip):
    if (type(issue) is not date or type(maturity) is not date
            or not isinstance(price, Decimal) or not price.is_finite() or not ZERO < price <= 100
            or not 0 < (maturity - issue).days <= 366
            or not date(year, 4, 6) <= maturity <= date(year + 1, 4, 5)):
        raise ValueError('Provide confirmed purchase entitlement and original Treasury auction terms for this tax year.')
    from .treasury_catalogue import fiscal_data_source

    if fiscal_data_source(source, cusip, issue):
        return
    link = urlsplit(source)
    if (link.scheme != 'https' or link.netloc not in ('www.treasurydirect.gov', 'treasurydirect.gov')
            or not link.path.startswith('/instit/annceresult/press/preanre/') or not link.path.endswith('.pdf')):
        raise ValueError('Provide the original TreasuryDirect auction results PDF link.')


def _event_date(kind, attrs):
    if kind == 'trade':
        return _day(attrs.get('tradeDate', ''), 'Treasury bill trade date')
    return _day(attrs.get('reportDate', ''), 'Treasury bill report date')


def _related_transfer(transfer, attrs):
    keys = ('conid', 'cusip', 'isin')
    return (any(transfer.get(key) == attrs.get(key) for key in keys if attrs.get(key))
            or (transfer.get('assetCategory') == 'BILL' and not any(transfer.get(key) for key in keys)))


def _full_redemption_amounts(purchase, maturity):
    if purchase.get('currency') != 'USD' or maturity.get('currency') != 'USD':
        raise ValueError('The purchase and redemption must both be in USD.')
    face = _decimal(purchase, 'quantity', signed=True)
    paid = _decimal(purchase, 'tradeMoney', signed=True).copy_abs()
    received = _decimal(maturity, 'proceeds', signed=True)
    if (purchase.get('multiplier') != '1' or maturity.get('multiplier') != '1'
            or face <= ZERO or paid <= ZERO or _decimal(purchase, 'proceeds', signed=True) != paid.copy_negate()
            or _decimal(maturity, 'quantity', signed=True) != face.copy_negate() or received != face):
        raise ValueError('Purchase cost, delivered face quantity and full redemption at par must reconcile.')
    return face, paid, received


def _redemption_dates_match(candidate, maturity_date):
    return (maturity_date == candidate.broker_report_date
            and 0 <= (maturity_date - candidate.broker_action_date).days <= 1)


def _redemption_result(candidate, dates, terms, purchase, maturity, periods, parsed, hashes, *,
                       offering_source='', settlement_evidence=()):
    issue_day, maturity_day, price, auction_source = terms
    # The Flex action can be booked on the preceding day.
    if not _redemption_dates_match(candidate, maturity_day):
        raise ValueError('The contractual maturity and broker action/report dates do not reconcile.')
    months = (maturity_day.year - issue_day.year) * 12 + maturity_day.month - issue_day.month
    months += maturity_day.day > issue_day.day
    discount = Decimal(100) - price
    # ITTOIA 2005 s430(2) counts each remaining part-month as a twelfth.
    if discount * 12 <= Decimal('0.5') * months:
        raise ValueError('Original issue does not clearly pass the DDS discount test. Review tranche or other treatment.')
    _verify_period_coverage(periods, (candidate.account,),
                            Coverage(issue_day, maturity_day, True, True))
    face, paid, received = _full_redemption_amounts(purchase, maturity)
    commission = _decimal(purchase, 'ibCommission', signed=True)
    currency = purchase.get('ibCommissionCurrency', '')
    if commission and not currency:
        raise ValueError('The purchase commission currency is missing.')
    rates = reference_rates(parsed, hashes, 'ibkr_trade_date', {},
                            ({'currency': 'USD', 'tradeDate': day.strftime('%d-%b-%y')}
                             for day in (*dates, maturity_day)))
    if any(('USD', day) not in rates for day in (*dates, maturity_day)):
        raise ValueError('A dated USD to GBP spot rate is missing for acquisition or redemption.')
    redeem_rate = rates['USD', maturity_day]
    scenarios = []
    with localcontext(Context(prec=200)) as calculation:
        proceeds = received * redeem_rate.gbp_per_unit
        for day in dates:
            rate = rates['USD', day]
            cost = paid * rate.gbp_per_unit
            delta = proceeds - cost
            scenarios.append(TreasuryBillAcquisition(day, rate, cost, delta, max(ZERO, delta)))
        if candidate.saved_review is None and calculation.flags[Inexact]:
            raise ValueError('The taxable profits cannot be compared exactly at the supported calculation precision.')
    # DDS contributes only taxable profit to the return. Costs and losses are calculation evidence.
    profits = {scenario.taxable_profit_gbp for scenario in scenarios}
    if len(profits) != 1:
        raise ValueError('The trade and settlement dates give different taxable profits. Confirm the acquisition date.')
    return TreasuryBillRedemption(candidate.saved_review, candidate.purchase, candidate.redemption,
        candidate.cusip, candidate.account, face, paid, received, commission, currency,
        candidate.trade_date, candidate.settlement_date, candidate.broker_action_date,
        candidate.broker_report_date, issue_day, maturity_day, price, auction_source, redeem_rate,
        proceeds, profits.pop(), tuple(scenarios), offering_source, settlement_evidence)


def _settlement_evidence(candidate, buy, parsed):
    """Require an unflagged secondary-market execution with corroborated next-weekday settlement."""
    from cgt_db.cash_broker_evidence import cash_broker_evidence

    trade, settlement = candidate.trade_date, candidate.settlement_date
    if (buy.get('transactionType') != 'ExchTrade' or not buy.get('tradeID')
            or any(buy.get(key) for key in ('notes', 'positionActionID', 'deliveryType', 'origTradeDate',
                                            'relatedTradeDate'))
            or any(buy.get(key) not in (None, '', '0') for key in ('origTradeID', 'origTransactionID'))
            or trade.weekday() >= 5
            or _timestamp_day(buy.get('dateTime', ''), 'execution date') != trade
            or settlement != trade + timedelta(days=3 if trade.weekday() == 4 else 1)
            or (buy.get('settleDate') and _day(buy['settleDate'], 'settlement date') != settlement)):
        return ()
    _, funds = cash_broker_evidence(parsed)
    rows = funds.get((candidate.account, buy['transactionID']), ())
    if any(a.get('accountId') != candidate.account or a.get('activityCode') != 'BUY'
           or a.get('tradeID') != buy['tradeID'] or a.get('conid') != buy['conid']
           or a.get('assetCategory') != 'BILL' or a.get('cusip') != candidate.cusip
           or a.get('actionID') or _day(a.get('date', ''), 'funds trade date') != trade
           or _day(a.get('settleDate', ''), 'funds settlement date') != settlement
           for a, _ in rows):
        return ()
    return tuple(ref for _, ref in rows)


def prepare_treasury_bills(db, profile, year, cutoff, reviews, *, historical_closed_refs=None, auction_inputs=None):
    """Prepare the year's DDS results, or collect broker-proven earlier closures."""
    from .application_confirmations import ShareReviewRequirement, TransferReviewRequirement
    from cgt_db.security_transfers import transfers
    from treasury_bill_evidence import local_treasury_auction

    historical_only = historical_closed_refs is not None
    auction_resources = {}
    start, end = date(year, 4, 6), min(cutoff, date(year + 1, 4, 5))
    rows = db.execute("""
        WITH bill_contracts AS (
            SELECT DISTINCT t.account_id,json_extract(v.attributes_json,'$.conid') AS conid
            FROM broker_transactions t JOIN source_versions v ON v.transaction_id=t.id
            WHERE json_extract(v.attributes_json,'$.assetCategory')='BILL'
               OR json_extract(v.attributes_json,'$.type')='TM'
        )
        SELECT a.broker_account_id,t.kind,t.id,v.id,v.attributes_json
        FROM broker_transactions t JOIN accounts a ON a.id=t.account_id
        JOIN source_versions v ON v.transaction_id=t.id
        WHERE t.kind IN ('trade','corporate_action') AND t.id IN (
            SELECT b.transaction_id FROM source_versions b
            JOIN broker_transactions tx ON tx.id=b.transaction_id
            WHERE json_extract(b.attributes_json,'$.assetCategory')='BILL'
               OR json_extract(b.attributes_json,'$.type')='TM'
               OR EXISTS (SELECT 1 FROM bill_contracts c WHERE c.account_id=tx.account_id
                   AND c.conid<>'' AND c.conid=json_extract(b.attributes_json,'$.conid'))
        )
        ORDER BY t.id,v.id
    """)
    by_transaction = defaultdict(list)
    cusips_by_contract = defaultdict(set)
    for account, kind, tid, vid, payload in rows:
        if account in profile.taxable_accounts:
            attrs = decode_source_attributes(payload)
            by_transaction[tid].append((account, kind, SourceRef(str(tid), str(vid)), attrs))
            if attrs.get('cusip') and attrs.get('conid'):
                cusips_by_contract[account, attrs['conid']].add(attrs['cusip'])
    groups = defaultdict(list)
    for tid, versions in by_transaction.items():
        bill = next((r for r in versions if r[3].get('assetCategory') == 'BILL' or r[3].get('type') == 'TM'), versions[0])
        account, kind, ref, attrs = bill
        if len(versions) > 1:
            choice = profile.version_selections.get(tid)
            if (choice and tuple(sorted(int(r[2].version_id) for r in versions)) ==
                    choice.acknowledged_version_ids and choice.reason.strip()):
                chosen = next((r for r in versions if int(r[2].version_id) == choice.version_id), None)
                if chosen is not None and all(
                        r[3].get(key) == chosen[3].get(key) for r in versions for key in ('conid', 'cusip', 'isin')
                ):
                    bill = chosen
                    versions = [bill]
        linked_cusips = cusips_by_contract[account, attrs.get('conid')]
        identities = linked_cusips | {r[3]['cusip'] for r in versions if r[3].get('cusip')}
        # An incompatible identity must be visible in every affected group.
        for identity in sorted(identities or {attrs.get('conid') or str(tid)}):
            groups[account, identity].append((bill, versions))
    facts, candidates, issues = [], [], []
    by_pair = {(r.purchase, r.redemption): r for r in reviews}
    saved_source_ids = {ref.canonical_id for pair in by_pair for ref in pair}
    issue_terms = defaultdict(set)
    for review in reviews:
        issue_terms[review.cusip].add((review.issue_date, review.maturity_date, review.price_per_100))
    periods = parsed = hashes = None
    custody = tuple(row for row in transfers(db)
                    if row.identity[1] in profile.taxable_accounts)
    linked_tokens = set()
    for (account, identity), items in groups.items():
        included = []
        malformed = False
        for (unused, kind, ref, attrs), versions in items:
            try:
                day = _event_date(kind, attrs)
                possible_dates = tuple(_event_date(kind, row[3]) for row in versions)
            except ValueError:
                malformed = True
                day = end
                possible_dates = (day,)
            if min(possible_dates) <= end:
                included.append((kind, ref, attrs, day, versions))
            if len(versions) > 1 and any(start <= value <= end for value in possible_dates):
                malformed = True
        disposals = [row for row in included if row[0] == 'corporate_action' or row[2].get('buySell') != 'BUY']
        if historical_only:
            if malformed or len(disposals) != 1 or disposals[0][3] >= start:
                continue
        elif not malformed and not any(start <= row[3] <= end for row in disposals):
            continue
        refs = tuple(sorted({r[2] for _, _, _, _, versions in included for r in versions}))
        related = tuple(row.token for row in custody if row.identity[1] == account
                        and any(_related_transfer(row.attributes, item[2]) for item in included))
        linked_tokens.update(related)
        try:
            trades = [row for row in included if row[0] == 'trade' and row[2].get('buySell') == 'BUY']
            if malformed or any(len(row[4]) != 1 for row in included):
                raise ValueError('Confirm the current broker versions and dates for this Treasury bill.')
            if len(trades) != 1 or len(disposals) != 1 or disposals[0][2].get('type') != 'TM':
                raise ValueError('Only one purchase held to a single full redemption is supported.')
            _, purchase_ref, buy, trade_date, _ = trades[0]
            _, maturity_ref, maturity, report_date, _ = disposals[0]
            if (buy.get('levelOfDetail') != 'EXECUTION' or maturity.get('levelOfDetail') != 'DETAIL'
                    or not re.fullmatch(r'[A-Z0-9]{9}', str(identity)) or maturity.get('cusip') != identity
                    or buy.get('cusip') != identity or not buy.get('conid')
                    or buy['conid'] != maturity.get('conid')
                    or any(a.get('assetCategory') != 'BILL' for a in (buy, maturity))
                    or buy.get('isin') != maturity.get('isin')
                    or not re.fullmatch(r'US' + identity + r'[0-9]', buy.get('isin', ''))
                    or len(cusips_by_contract[account, buy['conid']]) != 1):
                raise ValueError('The purchase and maturity need matching US CUSIP, ISIN and broker contract evidence.')
            settlement = _day(buy['settleDateTarget'], 'settlement date') if buy.get('settleDateTarget') else None
            action_day = _timestamp_day(maturity.get('dateTime', ''), 'Treasury bill action date')
            review = by_pair.get((purchase_ref, maturity_ref))
            candidate = TreasuryBillCandidate(account, identity, purchase_ref, maturity_ref, trade_date,
                                               settlement, action_day, report_date, review)
            if historical_only:
                if related or trade_date >= report_date or not _redemption_dates_match(candidate, report_date):
                    continue
                _full_redemption_amounts(buy, maturity)
                if periods is None:
                    accounts = {r[0] for r in db.execute('SELECT broker_account_id FROM accounts')}
                    periods, parsed, hashes = _verify_files(db, accounts)
                _verify_period_coverage(periods, (account,), Coverage(trade_date, report_date, True, True))
                historical_closed_refs.update((purchase_ref, maturity_ref))
                continue
            candidates.append(candidate)
            if related:
                raise ValueError('A related broker transfer requires separate Treasury bill review.')
            if review is not None:
                if review.cusip != identity:
                    raise ValueError('The reviewed auction CUSIP differs from the broker records.')
                validate_review(review, year)
                if len(issue_terms[identity]) != 1:
                    raise ValueError('The saved original auction terms conflict for this CUSIP.')
                if review.acquisition_date not in (trade_date, settlement):
                    raise ValueError('The confirmed entitlement date must match the recorded trade or settlement date.')
            elif saved_source_ids.intersection(ref.canonical_id for ref in (purchase_ref, maturity_ref)):
                raise ValueError('The broker sources for a saved Treasury bill review changed. Check the current evidence.')
            if periods is None:
                accounts = {r[0] for r in db.execute('SELECT broker_account_id FROM accounts')}
                periods, parsed, hashes = _verify_files(db, accounts)
            if review is not None:
                terms = (review.issue_date, review.maturity_date, review.price_per_100, review.auction_source)
                fact = _redemption_result(candidate, (review.acquisition_date,), terms,
                                          buy, maturity, periods, parsed, hashes)
            else:
                evidence = _settlement_evidence(candidate, buy, parsed)
                if not evidence:
                    raise ValueError('Confirm the original auction terms and purchase entitlement date.')
                auction, auction_issue = local_treasury_auction(
                    candidate, input_hashes=auction_inputs, resources=auction_resources)
                if auction_issue:
                    raise ValueError(auction_issue)
                issue_day, maturity_day = date.fromisoformat(auction.issue_date), date.fromisoformat(auction.maturity_date)
                terms = (issue_day, maturity_day, Decimal(auction.price_per_100), auction.result_url)
                _validate_terms(*terms, year, candidate.cusip)
                if issue_terms[identity] and issue_terms[identity] != {terms[:3]}:
                    raise ValueError('The saved original auction terms conflict with the verified terms for this CUSIP.')
                if not issue_day < trade_date < settlement < maturity_day:
                    raise ValueError('Confirm the purchase entitlement date for this Treasury bill.')
                fact = _redemption_result(candidate, (trade_date, settlement), terms,
                                          buy, maturity, periods, parsed, hashes,
                                          offering_source=auction.offering_url, settlement_evidence=evidence)
            facts.append(fact)
        except (ValueError, ArithmeticError, KeyError) as error:
            if historical_only:
                continue
            args = ('treasury_bill_dds', f'Treasury bill {identity}: {error}', account, refs)
            issues.append(TransferReviewRequirement(*args, transfer_tokens=related)
                          if related else ShareReviewRequirement(*args))
    if historical_only:
        return (), (), ()
    for row in custody:
        attrs = row.attributes
        if (attrs.get('assetCategory') == 'BILL' and row.token not in linked_tokens
                and start <= _day(attrs['date'], 'transfer') <= end):
            identity = attrs.get('cusip') or attrs.get('conid') or row.identity[2]
            issues.append(TransferReviewRequirement('treasury_bill_dds',
                f'Treasury bill {identity}: Broker transfer on {attrs["date"]} requires separate '
                'Treasury bill review. Acquisition cost and disposal treatment are unresolved.',
                row.identity[1], transfer_tokens=(row.token,)))
    return tuple(facts), tuple(candidates), tuple(issues)
