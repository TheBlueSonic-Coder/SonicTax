# Copyright (C) 2026 TheBlueSonic-Coder
# SPDX-License-Identifier: GPL-3.0-only

"""Adapt checked application facts to existing liability helpers; no matching."""
from dataclasses import replace
from decimal import Context, Decimal, localcontext

from cgt_db.annual_liability import calculate_personal_liability
from cgt_db.hs263 import Hs263Item
from cgt_db.income_reporting import FOREIGN_WITHHOLDING, TAXABLE_DIVIDEND
from cgt_db.tax_policy_store import resolve_policy, policy_snapshot
from cgt_matching.annual_runner import _option_rows

ZERO = Decimal(0)


def _sum(values):
    return sum(values, ZERO)


def credit_inputs(income):
    """Use every existing foreign-tax source/group; never equate net tax to FTCR."""
    decisions = {d.source: d for d in income.reporting_decisions}
    conversions = {c.source: c for c in income.conversions}
    zero_tax_sources = {leg.source for group in getattr(income,'reconciliations',())
        if group.source_net_withholding == ZERO for leg in group.withholding}
    foreign_tax = {source for source, d in decisions.items() if d.category == FOREIGN_WITHHOLDING
                   and conversions[source].exact_gbp != ZERO and source not in zero_tax_sources}
    items = income.ftcr_items
    if not foreign_tax and not items:
        return (), ''
    covered, candidates = set(), []
    seen_income = set()
    for item in items:
        if item.review_amount_gbp != ZERO or (item.status == 'pending_review' and
                item.qualifying_candidate_gbp != ZERO):
            return None, 'Foreign tax eligibility or allocation is unresolved for an existing broker action group.'
        if covered.intersection(item.withholding_sources):
            return None, 'A foreign tax source belongs to overlapping action groups.'
        covered.update(item.withholding_sources)
        if item.status != 'qualifying_candidate':
            continue
        if (item.country_code == 'GB' or not item.distribution_sources or
                seen_income.intersection(item.distribution_sources) or
                any(source not in decisions or decisions[source].category != TAXABLE_DIVIDEND
                    or source not in conversions for source in item.distribution_sources)):
            return None, 'Foreign tax relief for this income category or overlapping source group is unsupported.'
        seen_income.update(item.distribution_sources)
        gross = _sum(conversions[s].exact_gbp for s in item.distribution_sources)
        if gross <= ZERO or abs(gross-item.gross_income_gbp) > Decimal('1e-150'):
            return None, 'A foreign tax group does not reconcile to its existing gross dividend sources.'
        candidates.append(Hs263Item(item.item_id, item.gross_income_gbp,
            min(max(ZERO,item.net_foreign_tax_gbp),item.treaty_limited_tax_gbp)))
    if foreign_tax - covered:
        return None, 'Foreign tax credit attribution is unavailable for one or more imported tax charges.'
    return tuple(candidates), ''


def _written_capital_rows(result):
    """Reuse consolidated reporting facts, or the same fallback as the CSV.

    Lifecycle grant/close/bridge rows are never individual capital disposals.
    Reporting facts already contain the existing consolidation and original
    grant-year dates; no individual gain or bridge allocation is recalculated.
    """
    if not result.written_options.result.rows:
        return ()
    options = result.option_calculation
    if options.reporting is not None:
        return tuple(dict(disposal_date=fact.tax_date, gain_loss_gbp=fact.gain_gbp)
            for fact in options.reporting.disposals if fact.asset_kind == 'written_option')
    # The exporter also supports replay-only results. Reuse its consolidation
    # on the written category only, without touching purchased-option rows.
    replay = options.replay
    schedule = replace(replay.schedule,
        rows=tuple(r for r in replay.schedule.rows if r.category == 'written'),
        holder_gain_gbp=ZERO)
    # Symbol labels are irrelevant to liability; original monetary audits stay
    # intact. The export helper reads only 'symbol' from this metadata mapping.
    attributes = {int(ref.canonical_id): {} for ref in replay.selected_sources}
    writer, unused, bridges = _option_rows(replace(replay, schedule=schedule), attributes)
    return tuple(dict(disposal_date=row['disposal_date'], gain_loss_gbp=row['gain_loss_gbp'])
        for row in writer)


def application_liability(year, personal, result, *, policy=None, policy_record=None, include_ftcr=True):
    if getattr(result, 'partial_share_pools', False) and result.tax_year_start == year:
        raise ValueError('Annual liability requires resolution of the excluded holdings.')
    if policy is None:
        policy, policy_record = resolve_policy(None,year)
    elif policy_record is None:
        policy_record = policy_snapshot(policy,'caller-supplied','Caller-resolved policy')
    if policy_record != policy_snapshot(policy,policy_record.get('origin'),policy_record.get('provenance')):
        raise ValueError('The policy snapshot does not match the calculation policy')
    if result is None or result.tax_year_start != year:
        raise ValueError('Open Results & Review for a current investment calculation for this year')
    if getattr(result, 'provisional_share_window', None) is not None:
        raise ValueError('Provisional figures are available in Results & Review. Annual liability awaits complete matching coverage.')
    if getattr(getattr(result, 'option_calculation', None), 'provisional', None) is not None:
        raise ValueError('Annual liability requires complete option statement and matching coverage.')
    if getattr(result, 'observed_through', None) is not None:
        raise ValueError('In-progress figures are available in Results & Review; annual liability awaits complete year-end statements and matching coverage')
    for key in ('shares', 'purchased_options', 'written_options', 'futures', 'offshore_income_gains', 'investment_income'):
        category = getattr(result, key, None)
        if category is None and key == 'futures':
            continue
        if category.result is None or category.technical_error or category.requirements or (key == 'futures' and category.qualifications):
            raise ValueError('The {} investment figures are incomplete; see Results & Review'.format(key.replace('_',' ')))
    income = result.investment_income.result
    if (income.reporting_totals is None or income.interest is None or
            not income.cash_manifest.coverage_complete or not income.cash_manifest.tax_treatment_complete):
        raise ValueError('Complete investment income, interest and cash coverage are needed for liability')
    if any(r.uk_period != '{}/{}'.format(year,str(year+1)[-2:]) for r in income.reporting_totals):
        raise ValueError('Investment income includes a different tax year')
    # Full category results only; provisional/excluded facts never become zero.
    with localcontext(Context(prec=200)):
        components = dict(pid_gross=_sum(r.pid_gross_gbp for r in income.reporting_totals),
            pid_tax=_sum(r.pid_tax_gbp for r in income.reporting_totals),
            ordinary_interest=income.interest.ordinary_interest_gbp,
            treasury_bill_dds=getattr(income, 'dds_profit_gbp', ZERO),
            syep=income.interest.securities_lending_interest_gbp,
            dividends=_sum(r.taxable_dividends_gbp for r in income.reporting_totals))
        capital = capital_rows(result)
        oig = tuple(dict(disposal_date=fact.tax_date,gain_loss_gbp=fact.gain_gbp)
            for fact in result.offshore_income_gains.result.rows)
        credits, credit_note = credit_inputs(income) if include_ftcr else (None, '')
        view = calculate_personal_liability(year,personal,components,capital,oig,credits,policy=policy)
        view['policy_snapshot'] = policy_record
        view['credit_limitation'] = credit_note
        view['qualifications'] = tuple(dict.fromkeys(r.message for key in (
            'shares','purchased_options','written_options','offshore_income_gains','investment_income')
            for r in getattr(result,key).qualifications))
        return view


def capital_rows(result):
    """The canonical capital population shared by liability and loss reporting."""
    rows = []
    for fact in result.shares.result.rows:
        row = dict(disposal_date=fact.tax_date, gain_loss_gbp=fact.gain_gbp, asset=fact.instrument_id)
        if fact.category == 'unlisted_shares_and_securities' and fact.treatment == 'dissolution':
            row['unlisted_dissolution'] = True
        elif fact.category != 'listed_shares_and_securities':
            raise ValueError('Capital liability supports ordinary listed shares, unlisted share dissolutions and standard options')
        rows.append(row)
    rows.extend(dict(disposal_date=fact.tax_date, gain_loss_gbp=fact.gain_gbp)
                for fact in result.purchased_options.result.rows)
    rows.extend(_written_capital_rows(result))
    futures = getattr(result, 'futures', None)
    if futures is not None:
        if futures.requirements or futures.technical_error or futures.qualifications or futures.result is None:
            raise ValueError('Futures disposals are incomplete; see Results & Review')
        rows.extend(dict(disposal_date=fact.tax_date, gain_loss_gbp=fact.gain_gbp, asset=fact.instrument_id)
                    for fact in futures.result.rows)
    return tuple(rows)
