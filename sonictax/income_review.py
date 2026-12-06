# Copyright (C) 2026 TheBlueSonic-Coder
# SPDX-License-Identifier: GPL-3.0-only

"""Existing reporting questions, scoped to investment review or Export FTCR."""
from collections import OrderedDict
from dataclasses import replace
from datetime import date
from decimal import Context, Decimal, localcontext
import json
import hashlib

from application_store import application_connection
from cgt_db.annual_income import InterestReportingDecision
from cgt_db.ftcr_review import FtcrEligibilityDecision
from cgt_db.income_reporting import FOREIGN_WITHHOLDING
from cgt_db.treaty_defaults import COUNTRIES
from cgt_matching.application_income import load_income_reviews, save_income_reviews, _ledger, _group
from cgt_matching.application_income_reporting import historical_interest_path
from cgt_matching.application_confirmations import load_share_confirmations
from review_notes import decision_reference

PAYMENT_LABELS = {'portfolio_dividend':'Ordinary portfolio dividends', 'pil':'Payments in lieu',
    'property_dividend':'Property / REIT distributions', 'other_distribution':'Other special distributions'}


def reporting_token(year, question, index):
    suffix = (hashlib.sha256(repr(question['scope']).encode()).hexdigest()[:12]
        if question['code']=='interest_reporting' else str(index))
    return '{}_{}_{}'.format(year,question['code'],suffix)


def earlier_interest_answer(directory, year, income, account, kind, evidence_directory=None):
    """Suggest accepted evidence; never extend its approval without a save.

    Historical files are considered only for a saved reviewed owner/account.
    Check their cited events and classifications before offering a prefill;
    ambiguous answers are not collapsed into a new country decision.
    """
    from cgt_matching.models import SourceRef
    events = {e.source:e for e in income.ledger.events}
    with application_connection(directory) as db:
        profile = load_share_confirmations(db)
        for old_year, request in sorted(profile.reviewed_requests.items(), reverse=True):
            assignment = request.account_assignments.get(account)
            if (old_year >= year or assignment is None or not assignment.taxable_account_confirmed
                    or (assignment.owner_id,assignment.capacity) != (profile.owner_id,profile.capacity)):
                continue
            reviews, unused = load_income_reviews(db, old_year)
            classes = {d.source:d.category for d in reviews.interest if d.reviewed}
            root = evidence_directory if evidence_directory is not None else directory
            path = historical_interest_path(root, old_year)
            if not path.is_file():
                continue
            try:
                raw = json.loads(path.read_text(encoding='utf8'))
                if raw.get('tax_year_start') != old_year or not isinstance(raw.get('decisions'),list):
                    continue
                matches = set()
                for row in raw['decisions']:
                    if row.get('account_id') != account or row.get('calculated_category') != kind:
                        continue
                    source = SourceRef(str(row['canonical_id']),str(row['version_id']))
                    event = events.get(source)
                    if (event is None or classes.get(source) != kind or event.account_id != account
                            or event.broker_type != 'Broker Interest Received' or row.get('reviewed') is not True
                            or row.get('reporting_mapping_complete') is not True
                            or row.get('event_date') != str(event.event_date)
                            or row.get('original_description') != dict(event.attributes).get('description','')
                            or not all(isinstance(row.get(k),str) and row[k].strip() for k in
                                ('country_code','country_name','evidence','qualification','approval_provenance'))):
                        continue
                    country = row['country_code']
                    if (len(country) != 2 or not country.isalpha() or not country.isupper()
                            or (kind == 'ordinary_credit_interest' and (row.get('reporting_category'),country=='GB') not in
                                (('uk_interest',True),('foreign_interest',False)))
                            or (kind == 'securities_lending_interest' and
                                (row.get('reporting_category') != 'foreign_miscellaneous_income' or country=='GB'))):
                        continue
                    matches.add(tuple(row[k] for k in ('country_code','country_name','evidence','qualification')))
                if len(matches) == 1:
                    country,name,evidence,qualification = next(iter(matches))
                    return dict(country=country,country_name=name,period=old_year,
                        evidence=evidence+'; '+qualification,qualification=qualification)
            except (OSError,ValueError,KeyError,TypeError,AttributeError):
                continue
    return None


def reporting_questions(income, scope='all'):
    """Count the same scoped questions that the interface actually renders."""
    page_scope = scope
    if income is None:
        return []
    by_source = {e.source:e for e in income.ledger.events}
    grouped = OrderedDict()
    issues = tuple(getattr(income, 'reporting_requirements', ())) + tuple(
        q for q in income.requirements if q.code in ('income_prior_period_review', 'fund_payment_evidence'))
    for issue in issues:
        credit = issue.code.startswith('ftcr_')
        if (page_scope == 'income' and credit) or (page_scope == 'ftcr' and not credit):
            continue
        refs = set(issue.source_refs)
        sample = next((by_source[s] for s in refs if s in by_source), None)
        if issue.code == 'interest_reporting':
            facts = (income.interest or income.provisional_interest).taxable_facts
            kind = next((f.category for f in facts if f.source in refs), '')
            scope = (issue.account_id, kind)
        elif issue.code == 'ftcr_conditions':
            scope = ()
        elif issue.code in ('ftcr_pil', 'ftcr_treaty'):
            from cgt_matching.application_income_reporting import source_country, payment_type
            from cgt_matching.application_income import _tax_country
            key = _group(sample) if sample else None
            members = [e for e in income.ledger.events if _group(e) == key]
            country = next((i.country_code for i in income.ftcr_items if _group(i)==key),None)
            if country is None:
                country = next((f.country_code for f in getattr(income,'source_facts',()) if f.source in refs and f.country_code),None)
            country = country or source_country(members, _tax_country)
            scope = (country,payment_type(members)) if issue.code=='ftcr_treaty' else (country,)
        elif issue.code == 'income_prior_period_review':
            scope = (issue.message.split('dates:')[-1][:5],)
        else:
            scope = (_group(sample) if sample else ('', '', '', ''),)
        key = (issue.code, scope)
        q = grouped.setdefault(key, dict(code=issue.code, scope=scope, refs=set(), messages=set()))
        q['refs'].update(refs)
        q['messages'].add(issue.message)
    return list(grouped.values())


def ftcr_questions(income):
    """Show the existing review requirements beside the tax they affect."""
    if income is None:
        return []
    events = {event.source: event for event in income.ledger.events}
    conversions = {row.source: row.exact_gbp for row in income.conversions}
    reversed_tax = {leg.source for group in income.reconciliations if not group.source_net_withholding
                    for leg in group.withholding}
    foreign_tax = {row.source for row in income.reporting_decisions
                   if row.category == FOREIGN_WITHHOLDING and row.source not in reversed_tax}
    questions = reporting_questions(income, scope='ftcr')
    for question in reporting_questions(income, scope='income'):
        if question['code'] != 'income_country':
            continue
        groups = {_group(events[ref]) for ref in question['refs'] if ref in events}
        tax = {ref for ref in foreign_tax if ref in events and _group(events[ref]) in groups}
        if tax:
            questions.append(dict(question, refs=question['refs'] | tax))
    for issue in income.requirements:
        if issue.code in ('withholding_attribution', 'income_correction_review', 'income_correction_or_attribution'):
            questions.append(dict(code=issue.code, scope=tuple(issue.source_refs), refs=set(issue.source_refs),
                                  messages={issue.message}))
    covered = {ref for item in income.ftcr_items for ref in item.withholding_sources}
    known_questions = {ref for question in questions for ref in question['refs']}
    for ref in sorted(foreign_tax - covered - known_questions):
        if conversions.get(ref):
            questions.append(dict(code='withholding_attribution', scope=(ref,), refs={ref},
                                  messages={'The broker tax charge has no completed link to an eligible income group.'}))
    for question in questions:
        refs = question['refs']
        tax = refs & foreign_tax
        if question['code'] in ('withholding_attribution', 'income_correction_review', 'income_correction_or_attribution'):
            tax = {ref for ref in refs if ref in events and events[ref].broker_type == 'Withholding Tax'}
        question['withholding_sources'] = tax
        with localcontext(Context(prec=200)):
            question['withholding_gbp'] = (-sum((conversions[ref] for ref in tax), Decimal(0))
                                           if tax and tax <= conversions.keys() else None)
    return questions


def ftcr_question_reason(question):
    code = question['code']
    if code == 'ftcr_treaty':
        if any(message.startswith('Treaty scope changes') for message in question['messages']):
            return 'Treaty limits differ across payment dates in this broker group. Review the group as a whole.'
        country, payment = question['scope']
        country = COUNTRIES.get(country, country) or 'the source country'
        payment = PAYMENT_LABELS.get(payment, 'distributions').lower()
        return f'Missing applicable treaty rule for {country} {payment} on the payment dates.'
    if code == 'ftcr_conditions':
        return 'Missing investor information about treaty residence and beneficial ownership on the payment dates.'
    if code == 'ftcr_pil':
        return 'Review whether the broker evidence establishes foreign tax on these payments in lieu.'
    if code == 'income_country':
        return 'Missing source-country evidence for the payments linked to this withholding.'
    return ' '.join(sorted(question['messages']))


def save_eligibility(db, year, refs, country, status, reason, pil=False, *, expected_revision=None):
    if not refs:
        raise ValueError('Select at least one group to review.')
    if status not in ('qualifying_candidate', 'excluded', 'pending_review'):
        raise ValueError('Choose the credit eligibility for the selected groups.')
    if len(country) != 2 or not country.isalpha() or not country.isupper():
        raise ValueError('Enter a two-letter country code in capital letters.')
    reference = decision_reference(reason)
    profile = load_share_confirmations(db)
    database = next(r[2] for r in db.execute('PRAGMA database_list') if r[1] == 'main')
    ledger = _ledger(database, profile)
    keys = {_group(e) for e in ledger.events if e.source in refs}
    sources = {e.source for e in ledger.events}
    if not set(refs) <= sources:
        raise ValueError('A selected source changed; reload')
    old, unused = load_income_reviews(db, year)
    values = [d for d in old.ftcr if _group(d) not in keys]
    for key in sorted(keys):
        members = [e for e in ledger.events if _group(e) == key and e.broker_type in
            ('Dividends','Payment In Lieu Of Dividends','Withholding Tax')]
        if not any(e.broker_type in ('Dividends','Payment In Lieu Of Dividends') and
                date(year,4,6)<=e.event_date<=date(year+1,4,5) for e in members):
            raise ValueError('The selected distribution group belongs to a different tax year')
        if not {e.source for e in members} <= set(refs):
            raise ValueError('Review every current leg of each selected action group')
        values.append(FtcrEligibilityDecision(*key, country, status, reference, reference, pil, True))
    save_income_reviews(db, year, replace(old, ftcr=tuple(values)),
        reconfirm_groups=tuple(('ftcr', k) for k in keys), expected_revision=expected_revision)


def save_interest_mapping(db, year, income, refs, country, country_name, evidence):
    if not evidence.strip() or not refs or income.tax_year_start != year:
        raise ValueError('Select interest sources and provide country evidence')
    interest = income.interest or income.provisional_interest
    events = {e.source:e for e in income.ledger.events}
    facts = {f.source:f for f in interest.taxable_facts}
    if not set(refs) <= set(facts):
        raise ValueError('Interest calculation/source selection changed')
    values = []
    for source in sorted(refs):
        fact, event = facts[source], events[source]
        reporting = ('foreign_miscellaneous_income' if fact.category == 'securities_lending_interest'
            else 'uk_interest' if country == 'GB' else 'foreign_interest')
        if reporting == 'foreign_miscellaneous_income' and country == 'GB':
            raise ValueError('UK-source lending-fee reporting needs separate supported treatment')
        values.append(InterestReportingDecision(source, year, country, country_name, reporting,
            evidence, True, fact.account_id, fact.event_date, dict(event.attributes).get('description',''),
            fact.category, evidence, 'Investor source-country reporting decision; income category unchanged', evidence, True))
    old, unused = load_income_reviews(db, year)
    canonical = {s.canonical_id for s in refs}
    save_income_reviews(db, year, replace(old, interest_reporting=tuple(
        d for d in old.interest_reporting if d.source.canonical_id not in canonical)+tuple(values)))
