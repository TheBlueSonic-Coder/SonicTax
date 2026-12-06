# Copyright (C) 2026 TheBlueSonic-Coder
# SPDX-License-Identifier: GPL-3.0-only

"""Presentation and UI actions only; calculations and decisions use existing APIs."""
import json
import re
from dataclasses import dataclass, fields, is_dataclass
from datetime import date
from decimal import Context, Decimal, ROUND_HALF_UP, localcontext
from pathlib import Path

from cgt_db.application import (investments, classification_at,
    decision_history, save_classification)
from cgt_db.database import _expected
from cgt_db.repository import database_revision
from cgt_matching.database import _verify_files, _day
from application_store import application_connection, database_hash
from ibkr_flex.importer import import_flex_bytes
from review_notes import editable_note


CATEGORIES = (('shares', 'Shares'), ('written_options', 'Written options'),
    ('purchased_options', 'Purchased options'), ('futures', 'Futures'), ('offshore_income_gains', 'Offshore income gains'),
    ('investment_income', 'Investment income'))
FX_METHODS = {'IBKR daily rates': 'ibkr_trade_date', 'HMRC monthly rates': 'hmrc_monthly'}
TREATMENTS = {
    'Ordinary listed shares': ('capital', 'listed_shares_and_securities', 'not_offshore_fund'),
    'Standard options': ('capital', 'other_property_assets_and_gains', 'not_offshore_fund'),
    'Reporting offshore fund': ('capital', 'listed_shares_and_securities', 'reporting_fund'),
    'Non-reporting offshore fund': ('offshore_income_gain', None, 'non_reporting_fund'),
    'Unresolved — needs further review': ('unresolved', None, 'unresolved')}


def markdown_text(value):
    """Keep source labels literal: no broker-supplied image/link markup."""
    return re.sub(r'([\\`*_{}\[\]()<>#+.!|~-])', r'\\\1', str(value))


def import_files(directory, uploads, *, capture_revision=False, progress=None):
    """Import each full file once per explicit click; report every outcome."""
    reports = []
    with application_connection(directory, writable=True) as db:
        # Child inserts repeatedly seek large statement headers for their foreign-key
        # checks. Keep more of those pages cached on this batch's connection.
        db.execute('PRAGMA main.cache_size = -32768')
        if capture_revision:
            data_version = db.execute('PRAGMA data_version').fetchone()
            before = database_revision(db)
            accounts = tuple(db.execute('SELECT * FROM accounts ORDER BY id'))
        for number, (name, raw) in enumerate(uploads, 1):
            if progress:
                progress(f'Saving and verifying statement {number} of {len(uploads)}…')
            try:
                result = import_flex_bytes(db, raw, name)
                reports.append({'File': name, 'Status': 'Already imported' if result['duplicate_file'] else 'Imported',
                    'New transactions': sum(result['canonical_created'].values()),
                    'Existing transactions matched': result['canonical_reuses'],
                    'Securities transfer records': result.get('transfer_records', 0), 'Error': '', 'audit': result})
            except Exception as error:
                reports.append({'File': name, 'Status': 'Not imported — rolled back',
                    'New transactions': None, 'Existing transactions matched': None,
                    'Conflicting records': None, 'Error': str(error), 'audit': {}})
        if progress:
            progress('Checking overlapping broker records…')
        if any(report['audit'].get('conflicts') for report in reports):
            from cgt_matching.application_confirmations import load_share_confirmations
            from cgt_matching.source_resolution import automatic_version_selections

            automatic = automatic_version_selections(db, load_share_confirmations(db))
        else:
            automatic = {}
        for report in reports:
            if audit := report['audit']:
                equivalent = sum(row['transaction_id'] in automatic for row in audit['conflicts'])
                report['Equivalent versions'] = equivalent
                report['Conflicting records'] = len(audit['conflicts']) - equivalent + len(audit.get('transfer_conflicts', ()))
        if capture_revision:
            after = database_revision(db)
            same_accounts = accounts == tuple(db.execute('SELECT * FROM accounts ORDER BY id'))
            # data_version is connection-local. It changes for other writers,
            # including a review saved between two files in this batch.
            exclusive = data_version == db.execute('PRAGMA data_version').fetchone()
            # Managed migration triggers are checked by open_application.
            # An additional trigger could write decisions during an import.
            triggers = {('trigger', name) for name, in db.execute(
                "SELECT name FROM sqlite_master WHERE type='trigger'")}
            version = db.execute('PRAGMA user_version').fetchone()[0]
            exclusive &= triggers <= _expected(version).keys()
            imported = []
            for report in reports:
                audit = report['audit']
                if report['Status'] == 'Already imported' and audit['occurrences_added']:
                    exclusive = False
                if report['Status'] == 'Imported':
                    exclusive &= not (audit['canonical_reuses'] or audit['conflicts']
                                      or audit.get('transfer_records'))
                    imported.append(audit['file_id'])
            receipt = (before, after, tuple(imported)) if exclusive and same_accounts and imported else None
            return reports, receipt
    return reports


def source_records(db):
    from cgt_matching.preparation import decode_source_attributes
    sources = {}
    for tid, vid, account, kind, raw in db.execute(
            'SELECT t.id,v.id,a.broker_account_id,t.kind,v.attributes_json FROM source_versions v '
            'JOIN broker_transactions t ON t.id=v.transaction_id JOIN accounts a ON a.id=t.account_id ORDER BY t.id,v.id'):
        sources[tid, vid] = dict(account=account, kind=kind, attrs=decode_source_attributes(raw))
    return sources


def catalogue(db, *, sources=None):
    """Display grouping only. Broker underlying identity never becomes tax identity."""
    if sources is None:
        sources = source_records(db)
    records = investments(db)
    items = []
    names = {}
    for item in records:
        attrs = [sources[ref]['attrs'] for ref in item['sources']]
        if item['asset_category'] != 'OPT' and item['security_key']:
            for a in attrs:
                if a.get('conid'):
                    names[a['conid']] = ', '.join(item['symbols']) or a['conid']
    for original in records:
        item = dict(original)
        attrs = [sources[ref]['attrs'] for ref in item['sources']]
        ids = {a.get('underlyingConid') for a in attrs if a.get('underlyingConid')} if item['asset_category'] == 'OPT' else {a.get('conid') for a in attrs if a.get('conid')}
        if len(ids) == 1:
            underlying = next(iter(ids))
            group = 'IBKR:conid:' + underlying
            labels = {a.get('underlyingSymbol') for a in attrs if a.get('underlyingSymbol')}
            label = names.get(underlying) or (next(iter(labels)) if len(labels) == 1 else 'Underlying ' + underlying)
        else:
            group = item['security_key'] or 'unidentified:' + str(item['sources'][0])
            label = ', '.join(item['symbols']) or 'Security identity needs review'
            if item['asset_category'] == 'OPT':
                label = 'Unclear underlying: ' + label
        item.update(group=group, label=label, accounts=tuple(sorted({sources[r]['account'] for r in item['sources']})))
        items.append(item)
    return items, sources


def overview(db):
    accounts = tuple(r[0] for r in db.execute('SELECT broker_account_id FROM accounts ORDER BY id'))
    periods, parsed, unused = _verify_files(db, set(accounts))
    filenames = dict(db.execute('SELECT id,original_name FROM imported_files'))
    coverage = []
    for file_id, document in parsed.items():
        for statement in document.statements:
            a = statement.attributes
            coverage.append({'Account': a['accountId'], 'From': _day(a['fromDate'], 'statement start').isoformat(),
                'Through': _day(a['toDate'], 'statement end').isoformat(), 'File': filenames[file_id]})
    items, sources = catalogue(db)
    return dict(accounts=accounts, files=len(filenames), transactions=db.execute('SELECT count(*) FROM broker_transactions').fetchone()[0],
        coverage=coverage, periods=periods, items=items, sources=sources)


def imported_tax_years(data):
    """UK years touched by actual statement intervals, including empty/partial ones."""
    years = set()
    for intervals in data['periods'].values():
        for start, end in intervals:
            first = start.year - (start < date(start.year, 4, 6))
            last = end.year - (end < date(end.year, 4, 6))
            years.update(range(first, last + 1))
    return sorted(years)


def tax_year_label(year, today=None):
    today = today or date.today()
    label = '{}/{}'.format(year, str(year + 1)[-2:])
    if date(year, 4, 6) <= today <= date(year + 1, 4, 5):
        label += ' · In progress'
    return label


def current_decisions(db, key):
    history = decision_history(db, key)
    replaced = {r['supersedes'] for r in history}
    return tuple(r for r in history if r['id'] not in replaced)


def save_treatments(directory, keys, start, end, treatment, reason, revisions=None):
    """Each selected stable security receives its own existing backend decision."""
    outcomes = []
    with application_connection(directory, writable=True) as db:
        for key in keys:
            try:
                decision = save_classification(db, key, start, end, *TREATMENTS[treatment],
                    provenance=reason, supersedes=(revisions or {}).get(key))
                outcomes.append((key, decision, ''))
            except Exception as error:
                outcomes.append((key, None, str(error)))
    return outcomes


def grouped_questions(requirements, items, sources):
    from application_review import exception_questions
    return exception_questions(requirements, {'items': items, 'sources': sources})


def exact_sum(values):
    with localcontext(Context(prec=200)):
        return sum(values, Decimal(0))


def result_totals(result):
    """Presentation sums of existing facts only. None always stays unavailable."""
    from cgt_matching.application_calculate import income_component_status
    totals = []
    for key, label in CATEGORIES[:-1]:
        category = getattr(result, key, None)
        if category is None:
            continue
        if key == 'futures' and not has_futures_activity(category):
            continue
        amount = category.result.net_gain_gbp if category.result is not None else None
        if key == 'futures' and category.requirements and category.result is not None and not category.result.rows:
            amount = None
        totals.append((label, amount, category.status))
    category = result.investment_income
    income = category.result
    reporting = (income.reporting_totals if income.reporting_totals is not None else income.provisional_reporting_totals) if income is not None else None
    interest = (income.interest if income.interest is not None else income.provisional_interest) if income is not None else None
    for label, field in (('Dividends', 'taxable_dividends_gbp'), ('Foreign tax withheld', 'foreign_withholding_reporting_gbp'),
                         ('UK property income (gross)', 'pid_gross_gbp'), ('UK property income tax', 'pid_tax_gbp')):
        amount = exact_sum(getattr(r, field) for r in reporting) if reporting is not None else None
        if income is not None and income.reporting_totals is None and income.reporting_exclusions:
            tax = field in ('foreign_withholding_reporting_gbp', 'pid_tax_gbp')
            known = {d.source for d in income.reporting_decisions} & {c.source for c in income.conversions} - set(income.reporting_exclusions)
            candidates = [e for e in income.ledger.events if date(result.tax_year_start,4,6) <= e.event_date <= date(result.tax_year_start+1,4,5) and (e.broker_type == 'Withholding Tax' if tax else e.broker_type in ('Dividends','Payment In Lieu Of Dividends'))]
            if candidates and not any(e.source in known for e in candidates):
                amount = None
        totals.append((label, amount, income_component_status(category, field)))
    totals.append(('Interest', interest.taxable_interest_gbp if interest is not None else None, income_component_status(category, 'interest')))
    if getattr(income, 'treasury_bill_redemptions', ()) or any(
            q.code == 'treasury_bill_dds' for q in category.requirements):
        bills = getattr(income, 'treasury_bill_redemptions', ())
        totals.append(('Treasury bill DDS profit', income.dds_profit_gbp if bills else None,
                       income_component_status(category, 'dds_profit_gbp')))
    return totals


def has_futures_activity(category):
    if category is None:
        return False
    data = category.result
    return bool(category.requirements or category.qualifications or category.technical_error or
                data and (data.rows or data.positions or data.events))


def money(value):
    return 'Unavailable' if value is None else '£{:,.2f}'.format(value)


def plain(value):
    """Exact JSON-safe audit view; never cast financial Decimals to floats."""
    if is_dataclass(value):
        return {f.name: plain(getattr(value, f.name)) for f in fields(value)}
    if isinstance(value, dict):
        return {str(k): plain(v) for k, v in value.items()}
    if isinstance(value, (tuple, list, set)):
        return [plain(v) for v in value]
    if value is None or isinstance(value, (str, int, bool)):
        return value
    return str(value)


@dataclass(frozen=True)
class DissolutionEvidence:
    investment: str
    ownership: object
    dissolution: object
    fact: object

    def explanation(self):
        fact = self.fact
        note = editable_note(self.dissolution.evidence)
        with localcontext(Context(prec=200, rounding=ROUND_HALF_UP)):
            outcome = f'a capital loss of {money(fact.gain_gbp.copy_abs())}' if fact.gain_gbp < 0 else (
                f'a capital gain of {money(fact.gain_gbp)}' if fact.gain_gbp else 'no capital gain or loss')
            return (f'{self.investment}. The broker removed the shares on {self.ownership.effective_date:%d %B %Y}. '
                    'The investor confirmed that ownership rights continued after that removal and the tax holding '
                    f'and cost were retained. On {fact.tax_date:%d %B %Y}, the documented dissolution extinguished '
                    f'all {format(fact.quantity.normalize(), ",f")} remaining shares. '
                    f'Disposal proceeds were {money(fact.proceeds_gbp)} and the remaining allowable acquisition cost '
                    f'was {money(fact.acquisition_cost_gbp)}, resulting in {outcome} in '
                    f'{fact.tax_year_start}/{(fact.tax_year_start + 1) % 100:02d}. '
                    'The investor confirmed that no earlier disposal or claim recognised the loss.'
                    + (f'\nDocumentary evidence: {note}' if note else ''))


def documented_dissolutions(result, sources):
    """Link posted share facts to the reviews from the same calculation snapshot."""
    reviews = getattr(result, 'dissolution_reviews', ())
    if not reviews:
        return {}
    ownership = {r.source: r for r in reviews if r.kind == 'administrative_removal'}
    events = {(r.source, r.effective_date): r for r in reviews if r.kind == 'dissolution'}
    evidence = {}
    for fact in result.shares.result.rows:
        if fact.treatment != 'dissolution' or len(fact.source_refs) != 1:
            continue
        ref, = fact.source_refs
        event = events.get((ref, fact.tax_date))
        if event is None or ref not in ownership:
            continue
        attrs = sources.get((int(ref.canonical_id), int(ref.version_id)), {}).get('attrs', {})
        label = ' / '.join(filter(None, (attrs.get('symbol'), attrs.get('isin'))))
        evidence[fact.disposal_id] = DissolutionEvidence(label or fact.instrument_id, ownership[ref], event, fact)
    return evidence


def transaction_details(result, sources, items):
    lookup = {ref: i['label'] for i in items for ref in i['sources']}
    rows = []
    dissolutions = documented_dissolutions(result, sources)

    def add(category, fact, refs, day, amount, description):
        pairs = [(int(r.canonical_id), int(r.version_id)) for r in refs
                 if r.canonical_id.isascii() and r.canonical_id.isdigit()
                 and r.version_id.isascii() and r.version_id.isdigit()]
        attrs = [sources[p] for p in pairs if p in sources]
        rows.append({'Category': category, 'Investment': ', '.join(sorted({lookup.get(p, 'Unidentified') for p in pairs})),
            'Accounts': ', '.join(sorted({a['account'] for a in attrs})), 'Date': str(day),
            'Description': description, 'Amount GBP (exact)': str(amount) if amount is not None else 'Unavailable',
            'Source references': ', '.join(f'{ref.canonical_id}:{ref.version_id}' for ref in refs), '_audit': plain(fact)})

    for key, label in CATEGORIES[:-1]:
        category = getattr(result, key, None)
        if category is None:
            continue
        if category.result is not None:
            for fact in category.result.rows:
                add(label, fact, fact.source_refs, fact.tax_date, fact.gain_gbp, getattr(fact, 'treatment', 'Disposal'))
                dissolution = dissolutions.get(getattr(fact, 'disposal_id', None)) if key == 'shares' else None
                if dissolution:
                    rows[-1]['_dissolution'] = dissolution.explanation()
                    rows[-1]['_audit']['Continued ownership review'] = plain(dissolution.ownership)
                    rows[-1]['_audit']['Documented dissolution review'] = plain(dissolution.dissolution)
    income = result.investment_income.result
    if income is not None:
        for bill in getattr(income, 'treasury_bill_redemptions', ()):
            add('Deeply discounted securities', bill, bill.source_refs, bill.maturity_date,
                bill.taxable_profit_gbp, 'US Treasury bill redemption')
        for conversion in income.conversions:
            add('Investment income', conversion, (conversion.source,), conversion.event_date,
                conversion.exact_gbp, conversion.broker_type)
            rows[-1]['Subtotal inclusion'] = 'Excluded: review required' if conversion.source in income.reporting_exclusions else 'Included'
            decision = next((d for d in income.reporting_decisions if d.source == conversion.source), None)
            rows[-1]['_audit']['Selected treatment'] = plain(decision)
            if decision is not None:
                rows[-1]['Applied treatment'] = decision.category
                rows[-1]['Treatment source'] = decision.decision_reference
        for fact in income.cash_manifest.facts:
            label = ('Brokerage services (not deducted)' if fact.decision_reference == 'Application service-cash rule' else
                     'Account funding (not income or expenses)' if fact.decision_reference == 'Application corroborated funding rule' else
                     'Previously reviewed withholding (not counted again)' if fact.treatment.startswith('Withholding correction belongs to reviewed ') else None)
            if label:
                add(label, fact, (fact.source,), fact.event_date, None, fact.treatment)
                rows[-1]['Source amount (original)'] = '{} {}'.format(fact.source_amount, fact.currency)
        interest = income.interest or income.provisional_interest
        if interest is not None:
            for fact in interest.facts:
                add('Interest', fact, (fact.source,), fact.event_date, fact.exact_gbp, fact.category)
    return rows


def save_starting_holding(directory, security_key, quantity, cost, reason,
                          confirmed, expected_context, remove=False, *, expected_revision=None):
    """Save one investor-entered existing OpeningPoolPosition, never a calculated balance."""
    from decimal import InvalidOperation
    from dataclasses import replace
    from cgt_matching.application_confirmations import load_share_confirmations, save_share_confirmations
    from cgt_matching.models import PoolKey, OpeningPoolPosition
    from cgt_matching.engine import _number
    if confirmed is not True:
        raise ValueError('Confirm the starting-holding change before saving')
    with application_connection(directory, writable=True) as db:
        profile = load_share_confirmations(db)
        if profile is None:
            raise ValueError('Save account and history details first')
        if (profile.history_start, profile.owner_id, profile.capacity) != expected_context:
            raise ValueError('History or ownership details changed; reload before entering starting holdings')
        if not any(i['security_key'] == security_key and i['asset_category'] == 'STK' for i in investments(db)):
            raise ValueError('Choose an imported share or fund')
        identity = json.loads(security_key)
        if len(identity) != 4 or identity[:3] != ['IBKR', 'STK', 'conid']:
            raise ValueError('This investment needs an unambiguous broker identity first')
        pool = profile.pool_mappings.get(identity[3], ('IBKR:conid:' + identity[3], 'ordinary'))
        key = PoolKey(profile.owner_id, profile.capacity, *pool)
        positions = list(profile.opening_positions)
        found = next((n for n, p in enumerate(positions) if p.key == key), None)
        if remove:
            if found is None:
                raise ValueError('There is no saved starting holding for this investment')
            del positions[found]
        else:
            if not isinstance(reason, str) or not reason.strip():
                raise ValueError('Add a source or explanation for the starting figures')
            try:
                qty, gbp = Decimal(quantity.strip()), Decimal(cost.strip())
            except (InvalidOperation, AttributeError):
                raise ValueError('Enter quantity and GBP cost as numbers without commas')
            _number(qty, positive=True)
            _number(gbp, fractional_places=40)
            position = OpeningPoolPosition(key, profile.history_start, qty, gbp, reason.strip(), True)
            if found is None:
                positions.append(position)
            else:
                positions[found] = position
        positions = tuple(positions)
        save_share_confirmations(db, replace(profile, opening_positions=positions,
            zero_holdings_confirmed=False, starting_holdings_answer='held',
            opening_positions_complete_confirmed=(profile.opening_positions_complete_confirmed
                                                  if positions == profile.opening_positions else False)),
                                 expected_revision=expected_revision)


def confirm_starting_holdings(directory, confirmed, expected_positions, *, expected_revision=None):
    """The complete-set declaration is explicit and bound to the displayed holding list."""
    from dataclasses import replace
    from cgt_matching.application_confirmations import load_share_confirmations, save_share_confirmations
    if type(confirmed) is not bool:
        raise ValueError('Use an explicit starting-set confirmation')
    with application_connection(directory, writable=True) as db:
        profile = load_share_confirmations(db)
        if profile is None or not profile.opening_positions:
            raise ValueError('Enter the starting holdings first, or choose a genuine zero start')
        if profile.opening_positions != expected_positions:
            raise ValueError('The starting-holding list changed; review it again before confirming')
        save_share_confirmations(db, replace(profile, zero_holdings_confirmed=False,
            starting_holdings_answer='held', opening_positions_complete_confirmed=bool(confirmed)),
                                 expected_revision=expected_revision)
