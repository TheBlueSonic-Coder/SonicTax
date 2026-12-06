"""Issuer evidence for a fully reconciled nil-paid lapse."""
from dataclasses import dataclass
from datetime import date
from itertools import chain
import re

from .preparation import decode_source_attributes
from .database import _day, _verify_files


@dataclass(frozen=True)
class RightsIssue:
    parent_isin: str
    allotment_start: date
    expiry: date
    payment_through: date
    reference: str
    record_date: date | None = None
    sources: tuple = ()
    related_instruments: str = ''
    mixed_subscription: bool = False


# Issuer prospectus, Summary A.1.1, Part III and Part XI §1.1, and closing RNS.
# Each record identifies evidenced issuer terms and a receipt window.
RIGHTS_ISSUES = {
    'GB00BSRK4Y08': RightsIssue(
        'GB00BDR05C01', date(2024, 5, 24), date(2024, 6, 10), date(2024, 6, 24),
        'National Grid 2024 nil-paid ordinary-share rights prospectus (Parts III and XI) '
        'https://www.nationalgrid.com/document/152061/download and closing announcement '
        'https://data.fca.org.uk/artefacts/NSM/RNS/5220502.html'),
    'US29415C1273': RightsIssue(
        'US29415C1018', date(2026, 7, 2), date(2026, 7, 21), date(2026, 8, 3),
        'Eos Energy prospectus and expiry filing confirm a nil-paid right and no compensation on lapse.',
        record_date=date(2026, 7, 1),
        sources=(
            ('Nasdaq rights notice', 'https://www.nasdaqtrader.com/TraderNews.aspx?id=ECA2026-445'),
            ('Issuer expiry filing', 'https://www.sec.gov/Archives/edgar/data/1805077/000162828026049296/eose-20260721.htm'),
            ('Offering terms', 'https://www.sec.gov/Archives/edgar/data/1805077/000114036126027333/ny20077220x1_424b2.htm'),
        ),
        related_instruments=r'\b(?:EOSE[A-Z0-9]*|EOS ENERGY|(?:US)?29415C[A-Z0-9]*)\b',
        mixed_subscription=True),
}


def issuer_lapse_evidence(db, event, issue, broker_day):
    """Check broker statement evidence for issue terms with linked instruments."""
    if (event.issues or len(event.legs) != 2
            or {leg.role for leg in event.legs} != {'allocation', 'lapse'}):
        return None
    issued = event.allocation
    removed, = (leg for leg in event.legs if leg.role == 'lapse')
    attrs = issued.attrs
    account, conid = attrs.get('accountId'), attrs.get('conid')
    if (not account or not conid or issue.parent_isin not in event.parent_isins
            or not issue.allotment_start <= broker_day(issued) <= issue.expiry <= broker_day(removed)
            or any(leg.attrs.get('conid') != conid or leg.attrs.get('isin') != attrs.get('isin')
                   or leg.attrs.get('subCategory') != 'RIGHT'
                   or any(not re.fullmatch(r'[+-]?0+(?:\.0+)?', leg.attrs.get(key, ''))
                          for key in ('amount', 'proceeds', 'value')) for leg in event.legs)):
        return None
    related = re.compile(issue.related_instruments, re.I) if issue.related_instruments else None
    identities = {attrs['isin'], issue.parent_isin}
    contracts = {conid, *event.parent_conids}
    expected = {leg.attrs['transactionID']: leg.attrs for leg in event.legs}
    seen, through = set(), None
    report = removed.attrs.get('reportDate')
    end_date = max(issue.payment_through, broker_day(removed),
                   _day(report, 'rights removal report date') if report else broker_day(removed))
    accounts = {row[0] for row in db.execute('SELECT broker_account_id FROM accounts')}
    _, documents, _ = _verify_files(db, accounts)
    for document in documents.values():
        for statement in document.statements:
            if statement.attributes.get('accountId') != account:
                continue
            start, end = (_day(statement.attributes.get(key), 'rights statement coverage') for key in ('fromDate', 'toDate'))
            if start <= issue.record_date and end >= end_date and all(section in statement.section_attributes
                    for section in ('Trades', 'CashTransactions', 'CorporateActions')):
                through = max(through or end, end)
            records = ((row.tag, row.attributes) for row in statement.records + statement.ancillary_records)
            for tag, candidate in chain((('FlexStatement', statement.attributes),),
                                        statement.section_attributes.items(), records):
                if (not any(candidate.get(key) in contracts for key in ('conid', 'underlyingConid'))
                        and not any(candidate.get(key) in identities for key in ('isin', 'underlyingISIN'))
                        and not (related and related.search(' '.join(candidate.values())))):
                    continue
                if tag == 'CorporateAction' and candidate == expected.get(candidate.get('transactionID')):
                    seen.add(candidate['transactionID'])
                    continue
                if tag in ('Order', 'SecurityInfo', 'FinancialInstrument'):
                    continue
                if (tag == 'OpenPosition' and candidate.get('assetCategory') == 'STK'
                        and candidate.get('isin') == issue.parent_isin
                        and candidate.get('conid') in event.parent_conids
                        and not any(candidate.get(key) for key in ('actionID', 'positionActionID'))):
                    # A snapshot of the identified parent holding is not a subscription or delivery.
                    continue
                if (tag == 'Trade'
                        and (candidate.get('isin') == issue.parent_isin
                             or candidate.get('assetCategory') == 'OPT' and candidate.get('isin') != attrs['isin'])
                        and candidate.get('conid') != conid and candidate.get('transactionType') == 'ExchTrade'
                        and candidate.get('buySell') in ('BUY', 'SELL')
                        and not any(candidate.get(key) for key in ('actionID', 'positionActionID'))
                        and set(candidate.get('notes', '').split(';')) <= {'', 'P', 'IA', 'LI', 'FP', 'RP'}):
                    continue
                stamp = next((candidate[key] for key in ('tradeDate', 'dateTime', 'date', 'reportDate')
                              if candidate.get(key)), '')
                if not stamp or _day(stamp[:9], 'related rights source date') >= issue.record_date:
                    return None
    if through is None or seen != set(expected):
        return None
    return dict(allocated=broker_day(issued), expiry=issue.expiry, removed=broker_day(removed),
                through=through, required_through=end_date, sources=issue.sources,
                mixed_subscription=issue.mixed_subscription)


def ordinary_lapse_terms(db, event, selected, kinds, broker_day, *, lapse_evidence=None):
    """Bind the issuer terms to a fully reconciled allocation and expiry."""
    allocation = event.allocation.attrs
    issue = RIGHTS_ISSUES.get(allocation.get('isin'))
    if (issue is None or event.issues or not event.lapsed or event.lapsed != event.allocated
            or {leg.role for leg in event.legs} != {'allocation', 'lapse'}
            or issue.parent_isin not in event.parent_isins
            or not issue.allotment_start <= broker_day(event.allocation) <= issue.expiry
            or any(leg.role == 'lapse' and leg.attrs.get('isin') != allocation['isin'] for leg in event.legs)):
        return None
    if issue.record_date:
        lapse_evidence = lapse_evidence or issuer_lapse_evidence(db, event, issue, broker_day)
        if not lapse_evidence:
            return None
    related_isins = {allocation['isin'], issue.parent_isin}
    for tid, (_, raw, _) in selected.items():
        if kinds[tid] != 'cash':
            continue
        cash = decode_source_attributes(raw)
        if cash.get('accountId') != allocation.get('accountId'):
            continue
        description = cash.get('description', '')
        if (cash.get('isin') == allocation['isin']
                or any(isin in description for isin in related_isins)
                   and re.search(r'\bright[s]?\b|\brump\b', description, re.I)
                or cash.get('conid') in event.parent_conids
                   and re.search(r'\bright[s]?\b|\brump\b', description + ' ' + cash.get('type', ''), re.I)):
            # The dated cash evidence must be reconciled by the payout path.
            return None
    reference = ' '.join((issue.reference, *(url for _, url in issue.sources)))
    return dict(refs=tuple(sorted(event.refs)), ordinary=True, part_disposal=False,
                expiry=issue.expiry, evidence=reference,
                payment_through=lapse_evidence['required_through'] if lapse_evidence else issue.payment_through)
