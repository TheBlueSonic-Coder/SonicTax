"""Narrow reusable income-policy adapters over existing source and review models."""
import re
import json
from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation

from cgt_db.investor_policies import automatic_fund_treatment, income_policy_at
from cgt_db.income_reconciliation import (reconcile_distribution_withholding,
    IncomeReconciliationError, WithholdingAdjustmentDecision)


BROKER_GROSS_PID = 'IBKR structured UK REIT PID: gross cash credit, UK tax separate'
FUND_PAYMENT_EVIDENCE = 'fund_payment_evidence'


def structured_reit_dividend(event, catalogue, evidence):
    """Return (category, applicable); contradictory/insufficient hints stay reviewed.

    This is a source fallback, not a security-wide investor classification. The
    separate Statement of Funds credit corroborates the PID amount before tax.
    """
    from cgt_db.cash_broker_evidence import matching_funds
    a = dict(event.attributes)
    if (event.broker_type not in ('Dividends','Payment In Lieu Of Dividends') or a.get('assetCategory') != 'STK'
            or a.get('subCategory') != 'REIT' or not a.get('dividendType')):
        return None, False
    key = json.dumps(['IBKR', 'STK', 'conid', event.conid], separators=(',', ':'))
    item = catalogue.get(key, {})
    dtype = a['dividendType']
    category = {'PropertyIncomeDividend': 'uk_reit_pid',
                'Ordinary Dividend': 'taxable_dividend'}.get(dtype)
    text = a.get('description', '').upper()
    pil = event.broker_type=='Payment In Lieu Of Dividends'
    if pil and (dtype!='PropertyIncomeDividend' or 'PAYMENT IN LIEU OF DIVIDEND' not in text):
        return None, True
    pid_text = any(cue in text for cue in ('PROPERTYINCOMEDIVIDEND', 'PROPERTY INCOME DISTRIBUTION', ' PID'))
    if (category is None or event.amount < 0 or not event.action_id or not event.conid
            or event.currency != 'GBP' or not a.get('isin', '').startswith('GB')
            or a.get('issuerCountryCode', '') not in ('', 'GB') or a.get('listingExchange') != 'LSE'
            or (a.get('securityIDType') == 'ISIN' and a.get('securityID') != a['isin'])
            or item.get('identity_conflict', True) or item.get('isins') != (a['isin'],)
            or {s for s in item.get('subcategories', ()) if s} != {'REIT'}
            or (not pil and 'IN LIEU' in text)
            or any(cue in text for cue in ('RETURN OF CAPITAL', 'CAPITAL GAIN', 'LIQUIDAT'))
            or (dtype == 'Ordinary Dividend' and pid_text)
            or (dtype == 'PropertyIncomeDividend' and 'ORDINARY DIVIDEND' in text)):
        return None, True
    if category == 'uk_reit_pid':
        rows = [a for a, unused in matching_funds(event, evidence) if a.get('currency') == 'GBP']
        try:
            if not rows or any(Decimal(a.get('amount', '')) != event.amount
                    or Decimal(a.get('credit') or '0') != event.amount
                    or Decimal(a.get('debit') or '0') != 0 for a in rows):
                return None, True
        except InvalidOperation:
            return None, True
    return category, True


def gross_pid_tax_adjustment(events, conversions, decisions, uk):
    """Application amount-basis adapter; legacy engines stay net-based.

    Preserve every raw event/conversion. Only the new automatic basis subtracts
    uniquely linked UK tax from net cash, preventing a second gross-up.
    """
    gross = {d.distribution_source for d in uk if d.amount_basis == BROKER_GROSS_PID}
    converted = {c.source: c.exact_gbp for c in conversions}
    categories = {d.source: d.category for d in decisions}
    amounts = {}
    for event in events:
        if categories.get(event.source) != 'uk_pid_tax':
            continue
        key = (event.account_id, event.action_id, event.conid, event.currency)
        targets = [e for e in events if e.broker_type in ('Dividends', 'Payment In Lieu Of Dividends')
                   and (e.account_id, e.action_id, e.conid, e.currency) == key]
        if targets and all(e.source in gross for e in targets):
            period = next(d.uk_period for d in decisions if d.source == event.source)
            amounts[period] = amounts.get(period, Decimal(0)) - converted[event.source]
    return amounts


def event_policy(settings, event):
    if event.broker_type in ('Dividends', 'Payment In Lieu Of Dividends'):
        if dict(event.attributes).get('assetCategory') != 'STK':
            return None
        key = json.dumps(['IBKR', 'STK', 'conid', event.conid], separators=(',', ':'))
        return income_policy_at(settings, 'distribution' if event.broker_type == 'Dividends' else 'pil', key, event.event_date)
    if event.broker_type == 'Broker Interest Received' and event.amount >= 0 and \
            'MANAGED SECURITIES (SYEP) INTEREST' in dict(event.attributes).get('description', '').upper():
        return income_policy_at(settings, 'syep', '', event.event_date)
    return None


def ordinary_share_pil_default(event, catalogue, treatment):
    """Missing-fact reason, or empty text for the established ordinary PIL case.

    Recognise the original PIL, never relabel it as a broker dividend or infer
    issuer country, a PID amount basis or foreign-credit eligibility.
    """
    a = dict(event.attributes)
    key = json.dumps(['IBKR', 'STK', 'conid', event.conid], separators=(',', ':'))
    item = catalogue.get(key, {})
    if not event.action_id or not event.conid:
        return 'the original actionID and underlying conid are required'
    if event.amount < 0:
        return 'the negative PIL correction needs its original payment and reviewed adjustment treatment'
    if item.get('identity_conflict', True):
        return 'the underlying security has conflicting ISIN evidence'
    if (a.get('assetCategory') != 'STK' or a.get('subCategory') not in ('COMMON','ADR') or
            item.get('default_treatment') != 'ordinary_share'):
        return 'the underlying is not identified as an ordinary share; determine its applicable PIL income treatment'
    if (a.get('isin') and item.get('isins') != (a['isin'],)):
        return 'the payment and underlying security ISIN evidence do not agree'
    if a.get('dividendType') != 'Ordinary Dividend':
        return 'the original dividendType does not establish an ordinary dividend; distinguish ordinary, property or exceptional income'
    text = a.get('description', '').upper()
    if 'PAYMENT IN LIEU OF DIVIDEND' not in text:
        return 'the broker description does not corroborate the payment-in-lieu type'
    if (any(cue in text for cue in ('RETURN OF CAPITAL', 'CAPITAL GAIN', 'PROPERTY INCOME',
                                    'PROPERTYINCOME', 'LIQUIDAT', 'INTEREST DISTRIBUTION')) or
            re.search(r'\bPID\b', text)):
        return 'the payment description indicates property, capital or other exceptional income; determine its UK treatment'
    if (not treatment or treatment['tax_treatment'] != 'capital' or
            treatment['offshore_fund_status'] != 'not_offshore_fund'):
        return 'the effective underlying investment treatment does not support ordinary-share PIL income'
    return ''


def fund_payment(event, investment, treatment):
    """Recognise cases where the separate fund income policy applies."""
    attrs = dict(event.attributes)
    return (attrs.get('assetCategory') in ('FUND', 'MF')
            or attrs.get('subCategory') in ('ETF', 'FUND', 'MUTUAL', 'MUTUALFUND')
            or investment.get('fund_candidate', False)
            or (treatment or {}).get('offshore_fund_status') in ('reporting_fund', 'non_reporting_fund'))


def exceptional_fund_payment_label(text):
    return (any(cue in text for cue in ('RETURN OF CAPITAL', 'RETURNOFCAPITAL', 'CAPITAL GAIN', 'CAPITALGAIN',
                                        'PROPERTY INCOME', 'PROPERTYINCOME', 'LIQUIDAT')) or re.search(r'\bPID\b', text))


def fund_dividend_default_reason(event, investment, treatment, settings):
    """Return the specific reason the established gross dividend policy does not apply."""
    if not automatic_fund_treatment(settings, 'payments'):
        return 'Automatic ETF dividend treatment is disabled in the investor policy.'
    attrs = dict(event.attributes)
    if (not event.conid or not event.action_id or investment.get('identity_conflict', True)
            or len(investment.get('issuer_countries', ())) > 1
            or (attrs.get('isin') and investment.get('isins') != (attrs['isin'],))):
        return 'The payment or underlying fund has incomplete or conflicting security or issuer identity.'
    if (attrs.get('assetCategory') != 'STK'
            or {s for s in investment.get('subcategories', ()) if s} != {'ETF'}):
        return 'The established ETF dividend policy cannot establish this payment’s income treatment.'
    if ('GB' in investment.get('issuer_countries', ()) or any(isin.startswith('GB') for isin in investment.get('isins', ()))
            or (treatment and treatment['offshore_fund_status'] == 'not_offshore_fund')):
        return 'The foreign ETF dividend policy does not establish the UK distribution regime for this fund.'
    if event.amount < 0:
        return 'The negative payment needs its original receipt and supported correction treatment.'
    label = attrs.get('dividendType', '').strip().upper()
    description = attrs.get('description', '').upper()
    # Preserve the narrow established case for a gross broker cash dividend
    # bearing the short-term capital gain label.
    if label == 'SHORT TERM CAPITAL GAIN':
        if (event.broker_type != 'Dividends' or 'CASH DIVIDEND' not in description
                or len(re.findall(r'\bSHORT TERM CAPITAL GAIN\b', description)) != 1):
            return 'The short-term gain label is not corroborated by the established gross cash-dividend pattern.'
        label = ''
        description = re.sub(r'\bSHORT TERM CAPITAL GAIN\b', '', description, count=1)
    text = '{} {}'.format(label, description)
    if ('INTEREST' in label or 'SAVINGS' in label or re.search(
            r'\b(?:INTEREST DISTRIBUTION|DISTRIBUTION OF INTEREST|SAVINGS INCOME)\b', description)):
        return 'The broker payment type or description indicates possible savings income. Review the applicable fund evidence or select a supported reusable decision.'
    if exceptional_fund_payment_label(text):
        return 'Capital, property or exceptional income wording conflicts with the automatic dividend policy.'
    if label not in ('', 'ORDINARY DIVIDEND', 'CASH DIVIDEND', 'QUALIFIED DIVIDEND', 'NON-QUALIFIED DIVIDEND'):
        return 'An unrecognised broker distribution type needs a supported income treatment.'
    return ''


def policy_reference(policy):
    return 'Investor income policy #{} ({} to {}): {}'.format(policy['id'],
        policy['effective_from'], policy['effective_to'] or 'ongoing', policy['reason'])


_SERVICE_MONTH = r' FOR (?:JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC) [0-9]{4}'


def market_data_service(event):
    """Recognised broker subscription product labels only; never a tax deduction."""
    if event.broker_type not in ('Other Fees', 'Other Charges') or event.conid:
        return False
    text = dict(event.attributes).get('description', '').upper().strip()
    text = text.split(':', 1)[-1].replace('] FOR ', ' FOR ')
    products = (r'OPRA NP L1', r'LSE EQUITIES NP L1', r'LSE \(NP,L2\)',
        r'CME \(GLOBEX\) \(NP, L1\)', r'GLOBAL SNAPSHOT', r'US CONSOLIDATED SNAPSHOT',
        r'AMEX \(CTA TAPE B\) LEVEL 1', r'NASDAQ \(UTP TAPE C\) LEVEL 1',
        r'NYSE \(CTA TAPE A\) LEVEL 1', r'CBOE ONE PLUS NP', r'MARKET DATA SUBSCRIPTION')
    return any(re.fullmatch(product + _SERVICE_MONTH, text) for product in products)


def paxos_account_maintenance_fee(event):
    """Recognise the IBKR account-level service debit from its exact label."""
    if (event.broker_type != 'Other Fees' or event.amount >= 0
            or event.conid or event.broker_symbol or event.action_id):
        return False
    attrs = dict(event.attributes)
    return (not any(attrs.get(field) for field in ('assetCategory', 'isin', 'securityID'))
            and re.fullmatch(r'PAXOS ACCOUNT MAINTENANCE FEE' + _SERVICE_MONTH,
                             attrs.get('description', '').strip().upper()) is not None)


def mechanical_corrections(ledger, start, end, reporting, reviews, stale_ids, country):
    """Existing exact reversal mechanic; ambiguous/explicit exceptions stay reviewed.

    The established application convention retains the original distribution's
    UK period and every leg's event-date FX. No currency conversion is done here.
    """
    groups = {}
    for event in ledger.events:
        if event.broker_type in ('Dividends', 'Payment In Lieu Of Dividends', 'Withholding Tax'):
            groups.setdefault((event.account_id, event.action_id, event.conid, event.currency), []).append(event)
    result = {}
    for key, events in groups.items():
        distributions = [e for e in events if e.broker_type != 'Withholding Tax']
        tax = [e for e in events if e.broker_type == 'Withholding Tax']
        explicit = [r for r in reviews.reporting if r.source in {e.source for e in tax}]
        if (not distributions or any(not start <= d.event_date <= end for d in distributions) or
                not key[1] or not key[2] or any(e.source.canonical_id in stale_ids for e in events) or
                any((d.account_id, d.action_id, d.conid, d.currency) == key for d in reviews.adjustments) or
                any(d.category != 'foreign_withholding' for d in explicit) or
                any(d.source in {e.source for e in events} and d.status == 'unresolved' for d in reviews.cash)):
            continue
        if any(d.source not in reporting or reporting[d.source].category != 'taxable_dividend' for d in distributions) or not tax:
            continue
        countries = {country(e) for e in tax}
        if len(countries) != 1 or countries & {'', 'GB'} or not any(e.event_date > end and e.amount > 0 for e in tax):
            continue
        try:
            group = reconcile_distribution_withholding(replace(ledger, events=tuple(events)), (), start, end)[0]
        except IncomeReconciliationError:
            continue
        # Require an actual exact original/reversal pair, not merely a later fee.
        if (not any(leg.role == 'reversal' and leg.paired_source is not None for leg in group.withholding) or
                any(leg.amount > 0 and (leg.role != 'reversal' or leg.paired_source is None) for leg in group.withholding)):
            continue
        result[key] = WithholdingAdjustmentDecision(*key,
            '{}/{}'.format(start.year, str(end.year)[-2:]), 'Original event-date FX for every cash leg',
            'Application exact broker reversal rule; original distribution period, no FTCR approval', True)
    return result


def in_year_withholding_groups(ledger, start, end, reporting, reviews, stale_ids, country):
    """Classify exact action groups; do not allocate tax or approve a credit.

    Same-date reversals are common in Flex. Accept only a unique exact negative
    source with the same broker description and no later date. All distribution
    legs must already have the same taxable-dividend treatment in this UK year.
    """
    groups = {}
    for event in ledger.events:
        if event.broker_type in ('Dividends', 'Payment In Lieu Of Dividends', 'Withholding Tax'):
            groups.setdefault((event.account_id,event.action_id,event.conid,event.currency),[]).append(event)
    result = {}
    for key, events in groups.items():
        dist=[e for e in events if e.broker_type!='Withholding Tax']
        tax=[e for e in events if e.broker_type=='Withholding Tax']
        refs={e.source for e in events}
        if (not key[1] or not key[2] or not dist or not tax
                or any(not start<=e.event_date<=end for e in events)
                or any(e.source.canonical_id in stale_ids for e in events)
                or any(e.source not in reporting or reporting[e.source].category!='taxable_dividend' for e in dist)
                or any(d.source in refs and d.category!='foreign_withholding' for d in reviews.reporting)
                or any(d.source in refs and d.status=='unresolved' for d in reviews.cash)):
            continue
        countries={country(e) for e in tax}
        if len(countries)!=1 or countries & {'','GB'}:
            continue
        available=[e for e in tax if e.amount<0]
        paired=[]
        for positive in sorted((e for e in tax if e.amount>0),key=lambda e:(e.event_date,e.source)):
            matches=[e for e in available if e.amount == -positive.amount and e.event_date<=positive.event_date
                and dict(e.attributes).get('description','')==dict(positive.attributes).get('description','')]
            if len(matches)!=1:
                break
            original=matches[0];available.remove(original)
            paired.append('{}:{} -> {}:{}'.format(original.source.canonical_id,original.source.version_id,
                positive.source.canonical_id,positive.source.version_id))
        else:
            result[key]='Exact in-year broker action; all distribution legs taxable dividends; no per-leg tax allocation or FTCR approval' + ('; exact reversal sources '+', '.join(paired) if paired else '')
    return result


from cgt_db.cash_ledger import CashEvent


@dataclass(frozen=True)
class NoncashDividendEvent(CashEvent):
    """Derived valued income, kept outside the broker cash-completeness ledger."""


def noncash_share_income(db, profile, year, fx_method, reviews):
    """Project explicit dividend-in-shares facts; never add broker cash records."""
    from .preparation import TaxableShareDistribution,ShareDistribution,HistoricalCostTransfer,taxable_distribution_value
    from cgt_db.income_reporting import IncomeReportingDecision
    from datetime import date
    events=[];decisions=[];valuations=[];seen=set()
    start,end=date(year,4,6),min(date(year+1,4,5),profile.complete_through)
    for fact in profile.corporate_action_reviews:
        if not isinstance(fact,TaxableShareDistribution) or not start<=fact.effective_date<=end:continue
        if year in profile.reviewed_requests:
            raise ValueError('Taxable share distribution: this year has closed reviewed inputs; reconcile the new treatment with those inputs before applying it')
        if fact.source in seen or any(isinstance(f,ShareDistribution) and f is not fact and f.source==fact.source for f in profile.corporate_action_reviews) or any(isinstance(f,HistoricalCostTransfer) and fact.source in f.source_refs for f in profile.corporate_action_reviews):
            raise ValueError('Taxable share distribution: duplicate or conflicting corporate-action decisions require review')
        seen.add(fact.source)
        if any(d.source==fact.source for d in reviews.reporting) or any(d.distribution_source==fact.source for d in reviews.uk+reviews.issuer) or any(d.source==fact.source for d in reviews.cash):
            raise ValueError('Taxable share distribution: conflicting income/source decisions require review')
        valued=taxable_distribution_value(db,fact,fx_method,profile.monthly_fx_rates,profile.version_selections,profile.owner_id,profile.capacity)
        a=valued['source_attributes'];parent=valued['parent_attributes']
        if a['accountId'] not in profile.taxable_accounts:raise ValueError('Taxable share distribution: confirm the taxable account scope')
        attrs=dict(a)
        for field in ('conid','isin','securityID','securityIDType','issuerCountryCode','listingExchange','subCategory','symbol','issuer'):
            attrs[field]=parent.get(field,'')
        attrs.update(currency='GBP',amount=str(valued['gbp']),description='Noncash dividend from {}: {} shares received'.format(parent.get('symbol',fact.parent_conid),a.get('symbol',a.get('conid'))),
            originalCorporateAction=json.dumps(a,sort_keys=True),derivedIncomeKind='taxable_share_distribution',valuationEvidence=fact.provenance,
            originalValuationCurrency=fact.source_currency,originalValuePerShare=str(fact.value_per_share),originalEntitlementQuantity=str(valued['quantity']))
        events.append(NoncashDividendEvent(fact.source,a['accountId'],a['transactionID'],'Dividends','GBP',valued['gbp'],fact.effective_date,
            None,None,'noncash:'+a['actionID'],fact.parent_conid,parent.get('symbol',''),tuple(sorted(attrs.items()))))
        country=parent.get('issuerCountryCode','')
        decisions.append(IncomeReportingDecision(fact.source,'{}/{}'.format(year,str(year+1)[-2:]),'taxable_dividend',
            'Reviewed {} dividend paid in shares; parent cost retained'.format('UK company' if country=='GB' else 'foreign'),fact.treatment_reference,True))
        valuations.append((fact,valued))
    return tuple(events),tuple(decisions),tuple(valuations)
