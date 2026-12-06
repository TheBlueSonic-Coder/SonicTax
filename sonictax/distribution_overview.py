# Copyright (C) 2026 TheBlueSonic-Coder
# SPDX-License-Identifier: GPL-3.0-only

"""Presentation of accepted cash-distribution facts and broker action groups."""
from collections import defaultdict
from dataclasses import dataclass, replace
from decimal import Decimal
import json

from cgt_db.cash_ledger import DISTRIBUTION_TYPES, link_withholding
from cgt_db.income_fx import IncomeFxConversion
from cgt_db.income_reconciliation import DistributionReconciliation
from cgt_matching.application_income_policy import BROKER_GROSS_PID
from cgt_matching.application_income_reporting import group_key
from cgt_matching.models import SourceRef
from distribution_payments import Payment, distribution_events, payments
from application_presenter import exact_sum


@dataclass
class DistributionTableState:
    search: str = ''
    filter: str = 'All'
    sort: str = ''
    page: int = 1


@dataclass(frozen=True)
class WithholdingEvidence:
    group: DistributionReconciliation
    shared: bool
    foreign: Decimal | None
    uk_pid: Decimal | None
    supported: bool
    tax_legs: tuple  # Reconciliation leg, reporting category, and original FX.


@dataclass(frozen=True)
class PaymentView:
    payment: Payment
    conversion: IncomeFxConversion | None
    gross: Decimal | None = None
    group_gross: Decimal | None = None
    withholding: WithholdingEvidence | None = None
    group_linked: bool = False
    withholding_requirements: tuple = ()
    withholding_conversions: tuple = ()

    @property
    def review_needed(self):
        return bool(self.payment.requirements or self.withholding_requirements)

    @property
    def treatment_source(self):
        payment = self.payment
        if payment.saved or payment.notes:
            return 'Source-specific decision or evidence'
        if payment.provenance.startswith('Investor income policy #'):
            return 'Saved policy'
        if payment.provenance.startswith('Application'):
            return 'Automatic default'
        return payment.provenance or '—'


@dataclass(frozen=True)
class DistributionInvestment:
    identity: str | SourceRef
    ticker: str
    name: str
    identifiers: tuple
    payments: tuple[PaymentView, ...]
    dividends: int
    pil: int
    gross: Decimal | None
    foreign: Decimal | None
    gross_partial: bool
    foreign_partial: bool
    treatment: str
    review_needed: bool

    @property
    def identity_label(self):
        if not isinstance(self.identity, str):
            return 'Unidentified source'
        _, _, kind, identifier = json.loads(self.identity)
        return identifier if kind == 'isin' else 'Broker ID ' + identifier


def _sum_known(values):
    known = [value for value in values if value is not None]
    return exact_sum(known) if known else None


def _withholding(group, members, conversions, decisions, excluded):
    """Display only tax legs supported together by the reconciled action."""
    tax_legs = tuple((leg, decisions.get(leg.source), conversions.get(leg.source))
                     for leg in group.withholding)
    group_sources = {leg.source for leg in group.distributions + group.withholding}
    tax_roles = ('foreign_withholding', 'uk_pid_tax')
    supported = (group_sources == {e.source for e in members}
                 and all(leg.source not in excluded and leg.exact_gbp is not None
                         and decision is not None and decision.category in tax_roles
                         for leg, decision, _ in tax_legs))
    foreign, uk_pid = (_sum_known(leg.exact_gbp.copy_negate() for leg, decision, _ in tax_legs
                                  if decision.category == category) if supported else None
                       for category in tax_roles)
    shared = max(len(group.distributions), sum(e.broker_type in DISTRIBUTION_TYPES for e in members)) > 1
    return WithholdingEvidence(group, shared, foreign, uk_pid, supported, tax_legs)


def grouped_distributions(inventory, category, requirements, withholding_requirements=()):
    """Group by the existing catalogue identity and keep unidentified sources separate."""
    income = category.result if category else None
    cash_rows = payments(inventory, category, requirements)
    current = distribution_events(income)
    catalogue = {SourceRef(str(tid), str(vid)): item for item in inventory.investments
                 for tid, vid in item['sources']}
    identities = {row.source: (catalogue.get(row.source, {}).get('security_key') or row.source)
                  for row in cash_rows}
    fx = {c.source: c for c in income.conversions} if income else {}
    decisions = {d.source: d for d in income.reporting_decisions} if income else {}
    facts = {f.source: f for f in income.source_facts} if income else {}
    excluded = set(income.reporting_exclusions) if income else set()
    calc_members = defaultdict(list)
    noncash = set()
    if income:
        for event in income.ledger.events:
            if dict(event.attributes).get('derivedIncomeKind') in ('taxable_share_distribution', 'fund_eri'):
                noncash.add(event.source)
            if event.broker_type in DISTRIBUTION_TYPES + ('Withholding Tax',):
                calc_members[group_key(event)].append(event)
    tax_reviews = defaultdict(list)
    for question in withholding_requirements:
        for ref in question.source_refs:
            tax_reviews[ref].append(question)
    shared_links = {ref for link in link_withholding(income.ledger) if link.status == 'distribution_group'
                    for ref in link.distribution_sources} if income else set()
    views = {}
    for row in cash_rows:
        if row.source in noncash:
            continue
        fact = facts.get(row.source)
        gross = fact.exact_gbp if fact and fact.uk_category == 'taxable_dividend' else None
        tax_questions = dict.fromkeys((*tax_reviews[row.source],
                                     *(q for ref, _ in row.withholding for q in tax_reviews[ref])))
        views[row.source] = PaymentView(row, fx.get(row.source), gross,
                                        group_linked=row.source in shared_links,
                                        withholding_requirements=tuple(tax_questions),
                                        withholding_conversions=tuple(fx[ref] for ref, _ in row.withholding if ref in fx))

    gross_groups, foreign_groups = defaultdict(list), defaultdict(list)
    accounted_gross = set()
    for group in income.reconciliations if income else ():
        members = calc_members[group_key(group)]
        evidence = _withholding(group, members, fx, decisions, excluded)
        refs = tuple(leg.source for leg in group.distributions if leg.source in views)
        if not refs:
            continue
        keys = {identities[ref] for ref in refs}
        if len(keys) == 1 and evidence.foreign is not None:
            identity = next(iter(keys))
            if all(identities.get(leg.source) == identity for leg in group.distributions):
                foreign_groups[identity].append(evidence.foreign)
        for ref in refs:
            views[ref] = replace(views[ref], withholding=evidence if group.withholding else None)

        pid = [leg for leg in group.distributions if leg.source in views and leg.source in facts
               and facts[leg.source].uk_category == 'uk_reit_pid']
        gross_legs = [leg for leg in pid if leg.uk_decision and leg.uk_decision.amount_basis == BROKER_GROSS_PID]
        for leg in gross_legs:
            views[leg.source] = replace(views[leg.source], gross=facts[leg.source].exact_gbp)
        net_legs = [leg for leg in pid if leg not in gross_legs]
        if not net_legs or not evidence.supported:
            continue
        if evidence.uk_pid is None or evidence.uk_pid.is_zero():
            for leg in net_legs:
                views[leg.source] = replace(views[leg.source], gross=facts[leg.source].exact_gbp)
        elif len(refs) == 1 and not evidence.shared:
            ref = refs[0]
            views[ref] = replace(views[ref], gross=exact_sum((facts[ref].exact_gbp, evidence.uk_pid)))
        elif len(keys) == 1 and len(refs) == len(group.distributions):
            # Same-investment legacy PID gross-up belongs to the action, never
            # to an individual payment when the tax legs are shared.
            total = exact_sum([facts[leg.source].exact_gbp for leg in pid] + [evidence.uk_pid])
            gross_groups[next(iter(keys))].append(total)
            accounted_gross.update(leg.source for leg in pid)
            for leg in pid:
                views[leg.source] = replace(views[leg.source], group_gross=total)

    by_investment = defaultdict(list)
    for ref, view in views.items():
        by_investment[identities[ref]].append(view)
    groups = []
    for identity, rows in by_investment.items():
        item = catalogue.get(rows[0].payment.source, {})
        names = item.get('names', ())
        identifiers = (*item.get('isins', ()), identity if isinstance(identity, str) else '')
        ticker = ', '.join(filter(None, item.get('symbols', ()))) or rows[0].payment.investment
        treatments = {row.payment.treatment for row in rows if row.payment.provenance}
        treatment = 'Mixed treatments' if len(treatments) > 1 else next(iter(treatments), '—')
        gross = _sum_known([row.gross for row in rows if row.payment.source not in accounted_gross]
                           + gross_groups[identity])
        current_rows = [row for row in rows if row.payment.source in current]
        gross_partial = any(row.gross is None and row.payment.source not in accounted_gross
                            and row.payment.treatment != 'Excluded from income' for row in current_rows)
        foreign_partial = any(row.payment.withholding and (
            row.withholding is None or not row.withholding.supported or
            row.withholding.foreign is not None and any(identities.get(leg.source) != identity
                                                        for leg in row.withholding.group.distributions))
                              for row in rows)
        groups.append(DistributionInvestment(identity, ticker, names[0] if names else '', identifiers,
            tuple(rows), sum(row.payment.broker_type == DISTRIBUTION_TYPES[0] for row in current_rows),
            sum(row.payment.broker_type == DISTRIBUTION_TYPES[1] for row in current_rows),
            gross, _sum_known(foreign_groups[identity]), gross_partial, foreign_partial, treatment,
            any(row.review_needed for row in rows)))
    return sorted(groups, key=lambda group: (not group.review_needed, group.ticker, group.name))
