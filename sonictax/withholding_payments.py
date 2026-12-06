# Copyright (C) 2026 TheBlueSonic-Coder
# SPDX-License-Identifier: GPL-3.0-only

"""Withholding projections and revision-checked commands for existing reviews."""
from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import date
from pathlib import Path

from application_store import application_connection
from review_notes import decision_reference, editable_note
from cgt_db.cash_ledger import DISTRIBUTION_TYPES, INCOME_SOURCE_TYPES, link_withholding
from cgt_db.income_reconciliation import WithholdingAdjustmentDecision, reconcile_distribution_withholding
from cgt_db.income_reporting import FOREIGN_WITHHOLDING, UK_PID_TAX
from cgt_db.repository import StaleRevision, database_revision
from cgt_matching.application_confirmations import load_share_confirmations
from cgt_matching.application_income import _group_sources, _ledger, load_income_reviews, save_income_reviews
from cgt_matching.application_income_reporting import group_key
from cgt_matching.models import SourceRef
from funds_income import ClassificationSave, TAX_TYPE
from holdings_actions import HoldingsRevision
from application_review import save_cash_fx_date, save_payment_answers, source_day


TAX_TREATMENTS = {FOREIGN_WITHHOLDING: 'Foreign withholding', UK_PID_TAX: 'UK PID tax'}
EXCLUDED = 'Excluded from this reporting year'
CASH_TREATMENTS = {'excluded': EXCLUDED, 'unresolved': 'Cash treatment unresolved'}
ORIGINAL_FX = 'Original event-date FX for every cash leg'


def reporting_period(year):
    return f'{year}/{(year + 1) % 100:02d}'


@dataclass(frozen=True)
class ActionScope:
    key: tuple
    refs: tuple
    distributions: tuple
    reconciliation: object = None
    saved: object = None
    saved_refs: tuple = ()
    can_review: bool = False


@dataclass(frozen=True)
class WithholdingPayment:
    source: SourceRef
    account: str
    investment: str
    day: date | None
    currency: str
    amount: str
    conversion: object
    decision: object
    period: str
    scope: ActionScope | None
    linked: tuple
    leg: object
    prior: dict | None
    saved_tax: object
    saved_cash: object
    saved_fx: object
    requirements: tuple
    selected: bool
    incomplete: bool

    @property
    def saved_group(self):
        return self.scope.saved if self.scope else None

    @property
    def has_saved(self):
        return any((self.saved_tax, self.saved_cash, self.saved_fx, self.saved_group))

    @property
    def action(self):
        if self.requirements or self.incomplete:
            return 'Review'
        if self.has_saved and self.selected:
            return 'Edit'
        return 'View'

    @property
    def treatment(self):
        if self.prior:
            return 'Earlier-year correction'
        if self.saved_cash and self.saved_cash.status == 'excluded':
            return CASH_TREATMENTS[self.saved_cash.status]
        if self.decision:
            return TAX_TREATMENTS[self.decision.category]
        if self.saved_tax:
            return TAX_TREATMENTS[self.saved_tax.category] + ' · saved'
        if self.saved_cash:
            return CASH_TREATMENTS[self.saved_cash.status]
        return '—'


def withholding_payments(inventory, income, issues):
    start, end = date(inventory.year, 4, 6), date(inventory.year + 1, 4, 5)
    reviews = inventory.reviews
    saved_tax = {d.source: d for d in reviews.reporting if d.category in TAX_TREATMENTS}
    saved_cash = {d.source: d for d in reviews.cash}
    saved_fx = {d.source: d for d in reviews.fx_dates}
    saved_groups = {group_key(d): d for d in reviews.adjustments}
    events = {e.source: e for e in income.ledger.events} if income else {}
    decisions = {d.source: d for d in income.reporting_decisions if d.category in TAX_TREATMENTS} if income else {}
    conversions = {c.source: c for c in income.conversions} if income else {}
    excluded = set(income.reporting_exclusions) if income else set()
    reconciled = {group_key(g): g for g in income.reconciliations} if income else {}
    prior = {ref: audit for audit in income.prior_period_attributions for ref in audit['sources']} if income else {}
    links = {link.withholding_source: link for link in link_withholding(income.ledger)} if income else {}
    members, needs, versions = defaultdict(list), defaultdict(list), defaultdict(set)
    for event in events.values():
        if event.broker_type in INCOME_SOURCE_TYPES:
            members[group_key(event)].append(event)
    for issue in issues:
        for ref in issue.source_refs:
            needs[ref].append(issue)
    for key, events_in_group in members.items():
        if not any(q.code == 'income_correction_review' for e in events_in_group for q in needs[e.source]):
            continue
        group_questions = tuple(dict.fromkeys(q for e in events_in_group for q in needs[e.source]
                                             if q.code == 'income_correction_review'))
        for e in events_in_group:
            needs[e.source] = list(dict.fromkeys((*needs[e.source], *group_questions)))
    for ref in inventory.sources:
        versions[ref.canonical_id].add(ref)

    scopes = {}
    for key in dict.fromkeys((*members, *saved_groups)):
        if not key[1] or not key[2]:
            continue
        group = reconciled.get(key)
        saved = saved_groups.get(key)
        saved_refs = inventory.review_bindings.get(('adjustments', key), ())
        current = members[key]
        refs = tuple(sorted(e.source for e in current)) if income else saved_refs
        distributions = tuple(e.source for e in current if e.broker_type in DISTRIBUTION_TYPES) if income else tuple(
            ref for ref in refs if inventory.sources.get(ref, {}).get('attrs', {}).get('type') in DISTRIBUTION_TYPES)
        can_review = bool(group and distributions
                          and all(start <= events[ref].event_date <= end for ref in distributions)
                          and all(events[ref].event_date <= income.evidence_cutoff for ref in refs)
                          and any(leg.event_date > end for leg in group.withholding)
                          and set(refs) == {leg.source for leg in group.distributions + group.withholding})
        scopes[key] = ActionScope(key, refs, distributions, group, saved, saved_refs, can_review)
    group_for_ref = {ref: scope for scope in scopes.values() for ref in (*scope.refs, *scope.saved_refs)}

    rows = []
    for ref, source in inventory.sources.items():
        attrs = source['attrs']
        if source['kind'] != 'cash' or attrs.get('type') != TAX_TYPE:
            continue
        event, audit, scope = events.get(ref), prior.get(ref), group_for_ref.get(ref)
        has_saved = ref in saved_tax or ref in saved_cash or ref in saved_fx or (scope and scope.saved)
        try:
            day = event.event_date if event else source_day(source)
        except (KeyError, ValueError):
            day = None
        in_year = day is not None and start <= day <= end
        if not (has_saved or needs[ref] or ref in decisions or audit or (in_year and (event or not income))
                or (scope and scope.reconciliation)):
            continue
        reconciliation = (audit.get('reconciliation') if audit else None) or (scope.reconciliation if scope else None)
        leg = next((leg for leg in reconciliation.withholding if leg.source == ref), None) if reconciliation else None
        conversion = conversions.get(ref)
        if audit:
            conversion = next((c for c in audit.get('conversions', ()) if c.source == ref), conversion)
        decision = decisions.get(ref)
        cash = saved_cash.get(ref)
        period = (audit['uk_period'] if audit else decision.uk_period if decision else
                  saved_tax[ref].uk_period if ref in saved_tax else reporting_period(inventory.year)
                  if cash and cash.status == 'excluded' else '')
        link = links.get(ref)
        linked = link.distribution_sources if link else scope.distributions if scope else ()
        linked_symbols = {inventory.sources.get(s, {}).get('attrs', {}).get('symbol', '') for s in linked} - {''}
        rows.append(WithholdingPayment(
            ref, source['account'], attrs.get('symbol') or ', '.join(sorted(linked_symbols)) or 'Unidentified investment',
            day, attrs.get('currency', ''), attrs.get('amount', ''), conversion, decision, period, scope, tuple(linked),
            leg, audit, saved_tax.get(ref), cash, saved_fx.get(ref), tuple(needs[ref]),
            event is not None or (income is None and len(versions[ref.canonical_id]) == 1), ref in excluded))
    return rows


@dataclass(frozen=True)
class WithholdingEdit:
    kind: str
    reason: str = ''
    category: str | None = None
    rate_date: str = ''
    confirmed: bool = False

    @classmethod
    def from_saved(cls, kind, decision):
        if kind == 'cash':
            return cls(kind, editable_note(decision.reason), decision.status)
        date_text = decision.rate_date.isoformat() if kind == 'fx' else ''
        return cls(kind, editable_note(decision.decision_reference), getattr(decision, 'category', None), date_text)


@dataclass
class WithholdingDraft:
    revision: HoldingsRevision
    payment: WithholdingPayment
    method: str
    edit: WithholdingEdit | None = None
    message: str = ''
    stale: bool = False


def _period_members(ledger, event, year):
    start, end = date(year, 4, 6), date(year + 1, 4, 5)
    key = group_key(event)
    members = tuple(e for e in ledger.events if e.broker_type in INCOME_SOURCE_TYPES and group_key(e) == key)
    distributions = tuple(e for e in members if e.broker_type in DISTRIBUTION_TYPES)
    return start, end, members, distributions


def submit_withholding_edit(directory, draft, year):
    revision, row, edit = draft.revision, draft.payment, draft.edit
    try:
        with application_connection(directory) as db:
            if str(Path(directory).resolve()) != revision.store or database_revision(db) != revision.digest:
                raise StaleRevision('Saved inputs changed. Reopen the withholding decision before saving again.')
            if not edit or not row.selected or row.prior:
                raise ValueError('Select a current withholding source for review.')
            reviews, bindings = load_income_reviews(db, year)
            field = {'tax': 'reporting', 'cash': 'cash', 'fx': 'fx_dates', 'group': 'adjustments'}.get(edit.kind)
            if not field:
                raise ValueError('Choose a supported withholding review.')
            values = getattr(reviews, field)
            if edit.kind == 'group':
                if not row.scope:
                    raise ValueError('Select a complete broker action group.')
                old = next((d for d in values if group_key(d) == row.scope.key), None)
            else:
                old = next((d for d in values if d.source == row.source), None)
            if old and replace(edit, confirmed=False) == WithholdingEdit.from_saved(edit.kind, old):
                if edit.kind != 'group' or bindings.get(('adjustments', row.scope.key)) == row.scope.refs:
                    return ClassificationSave('unchanged', 'Decision unchanged. Current results are retained.')
            if not edit.confirmed:
                raise ValueError('Confirm the displayed withholding decision.')
            reason = decision_reference(edit.reason.strip())
            profile = load_share_confirmations(db)
            if profile is None:
                raise ValueError('Save investor account scope before reviewing withholding.')
            ledger = _ledger(Path(directory) / 'application.sqlite', profile)
            event = next((e for e in ledger.events if e.source == row.source and e.broker_type == TAX_TYPE), None)
            if event is None:
                raise StaleRevision('The selected broker source changed. Reopen the withholding decision.')
            start, end, members, distributions = _period_members(ledger, event, year)
            from cgt_matching.application_confirmations import verified_statement_frontier
            observed = verified_statement_frontier(db, profile, start=max(start, profile.history_start))
            if event.event_date > observed:
                raise ValueError('Import statements covering this withholding source before editing it.')
            in_year = start <= event.event_date <= end
            original_year = bool(distributions and all(start <= d.event_date <= end for d in distributions))
            prior_year = bool(distributions and all(d.event_date < start for d in distributions))
            if edit.kind == 'group':
                key, scope = group_key(event), row.scope
                if key != scope.key or _group_sources(ledger, key) != scope.refs:
                    raise StaleRevision('The action group changed. Review every current source leg before saving.')
                if (not all(key) or not original_year or not any(e.event_date > end for e in members)
                        or any(e.event_date > observed for e in members)
                        or any(d.status == 'excluded' and d.source in scope.refs for d in reviews.cash)):
                    raise ValueError('Open the complete correction group in its original distribution year.')
                if old and old.uk_period != reporting_period(year):
                    raise ValueError('The saved adjustment uses a different reporting period. Review its historical inputs.')
                chosen = WithholdingAdjustmentDecision(*key, reporting_period(year),
                    old.fx_treatment if old else ORIGINAL_FX, reason, True)
                # Reuse the exact-pair and correction-scope validator on the immutable legs.
                reconcile_distribution_withholding(replace(ledger, events=members), (), start, end,
                                                  adjustment_decisions=(chosen,))
            elif edit.kind == 'cash':
                if not in_year or edit.category not in CASH_TREATMENTS:
                    raise ValueError('The exclusion or unresolved cash treatment must belong to this posting year.')
                if edit.category == 'excluded' and any(start <= d.event_date <= end for d in distributions):
                    raise ValueError('Retain every tax leg linked to an in-year distribution.')
            elif edit.kind == 'tax':
                if (not in_year and not original_year) or (in_year and prior_year):
                    raise ValueError('Use the original distribution year to edit this withholding treatment.')
                if edit.category not in TAX_TREATMENTS or (edit.category == UK_PID_TAX and event.amount > 0):
                    raise ValueError('Choose a supported tax treatment. UK PID tax must be a charge or zero.')
            elif draft.method != 'ibkr_trade_date' or (not in_year and not original_year) or prior_year:
                raise ValueError('Review an IBKR daily rate date in the original reporting context.')
            elif date.fromisoformat(edit.rate_date).isoformat() != edit.rate_date:
                raise ValueError('Enter the FX rate date in YYYY-MM-DD format.')

        with application_connection(directory, writable=True) as db:
            if edit.kind == 'group':
                updated = replace(reviews, adjustments=tuple(d for d in values if group_key(d) != key) + (chosen,))
                save_income_reviews(db, year, updated, reconfirm_groups=(('adjustments', key),),
                                    expected_revision=revision.digest)
            elif edit.kind == 'fx':
                save_cash_fx_date(db, year, (row.source,), date.fromisoformat(edit.rate_date), reason,
                                  expected_revision=revision.digest)
            else:
                save_payment_answers(db, year, (row.source,), field, edit.category, reason,
                                     expected_revision=revision.digest)
    except StaleRevision as error:
        return ClassificationSave('stale', str(error))
    except ValueError as error:
        return ClassificationSave('invalid', str(error))
    return ClassificationSave('saved', 'Withholding decision saved. Results are updating.')
