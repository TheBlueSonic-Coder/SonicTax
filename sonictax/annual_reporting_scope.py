# Copyright (C) 2026 TheBlueSonic-Coder
# SPDX-License-Identifier: GPL-3.0-only

"""Classify the reporting dependencies of source-bound investment exclusions."""
import json
from dataclasses import replace
from datetime import date, timedelta

from cgt_db.application import classification_at, decision_history, investments
from cgt_db.cash_ledger import DISTRIBUTION_TYPES
from cgt_db.income_reporting import TAXABLE_FUND_INTEREST
from cgt_db.interest import ORDINARY_INTEREST, SECURITIES_LENDING_INTEREST
from cgt_matching.database import _select_versions
from cgt_matching.rights_lifecycle import rights_lifecycles


CAPITAL_CATEGORIES = frozenset({'shares', 'offshore_income_gains'})


def capital_dependencies(db, result, version_selections):
    """Return the annual categories that the excluded scope could affect."""
    affected = tuple(item for item in result.partial_exclusions if item.affects_current_year_capital)
    if not affected:
        return frozenset()
    catalogue = investments(db)
    shares, rights = {}, set()
    for item in catalogue:
        key = item['security_key']
        identity = json.loads(key) if key else ()
        if not identity or identity[:3] != ['IBKR', 'STK', 'conid']:
            continue
        if set(item['subcategories']) - {''} == {'RIGHT'}:
            rights.add(identity[3])
        shares[identity[3]] = item
    unresolved_rights = {conid for item in affected for conid, _ in item.holdings} & rights
    closed_rights = ()
    if unresolved_rights:
        selected, _ = _select_versions(db, version_selections)
        kinds = dict(db.execute('SELECT id, kind FROM broker_transactions'))
        closed_rights = tuple(event for event in rights_lifecycles(selected, kinds)
                              if event.parent_conids and event.lapsed and not event.outstanding
                              and not event.sold and not event.exercised
                              and all(leg.role in ('allocation', 'lapse') for leg in event.legs))

    year = result.tax_year_start
    start, end = date(year, 4, 6), date(year + 1, 4, 5)

    def dependencies(conid):
        item = shares.get(conid)
        if item is None or item['identity_conflict']:
            return CAPITAL_CATEGORIES
        key = item['security_key']
        days = {start}
        for decision in decision_history(db, key):
            days.add(date.fromisoformat(decision['effective_from']))
            if decision['effective_to'] and decision['effective_to'] < end.isoformat():
                days.add(date.fromisoformat(decision['effective_to']) + timedelta(days=1))
        blocked = set()
        for day in sorted(day for day in days if start <= day <= end):
            decision = classification_at(db, key, day, catalogue)
            if decision is None or decision.get('application_assumption'):
                return CAPITAL_CATEGORIES
            treatment, fund = decision['tax_treatment'], decision['offshore_fund_status']
            if treatment == 'capital' and fund in ('not_offshore_fund', 'reporting_fund'):
                if decision['sa108_category'] == 'listed_shares_and_securities':
                    blocked.add('shares')
            elif treatment == 'offshore_income_gain' and fund == 'non_reporting_fund':
                blocked.add('offshore_income_gains')
            else:
                return CAPITAL_CATEGORIES
        return blocked

    blocked = set()
    for item in affected:
        conids = {conid for conid, _ in item.holdings}
        if not conids:
            return CAPITAL_CATEGORIES
        for conid in conids:
            if conid not in shares and conid in item.option_contracts:
                continue
            # A fully lapsed entitlement has no separate delivery instrument.
            # Its parent's classification bounds this dependency, while the
            # treatment and amount of the event itself stay unresolved.
            if conid in rights and any(
                    event.allocation.attrs.get('conid') == conid
                    and event.refs <= set(item.source_refs)
                    and set(event.parent_conids) <= conids for event in closed_rights):
                # A right may have its own capital consequence even when its
                # parent is a non-reporting fund.
                blocked.add('shares')
                continue
            blocked.update(dependencies(conid))
    return frozenset(blocked)


def independent_capital(result, category):
    """Project away only the precise requirements created by pool isolation."""
    requirements = tuple(req for req in category.requirements if not (
        req.code in ('source_review', 'saved_distribution_date') and req.source_refs and any(
            req.message in item.reasons and set(req.source_refs) <= set(item.source_refs)
            for item in result.partial_exclusions)))
    return replace(category, requirements=requirements)


def income_dependencies(result):
    """Use selected cash identities and existing reporting/group evidence."""
    category = result.investment_income
    income = category.result
    if income is None:
        return set()
    refs = {ref for item in result.partial_exclusions if item.affects_current_year_income
            for ref in item.source_refs}
    events = {event.source: event for event in income.ledger.events}
    groups = {source: item.country_code for item in income.ftcr_items
              for source in item.distribution_sources + item.withholding_sources}
    start, end = date(result.tax_year_start, 4, 6), date(result.tax_year_start + 1, 4, 5)
    relevant = {source for source in refs if source in events
                and (start <= events[source].event_date <= end or source in groups)}
    if refs and not relevant:
        return {('all', '')}
    for req in category.requirements:
        if req.code in ('cash_treatment', 'income_source_review'):
            if not req.source_refs or not set(req.source_refs) <= events.keys():
                return {('all', '')}
            relevant.update(req.source_refs)
    if not relevant:
        return set()
    facts = {fact.source: fact for fact in income.source_facts}
    interest = {item.source: item.calculated_category for item in income.interest_reporting_decisions}
    fund_savings = {item.source for item in getattr(income, 'reporting_decisions', ())
                    if item.category == TAXABLE_FUND_INTEREST}
    blocked = set()
    for source in relevant:
        fact = facts.get(source)
        country = (fact.country_code if fact else groups.get(source)) or ''
        event = events[source]
        if source in fund_savings:
            blocked.add(('interest', ''))
        elif event.broker_type in DISTRIBUTION_TYPES:
            if country != 'GB' or fact is None or fact.uk_category != 'uk_reit_pid':
                blocked.add(('dividends', country))
            if not country or (country == 'GB' and (fact is None or fact.uk_category != 'taxable_dividend')):
                blocked.add(('pid', ''))
        elif event.broker_type == 'Withholding Tax':
            if country != 'GB':
                blocked.add(('withholding', country))
            if not country or country == 'GB':
                blocked.add(('pid_tax', ''))
        elif event.broker_type in ('Broker Interest Received', 'Broker Interest Paid'):
            if interest.get(source) != SECURITIES_LENDING_INTEREST:
                blocked.add(('interest', ''))
            if interest.get(source) != ORDINARY_INTEREST:
                blocked.add(('lending', ''))
        else:
            return {('all', '')}
    return blocked
