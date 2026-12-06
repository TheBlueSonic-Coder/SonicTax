# Copyright (C) 2026 TheBlueSonic-Coder
# SPDX-License-Identifier: GPL-3.0-only

"""Interest views and revision-bound commands over existing investor inputs."""
from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path

from application_store import application_connection
from cgt_db.annual_income import InterestReportingDecision
from cgt_db.interest import DEBIT_INTEREST, ORDINARY_INTEREST, SECURITIES_LENDING_INTEREST
from cgt_db.investor_policies import load_policy_settings, save_income_policy
from cgt_db.repository import StaleRevision, database_revision
from cgt_db.treaty_defaults import save_local_rule, validate_local
from cgt_matching.application_income import load_income_reviews, save_income_reviews
from cgt_matching.models import SourceRef
from distribution_payments import PolicyEdit
from funds_income import ClassificationSave, INTEREST_TYPES
from holdings_actions import HoldingsRevision
from review_notes import decision_reference, editable_note
from application_review import save_payment_answers, selected_cash, source_day


ORDINARY = ORDINARY_INTEREST
SYEP = SECURITIES_LENDING_INTEREST
DEBIT = DEBIT_INTEREST
CATEGORIES = {ORDINARY: 'Ordinary credit interest', SYEP: 'SYEP', DEBIT: 'Debit interest'}
REPORTING_RULES = 'interest_reporting_rules'


@dataclass(frozen=True)
class InterestPayment:
    source: SourceRef
    account: str
    day: date | None
    amount: str
    currency: str
    broker_type: str
    fact: object
    mapping: object
    saved_treatment: object
    saved_mapping: object
    saved_cash: object
    requirements: tuple
    selected: bool

    @property
    def action(self):
        if self.requirements:
            return 'Review'
        if self.saved_treatment or self.saved_mapping or self.saved_cash:
            return 'Edit' if self.selected else 'View'
        return 'View'

    @property
    def category(self):
        if self.fact:
            return self.fact.category
        if self.saved_treatment and self.selected:
            return self.saved_treatment.category
        if self.broker_type == 'Broker Interest Paid':
            return DEBIT

    @property
    def treatment_source(self):
        if self.saved_treatment or self.saved_cash:
            return 'Source-specific decision'
        if self.fact:
            if self.fact.decision_reference.startswith('Investor income policy #'):
                return 'Investor policy'
            return 'Automatic default'
        return '—'

    @property
    def reporting_source(self):
        if self.mapping is None:
            return ''
        if self.mapping == self.saved_mapping:
            return 'Source-specific decision'
        reference = self.mapping.decision_reference
        if reference.startswith('Recurring investor reporting rule:'):
            return 'Investor account policy'
        if reference == 'Investor-adjustable IBKR application assumption':
            return 'Application assumption'
        if reference == 'Automatic explicit payer/source-country evidence':
            return 'Broker payer evidence'
        return 'Historical source mapping'


def interest_result(income):
    return (income.interest or income.provisional_interest) if income else None


def interest_payments(inventory, income, requirements):
    start, end = date(inventory.year, 4, 6), date(inventory.year + 1, 4, 5)
    interest = interest_result(income)
    facts = {fact.source: fact for fact in interest.facts} if interest else {}
    mappings = {d.source: d for d in income.interest_reporting_decisions} if income else {}
    events = {e.source: e for e in income.ledger.events if e.broker_type in INTEREST_TYPES
              and start <= e.event_date <= min(end, income.evidence_cutoff)} if income else {}
    reviews = inventory.reviews
    saved_treatments = {d.source: d for d in reviews.interest}
    saved_mappings = {d.source: d for d in reviews.interest_reporting}
    saved_cash = {d.source: d for d in reviews.cash}
    needs = defaultdict(list)
    for item in requirements:
        for ref in item.source_refs:
            needs[ref].append(item)

    versions = defaultdict(list)
    for ref, record in inventory.sources.items():
        if record['kind'] == 'cash' and record['attrs'].get('type') in INTEREST_TYPES:
            versions[ref.canonical_id].append(ref)
    rows = []
    for refs in versions.values():
        for ref in refs:
            record = inventory.sources[ref]
            attrs = record['attrs']
            event = events.get(ref)
            saved = ref in saved_treatments or ref in saved_mappings or ref in saved_cash
            try:
                day = event.event_date if event else source_day(record)
            except (KeyError, ValueError):
                day = None
            if not (event or saved or ref in needs or
                    (income is None and day is not None and start <= day <= end)):
                continue
            selected = event is not None or (income is None and len(refs) == 1)
            rows.append(InterestPayment(ref, record['account'], day, attrs.get('amount', ''),
                                        attrs.get('currency', ''), attrs['type'], facts.get(ref),
                                        mappings.get(ref), saved_treatments.get(ref), saved_mappings.get(ref),
                                        saved_cash.get(ref), tuple(needs.get(ref, ())), selected))
    return rows


@dataclass(frozen=True)
class InterestSourceEdit:
    source: SourceRef
    kind: str
    category: str | None
    evidence: str
    confirmed: bool = False
    country: str = ''
    country_name: str = ''

    @classmethod
    def from_saved(cls, source, kind, decision):
        if kind == 'mapping':
            return cls(source, kind, decision.calculated_category, editable_note(decision.evidence),
                       country=decision.country_code, country_name=decision.country_name)
        if kind == 'cash':
            return cls(source, kind, decision.status, editable_note(decision.reason))
        return cls(source, kind, decision.category, editable_note(decision.decision_reference))


@dataclass(frozen=True)
class InterestRuleEdit:
    account: str
    category: str
    start: str
    end: str = ''
    evidence: str = ''
    country: str = ''
    country_name: str = ''

    @classmethod
    def from_saved(cls, record):
        return cls(record['account'], record['calculated_category'], record['effective_from'],
                   record['effective_to'] or '', editable_note(record['evidence']), record['country'], record['country_name'])


@dataclass
class InterestDraft:
    revision: HoldingsRevision
    edit: InterestSourceEdit | InterestRuleEdit | PolicyEdit | None = None
    payment: InterestPayment | None = None
    rule: dict | None = None
    message: str = ''
    stale: bool = False


def reporting_category(category, country):
    if category == SYEP:
        return 'foreign_miscellaneous_income'
    return 'uk_interest' if country == 'GB' else 'foreign_interest'


def _reporting_fields(edit):
    country = edit.country.strip().upper()
    return dict(calculated_category=edit.category, country=country, country_name=edit.country_name.strip(),
                reporting_category=reporting_category(edit.category, country), evidence=decision_reference(edit.evidence.strip()))


def _source_edit(db, year, draft, edit):
    reviews, _ = load_income_reviews(db, year)
    field = {'mapping': 'interest_reporting', 'treatment': 'interest', 'cash': 'cash'}.get(edit.kind)
    if not field or not draft.payment or draft.payment.source != edit.source or not draft.payment.selected:
        raise ValueError('Reopen a current interest source before editing.')
    values = getattr(reviews, field)
    old = next((d for d in values if d.source == edit.source), None)
    if old and replace(edit, confirmed=False) == InterestSourceEdit.from_saved(edit.source, edit.kind, old):
        return False
    if not edit.confirmed:
        raise ValueError('Confirm the decision for this payment.')
    _, events = selected_cash(db, year, (edit.source,))
    event = events[edit.source]
    if event.broker_type not in INTEREST_TYPES or not date(year, 4, 6) <= event.event_date <= date(year + 1, 4, 5):
        raise ValueError('Choose an interest payment in the selected tax year.')
    description = dict(event.attributes).get('description', '')
    # Match the existing source compatibility checks before saving an exception.
    if event.broker_type == 'Broker Interest Paid':
        allowed = DEBIT if event.amount <= 0 else None
    else:
        allowed = (SYEP if 'MANAGED SECURITIES (SYEP) INTEREST' in description.upper()
                   else ORDINARY) if event.amount >= 0 else None
    if edit.kind == 'mapping':
        fact = draft.payment.fact
        bound_category = fact.category if fact and fact.treatment == 'taxable' else (
            old.calculated_category if old else None)
        if (edit.category not in (ORDINARY, SYEP) or edit.category != allowed or edit.category != bound_category
                or (not fact and old and (old.account_id, old.event_date, old.original_description)
                    != (event.account_id, event.event_date, description))):
            raise ValueError('A current taxable interest category is required for this reporting mapping.')
        record = dict(_reporting_fields(edit), account=event.account_id, effective_from=event.event_date.isoformat(),
                      effective_to=None)
        validate_local({REPORTING_RULES: [record]})
        evidence = record['evidence']
        decision = InterestReportingDecision(
            edit.source, year, record['country'], record['country_name'], record['reporting_category'],
            evidence, True, event.account_id, event.event_date, description, edit.category, evidence,
            'Investor source-country reporting decision; income category unchanged', evidence, True)
        save_income_reviews(db, year, replace(reviews, interest_reporting=tuple(
            d for d in values if d.source.canonical_id != edit.source.canonical_id) + (decision,)),
            expected_revision=draft.revision.digest)
    elif edit.kind == 'treatment':
        if not allowed or edit.category != allowed:
            raise ValueError('The selected treatment is incompatible with the broker type, sign or description.')
        save_payment_answers(db, year, (edit.source,), 'interest', edit.category, decision_reference(edit.evidence.strip()),
                             expected_revision=draft.revision.digest)
    else:
        save_payment_answers(db, year, (edit.source,), 'cash', edit.category, decision_reference(edit.evidence.strip()),
                             expected_revision=draft.revision.digest)
    return True


def submit_interest_edit(directory, draft, year):
    edit, revision = draft.edit, draft.revision
    try:
        with application_connection(directory) as db:
            if str(Path(directory).resolve()) != revision.store or database_revision(db) != revision.digest:
                raise StaleRevision('Saved inputs changed. Reopen the interest decision before saving again.')
            settings = load_policy_settings(db)
            if isinstance(edit, PolicyEdit):
                if (edit.kind, edit.key) != ('syep', ''):
                    raise ValueError('Recurring treatment is supported for identified SYEP.')
                old = next((p for p in settings['income'] if p['id'] == edit.policy_id), None)
                if old and edit == PolicyEdit.from_saved(old):
                    return ClassificationSave('unchanged', 'Decision unchanged. Current results are retained.')
            elif isinstance(edit, InterestRuleEdit) and draft.rule:
                if draft.rule not in settings.get(REPORTING_RULES, ()) or (
                    edit.account, edit.category) != (draft.rule['account'], draft.rule['calculated_category']):
                    raise StaleRevision('The reporting rule changed. Reopen it before saving again.')
                if edit == InterestRuleEdit.from_saved(draft.rule):
                    return ClassificationSave('unchanged', 'Decision unchanged. Current results are retained.')
            elif (isinstance(edit, InterestSourceEdit) and draft.payment and draft.payment.selected
                  and draft.payment.source == edit.source):
                saved = {'treatment': draft.payment.saved_treatment, 'mapping': draft.payment.saved_mapping,
                         'cash': draft.payment.saved_cash}.get(edit.kind)
                if saved and replace(edit, confirmed=False) == InterestSourceEdit.from_saved(edit.source, edit.kind, saved):
                    return ClassificationSave('unchanged', 'Decision unchanged. Current results are retained.')
        with application_connection(directory, writable=True) as db:
            if isinstance(edit, PolicyEdit):
                start, end = date.fromisoformat(edit.start), date.fromisoformat(edit.end) if edit.end else None
                if start.isoformat() != edit.start or (end and end.isoformat() != edit.end):
                    raise ValueError('Use effective dates in YYYY-MM-DD format.')
                save_income_policy(db, 'syep', '', start, end, edit.treatment, decision_reference(edit.reason.strip()),
                                   edit.policy_id, expected_revision=revision.digest)
            elif isinstance(edit, InterestRuleEdit):
                record = dict(_reporting_fields(edit), account=edit.account, effective_from=edit.start,
                              effective_to=edit.end or None)
                if db.execute('SELECT 1 FROM accounts WHERE broker_account_id=?', (edit.account,)).fetchone() is None:
                    raise ValueError('Choose an imported broker account.')
                save_local_rule(db, REPORTING_RULES, record, draft.rule, expected_revision=revision.digest)
            elif isinstance(edit, InterestSourceEdit):
                if not _source_edit(db, year, draft, edit):
                    return ClassificationSave('unchanged', 'Decision unchanged. Current results are retained.')
            else:
                raise ValueError('Choose an interest decision.')
    except StaleRevision as error:
        return ClassificationSave('stale', str(error))
    except ValueError as error:
        return ClassificationSave('invalid', str(error))
    return ClassificationSave('saved', 'Interest decision saved. Results are updating.')


def sort_amount(value):
    try:
        number = Decimal(value)
        return number if number.is_finite() else Decimal(0)
    except InvalidOperation:
        return Decimal(0)
