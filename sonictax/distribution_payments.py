# Copyright (C) 2026 TheBlueSonic-Coder
# SPDX-License-Identifier: GPL-3.0-only

"""Read projections and revision-bound commands for cash distributions and PIL."""
from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from application_store import application_connection
from cgt_db.cash_ledger import DISTRIBUTION_TYPES, link_withholding
from cgt_db.investor_policies import load_policy_settings, save_income_policy
from cgt_db.repository import StaleRevision, database_revision
from cgt_matching.application_income import load_income_reviews
from cgt_matching.application_income_policy import FUND_PAYMENT_EVIDENCE, fund_payment
from cgt_matching.models import SourceRef
from funds_income import ClassificationSave
from holdings_actions import HoldingsRevision
from review_notes import decision_reference, editable_note
from application_review import save_payment_answers, source_day


POLICY_SCOPES = {'distribution': 'Fund distributions', 'pil': 'Payments in lieu'}
PAYMENT_TREATMENTS = {'taxable_dividend': 'Taxable dividend (full source cash)',
                      'taxable_fund_interest': 'Fund distribution treated as savings',
                      'uk_reit_pid': 'UK property income distribution'}
PAYMENT_REVIEW_CODES = {'income_classification', FUND_PAYMENT_EVIDENCE}


def policy_periods(settings):
    return tuple(p for p in settings['income'] if p['kind'] in POLICY_SCOPES)


def replaced_policies(settings):
    return {p['supersedes'] for p in policy_periods(settings)}


@dataclass(frozen=True)
class PolicyEdit:
    kind: str
    key: str
    treatment: str | None
    start: str
    end: str = ''
    reason: str = ''
    policy_id: int | None = None

    @classmethod
    def from_saved(cls, row):
        return cls(row['kind'], row['security_key'], row['treatment'], row['effective_from'],
                   row['effective_to'] or '', editable_note(row['reason']), row['id'])


@dataclass(frozen=True)
class PaymentEdit:
    source: SourceRef
    category: str | None
    reason: str
    confirmed: bool = False

    @classmethod
    def from_saved(cls, row):
        return cls(row.source, row.category, editable_note(row.decision_reference))


def reporting_answers(reviews):
    return {d.source: d for d in reviews.reporting if d.category in PAYMENT_TREATMENTS}


def exceptional_bindings(reviews):
    return {d.source.canonical_id for d in reviews.cash} | {
        d.distribution_source.canonical_id for d in (*reviews.uk, *reviews.issuer)}


def _date(value):
    try:
        day = date.fromisoformat(value)
        if day.isoformat() == value:
            return day
    except ValueError:
        pass
    raise ValueError('Enter effective dates in YYYY-MM-DD format.')


def submit_distribution_edit(directory, revision, year, edit):
    """An unchanged edit is read-only; changed edits use the shared validators."""
    try:
        with application_connection(directory) as db:
            if str(Path(directory).resolve()) != revision.store or database_revision(db) != revision.digest:
                raise StaleRevision('Saved inputs changed. Reopen the editor before saving again.')
            if isinstance(edit, PolicyEdit):
                settings = load_policy_settings(db)
                old = next((p for p in policy_periods(settings) if p['id'] == edit.policy_id
                            and p['id'] not in replaced_policies(settings)), None)
                if edit.policy_id is not None and (not old or (old['kind'], old['security_key']) != (edit.kind, edit.key)):
                    raise StaleRevision('This policy period has changed. Reopen it before saving again.')
                if old and edit == PolicyEdit.from_saved(old):
                    return ClassificationSave('unchanged', 'Policy unchanged. Current results are retained.')
                if edit.kind not in POLICY_SCOPES:
                    raise ValueError('Choose a distribution or PIL policy.')
                start, end = _date(edit.start), _date(edit.end) if edit.end else None
            else:
                reviews, _ = load_income_reviews(db, year)
                old = reporting_answers(reviews).get(edit.source)
                if old and (edit.category, edit.reason) == (old.category, editable_note(old.decision_reference)):
                    return ClassificationSave('unchanged', 'Payment decision unchanged. Current results are retained.')
                if edit.category not in PAYMENT_TREATMENTS or not edit.confirmed:
                    raise ValueError('Choose the treatment and confirm this payment.')
        with application_connection(directory, writable=True) as db:
            if isinstance(edit, PolicyEdit):
                save_income_policy(db, edit.kind, edit.key, start, end, edit.treatment,
                                   decision_reference(edit.reason.strip()),
                                   edit.policy_id, expected_revision=revision.digest)
            else:
                save_payment_answers(db, year, (edit.source,), 'reporting', edit.category, decision_reference(edit.reason),
                                     expected_revision=revision.digest)
    except StaleRevision as error:
        return ClassificationSave('stale', str(error))
    except ValueError as error:
        return ClassificationSave('invalid', str(error))
    return ClassificationSave('saved', 'Treatment saved. Results are updating.')


def distribution_events(income):
    if income is None:
        return {}
    start = date(income.tax_year_start, 4, 6)
    end = min(date(income.tax_year_start + 1, 4, 5), income.evidence_cutoff)
    return {event.source: event for event in income.ledger.events
            if event.broker_type in DISTRIBUTION_TYPES and start <= event.event_date <= end}


def treatment_requirements(category):
    """Project cash classification and dated fund evidence questions by source."""
    events = distribution_events(category.result)
    found = defaultdict(list)
    for item in category.requirements + (category.result.requirements if category.result else ()):
        if item.code in PAYMENT_REVIEW_CODES:
            for ref in item.source_refs:
                if ref in events and item not in found[ref]:
                    found[ref].append(item)
    return found


@dataclass(frozen=True)
class Payment:
    source: SourceRef
    investment: str
    day: date | None
    broker_type: str
    amount: str
    currency: str
    treatment: str
    provenance: str
    saved: object
    notes: tuple
    requirements: tuple
    editable: bool
    withholding: tuple
    fund_evidence_required: bool = False
    classification_state: str | None = None

    @property
    def action(self):
        if self.saved and self.editable:
            return 'Edit'
        if self.editable and any(q.code in PAYMENT_REVIEW_CODES for q in self.requirements):
            return 'Review'
        return 'View'


@dataclass
class DistributionDraft:
    revision: HoldingsRevision
    edit: PolicyEdit | PaymentEdit | None
    payment: Payment | None = None
    message: str = ''
    stale: bool = False


def payments(inventory, category, requirements):
    income = category.result if category else None
    events = distribution_events(income)
    answers = reporting_answers(inventory.reviews)
    decisions = {d.source: d for d in income.reporting_decisions} if income else {}
    cash = {d.source: d for d in inventory.reviews.cash}
    uk = {d.distribution_source: d for d in inventory.reviews.uk}
    issuer = {d.distribution_source: d for d in inventory.reviews.issuer}
    needs, linked = defaultdict(list), defaultdict(list)
    exclusions = {fact.source: fact for fact in income.cash_manifest.facts
                  if fact.status == 'excluded' and fact.broker_type in DISTRIBUTION_TYPES} if income else {}
    for q in requirements:
        for ref in q.source_refs:
            needs[ref].append(q)
    if income:
        for link in link_withholding(income.ledger):
            for ref in link.distribution_sources:
                linked[ref].append(link.withholding_source)
        for group in income.reconciliations:
            for leg in group.distributions:
                for tax in group.withholding:
                    if tax.source not in linked[leg.source]:
                        linked[leg.source].append(tax.source)

    rows = []
    source_investments = {SourceRef(str(tid), str(vid)): item for item in inventory.investments
                          for tid, vid in item['sources']}
    current_versions = {ref.canonical_id for ref in events}
    fund_states = dict(getattr(income, 'fund_income_classifications', ()))
    other_bindings = exceptional_bindings(inventory.reviews)
    for ref in dict.fromkeys((*events, *answers, *cash, *uk, *issuer)):
        source = inventory.sources.get(ref, {})
        attrs = source.get('attrs', {})
        event = events.get(ref)
        kind = event.broker_type if event else attrs.get('type')
        if kind not in DISTRIBUTION_TYPES:
            continue
        try:
            day = event.event_date if event else source_day(source)
        except (KeyError, ValueError):
            day = None
        saved = answers.get(ref)
        decision = decisions.get(ref)
        stale_version = ((not event and (ref.canonical_id in current_versions or income is not None))
                         or any(q.code == 'income_source_review' for q in needs[ref]))
        other = tuple(d for d in (cash.get(ref), uk.get(ref), issuer.get(ref)) if d)
        if decision:
            treatment, provenance = PAYMENT_TREATMENTS[decision.category], decision.decision_reference
        elif ref in exclusions and not stale_version:
            treatment, provenance = 'Excluded from income', exclusions[ref].decision_reference
        elif ref in cash and cash[ref].status == 'excluded' and not stale_version:
            treatment, provenance = 'Excluded from income', cash[ref].decision_reference
        elif saved and not stale_version:
            treatment, provenance = PAYMENT_TREATMENTS[saved.category], saved.decision_reference
        else:
            treatment = 'Saved source needs reconfirmation' if stale_version else 'Treatment unresolved'
            provenance = ''
        # Another editor or calculation may own a conflicting basis, issuer
        # allocation or cash exclusion. Preserve it and show the actual evidence.
        editable = not stale_version and (saved is not None or (
            ref.canonical_id not in other_bindings and ref not in exclusions
            and (decision is not None or (event is not None and
                 any(q.code in PAYMENT_REVIEW_CODES for q in needs[ref])))))
        investment = source_investments.get(ref, {})
        stamp = day.isoformat() if day else ''
        disposal_status = next((d for d in investment.get('decisions', ()) if stamp and
                                d['effective_from'] <= stamp <= (d['effective_to'] or '9999-12-31')), None)
        fund_evidence_required = (any(q.code == FUND_PAYMENT_EVIDENCE for q in needs[ref])
                                  or bool(event and fund_payment(event, investment, disposal_status))
                                  or bool(investment.get('fund_candidate'))
                                  or (disposal_status or {}).get('offshore_fund_status') in
                                  ('reporting_fund', 'non_reporting_fund'))
        state = fund_states.get(ref)
        if state is None and fund_evidence_required and not (decision or saved):
            state = 'unresolved'
        rows.append(Payment(ref, attrs.get('symbol') or 'Unidentified investment', day, kind,
                            attrs.get('amount', str(event.amount) if event else 'Not supplied'),
                            attrs.get('currency', event.currency if event else ''), treatment, provenance,
                            saved, other, tuple(needs[ref]), editable, tuple(
                                (tax, decisions.get(tax)) for tax in linked[ref]), fund_evidence_required, state))
    return sorted(rows, key=lambda p: (p.action != 'Review', not (p.saved or p.notes),
                                       p.investment, p.day or date.min, p.source))
