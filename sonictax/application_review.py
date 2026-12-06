# Copyright (C) 2026 TheBlueSonic-Coder
# SPDX-License-Identifier: GPL-3.0-only

"""Review-by-exception presentation and existing decision API adapters.

No matching, FX arithmetic, tax routing or new decision storage lives here.
"""
import json
import re
from dataclasses import replace
from datetime import date
from pathlib import Path

from cgt_db.application import classification_at, decision_history, investments, save_classification
from cgt_db.cash_ledger import DISTRIBUTION_TYPES
from cgt_db.income_fx import CashFxDateReview, read_ibkr_cash_rates
from cgt_db.income_reporting import IncomeReportingDecision
from cgt_db.interest import InterestDecision
from cgt_db.cash_completeness import CashCoverageDecision
from cgt_matching.application_confirmations import load_share_confirmations
from cgt_matching.application_income import load_income_reviews, save_income_reviews, _ledger
from cgt_matching.option_classification_inputs import option_classification_source_evidence
from cgt_matching.models import SourceRef
from cgt_matching.database import _day, _timestamp_day


from cgt_matching.application_calculate import RETAINED_CAVEATS
INCOME_CODES = {'income_classification', 'fund_payment_evidence', 'withholding_attribution', 'income_amount_basis',
    'income_correction_review', 'income_correction_or_attribution', 'income_reporting_input'}


def source_day(source):
    attrs = source['attrs']
    if source['kind'] == 'trade':
        return _day(attrs['tradeDate'], 'trade')
    raw = attrs['dateTime']
    return _day(raw, 'cash event') if len(raw) == 9 else _timestamp_day(raw, 'cash event')


def pairs(refs):
    return {(int(r.canonical_id), int(r.version_id)) for r in refs
            if r.canonical_id.isascii() and r.canonical_id.isdigit()
            and r.version_id.isascii() and r.version_id.isdigit()}


def requirements(result):
    return [(label, r) for key, label in (
        ('shares', 'Shares'), ('offshore_income_gains', 'Offshore income gains'),
        ('written_options', 'Written options'), ('purchased_options', 'Purchased options'),
        ('investment_income', 'Investment income')) for r in getattr(result, key).requirements + getattr(result, key).qualifications]


def treatment_work(db, data, year, result, needs=()):
    """Required classification dates come from backend result evidence, not 6 April."""
    by_ref = {ref: item for item in data['items'] for ref in item['sources']}
    catalogue = tuple(data['items'])
    work = {}

    def add(refs, day, category):
        for pair in pairs(refs):
            item = by_ref.get(pair)
            if not item or not item['security_key']:
                continue
            key = item['security_key']
            task = work.setdefault(key, dict(key=key, label=item['label'], group=item['group'],
                asset_category=item['asset_category'], symbols=', '.join(item['symbols']), dates={}, history=decision_history(db, key)))
            entry = task['dates'].setdefault(day, dict(refs=set(), categories=set()))
            entry['refs'].add(SourceRef(str(pair[0]), str(pair[1])))
            entry['categories'].add(category)

    if result is not None:
        if result.share_calculation is not None:
            for disposal in result.share_calculation.calculation.disposals:
                add(disposal.source_refs, disposal.trade_date, 'Shares / offshore income gains')
        if result.option_calculation is not None:
            for evidence in option_classification_source_evidence(result.option_calculation.replay):
                add((evidence.source_ref,), evidence.reporting_date, 'Options')
    # Automatic preparation can stop at one missing classification before a
    # result exists. Use that explicit backend gate, not our own scope selection.
    for unused_category, issue in needs:
        if issue.code == 'investment_classification':
            match = re.fullmatch(r'Confirm an effective investment treatment for conid (.+) on (\d{4}-\d{2}-\d{2})', issue.message)
            if match:
                conid, text_day = match.groups()
                day = date.fromisoformat(text_day)
                refs = [SourceRef(str(t), str(v)) for (t, v), row in data['sources'].items()
                    if row['kind'] == 'trade' and row['attrs'].get('assetCategory') == 'STK'
                    and row['attrs'].get('conid') == conid and source_day(row) == day]
                add(refs, day, 'Share preparation')
    option_defaults = {(u['security_key'], u['reporting_date']): u['decision']
        for u in result.option_calculation.decision_uses} if result and result.option_calculation else {}
    for task in work.values():
        for day, entry in task['dates'].items():
            decision = classification_at(db, task['key'], day, catalogue) or option_defaults.get((task['key'], day))
            supported = decision is not None and decision['tax_treatment'] != 'unresolved'
            if 'Share preparation' in entry['categories']:
                supported = supported and decision['tax_treatment'] in ('capital', 'offshore_income_gain')
            if task['asset_category'] == 'OPT':
                supported = supported and (decision['tax_treatment'], decision['sa108_category'], decision['offshore_fund_status']) == (
                    'capital', 'other_property_assets_and_gains', 'not_offshore_fund')
            entry['decision'] = decision
            entry['handled'] = bool(supported)
        task['pending_dates'] = tuple(sorted(d for d, e in task['dates'].items() if not e['handled']))
    return list(work.values())


def treatment_rows(work, pending=None):
    rows = []
    for task in work:
        for day, entry in sorted(task['dates'].items()):
            if pending is not None and (not entry['handled']) != pending:
                continue
            decision = entry['decision']
            rows.append({'Investment': task['label'], 'Instrument': task['symbols'], 'Broker identity': json.loads(task['key'])[-1],
                'Type': 'Options' if task['asset_category'] == 'OPT' else 'Shares / fund',
                'Event date': day.isoformat(), 'Status': 'Saved answer reused' if entry['handled'] and decision['user_confirmed'] else
                'Standard option capital treatment' if entry['handled'] and task['asset_category'] == 'OPT' else
                'HMRC reporting-fund match' if entry['handled'] and decision['offshore_fund_status'] == 'reporting_fund' else
                'Ordinary-share broker default' if entry['handled'] else 'Treatment needed',
                'Treatment': decision['tax_treatment'] if decision else 'Not decided',
                'Reason': decision['provenance'] if decision else '', 'Security': task['key']})
    return rows


def save_needed_treatments(db, work, keys, treatment, reason, period=None):
    """One click, separate backend decisions; existing covered scopes stay intact."""
    tasks = {t['key']: t for t in work}
    outcomes = []
    for key in keys:
        task = tasks[key]
        intervals = [period] if period is not None else [(d, d) for d in task['pending_dates']]
        for start, end in intervals:
            try:
                current = classification_at(db, key, start)
                # Exact covered answers are reused without even an INSERT.
                if start == end and current and (current['tax_treatment'], current['sa108_category'], current['offshore_fund_status']) == treatment:
                    outcomes.append((key, start, None, 'Reused', ''))
                    continue
                saved = save_classification(db, key, start, end, *treatment, provenance=reason)
                outcomes.append((key, start, saved, 'Saved', ''))
            except Exception as error:
                outcomes.append((key, start, None, 'Not saved', str(error)))
    return outcomes


def issue_family(code, message):
    if code == 'saved_distribution_date':
        return 'spinoff', 'Please check your saved distribution date', 'Review your saved decision and check the distribution date.'
    if code == 'source_review' and 'Corporate action TC' in message:
        return 'merger', 'Review the share merger', 'Review the source legs and choose an evidenced UK treatment; no acquisition cost or cash settlement is assumed.'
    if code=='source_review' and 'Corporate action SO' in message:
        return 'spinoff','Review the spin-off treatment and valuation','Open the source-linked spin-off review. Establish the UK treatment and qualifying valuation evidence; no carryover or dividend treatment is inferred.'
    if code == 'capital_event_review' and message.startswith('Taxable share distribution:'):
        return 'spinoff','Complete the share distribution review','Open the spin-off review to supply the missing treatment, distribution-date market value or FX evidence.'
    if code == 'capital_event_review':
        return 'history','Review the exceptional capital event','Open Opening holdings for the source-linked broker-removal and documented dissolution reviews. No loss date or amount is inferred from a broker label.'
    if code == 'securities_transfer_history':
        return 'history', 'Review securities transfers and original costs', 'Open Opening holdings to review imported incoming acquisitions and internal transfer ownership. These facts apply across tax years; transfer values are not verified UK costs.'
    if code == 'opening_positions':
        return 'history', 'Complete your starting shares and funds', 'Open Historical records & starting holdings. Confirm a genuine zero start, or enter the starting quantities and UK tax costs, then confirm the complete list.'
    if code == 'option_starting_positions':
        return 'history', 'Save your option starting-history answer', 'Open the separate Options at the start section and save its answers. Saving account and share-history details does not save the option form.'
    if code in ('account_history', 'income_history', 'history_coverage', 'option_history'):
        return 'history', 'Resolve the statement coverage requirements', 'Review the exact missing dates or history boundary below. Import missing records, or explicitly confirm an empty interval only where that is true.'
    if code == 'commission_rebate_qualification':
        return 'caveat', 'Unallocated commission rebate qualification', 'Rebate amounts remain disclosed and unallocated. No tax cost or fee deduction is invented; further trade-allocation evidence is needed to change the reviewed inputs.'
    if code == 'income_prior_period':
        return 'caveat', 'Withholding attributed to an earlier year', 'Original correction legs, source references and period/FX treatment remain in the original UK year. They are not counted again in this year. Any previously claimed credit remains a separate review.'
    if code in ('historical_completeness', 'option_initial_history'):
        return 'caveat', 'Initial history qualification', 'Retained initial-history limitation; available numerical results are reconstructed from source records. This does not independently verify the full historical record.'
    if code == 'share_calculation' and message in RETAINED_CAVEATS:
        return 'caveat', 'Known historical qualification', 'Existing qualification retained; no repeat approval is requested. Results remain qualified.'
    if code == 'income_ftcr_attribution':
        return 'ftcr', 'Foreign tax credit review is separate', 'Review credit eligibility and treaty limits separately before making a claim. Independently calculated income remains available; this does not approve a claim.'
    if code == 'share_calculation' and 'outside-IBKR history gap' in message:
        return 'history', 'Earlier outside-IBKR history is missing', 'Import the earlier account history or supply reviewed opening evidence; a completeness checkbox cannot replace missing purchases.'
    if code == 'missing_acquisition_history':
        return 'calculation', 'Missing acquisition history for this share holding', 'Import the original acquisitions or supply supported initial-history inputs for this holding. A new annual opening declaration cannot replace missing costs.'
    if code in ('option_event_history', 'option_lifecycle', 'option_source_value'):
        return 'calculation', 'Resolve this option contract or source deficiency', 'Inspect the affected contract and source records. Import missing openings or financial inputs, or use the existing supported identity/bridge review. No premium or cost is assumed to be zero.'
    if code in ('share_classification', 'investment_classification', 'option_tax_treatment'):
        return 'treatment', 'Confirm the treatment on the affected event dates', 'Use an applicable saved answer or confirm a treatment for the selected dates below.'
    if code == 'fund_payment_evidence':
        return 'income', 'Find evidence for this fund payment', message
    if code in INCOME_CODES:
        return 'income', 'Confirm the treatment of these payments and linked tax entries', 'Set a reusable treatment under Reusable fund and income treatments, or save an individual source exception below. Review linked tax legs together.'
    if code.startswith('income_fx'):
        return 'fx', 'Supply the missing exchange-rate evidence', 'Import the missing daily rate or explicitly review a supported rate date for these cash sources.'
    if code in ('interest_classification', 'interest_input'):
        return 'interest', 'Confirm the type of interest received', 'Choose the supported interest treatment for the selected payments.'
    if code == 'cash_treatment':
        return 'cash', 'Review cash movements', 'Check the broker descriptions and amounts before choosing a treatment.'
    if code in ('source_version_selection', 'income_source_selection', 'futures_source_version'):
        return ('conflict', 'Confirm the correct record with IBKR evidence',
                'Compare the imported records. The affected figures require a broker-confirmed version. '
                'You can leave the difference open while you obtain evidence.')
    if code == 'share_fee_policy':
        return ('history', 'Check the recorded fees for this investment',
                'Review the broker transaction and confirm whether the recorded fees are allowable.')
    if code in ('option_starting_positions', 'opening_positions', 'investor_confirmations', 'investor_scope',
            'account_universe', 'account_taxability', 'residence', 'share_fee_policy') or 'history' in code or 'coverage' in code:
        return 'history', 'Confirm investor accounts and history', 'Open Historical records & starting holdings and review the saved account, residence and history details. Import earlier records where needed.'
    if code == 'share_eri_basis':
        return 'fund_basis', 'Supply the fund cost-basis evidence', 'Review the actual disposal and record a source-bound nil adjustment only if it is evidenced; otherwise numerical evidence is still required.'
    return 'evidence', 'Supporting evidence is still needed', 'Inspect the explanation and affected records below. No generic acknowledgement will clear this requirement.'


def exception_questions(needs, data):
    """Group shared causes while retaining all original issues and exact sources."""
    by_ref = {ref: item for item in data['items'] for ref in item['sources']}
    grouped = {}
    for category, issue in needs:
        route, title, action = issue_family(issue.code, issue.message)
        if issue.code in ('option_starting_positions', 'opening_positions', 'investor_confirmations',
                'investor_scope', 'account_universe', 'account_taxability', 'residence'):
            section = 'Investor confirmations'
        elif (issue.code in ('historical_completeness', 'option_initial_history') or
                'history' in issue.code and issue.code not in ('missing_acquisition_history', 'option_event_history') or
                'coverage' in issue.code):
            section = 'Historical coverage'
        elif route in ('calculation', 'evidence', 'fund_basis'):
            section = 'Calculation deficiencies'
        else:
            section = 'Investor treatment decisions' if route in ('income', 'interest', 'treatment', 'cash') else 'Other review requirements'
        refs = set(issue.source_refs)
        contexts = set()
        scoped_refs = {}
        if route in ('history', 'caveat'):
            family = ('shares_start' if issue.code == 'opening_positions' else
                      'options_start' if issue.code == 'option_starting_positions' else
                      'coverage' if issue.code in ('account_history', 'income_history', 'history_coverage', 'option_history') else '')
            contexts.add(('', family, 'Portfolio'))
        elif route == 'fx':
            contexts.add(('', issue.message, 'Shared currency / rate date'))
        elif issue.code == 'option_tax_treatment':
            contexts.add(('', 'standard_options', 'Standard option contracts'))
        else:
            for pair in pairs(refs):
                row, item = data['sources'].get(pair), by_ref.get(pair)
                if row:
                    attrs = row['attrs']
                    identity = item['security_key'] if item else attrs.get('conid', '')
                    if route in ('cash', 'interest'):
                        identity = attrs.get('type', '') + ':' + attrs.get('currency', '')
                    if route == 'conflict':
                        identity = str(pair[0])
                    label = attrs.get('type', 'Cash') + ' / ' + attrs.get('currency', '') if route in ('cash', 'interest') else (item['label'] if item else attrs.get('type', 'Unidentified source'))
                    account = row['account']
                    # A reusable security policy spans accounts; group its
                    # dependent source messages without changing backend routing.
                    if route == 'income' and identity:
                        account = ''
                    if route == 'interest' and issue.code == 'interest_classification' and 'MANAGED SECURITIES (SYEP) INTEREST' in attrs.get('description', '').upper():
                        account, identity, label = '', 'identified_syep', 'Identified securities-lending interest (all currencies)'
                    context = (account, identity or '', label)
                    contexts.add(context)
                    scoped_refs.setdefault(context, set()).add(SourceRef(str(pair[0]), str(pair[1])))
        if not contexts:
            contexts.add((getattr(issue, 'account_id', ''), '', 'Portfolio'))
        for account, identity, label in contexts:
            # Income dependencies share one security-level question; distinct
            # correction concerns remain visible in the retained code/message set.
            key = (section, route, account, identity, issue.message if route in ('caveat', 'evidence') else '')
            q = grouped.setdefault(key, dict(section=section, route=route, title=title, action=action, account=account or 'All relevant accounts',
                label=label, identity=identity, categories=set(), codes=set(), messages=set(), refs=set()))
            q['categories'].add(category)
            q['codes'].add(issue.code)
            q['messages'].add(issue.message)
            q['refs'].update(scoped_refs.get((account, identity, label), refs))
    return list(grouped.values())


def affected_rows(refs, data):
    rows = []
    for pair in sorted(pairs(refs)):
        source = data['sources'].get(pair)
        if source:
            attrs = source['attrs']
            try:
                day = source_day(source).isoformat()
            except (ValueError, KeyError):
                day = attrs.get('dateTime', attrs.get('tradeDate', 'Unknown'))
            rows.append({'Account': source['account'], 'Investment': attrs.get('symbol', ''), 'Date': day,
                'Type': attrs.get('type', attrs.get('buySell', source['kind'])), 'Currency': attrs.get('currency', ''),
                'Source amount': attrs.get('amount', attrs.get('proceeds', 'Not supplied')),
                'Broker description': attrs.get('description', ''),
                'Broker action': attrs.get('actionID', ''), 'Source': '{}:{}'.format(*pair)})
    return rows


def selected_cash(db, year, refs):
    profile = load_share_confirmations(db)
    if profile is None:
        raise ValueError('Save investor scope first')
    path = next(row[2] for row in db.execute('PRAGMA database_list') if row[1] == 'main')
    ledger = _ledger(Path(path), profile)
    selected = {e.source: e for e in ledger.events if e.source in set(refs)}
    if set(selected) != set(refs):
        raise ValueError('Source versions changed or are outside the saved selection. Recalculate before saving.')
    return path, selected


def save_cash_fx_date(db, year, refs, rate_date, reason, *, expected_revision=None):
    path, events = selected_cash(db, year, refs)
    if not refs or not reason.strip():
        raise ValueError('Select cash sources and give a review reason')
    if any(e.broker_type not in ('Dividends', 'Payment In Lieu Of Dividends', 'Withholding Tax') for e in events.values()):
        raise ValueError('Alternate FX dates are supported for distribution/withholding cash, not interest or trades')
    reviews = tuple(CashFxDateReview(e.source, e.event_date, e.currency, rate_date, reason, True) for e in events.values())
    # Existing API validates source date/currency and actual imported FX evidence.
    rates = read_ibkr_cash_rates(path, tuple(events.values()), reviews)
    from cgt_db.income_fx import daily_cash_rate
    for e in events.values():
        daily_cash_rate(rates, e.currency, rate_date)
    old, unused = load_income_reviews(db, year)
    save_income_reviews(db, year, replace(old, fx_dates=tuple(r for r in old.fx_dates if r.source not in events) + reviews),
                        expected_revision=expected_revision)


def save_payment_answers(db, year, refs, kind, category, reason, *, expected_revision=None):
    unused_path, events = selected_cash(db, year, refs)
    if not refs or not reason.strip():
        raise ValueError('Select the affected payments and give a review reason')
    old, unused = load_income_reviews(db, year)
    period = '{}/{}'.format(year, str(year + 1)[-2:])
    values = []
    catalogue = ({item['security_key']: item for item in investments(db)}
                 if kind == 'reporting' and category == 'taxable_fund_interest' else {})
    for event in events.values():
        if kind == 'reporting':
            allowed = ('taxable_dividend', 'taxable_fund_interest', 'uk_reit_pid') if event.broker_type in DISTRIBUTION_TYPES else (
                ('foreign_withholding', 'uk_pid_tax') if event.broker_type == 'Withholding Tax' else ())
            if category not in allowed:
                raise ValueError('Choose a compatible full-source distribution or withholding category')
            decision = IncomeReportingDecision(event.source, period, category, reason, reason, True)
            if category == 'taxable_fund_interest' and decision not in old.reporting:
                from cgt_db.investor_policies import require_fund_income_reference
                from cgt_matching.application_income_policy import fund_payment
                key = json.dumps(['IBKR', 'STK', 'conid', event.conid], separators=(',', ':'))
                item = catalogue.get(key, {})
                treatment = classification_at(db, key, event.event_date, catalogue.values()) if item else None
                if not fund_payment(event, item, treatment):
                    raise ValueError('Choose an identified fund payment for a fund savings treatment.')
                require_fund_income_reference(reason)
            values.append(decision)
        elif kind == 'interest':
            if event.broker_type not in ('Broker Interest Received', 'Broker Interest Paid') or category not in (
                    'ordinary_credit_interest', 'securities_lending_interest', 'debit_interest'):
                raise ValueError('Choose a supported interest category for interest sources only')
            treatment = 'excluded_non_deducted' if category == 'debit_interest' else 'taxable'
            values.append(InterestDecision(event.source, year, category, treatment, reason, reason, True))
        elif kind == 'cash':
            if category not in ('excluded', 'unresolved'):
                raise ValueError('Cash coverage decisions may exclude or remain unresolved, never manufacture calculated values')
            if not date(year, 4, 6) <= event.event_date <= date(year + 1, 4, 5):
                raise ValueError('Cash movements must belong to the selected tax year.')
            values.append(CashCoverageDecision(event.source, year, category, reason, reason, reason, reason, True))
        else:
            raise ValueError('Unsupported payment review')
    field = {'reporting': 'reporting', 'interest': 'interest', 'cash': 'cash'}[kind]
    # All selected sources are validated before this single existing atomic API.
    selected_canonical = {source.canonical_id for source in events}
    updated = tuple(r for r in getattr(old, field) if r.source.canonical_id not in selected_canonical) + tuple(values)
    save_income_reviews(db, year, replace(old, **{field: updated}), expected_revision=expected_revision)
