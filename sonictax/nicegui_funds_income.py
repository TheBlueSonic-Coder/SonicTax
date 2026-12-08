# Copyright (C) 2026 TheBlueSonic-Coder
# SPDX-License-Identifier: GPL-3.0-only

"""Investor-facing Investments & Funds and Income pages."""
import asyncio
import json
from collections import defaultdict
from dataclasses import replace
from datetime import date
from functools import partial

from nicegui import ui

from cgt_db.cash_ledger import DISTRIBUTION_TYPES
from cgt_db.investor_policies import KINDS
from cgt_matching.models import SourceRef
from cgt_matching.option_replay import OptionReplayError, _day as option_day
from fund_notices import review_wording
from funds_income import (catalogue_treasury_bills, classification_choices, classification_reviews,
                          dated_option_treatments, decision_treatment, fund_requirements, income_requirements)
from distribution_payments import (DistributionDraft, PAYMENT_TREATMENTS, POLICY_SCOPES, PaymentEdit, PolicyEdit,
                                   policy_periods, replaced_policies)
from distribution_overview import grouped_distributions
from interest_payments import (CATEGORIES as INTEREST_CATEGORIES, ORDINARY, SYEP, DEBIT, REPORTING_RULES,
                               InterestDraft, InterestRuleEdit, InterestSourceEdit, interest_payments,
                               interest_result, reporting_category, sort_amount)
from sonictax_components import button
from application_presenter import TREATMENTS, exact_sum, money, plain, tax_year_label
from application_review import issue_family, source_day
from cgt_matching.treasury_catalogue import fiscal_data_source, price_value
from treasury_bill_evidence import local_treasury_auction, treasury_broker_amounts
from treasury_bill_reviews import TreasuryBillDraft, TreasuryBillEdit
from withholding_payments import (CASH_TREATMENTS, ORIGINAL_FX, TAX_TREATMENTS, WithholdingDraft,
                                  WithholdingEdit, reporting_period, withholding_payments)


LABELS = {
    'distribution': 'Fund distributions', 'pil': 'Payments in lieu', 'syep': 'Securities-lending interest',
    'taxable_dividend': 'Taxable dividend', 'uk_reit_pid': 'UK property income distribution',
    'foreign_withholding': 'Foreign withholding tax', 'uk_pid_tax': 'UK property income distribution tax',
    'full_gross_foreign_dividend': 'Full gross foreign dividend',
    'source_review': 'Review individual payments', 'ordinary_credit_interest': 'Ordinary credit interest',
    'fund_interest': 'Fund distribution treated as savings',
    'securities_lending_interest': 'Securities-lending interest', 'debit_interest': 'Debit interest',
    'taxable': 'Taxable', 'excluded_non_deducted': 'Excluded from deductions',
    'uk_interest': 'UK interest',
    'Dividends': 'Dividend', 'Payment In Lieu Of Dividends': 'Payment in lieu',
    'Withholding Tax': 'Withholding tax',
}
CLASSIFICATIONS = {value: label for label, value in TREATMENTS.items()}


def label(value):
    return LABELS.get(value, value.replace('_', ' ').capitalize())


def note(text):
    ui.label(text).classes('pilot-caption')


def advanced(render, title='Advanced details'):
    """Build evidence only when opened, keeping the overview compact."""
    def toggle(event):
        detail.clear()
        if event.value:
            with detail:
                render()

    with ui.expansion(title, on_value_change=toggle).props('dense').classes('w-full'):
        detail = ui.column().classes('w-full gap-1 break-words')


def treatment(row):
    if row is None:
        return 'No classification on the display date'
    key = decision_treatment(row)
    return CLASSIFICATIONS.get(key, ' · '.join(label(value) for value in key if value))


def source_detail(inventory, ref):
    row = inventory.sources.get(ref, {})
    attrs = row.get('attrs', {})
    note(' · '.join(filter(None, (attrs.get('symbol'), attrs.get('type'),
        attrs.get('tradeDate') or attrs.get('dateTime'), attrs.get('amount'), attrs.get('currency'),
        f'Source {ref.canonical_id}, version {ref.version_id}', row.get('account'),
        'Broker transaction ' + attrs['transactionID'] if attrs.get('transactionID') else '',
        'Action ' + attrs['actionID'] if attrs.get('actionID') else ''))))


def source_label(inventory, ref, fallback):
    row = inventory.sources.get(ref)
    if not row:
        return fallback
    name = row['attrs'].get('symbol') or fallback
    try:
        return f'{name} · {source_day(row):%d %b %Y}'
    except (KeyError, ValueError):
        return name


def investment_name(row):
    return ', '.join(filter(None, row['symbols'])) or 'Unidentified investment'


def period(row):
    return row['effective_from'] + ' to ' + (row['effective_to'] or 'ongoing')


def broker_identifies_fund(row):
    return row['fund_candidate']


def instrument_category(row):
    category = row['asset_category']
    if category == 'OPT':
        return 'Option'
    if 'ETF' in row['subcategories']:
        return 'ETF'
    if broker_identifies_fund(row):
        return 'Fund'
    if category == 'STK' and any(d and d['offshore_fund_status'] in ('reporting_fund', 'non_reporting_fund')
                                 for d in (row['treatment'], *row['overrides'])):
        return 'Fund'
    return {'STK': 'Share', 'FUT': 'Future', 'BILL': 'Treasury bill',
            'BOND': 'Bond'}.get(category, category)


def classification_labels(row, choices):
    """Label exceptions against the imported/default context, preserving choice keys."""
    ordinary = row['default_treatment'] == 'ordinary_share'
    broker_fund = broker_identifies_fund(row)
    routine, exceptional, other = {}, {}, {}
    for name, value in choices.items():
        if name == 'Keep the saved treatment' or value[0] == 'unresolved':
            other[name] = name
        elif (ordinary and value[2] in ('reporting_fund', 'non_reporting_fund')
              or broker_fund and value == TREATMENTS['Ordinary listed shares']):
            exceptional[name] = name + ' · Exceptional override'
        else:
            routine[name] = name
    return {**routine, **exceptional, **other}


def reporting_status(row):
    decision = row['treatment']
    status = decision['offshore_fund_status'] if decision else None
    if status == 'non_reporting_fund' and decision.get('application_assumption'):
        return 'Assumed non-reporting offshore fund'
    if status in ('reporting_fund', 'non_reporting_fund'):
        return 'UK reporting fund' if status == 'reporting_fund' else 'UK non-reporting fund'
    if status == 'unresolved' or status is None and instrument_category(row) in ('ETF', 'Fund'):
        return 'Unresolved'
    return '—'


def classification_origin(decision):
    if decision is None:
        return 'Unresolved'
    if decision.get('user_confirmed'):
        return 'Saved investor decision'
    if decision.get('application_assumption') == 'etf_non_reporting':
        return 'Assumed under an established policy · ' + decision['provenance']
    if decision.get('provenance', '').startswith('HMRC reporting-fund list'):
        return 'Verified · ' + decision['provenance']
    return 'Application default'


def displayed_treatment(row, uses):
    decision = uses[-1]['decision'] if uses else row['treatment']
    if row['asset_category'] == 'OPT' and decision is None:
        return None, 'No dated option treatment available in loaded results', '—'
    text = 'Standard listed equity option' if uses and not decision.get('user_confirmed') else treatment(decision)
    return decision, text, classification_origin(decision)


def treasury_bill_cells(bill):
    if bill and bill.redemptions:
        status = 'Needs review' if bill.requirements else 'Calculated'
        if not bill.requirements and bill.saved_reviews:
            status = 'Calculated · review saved'
        return 'Deeply discounted security', 'Verified redemption', status
    if bill and bill.saved_reviews:
        status = 'Needs review' if bill.requirements else 'Review saved'
        return 'DDS treatment awaiting verification', 'Saved investor review', status
    if bill and bill.requirements:
        return 'DDS treatment pending', 'Broker evidence', 'Needs review'
    return '—', '—', 'No DDS result available'


def investment_list(state, render, classifications, option_evidence, option_uses, bills):
    inventory = state.funds_inventory
    note(f'Treatment on {inventory.display_date:%d %B %Y}')

    def change_filter(event):
        state.funds_filter = event.value
        draw(reset=True)

    def change_search(event):
        state.funds_search = event.value or ''
        draw(reset=True)

    def draw(reset=False):
        query = state.funds_search.strip().casefold()
        selected_filter = state.funds_filter
        by_category = {'Share': 'Shares', 'Fund': 'Funds & ETFs', 'ETF': 'Funds & ETFs', 'Option': 'Options'}
        filtered = []
        for row in inventory.investments:
            group = by_category.get(instrument_category(row), 'Other')
            if selected_filter == 'Needs review':
                token = row['token']
                bill = bills.get(token)
                matches = token in classifications or token in option_evidence or (bill and bill.requirements)
            else:
                matches = selected_filter in ('All', group)
            if not matches:
                continue
            if any(query in value.casefold() for value in (*row['symbols'], *row['names'],
                                                           *row['isins'], row['security_key'] or '')):
                filtered.append(row)
        pager.max = max(1, (len(filtered) + 9) // 10)
        state.funds_page = 1 if reset else min(state.funds_page, pager.max)
        pager.value = state.funds_page
        pager.set_visibility(pager.max > 1)
        count.set_text(f'{len(filtered)} of {len(inventory.investments)} investments')
        body.clear()
        with body:
            if not filtered:
                if state.funds_filter == 'Needs review' and not state.funds_results:
                    text = 'Current results are needed to identify classification reviews.'
                else:
                    text = 'No investments match these filters.'
                with ui.element('tr'), ui.element('td').props('colspan=7'):
                    note(text)
            start = (state.funds_page - 1) * 10
            for row in filtered[start:start + 10]:
                token = row['token']
                category = instrument_category(row)
                uses = option_uses.get(token, ())
                decision, treatment_text, origin = displayed_treatment(row, uses)
                if row['asset_category'] == 'BILL':
                    treatment_text, origin, status = treasury_bill_cells(bills.get(token))
                elif row['asset_category'] in ('FUT', 'FOP'):
                    treatment_text, origin, status = 'Futures lifecycle', 'Broker contract', 'See Futures'
                elif token in classifications:
                    status = 'Needs review'
                elif token in option_evidence:
                    status = 'Option evidence needs review'
                elif decision is None or decision['tax_treatment'] == 'unresolved':
                    status = 'Informational'
                else:
                    status = '—'
                editable = row['security_key'] and classification_choices(row['asset_category'])
                if editable and token in classifications:
                    action_label = 'Review'
                elif editable and category in ('Fund', 'ETF'):
                    action_label = 'Edit'
                else:
                    action_label = 'View'
                with ui.element('tr'):
                    with ui.element('td'):
                        ui.label(investment_name(row)).classes('pilot-strong').mark('funds-investment')
                        if row['names'] and row['names'][0] not in row['symbols']:
                            note(row['names'][0])
                    for value in (category, treatment_text, reporting_status(row), origin, status):
                        with ui.element('td'):
                            ui.label(value)
                    with ui.element('td'):
                        action = button(action_label, partial(open_investment, token, action_label == 'Edit'))
                        action.props('dense').mark('classification-open').props['aria-label'] = f'{action.text} {investment_name(row)}'

    def open_investment(token, edit):
        state.open_classification(token)
        if edit:
            state.edit_classification(state.classification_draft.row['treatment'])
        render()

    def change_page(event):
        if event.value and event.value != state.funds_page:
            state.funds_page = event.value
            draw()

    with ui.row().classes('pilot-full items-center'):
        ui.input('Search investments', value=state.funds_search, on_change=change_search).props(
            'outlined dense clearable').classes('col').mark('funds-search')
        ui.select(['All', 'Shares', 'Funds & ETFs', 'Options', 'Other', 'Needs review'],
                  value=state.funds_filter, label='Filter investments', on_change=change_filter).props(
                      'outlined dense').classes('pilot-funds-filter').mark('funds-filter')
    with ui.element('div').classes('q-table__container q-table--dense q-table--horizontal-separator pilot-full'):
        with ui.element('div').classes('q-table__middle scroll').props(
                'tabindex="0" role="region" aria-label="Portfolio rows"'):
            with ui.element('table').classes('q-table text-left').props('aria-label="Portfolio"'):
                with ui.element('thead'), ui.element('tr'):
                    for title in ('Investment', 'Instrument', 'UK tax classification', 'Offshore reporting status',
                                  'Classification source', 'Review status', 'Action'):
                        with ui.element('th').props('scope=col').classes('text-left'):
                            ui.label(title)
                body = ui.element('tbody')
    with ui.row().classes('pilot-full items-center justify-between'):
        count = ui.label().classes('pilot-caption').mark('funds-investment-count')
        pager = ui.pagination(1, max(1, state.funds_page), value=state.funds_page,
                              on_change=change_page).props('max-pages=5').mark('funds-pagination')
    draw()


def treasury_bill_details(bill, navigate):
    if bill is None:
        note('No Treasury bill calculation is available for this investment.')
        return

    refs_by_year = defaultdict(set)
    for year, redemption in bill.redemptions:
        note(f'{redemption.maturity_date:%d %B %Y} · Deeply discounted security · '
             f'{money(redemption.taxable_profit_gbp)} taxable profit')
        if redemption.qualification:
            note(redemption.qualification)
        refs_by_year[year].add(redemption.redemption)
    for year, review in bill.saved_reviews:
        note(f'{review.maturity_date:%d %B %Y} · Investor review saved · Calculation awaiting verification')
        refs_by_year[year].add(review.redemption)
    for year, issue in bill.requirements:
        note(issue.message)
        refs_by_year[year].add(None)
    for year, refs in sorted(refs_by_year.items()):
        focus = next(iter(refs)) if len(refs) == 1 else None
        open_income = partial(navigate, 'income', ('interest', focus, 'treasury_bill_dds'), tax_year=year)
        button(f'Open Income · {tax_year_label(year)}', open_income).mark('catalogue-dds-income')


def classification_editor(state, navigate, render, save, requirements, evidence_requirements, uses, show_eri, bill,
                          show_futures=None):
    draft = state.classification_draft
    row, edit = draft.row, draft.edit
    saved = next((decision for decision in row['decisions'] if edit and decision['id'] == edit.decision_id), None)
    choices = classification_choices(row['asset_category'], saved) if row['security_key'] else {}
    ui.label(investment_name(row)).classes('pilot-heading').mark('classification-title')
    current, treatment_text, origin = displayed_treatment(row, uses)
    check_years = set()
    if row['asset_category'] == 'BILL':
        treasury_bill_details(bill, navigate)
    elif row['asset_category'] in ('FUT', 'FOP') and show_futures:
        button('View futures positions and evidence', show_futures).mark('catalogue-futures')
    elif row['asset_category'] == 'OPT':
        expiries, source_days = set(), set()
        for tid, vid in row['sources']:
            attrs = state.funds_inventory.sources.get(SourceRef(str(tid), str(vid)), {}).get('attrs', {})
            for field, dates in (('expiry', expiries), ('tradeDate', source_days)):
                try:
                    dates.add(option_day(attrs.get(field)))
                except OptionReplayError:
                    continue
        if len(expiries) == 1:
            expiry = next(iter(expiries))
            note(f'Contract expiry {expiry:%d %B %Y}')
        if uses:
            for day, text, source in dict.fromkeys((use['reporting_date'], *displayed_treatment(row, (use,))[1:])
                                                   for use in uses):
                note(f'{day:%d %B %Y} · {text} · {source}')
        elif current is None:
            note(treatment_text)
            if edit is None:
                loaded = {result.tax_year_start for result in state.funds_results}
                today = date.today()
                check_years = {day.year - (day < date(day.year, 4, 6))
                               for day in source_days | expiries if date(2008, 4, 6) <= day <= today} - loaded
        else:
            note(f'{state.funds_inventory.display_date:%d %B %Y} · {treatment_text} · {origin}')
        note('Contract identity, premiums and lifecycle are assessed separately in Results & Review.')
    else:
        note(f'{state.funds_inventory.display_date:%d %B %Y} · {treatment_text} · {origin}')
    default = row['default']
    if default and (row['overrides'] or current and current.get('user_confirmed')):
        note(f'{classification_origin(default)} · {treatment(default)}')
    periods = row['decisions'] if row['asset_category'] == 'OPT' else row['overrides']
    for override in periods:
        note(f'Saved override · {treatment(override)} · {period(override)}')
    if any(d and d['offshore_fund_status'] == 'reporting_fund' for d in (current, *row['overrides'])):
        note('You have saved reporting-fund status for this fund. Check the dates above to see which sales it covers.')
        button('View excess reportable income', show_eri).mark('classification-eri')

    if requirements or evidence_requirements:
        if requirements:
            ui.label('Classification needs review').classes('pilot-strong')
            for requirement in requirements:
                note(requirement.message)
        if evidence_requirements:
            ui.label('Option evidence needs review').classes('pilot-strong')
            for requirement in evidence_requirements:
                note(requirement.message)

    def details():
        note(row['security_key'] or 'No stable broker identity')
        if row['isins']:
            note('ISIN ' + ', '.join(row['isins']))
        if row['identity_conflict']:
            note('The imported identity has conflicting ISINs.')
        if default:
            note(default['provenance'])
        for decision in row['decisions']:
            note(' · '.join(filter(None, (period(decision), decision['provenance'],
                                         decision['independent_evidence']))))
        for tid, vid in row['sources']:
            ref = SourceRef(str(tid), str(vid))
            source_detail(state.funds_inventory, ref)
            attrs = state.funds_inventory.sources.get(ref, {}).get('attrs', {})
            if attrs.get('tradePrice') or attrs.get('quantity'):
                note(' · '.join(filter(None, (f'Quantity {attrs["quantity"]}' if attrs.get('quantity') else '',
                                             f'Execution price {attrs["tradePrice"]}' if attrs.get('tradePrice') else '',
                                             attrs.get('currency')))))

    advanced(details)

    def close():
        if not state.saving:
            if state.review_return:
                return state.return_to_review()
            state.classification_draft = None
            render()

    if edit is None:
        async def check(year):
            task = asyncio.create_task(state.check_option_treatment(year))
            await asyncio.sleep(0)
            render()
            await task
            if state.classification_draft is draft:
                render()

        def override():
            state.edit_classification(current)
            render()

        with ui.row():
            if not draft.stale:
                for year in sorted(check_years):
                    button(f'Check {tax_year_label(year)} treatment', partial(check, year),
                           disabled=draft.checking_options).mark(f'option-treatment-check-{year}')
            if choices and not draft.stale and not draft.checking_options:
                button('Override tax treatment', override).mark('classification-override')
            button('Back to investments', close).mark('classification-back')
        if draft.checking_options:
            note('Checking option treatment…')
        if draft.message:
            note(draft.message)
        return

    def choose_period(event):
        state.select_classification_period(event.value or None)
        render()

    def change(field, event):
        draft.edit = replace(draft.edit, **{field: event.value or ''})

    disabled = state.saving or draft.stale
    if row['decisions']:
        period_choices = {0: 'New effective period'}
        period_choices.update({d['id']: period(d) for d in row['decisions']})
        ui.select(period_choices, label='Decision period', value=edit.decision_id or 0,
                  on_change=choose_period).props('outlined dense').mark('classification-period').set_enabled(not disabled)
    else:
        ui.label('New decision period').classes('pilot-caption').mark('classification-new-period')
    selected = next((name for name, value in choices.items() if value == edit.treatment), None)
    if not row['decisions']:
        note('No saved investor decision. ' + (
            'The current treatment is preselected; Save records your decision for the dates below.' if selected else
            'Choose a classification for the dates below.'))
    elif edit.decision_id is None:
        note('Save records a new investor override for the dates below.')

    def change_treatment(event):
        draft.edit = replace(draft.edit, treatment=choices.get(event.value))
        if draft.edit.treatment and draft.edit.treatment[2] in ('reporting_fund', 'non_reporting_fund'):
            supporting_evidence.open()

    ui.select(classification_labels(row, choices), label='UK investment tax classification', value=selected,
              on_change=change_treatment).props('outlined dense stack-label').classes(
                  'pilot-classification-select').mark('classification-treatment').set_enabled(not disabled)
    with ui.row().classes('items-center'):
        for field, title in (('start', 'Effective from'), ('end', 'Effective to')):
            ui.input(title, value=getattr(edit, field), on_change=partial(change, field)).props(
                'outlined dense type=date stack-label').mark('classification-' + field).set_enabled(not disabled)
    note('Leave Effective to blank for an ongoing decision.')
    fund = row['fund_candidate']
    with ui.expansion('Supporting evidence and notes', value=fund).classes('pilot-full') as supporting_evidence:
        note('Add a supporting reference for the share class, legal form or status if you have one.')
        evidence_label = 'Dated share-class evidence reference (optional)' if fund else 'Independent supporting evidence'
        for field, title in (('evidence', evidence_label), ('note', 'Classification note (optional)')):
            ui.textarea(title, value=getattr(edit, field), on_change=partial(change, field)).props(
                'outlined dense').classes('pilot-full').mark('classification-' + field).set_enabled(not disabled)
    if draft.message:
        ui.label(draft.message).classes('pilot-warning').props('role=status')
    with ui.row():
        button('Save', save, primary=True, disabled=disabled).mark('classification-save')
        button('Cancel', close, disabled=state.saving).mark('classification-cancel')


def review_items(inventory, items, navigate):
    for item in items:
        _, default_title, message = review_wording(item)
        title = {
            'income_country': 'Income source country needs review',
            'interest_reporting': 'Interest reporting needs review',
            'income_history': 'Income statement coverage needs review',
            'withholding_attribution': 'Withholding attribution needs review',
            'income_prior_period_review': 'Earlier-year withholding attribution needs review',
        }.get(item.code, default_title)
        names = sorted({source_label(inventory, ref, 'Fund disposal') if item.code == 'share_eri_basis'
                        else inventory.sources[ref]['attrs']['symbol'] for ref in item.source_refs
                        if ref in inventory.sources
                        and (item.code == 'share_eri_basis' or inventory.sources[ref]['attrs'].get('symbol'))})
        ui.label(' · '.join([title, *names])).classes('pilot-strong').mark('funds-requirement')
        note(message)

        def details(item=item, message=message):
            if item.message != message:
                note(item.message)
            for ref in item.source_refs:
                source_detail(inventory, ref)

        advanced(details)
    if items:
        button('Go to Results & Review', partial(navigate, 'results', 'requirements')).mark('funds-review-link')


def section_tabs(state, selection, sections, render_section):
    """Keep the tab controls mounted and build only the selected section."""
    labels = dict(sections)

    def draw():
        key = getattr(state, selection)
        panel.clear()
        panel.props['aria-label'] = labels[key]
        with panel:
            render_section(key, tabs)

    def select(event):
        if event.value in labels:
            setattr(state, selection, event.value)
            draw()

    with ui.tabs(value=getattr(state, selection), on_change=select).props(
            'align=left no-caps dense').classes('pilot-full').mark(selection.replace('_', '-')) as tabs:
        for key, title in sections:
            ui.tab(key, title)
    panel = ui.column().classes('pilot-panel pilot-full q-pa-md gap-2').props('role=tabpanel')
    draw()


def investments_view(state, navigate, render, save_classification, submit=None):
    inventory, result = state.funds_inventory, state.funds_result
    fund_issues = fund_requirements(result) if result else ()

    def show_section(key, tabs):
        if key == 'futures':
            from nicegui_futures import futures_view
            futures_view(state, navigate)
            return
        if key == 'eri':
            if submit:
                from nicegui_eri import fund_period_editor
                fund_period_editor(inventory, state, submit, navigate)
            eri_view(inventory, result, fund_issues, navigate)
            return
        classifications, option_evidence = classification_reviews(inventory, result, state.funds_results)
        option_uses = dated_option_treatments(inventory, state.funds_results)
        bills = catalogue_treasury_bills(inventory, state.funds_results)
        if state.classification_draft:
            token = state.classification_draft.row['token']
            classification_editor(state, navigate, render, save_classification, classifications.get(token, ()),
                                  option_evidence.get(token, ()), option_uses.get(token, ()),
                                  partial(tabs.set_value, 'eri'), bills.get(token), partial(tabs.set_value, 'futures'))
        else:
            if state.classification_feedback:
                ui.label(state.classification_feedback).classes('pilot-notice').props('role=status')
            investment_list(state, render, classifications, option_evidence, option_uses, bills)
            review_items(inventory, [q for q in fund_issues if q.code != 'share_eri_basis'], navigate)

    section_tabs(state, 'investments_tab', (('catalogue', 'Portfolio'), ('eri', 'Excess reportable income'),
                                           ('futures', 'Futures')), show_section)


def eri_view(inventory, result, fund_issues, navigate):
    for ref, day, reason in inventory.nil_reviews:
        row = inventory.sources.get(ref, {}).get('attrs', {})
        status = ('Earlier zero for this sale · fund periods selected' if (ref, day) in inventory.accepted_period_sales
                  else 'Zero adjustment confirmed for this sale')
        note(f'{row.get("symbol") or "Fund sale"} · {day:%d %b %Y} · {status}')

        def details(ref=ref, reason=reason):
            source_detail(inventory, ref)
            if reason:
                note(reason)

        advanced(details)
    eri = [q for q in fund_issues if q.code in ('share_eri_basis', 'fund_eri_period', 'fund_eri_conflict')]
    if not result:
        note('Results needed to identify fund sales requiring a reporting-income check for this year.')
    elif result.share_calculation is None or result.shares.technical_error or result.offshore_income_gains.technical_error:
        category = result.offshore_income_gains if result.offshore_income_gains.technical_error else result.shares
        reason = category.technical_error or (review_wording(category.requirements[0])[2] if category.requirements else
                                             'A complete share calculation is needed to identify the affected fund sales.')
        note(reason)
        button('Go to Results & Review', partial(navigate, 'results', 'requirements'))
    elif not eri:
        note('No fund sales in these results need an income check.')
    review_items(inventory, eri, navigate)


def distribution_policy_list(state, render):
    inventory = state.funds_inventory
    names = {row['security_key']: investment_name(row) for row in inventory.investments
             if row['security_key'] and row['asset_category'] == 'STK'}
    history = policy_periods(inventory.settings)
    replaced = replaced_policies(inventory.settings)

    def describe(row):
        return ' · '.join((names.get(row['security_key'], 'Saved investment'), label(row['kind']),
                           label(row['treatment']), period(row)))

    def open_policy(row):
        edit = PolicyEdit.from_saved(row) if row else PolicyEdit(
            'distribution', '', None, inventory.history_start.isoformat())
        state.distribution_draft = DistributionDraft(inventory.revision, edit)
        state.distribution_feedback = ''
        render()

    def details():
        for row in history:
            if row['id'] not in replaced:
                with ui.row().classes('items-center'):
                    note(describe(row))
                    if inventory.history_start:
                        button('Edit', partial(open_policy, row)).mark('distribution-policy-edit',
                                                                     f'distribution-policy-{row["id"]}')
        if inventory.history_start and names:
            button('Add policy', partial(open_policy, None)).mark('distribution-policy-add')
        elif not inventory.history_start:
            note('Save investor account scope before adding recurring treatments.')
        if any(row['id'] in replaced for row in history):
            def past_periods():
                for row in history:
                    if row['id'] in replaced:
                        note(describe(row) + ' · Replaced')
                        note(row['reason'])
            advanced(past_periods, 'Replaced policy periods')

    count = sum(row['id'] not in replaced for row in history)
    note(f'Reusable policies · {count}')
    advanced(details, 'Saved treatments and evidence')


def payment_heading(payment):
    day = payment.day.strftime('%d %b %Y') if payment.day else 'Date unavailable'
    return f'{payment.investment} · {day} · {payment.broker_type} · {payment.amount} {payment.currency}'


def open_payment(state, payment, render):
    edit = PaymentEdit.from_saved(payment.saved) if payment.action == 'Edit' else (
        PaymentEdit(payment.source, None, '') if payment.action == 'Review' else None)
    state.distribution_draft = DistributionDraft(state.funds_inventory.revision, edit, payment)
    state.distribution_feedback = ''
    render()


def distribution_table(state, marker, title, headers, rows, matches, orders, show_row, choices=(), amount_headers=()):
    page_size = 10

    def change(field, event):
        setattr(state, field, event.value or '')
        state.page = 1
        draw()

    def change_page(event):
        if event.value and event.value != state.page:
            state.page = event.value
            draw()

    def draw():
        query = state.search.strip().casefold()
        key, desc = orders[state.sort]
        filtered = sorted((row for row in rows if matches(row, query, state.filter)), key=key, reverse=desc)
        last = max(1, (len(filtered) + page_size - 1) // page_size)
        state.page = min(last, state.page)
        pager.max, pager.value = last, state.page
        pager.set_visibility(last > 1)
        count.set_text(f'{len(filtered)} of {len(rows)} {title.lower()}')
        offset = (state.page - 1) * page_size
        body.clear()
        with body:
            if not filtered:
                with ui.element('tr'), ui.element('td').props(f'colspan={len(headers)}'):
                    note('No matches for these filters.')
            for row in filtered[offset:offset + page_size]:
                with ui.element('tr'):
                    show_row(row)

    with ui.row().classes('pilot-full items-center'):
        ui.input(f'Search {title.lower()}', value=state.search, on_change=partial(change, 'search')).props(
            'outlined dense clearable').classes('col pilot-distribution-search').mark(marker + '-search')
        if choices:
            ui.select(choices, label='Payments', value=state.filter, on_change=partial(change, 'filter')).props(
                'outlined dense').classes('pilot-distribution-filter').mark(marker + '-filter')
        ui.select(list(orders), label='Sort by', value=state.sort, on_change=partial(change, 'sort')).props(
            'outlined dense').mark(marker + '-sort')
    with ui.element('div').classes('q-table__container q-table--dense q-table--horizontal-separator pilot-full'):
        with ui.element('div').classes('q-table__middle scroll').props(
                f'tabindex="0" role="region" aria-label="{title} rows"'):
            with ui.element('table').classes('q-table text-left').props(f'aria-label="{title}"').mark(marker + '-table'):
                with ui.element('thead'), ui.element('tr'):
                    for header in headers:
                        with ui.element('th').props('scope=col').classes(
                                'text-right' if header in amount_headers else 'text-left'):
                            ui.label(header)
                body = ui.element('tbody')
    with ui.row().classes('pilot-full items-center justify-between'):
        count = ui.label().classes('pilot-caption').mark(marker + '-count')
        pager = ui.pagination(1, max(1, state.page), value=state.page, on_change=change_page).props(
            'max-pages=5').mark(marker + '-page')
    draw()


def distribution_cells(*values, amounts=False):
    for value in values:
        with ui.element('td').classes('text-right' if amounts else 'text-left'):
            ui.label(value)


def distribution_status(needs_review, current):
    return 'Needs review' if needs_review else '—' if current else 'Results needed'


def distribution_amount(value, partial=False):
    if value is None:
        return 'Unavailable' if partial else '—'
    return money(value) + (' · partial' if partial else '')


def withholding_amounts(view):
    evidence = view.withholding
    shared = view.group_linked or evidence and evidence.shared
    amounts = []
    if evidence and evidence.foreign is not None:
        amounts.append('Foreign ' + money(evidence.foreign))
    if evidence and evidence.uk_pid is not None:
        amounts.append('UK PID tax ' + money(evidence.uk_pid))
    if not amounts and view.payment.withholding:
        amounts.append('GBP amount unavailable')
    if shared and amounts:
        amounts.insert(0, 'Group-linked withholding')
    return ' · '.join(amounts)


def distribution_investments(state, groups, current, render):
    def open_investment(identity):
        state.distribution_investment = identity
        render()

    def matches(group, query, _mode):
        return any(query in value.casefold() for value in (group.ticker, group.name, *group.identifiers))

    def show_row(group):
        with ui.element('td'):
            ui.label(group.ticker).classes('pilot-strong').mark('distribution-investment')
            if group.name and group.name != group.ticker:
                note(group.name)
            if duplicates[group.ticker, group.name] > 1:
                note(group.identity_label)
        distribution_cells(str(group.dividends) if current else '—', str(group.pil) if current else '—')
        distribution_cells(distribution_amount(group.gross, current and group.gross_partial),
                           distribution_amount(group.foreign, group.foreign_partial), amounts=True)
        distribution_cells(group.treatment, distribution_status(group.review_needed, current))
        with ui.element('td'):
            button('View', partial(open_investment, group.identity)).props('dense').mark('distribution-investment-open')

    duplicates = defaultdict(int)
    for group in groups:
        duplicates[group.ticker, group.name] += 1
    orders = {'Investment': (lambda g: (g.ticker.casefold(), g.name.casefold()), False),
              'Gross GBP': (lambda g: (g.gross is not None, g.gross), True),
              'Needs review first': (lambda g: not g.review_needed, False)}
    distribution_table(state.distribution_summary_table, 'distribution-investment', 'Investments',
        ('Investment', 'Dividends', 'PIL', 'Gross GBP', 'Foreign withholding GBP', 'UK tax treatment', 'Review status', 'Action'),
        groups, matches, orders, show_row, amount_headers=('Gross GBP', 'Foreign withholding GBP'))


def distribution_payment_table(state, group, current, render):
    def back():
        state.distribution_investment = None
        state.distribution_feedback = ''
        render()

    def matches(view, query, mode):
        row = view.payment
        return query in payment_heading(row).casefold() + ' ' + row.treatment.casefold() and (
            mode in ('All', row.broker_type) or mode == 'Needs review' and view.review_needed
            or mode == 'Saved decisions' and (row.saved or row.notes))

    def show_row(view):
        row = view.payment
        with ui.element('td'):
            ui.label(row.day.strftime('%d %b %Y') if row.day else '—').mark('distribution-payment')
        distribution_cells(label(row.broker_type) if row.broker_type == 'Dividends' else row.broker_type)
        distribution_cells(f'{row.amount} {row.currency}',
                           'Group PID gross ' + money(view.group_gross) if view.gross is None and view.group_gross is not None
                           else distribution_amount(view.gross),
                           withholding_amounts(view) or '—', amounts=True)
        distribution_cells(row.treatment, view.treatment_source,
                           distribution_status(view.review_needed, current))
        with ui.element('td'):
            button(row.action, partial(open_payment, state, row, render)).props('dense').mark('distribution-payment-open')

    button('Back to investments', back).mark('distribution-investments-back')
    ui.label(' · '.join(filter(None, (group.ticker, group.name)))).classes('pilot-strong').mark('distribution-selected')
    orders = {'Newest first': (lambda view: view.payment.day or date.min, True),
              'Oldest first': (lambda view: (view.payment.day is None, view.payment.day), False),
              'Gross GBP': (lambda view: (view.gross is not None, view.gross), True),
              'Payment type': (lambda view: view.payment.broker_type, False),
              'Needs review first': (lambda view: not view.review_needed, False)}
    choices = ['All', *DISTRIBUTION_TYPES, 'Needs review', 'Saved decisions']
    distribution_table(state.distribution_payment_table, 'distribution-payment', 'Payments',
        ('Payment date', 'Broker payment type', 'Original amount', 'Gross GBP', 'Linked withholding GBP',
         'UK tax treatment', 'Treatment source', 'Review status', 'Action'),
        group.payments, matches, orders, show_row, choices,
        amount_headers=('Original amount', 'Gross GBP', 'Linked withholding GBP'))


def _income_results_needed(figure, issues, technical_error=''):
    reason = review_wording(issues[0])[2] if issues else technical_error
    note(f'Results needed for {figure}. ' + (reason or 'Calculate investment results for this tax year first.'))


def distribution_totals(income, navigate):
    totals = income.reporting_totals or income.provisional_reporting_totals or ()
    if not totals:
        if income.reporting_totals is not None:
            note('No calculated distributions or payments in lieu in the current results.')
            return
        if income.requirements:
            note('Distribution totals are incomplete. ' + review_wording(income.requirements[0])[2])
        elif not income.cash_manifest.coverage_complete:
            note('Distribution totals need broker statements for the full period.')
            button('Open Import for statements', partial(navigate, 'import'))
            return
        else:
            note('SonicTax could not reconcile a complete total from the available distribution and withholding records.')
        button('Review investment income requirements', partial(navigate, 'results', ('requirements', 'investment_income')))
        return

    pil = [fact.exact_gbp for fact in income.source_facts
           if fact.payment_in_lieu and fact.uk_category == 'taxable_dividend']
    noncash_refs = {decision.source for decision, _ in income.noncash_distributions}
    noncash = [fact.exact_gbp for fact in income.source_facts if fact.source in noncash_refs]
    for total in totals:
        note(total.uk_period + (' · provisional' if income.reporting_totals is None else ''))
        figures = [('Dividends including taxable PIL', total.taxable_dividends_gbp, 'dividends')]
        if pil:
            figures.append(('Taxable PIL included above', exact_sum(pil), 'pil'))
        if noncash:
            figures.append(('Taxable share distributions included above', exact_sum(noncash), 'share-distributions'))
        with ui.element('div').classes('pilot-result-grid'):
            for title, amount, marker in figures:
                with ui.column().classes('pilot-metric').mark('distribution-total-' + marker):
                    note(title)
                    ui.label(money(amount)).classes('pilot-value')
        note(f'Property income distributions {money(total.pid_gross_gbp)}')


def distribution_editor(state, render, save, view=None, group=None):
    draft = state.distribution_draft
    inventory = state.funds_inventory
    edit = draft.edit
    disabled = state.saving or draft.stale

    def close():
        if state.review_return:
            return state.return_to_review()
        state.distribution_draft = None
        render()

    def change(field, event):
        draft.edit = replace(draft.edit, **{field: event.value})

    if draft.payment:
        payment = draft.payment
        ui.label(payment_heading(payment)).classes('pilot-strong').mark('distribution-editor')
        if group and group.name and group.name != payment.investment:
            note(group.name)
        if view and not draft.stale:
            if view.gross is not None:
                note('Gross income · ' + money(view.gross))
            if view.group_gross is not None:
                note('PID gross for the linked group · ' + money(view.group_gross))
            if view.conversion:
                conversion = view.conversion
                note(f'Converted source amount · {money(conversion.exact_gbp)} · '
                     f'{conversion.gbp_per_unit:.10g} GBP per {conversion.source_currency}')
            withholding = withholding_amounts(view)
            if withholding:
                note(withholding)
            if view.withholding_requirements:
                note('Linked withholding needs review. See the Withholding tab.')
        note(payment.treatment)
        if payment.classification_state == 'assumed':
            note('Assumed under an established policy · ' + payment.provenance)
        elif payment.classification_state == 'verified':
            note('Verified treatment · Evidence recorded by the investor · ' + payment.provenance)
        elif view and view.treatment_source == 'Saved policy':
            note(view.treatment_source)
        elif payment.provenance:
            note(payment.provenance)
        if payment.saved and payment.saved.decision_reference != payment.provenance:
            note('Saved decision · ' + payment.saved.decision_reference)
        for requirement in payment.requirements:
            if requirement.code in ('income_classification', 'fund_payment_evidence'):
                note(review_wording(requirement)[2].partition('. Broker description:')[0])
            else:
                note(issue_family(requirement.code, requirement.message)[1])

        def evidence():
            source_detail(inventory, payment.source)
            note(inventory.sources.get(payment.source, {}).get('attrs', {}).get('description', ''))
            if view and view.treatment_source == 'Saved policy':
                note(payment.provenance)
            if view and view.conversion and not draft.stale:
                fx = view.conversion
                note(f'FX · {fx.gbp_per_unit} GBP per {fx.source_currency} · exact GBP {fx.exact_gbp}')
                note(fx.rate_provenance)
            for decision in payment.notes:
                reference = getattr(decision, 'decision_reference', '') or getattr(decision, 'evidence_reference', '')
                if reference:
                    note(reference)
                for field in ('treatment', 'amount_basis', 'issuer_classification', 'evidence_status'):
                    if getattr(decision, field, None):
                        note(getattr(decision, field))
            for requirement in payment.requirements:
                note(requirement.message)
            if view and not draft.stale:
                for requirement in view.withholding_requirements:
                    note(requirement.message)
            tax_legs = view.withholding.tax_legs if view and view.withholding and not draft.stale else ()
            if tax_legs:
                group = view.withholding.group
                note(group.status)
                if group.adjustment_decision:
                    note(group.adjustment_decision.fx_treatment + ' · ' + group.adjustment_decision.decision_reference)
                for leg, _, fx in tax_legs:
                    note(f'{label(leg.role)} · {leg.event_date:%d %b %Y} · {leg.amount} {group.currency}')
                    if fx:
                        note(f'Exact GBP {fx.exact_gbp} · {fx.gbp_per_unit} GBP per {fx.source_currency} · {fx.rate_provenance}')
                    if leg.paired_source:
                        note(f'Paired to source {leg.paired_source.canonical_id}, version {leg.paired_source.version_id}')
            linked_fx = {fx.source: fx for fx in view.withholding_conversions} if view and not draft.stale and not tax_legs else {}
            for ref, decision in payment.withholding:
                if decision:
                    note(label(decision.category) + ' · ' + decision.decision_reference)
                source_detail(inventory, ref)
                if ref in linked_fx:
                    fx = linked_fx[ref]
                    note(f'Exact GBP {fx.exact_gbp} · {fx.gbp_per_unit} GBP per {fx.source_currency} · {fx.rate_provenance}')

        advanced(evidence)
        if not edit:
            def override():
                draft.edit = PaymentEdit(payment.source, None, '')
                render()

            with ui.row():
                if payment.editable and inventory.history_start and not disabled:
                    button('Override treatment', override).mark('distribution-payment-override')
                button('Back to payments', close).mark('distribution-back')
            if draft.message:
                note(draft.message)
            return
        ui.select(PAYMENT_TREATMENTS, label='Reviewed payment treatment', value=edit.category,
                  on_change=partial(change, 'category')).props('outlined dense stack-label').classes(
                      'pilot-classification-select').mark('distribution-payment-treatment').set_enabled(not disabled)
        if payment.fund_evidence_required:
            note('Use the evidence for the share class and payment to choose its treatment. '
                 'A fund savings decision requires an evidence reference.')
        title = 'Supporting note or fund savings evidence'
        ui.textarea(title, value=edit.reason, on_change=partial(change, 'reason')).props(
            'outlined dense').classes('pilot-full').mark('distribution-payment-reason').set_enabled(not disabled)
        ui.checkbox('I reviewed this payment and confirm the treatment', value=edit.confirmed,
                    on_change=partial(change, 'confirmed')).mark('distribution-payment-confirm').set_enabled(not disabled)
        note('Applies to this exact broker record. Foreign tax credit review is separate.')
    else:
        names = {row['security_key']: investment_name(row) for row in inventory.investments
                 if row['security_key'] and row['asset_category'] == 'STK'}
        ui.label('Reusable payment policy').classes('pilot-strong').mark('distribution-policy-editor')
        if edit.policy_id is None:
            ui.select(names, label='Investment', value=edit.key or None, with_input=True,
                      on_change=partial(change, 'key')).props('outlined dense').classes(
                          'pilot-classification-select').mark('distribution-policy-investment').set_enabled(not disabled)
            ui.select(POLICY_SCOPES, label='Payment type', value=edit.kind,
                      on_change=partial(change, 'kind')).props('outlined dense').mark(
                          'distribution-policy-scope').set_enabled(not disabled)
        else:
            note(' · '.join((names.get(edit.key, 'Saved investment'), POLICY_SCOPES[edit.kind])))
        note('Applies across applicable accounts. Individual source exceptions retain precedence.')
        ui.select({value: label(value) for value in KINDS[edit.kind]}, label='Treatment', value=edit.treatment,
                  on_change=partial(change, 'treatment')).props('outlined dense stack-label').classes(
                      'pilot-classification-select').mark('distribution-policy-treatment').set_enabled(not disabled)
        with ui.row():
            for field, title in (('start', 'Effective from'), ('end', 'Effective through')):
                ui.input(title, value=getattr(edit, field), on_change=partial(change, field)).props(
                    'outlined dense type=date stack-label').mark('distribution-policy-' + field).set_enabled(not disabled)
        note('For a savings policy, enter an end date and an evidence reference covering the payment type and period.')
        ui.textarea('Supporting note or fund savings evidence', value=edit.reason, on_change=partial(change, 'reason')).props(
            'outlined dense').classes('pilot-full').mark('distribution-policy-reason').set_enabled(not disabled)
    if draft.message:
        ui.label(draft.message).classes('pilot-warning').props('role=status').mark('distribution-edit-message')
    with ui.row():
        button('Save', save, primary=True, disabled=disabled).mark('distribution-save')
        button('Cancel', close, disabled=state.saving).mark('distribution-cancel')


def interest_treatment(row):
    if row.saved_cash:
        return 'Excluded from income' if row.saved_cash.status == 'excluded' else 'Cash treatment unresolved'
    if row.fact:
        return label(row.fact.treatment)
    if row.saved_treatment and row.selected:
        return label(row.saved_treatment.treatment) + ' · saved'
    return '—'


def interest_reporting(row):
    mapping = row.mapping
    if mapping:
        return f'{mapping.country_name} ({mapping.country_code}) · {label(mapping.reporting_category)}'
    if row.fact and row.fact.category == DEBIT:
        return '—'
    if any(item.code == 'interest_reporting' for item in row.requirements):
        return 'Reporting needs review'
    return '—'


def interest_status(row, current):
    if row.requirements:
        return 'Needs review'
    if not row.selected:
        return 'Source version unchecked' if not current else 'Outside current result'
    if not current:
        return 'Results needed'
    if row.fact or row.saved_cash:
        return 'Recognised' if not (row.saved_cash or row.saved_treatment or row.saved_mapping) else 'Saved decision'
    return 'Awaiting evidence'


def saved_interest_edits(row):
    edits = {}
    for kind, saved in (('treatment', row.saved_treatment), ('mapping', row.saved_mapping), ('cash', row.saved_cash)):
        if saved:
            edit = InterestSourceEdit.from_saved(row.source, kind, saved)
            if kind == 'mapping' and row.fact and row.fact.treatment == 'taxable':
                edit = replace(edit, category=row.fact.category)
            edits[kind] = edit
    return edits


def interest_table(state, rows, current, render):
    def open_payment(row):
        state.interest_feedback = ''
        edits = saved_interest_edits(row) if row.action == 'Edit' else {}
        edit = next(iter(edits.values())) if len(edits) == 1 else None
        state.interest_draft = InterestDraft(state.funds_inventory.revision, edit, payment=row)
        render()

    def matches(row, query, mode):
        status = interest_status(row, current)
        text = ' '.join((str(row.day or ''), row.account, row.amount, row.currency,
                         INTEREST_CATEGORIES.get(row.category, row.broker_type),
                         interest_treatment(row), interest_reporting(row), status))
        return query in text.casefold() and (
            mode in ('All', INTEREST_CATEGORIES.get(row.category))
            or mode == 'Needs review' and row.requirements
            or mode == 'Saved decisions' and (row.saved_treatment or row.saved_mapping or row.saved_cash))

    def show_row(row):
        distribution_cells(row.day.strftime('%d %b %Y') if row.day else '—', row.account,
                           INTEREST_CATEGORIES.get(row.category, row.broker_type))
        distribution_cells(f'{row.amount} {row.currency}', money(row.fact.exact_gbp) if row.fact else '—', amounts=True)
        with ui.element('td'):
            ui.label(interest_treatment(row))
            note(row.treatment_source)
        with ui.element('td'):
            ui.label(interest_reporting(row))
            if row.reporting_source:
                note(row.reporting_source)
        distribution_cells(interest_status(row, current))
        with ui.element('td'):
            button(row.action, partial(open_payment, row)).props('dense').mark('interest-payment-open')

    orders = {'Newest first': (lambda row: row.day or date.min, True),
              'Oldest first': (lambda row: row.day or date.max, False),
              'Account': (lambda row: row.account, False),
              'Interest category': (lambda row: INTEREST_CATEGORIES.get(row.category, row.broker_type), False),
              'Original amount': (lambda row: (row.currency, sort_amount(row.amount)), True),
              'Calculated GBP': (lambda row: (row.fact is not None, row.fact.exact_gbp if row.fact else None), True),
              'Needs review first': (lambda row: not row.requirements, False)}
    distribution_table(state.interest_table, 'interest-payment', 'Interest payments',
                       ('Payment date', 'Account', 'Interest category', 'Original amount', 'Calculated GBP',
                        'Tax treatment', 'Source country & reporting', 'Review status', 'Action'),
                       rows, matches, orders, show_row,
                       ['All', *INTEREST_CATEGORIES.values(), 'Needs review', 'Saved decisions'],
                       amount_headers=('Original amount', 'Calculated GBP'))


def interest_editor(state, rows, render, save):
    draft = state.interest_draft
    edit, row = draft.edit, draft.payment
    inventory = state.funds_inventory
    disabled = state.saving or draft.stale

    def change(field, event):
        draft.edit = replace(draft.edit, **{field: event.value or (False if field == 'confirmed' else '')})
        if field in ('country', 'category') and mapping_label:
            mapping_label.set_text(label(reporting_category(draft.edit.category, draft.edit.country.strip().upper()))
                                   if draft.edit.country.strip() else 'Choose a source country')

    def close():
        if not state.saving:
            if state.review_return:
                return state.return_to_review()
            if edit is not None and row is not None:
                current = next((p for p in rows if p.source == row.source), None)
                state.interest_draft = InterestDraft(inventory.revision, payment=current) if current else None
            else:
                state.interest_draft = None
            render()

    def begin(value):
        draft.edit = value
        render()

    def input_field(field, title, kind=ui.input, props=''):
        return kind(title, value=getattr(edit, field), on_change=partial(change, field)).props(
            'outlined dense ' + props).mark('interest-edit-' + field).set_enabled(not disabled)

    if row:
        ui.label(f'{row.day or "Date unavailable"} · {row.account} · {row.amount} {row.currency}').classes(
            'pilot-strong').mark('interest-payment-detail')
        note(f'{INTEREST_CATEGORIES.get(row.category, row.broker_type)} · {interest_treatment(row)}')
        if row.fact:
            note(money(row.fact.exact_gbp))
        if row.mapping:
            note(f'{interest_reporting(row)} · {row.reporting_source}')
        if row.requirements:
            note('This payment has an outstanding review requirement.')

        def details():
            source_detail(inventory, row.source)
            note(inventory.sources.get(row.source, {}).get('attrs', {}).get('description', ''))
            for item in row.requirements:
                note(item.message)
            if row.fact:
                fact = row.fact
                note(f'Exact GBP {fact.exact_gbp} · GBP per unit {fact.gbp_per_unit} · {fact.fx_method}')
                note(f'FX reference {fact.fx_rate_date or fact.rate_month} · {fact.rate_provenance}')
                note(fact.decision_reference)
                for occurrence in fact.source_occurrences:
                    note(f'{occurrence.file_sha256} · {occurrence.locator}')
            for saved in (row.saved_treatment, row.saved_cash, row.saved_mapping, row.mapping):
                if saved:
                    note(saved.decision_reference)
                    if getattr(saved, 'evidence', ''):
                        note(saved.evidence)
            if row.saved_mapping:
                note(f'Saved reporting · {row.saved_mapping.country_name} · {label(row.saved_mapping.reporting_category)}')

        advanced(details)
        if edit is None:
            codes = {q.code for q in row.requirements}
            saved = saved_interest_edits(row)
            with ui.row():
                if row.selected and not draft.stale:
                    for kind, title in (
                        ('treatment', 'tax treatment'),
                        ('mapping', 'source country & reporting'),
                        ('cash', 'cash exception'),
                    ):
                        if kind in saved:
                            button('Edit ' + title, partial(begin, saved[kind]),
                                   disabled=state.saving).mark('interest-edit-' + kind)
                        elif kind == 'treatment' and 'interest_classification' in codes and not row.saved_cash:
                            button('Review tax treatment', partial(begin, InterestSourceEdit(row.source, kind, None, '')),
                                   disabled=state.saving).mark('interest-edit-treatment')
                        elif kind == 'mapping' and row.fact and row.fact.category in (ORDINARY, SYEP):
                            mapping = row.mapping
                            value = InterestSourceEdit(row.source, kind, row.fact.category, '',
                                country=mapping.country_code if mapping else '',
                                country_name=mapping.country_name if mapping else '')
                            button(('Review ' if 'interest_reporting' in codes else 'Override ') + title,
                                   partial(begin, value), disabled=state.saving).mark('interest-edit-mapping')
                button('Back to interest payments', close, disabled=state.saving).mark('interest-close')
            if draft.message:
                note(draft.message)
            return

    mapping_label = None
    if isinstance(edit, InterestSourceEdit) and edit.kind != 'mapping':
        choices = (INTEREST_CATEGORIES if edit.kind == 'treatment' else
                   {'excluded': 'Excluded from income', 'unresolved': 'Still unresolved'})
        ui.select(choices, value=edit.category, label='Treatment', on_change=partial(change, 'category')).props(
            'outlined dense').mark('interest-edit-category').set_enabled(not disabled)
    elif isinstance(edit, PolicyEdit):
        ui.label('Recurring SYEP treatment').classes('pilot-strong')
        note('SonicTax automatically treats identified IBKR SYEP receipts as taxable securities-lending income. '
             'Add a policy only to record an explicit recurring treatment or require individual payment review.')
        note('The policy applies across accounts from the start date through the end date. Leave the end date blank '
             'to continue the policy. Saved payment decisions take precedence. Requiring review can leave payments '
             'out of taxable income until resolved.')
        ui.select({kind: label(kind) for kind in KINDS['syep']}, value=edit.treatment, label='Treatment',
                  on_change=partial(change, 'treatment')).props('outlined dense').mark(
                      'interest-edit-treatment').set_enabled(not disabled)
    elif isinstance(edit, InterestRuleEdit):
        ui.label('Override interest reporting').classes('pilot-strong')
        note('For UK residents, SonicTax normally reports eligible IBKR credit interest as UK interest and identified '
             'SYEP as US-source foreign miscellaneous income. Use an override when your evidence supports a different '
             'source country.')
        note('An override can change where income appears on your tax return for one account and interest category '
             'during the dates you choose. Leave the end date blank for an ongoing override. Saved payment and '
             'validated historical mappings take precedence.')
        if draft.rule:
            note(f'{edit.account} · {INTEREST_CATEGORIES[edit.category]}')
        else:
            accounts = sorted({r.account for r in rows if r.broker_type == 'Broker Interest Received'})
            ui.select(accounts, value=edit.account or None, label='Account', on_change=partial(change, 'account')).props(
                'outlined dense').mark('interest-edit-account').set_enabled(not disabled)
            ui.select({k: INTEREST_CATEGORIES[k] for k in (ORDINARY, SYEP)}, value=edit.category,
                      label='Interest category', on_change=partial(change, 'category')).props(
                          'outlined dense').mark('interest-edit-category').set_enabled(not disabled)

    if not isinstance(edit, InterestSourceEdit):
        with ui.row():
            input_field('start', 'Effective from', props='type=date stack-label')
            input_field('end', 'Effective through (optional)', props='type=date stack-label')
    if isinstance(edit, InterestRuleEdit) or isinstance(edit, InterestSourceEdit) and edit.kind == 'mapping':
        with ui.row():
            input_field('country', 'Country code')
            input_field('country_name', 'Country name')
        mapping = (row.saved_mapping if row and row.saved_mapping and
                   edit.category == row.saved_mapping.calculated_category and edit.country == row.saved_mapping.country_code
                   else None)
        mapping_label = ui.label(label(mapping.reporting_category if mapping else reporting_category(edit.category, edit.country))
                                 if edit.country else 'Choose a source country').classes('pilot-caption')
    input_field('reason' if isinstance(edit, PolicyEdit) else 'evidence', 'Supporting note (optional)', ui.textarea).classes('pilot-full')
    if isinstance(edit, InterestSourceEdit):
        ui.checkbox('I confirm this decision for the displayed broker source', value=edit.confirmed,
                    on_change=partial(change, 'confirmed')).mark('interest-edit-confirmed').set_enabled(not disabled)
    if draft.message:
        ui.label(draft.message).classes('pilot-warning').props('role=status').mark('interest-edit-message')
    with ui.row():
        button('Save', save, primary=True, disabled=disabled).mark('interest-save')
        button('Cancel', close, disabled=state.saving).mark('interest-cancel')


def treasury_bill_section(state, income, issues, save, focus, render):
    ui.label('Deeply discounted securities').classes('pilot-strong').mark('dds-section')
    if state.treasury_bill_feedback:
        note(state.treasury_bill_feedback)
    if income is None:
        note('Open Results & Review to calculate Treasury bill redemptions.')
        return
    auction_resources = {}
    for issue in issues:
        note(issue.message)
    calculated = {item.redemption: item for item in income.treasury_bill_redemptions}
    if not income.treasury_bill_candidates and not issues:
        note('No Treasury bill redemptions in the current results.')
    for candidate in income.treasury_bill_candidates:
        bill = calculated.get(candidate.redemption)
        status = money(bill.taxable_profit_gbp) + ' taxable profit' if bill else 'Needs review'
        if bill and bill.qualification:
            status += ' · Calculated with a qualification'
        with ui.expansion(f'{candidate.cusip} · {candidate.broker_report_date} · {status}',
                          value=focus == candidate.redemption or bill is None).classes('pilot-full').mark('dds-bill'):
            def broker_details(item=candidate, redemption=bill):
                note(f'Broker trade {item.trade_date} · Settlement {item.settlement_date or "unavailable"}')
                note(f'Broker action {item.broker_action_date} · Broker report {item.broker_report_date}')
                note(f'Purchase {item.purchase.canonical_id}:{item.purchase.version_id} · '
                     f'Redemption {item.redemption.canonical_id}:{item.redemption.version_id}')
                if redemption:
                    for scenario in redemption.acquisition_scenarios:
                        label = 'Acquisition'
                        if redemption.qualification:
                            label = 'Trade-date scenario' if scenario.acquisition_date == item.trade_date else 'Settlement-date scenario'
                        note(f'{label} · USD {redemption.acquisition_usd} × {scenario.rate.gbp_per_unit} '
                             f'on {scenario.acquisition_date} = {money(scenario.cost_gbp)} · '
                             f'Sterling difference {money(scenario.difference_gbp)}')
                    note(f'Redemption: USD {redemption.redemption_usd} × {redemption.redemption_rate.gbp_per_unit} '
                         f'on {redemption.maturity_date} = {money(redemption.redemption_gbp)}')
                    if fiscal_data_source(redemption.auction_source, redemption.cusip, redemption.issue_date):
                        version = redemption.auction_source.rpartition('=')[2]
                        ui.link(f'U.S. Treasury Fiscal Data · catalogue {version}', redemption.auction_source,
                                new_tab=True)
                    elif redemption.qualification:
                        ui.link('Verified Treasury auction result', redemption.auction_source, new_tab=True)
                    note(f'Excluded commission: {redemption.commission.copy_abs()} {redemption.commission_currency} · IBKR dated spot rates')
                    advanced(lambda: ui.code(json.dumps(plain(redemption), indent=2), language='json'),
                             'Exact calculation evidence')

            if bill and bill.qualification:
                note(bill.qualification)
            elif bill:
                note(f'Sterling difference {money(bill.difference_gbp)} · Taxable profit {money(bill.taxable_profit_gbp)}')
                with ui.expansion('Edit reviewed evidence', value=focus == candidate.redemption and bool(
                        state.review_return)).classes('pilot-full').mark('dds-review-evidence'):
                    treasury_bill_form(state, candidate, save, render, auction_resources)
            else:
                treasury_bill_form(state, candidate, save, render, auction_resources)
            advanced(broker_details, 'Broker dates and source references')


def treasury_bill_form(state, candidate, save, render, auction_resources):
    inventory = state.funds_inventory
    draft = state.treasury_bill_draft
    # Keep edits tied to the exact candidate, including both source versions.
    if draft and draft.edit.candidate != candidate:
        draft = None
    old = candidate.saved_review
    auction, auction_issue = local_treasury_auction(candidate, resources=auction_resources)
    verified = (auction.issue_date, auction.maturity_date, auction.price_per_100, auction.result_url) if auction else ()
    saved_terms = (old.issue_date.isoformat(), old.maturity_date.isoformat(),
                   str(old.price_per_100), old.auction_source) if old else ()
    terms = saved_terms or (verified if not auction_issue else ()) or ('', '', '', '')
    edit = draft.edit if draft else TreasuryBillEdit(
        candidate, *terms, old.acquisition_date.isoformat() if old else '',
        old.entitlement_evidence if old else '', False)
    initial = (edit.issue_date, edit.maturity_date, edit.price_per_100, edit.auction_source)

    def matches_auction(values):
        if not verified or values[:2] != verified[:2]:
            return False
        try:
            return price_value(values[2]) == price_value(verified[2])
        except ValueError:
            return False

    retained_api = bool(old and initial[3] == old.auction_source
                        and fiscal_data_source(old.auction_source, old.cusip, old.issue_date))
    read_only = bool(not auction_issue and matches_auction(initial) and (retained_api or initial[3] == verified[3]))
    disabled = state.saving or bool(draft and draft.stale)
    revision = draft.revision if draft else inventory.revision
    inputs = []

    fields = (
        ('Original issue date', 'dds-issue-date'),
        ('Maturity date', 'dds-maturity-date'),
        ('Issue price per $100', 'dds-issue-price'),
        ('Original auction evidence', 'dds-auction-source'),
    )
    if read_only:
        with ui.column().classes('pilot-dds-auction').mark('dds-auction-summary'):
            version = initial[3].rpartition('=')[2] if retained_api else auction.catalogue_version
            source_label = (f'U.S. Treasury Fiscal Data · catalogue {version}'
                            if version else 'Individually reviewed TreasuryDirect PDFs')
            ui.label(source_label).classes('pilot-strong')
            with ui.row().classes('gap-x-4 gap-y-1'):
                for (title, marker), value in zip(fields[:3], initial[:3], strict=True):
                    with ui.row().classes('items-baseline gap-1'):
                        note(title)
                        ui.label(value).mark(marker)
            ui.link('Official auction evidence', initial[3], new_tab=True).mark('dds-auction-source')

    note('Select the acquisition date supported by your evidence.')
    trade, settlement = candidate.trade_date, candidate.settlement_date
    choices = {'': 'Not yet confirmed'}
    for day, label in ((trade, 'Trade and settlement date' if trade == settlement else 'Trade date'),
                       (settlement, 'Settlement date')):
        if day and day.isoformat() not in choices:
            choices[day.isoformat()] = f'{day.day} {day:%B %Y} · {label}'
    if settlement is None:
        note('IBKR settlement date unavailable.')
    acquisition = ui.radio(choices, value=edit.acquisition_date).props('aria-label="Acquisition date"').mark('dds-acquisition-date')
    note('Purchase entitlement evidence (optional)')
    reason = ui.textarea(value=edit.entitlement_evidence, placeholder='IBKR trade confirmation or supporting reference')
    reason.props('outlined dense autogrow aria-label="Purchase entitlement evidence (optional)"').classes('pilot-full').mark('dds-entitlement')

    if not read_only:
        if auction_issue:
            note(auction_issue)
        elif old and not matches_auction(saved_terms):
            source_name = 'Treasury Fiscal Data' if auction.catalogue_version else 'TreasuryDirect'
            note(f'The saved terms differ from the retained {source_name} evidence. Compare them before confirming.')
            note(f'{source_name} records {auction.issue_date} · {auction.maturity_date} · USD {auction.price_per_100} per $100.')
        with ui.element('div').classes('pilot-dds-grid'):
            for (title, marker), value in zip(fields, initial, strict=True):
                with ui.column().classes('pilot-full gap-1'):
                    note(title)
                    placeholder = 'YYYY-MM-DD' if marker.endswith('-date') else ''
                    inputs.append(ui.input(value=value, placeholder=placeholder)
                                  .props(f'outlined dense aria-label="{title}"').classes('pilot-full').mark(marker))
        if auction:
            ui.link('Official auction evidence', auction.result_url, new_tab=True).mark('dds-reference-link')
            if not auction_issue:
                def use_verified_terms():
                    for field, value in zip(inputs, verified, strict=True):
                        field.value = value
                button('Use verified issue terms', use_verified_terms, disabled=disabled).mark('dds-use-reference')
        else:
            ui.link('Find US Treasury auction results', 'https://www.treasurydirect.gov/auctions/auction-query/', new_tab=True)

    amounts = treasury_broker_amounts(candidate, inventory.sources)
    values = ('Unavailable or conflicting' if amount is None else f'${amount:,.{max(2, -amount.as_tuple().exponent)}f}'
              for amount in amounts)
    with ui.row().classes('items-baseline gap-2').mark('dds-gross-amounts'):
        note('Gross purchase / redemption · IBKR')
        ui.label(' / '.join(values)).classes('pilot-strong')
        note('Commission excluded from DDS')
    actions = ui.row().classes('pilot-full items-center gap-x-4 gap-y-1').mark('dds-actions')
    confirmation = ('I confirm the acquisition entitlement date.' if read_only and None not in amounts
                    else 'I confirm the auction terms, broker amounts and acquisition date.')
    with actions:
        checked = ui.checkbox(confirmation, value=edit.reviewed).mark('dds-confirm')
    for field in (*inputs, acquisition, reason, checked):
        field.set_enabled(not disabled)
    if draft and draft.message:
        note(draft.message)
    if draft and draft.stale:
        def reload_evidence():
            state.treasury_bill_draft = None
            render()
        button('Reload current evidence', reload_evidence, disabled=state.saving).mark('dds-reload')

    def current_edit():
        terms = tuple(field.value.strip() for field in inputs) if inputs else initial
        return TreasuryBillEdit(candidate, *terms, acquisition.value or '', reason.value.strip(), checked.value)

    def ready(value):
        return not disabled and bool(value.issue_date and value.maturity_date and value.price_per_100
            and value.auction_source and value.acquisition_date and value.reviewed)

    def track_change(event):
        if disabled:
            return
        if event.sender is not checked and checked.value:
            checked.value = False
        value = current_edit()
        state.treasury_bill_draft = TreasuryBillDraft(revision, value)
        save_button.set_enabled(ready(value))

    async def submit():
        value = current_edit()
        if ready(value):
            state.treasury_bill_draft = TreasuryBillDraft(revision, value)
            await save()

    with actions:
        save_button = button('Save Treasury bill evidence', submit, primary=True,
                             disabled=not ready(edit)).mark('dds-save')
    for field in (*inputs, acquisition, reason, checked):
        field.on_value_change(track_change)


def interest_section(state, navigate, render, save, income, issues, save_dds=None):
    inventory = state.funds_inventory
    rows = interest_payments(inventory, income, issues)
    focus = None
    if isinstance(state.token, tuple) and state.token[0] == 'interest' and state.token[2] == 'treasury_bill_dds':
        focus = state.token[1]
    elif isinstance(state.token, tuple) and state.token[0] == 'interest':
        _, ref, code = state.token
        state.token = None
        row = next((row for row in rows if row.source == ref), None)
        if row:
            edit = saved_interest_edits(row).get('treatment') if code == 'interest_classification' else None
            if row.selected and code == 'interest_classification' and edit is None and not row.saved_cash:
                edit = InterestSourceEdit(ref, 'treatment', None, '')
            if row.selected and code == 'interest_reporting' and row.fact and row.fact.category in (ORDINARY, SYEP):
                mapping = row.mapping
                edit = InterestSourceEdit(ref, 'mapping', row.fact.category, '',
                                          country=mapping.country_code if mapping else '',
                                          country_name=mapping.country_name if mapping else '')
            state.interest_draft = InterestDraft(inventory.revision, edit, payment=row)
    if state.interest_draft:
        interest_editor(state, rows, render, save)
        return
    if state.interest_feedback:
        ui.label(state.interest_feedback).classes('pilot-notice').props('role=status').mark('interest-feedback')
    result = interest_result(income)
    if result:
        if income.interest is None:
            note('Provisional amounts from recognised payments')
        with ui.element('div').classes('pilot-result-grid'):
            for title, value, key in (
                ('Ordinary interest', result.ordinary_interest_gbp, 'ordinary'),
                ('Securities lending (SYEP)', result.securities_lending_interest_gbp, 'syep'),
                ('Total taxable interest', result.taxable_interest_gbp, 'taxable'),
                ('Debit interest — not deductible', exact_sum(f.exact_gbp for f in result.exclusions), 'debit'),
            ):
                with ui.column().classes('pilot-metric').mark('interest-total-' + key):
                    note(title)
                    amount = f'−{money(value.copy_abs())}' if key == 'debit' and value < 0 else money(value)
                    ui.label(amount).classes('pilot-value')
    else:
        _income_results_needed('interest', issues)
    dds_issues = tuple(issue for issue in issues if issue.code == 'treasury_bill_dds')
    if save_dds is not None:
        treasury_bill_section(state, income, dds_issues, save_dds, focus, render)
    issues = tuple(issue for issue in issues if issue.code != 'treasury_bill_dds')
    if issues:
        note(f'{len(issues)} outstanding interest requirement{"s" if len(issues) != 1 else ""}')
        button('Open income requirements', partial(navigate, 'results', ('requirements', 'investment_income'))).mark('interest-results-link')
    other_issues = [item for item in issues if not set(item.source_refs).intersection(p.source for p in rows)]
    if other_issues:
        advanced(lambda: review_items(inventory, other_issues, navigate), 'Other interest requirements')
    if rows:
        interest_table(state, rows, income is not None, render)

    def open_policy(edit, rule=None):
        state.interest_draft = InterestDraft(inventory.revision, edit, rule=rule)
        state.interest_feedback = ''
        render()

    def saved_policies():
        start = f'{state.year}-04-06'
        history = inventory.settings['income']
        superseded = {p['supersedes'] for p in history}
        for policy in history:
            if policy['kind'] == 'syep' and policy['id'] not in superseded:
                with ui.row().classes('items-center'):
                    note(f'SYEP · {label(policy["treatment"])} · {period(policy)}')
                    button('Edit', partial(open_policy, PolicyEdit.from_saved(policy))).mark('interest-policy-edit')
        for rule in inventory.settings.get(REPORTING_RULES, ()):
            with ui.row().classes('items-center'):
                note(f'{rule["account"]} · {INTEREST_CATEGORIES[rule["calculated_category"]]} · '
                     f'{rule["country_name"]} · {label(rule["reporting_category"])} · {period(rule)}')
                button('Edit', partial(open_policy, InterestRuleEdit.from_saved(rule), rule)).mark('interest-rule-edit')
        note('These corrections are optional. Automatic treatments and reporting assumptions apply without confirmation.')
        with ui.row():
            button('Add SYEP policy', partial(open_policy, PolicyEdit('syep', '', None, start))).mark('interest-policy-add')
            if any(p.broker_type == 'Broker Interest Received' for p in rows):
                button('Override interest reporting', partial(open_policy, InterestRuleEdit('', ORDINARY, start))).mark(
                    'interest-rule-add')

    advanced(saved_policies, 'Saved policies and account overrides')


def withholding_status(row, current):
    if row.prior:
        return f'Settled correction attributed to {row.period}'
    if row.requirements or row.incomplete:
        return 'Withholding needs review'
    if not row.selected:
        return 'Check source version'
    if not current:
        return 'Results needed'
    if row.has_saved:
        return 'Saved decision'
    return 'Attributed' if row.decision else 'Awaiting evidence'


def withholding_link(row, inventory):
    if not row.linked:
        return '—'
    if len(row.linked) == 1:
        return source_label(inventory, row.linked[0], 'Distribution')
    return f'Shared action · {len(row.linked)} distributions'


def withholding_table(state, rows, current, render):
    inventory = state.funds_inventory

    def open_payment(row):
        state.withholding_feedback = ''
        state.withholding_draft = WithholdingDraft(inventory.revision, row, state.method)
        render()

    def matches(row, query, mode):
        status = withholding_status(row, current)
        text = ' '.join((str(row.day or ''), row.account, row.investment, row.amount, row.currency,
                         row.treatment, row.period, withholding_link(row, inventory), status,
                         label(row.leg.role) if row.leg else ''))
        return query in text.casefold() and (
            mode == 'All' or mode == row.treatment or mode == 'Needs review' and row.action == 'Review'
            or mode == 'Saved decisions' and row.has_saved or mode == 'Earlier-year corrections' and row.prior)

    def show_row(row):
        distribution_cells(row.day.strftime('%d %b %Y') if row.day else '—', row.account, row.investment)
        distribution_cells(f'{row.amount} {row.currency}',
                           money(row.conversion.exact_gbp) if row.conversion else '—', amounts=True)
        with ui.element('td'):
            ui.label(row.treatment)
            if row.leg:
                note(label(row.leg.role))
        distribution_cells(withholding_link(row, inventory), row.period or '—', withholding_status(row, current))
        with ui.element('td'):
            button(row.action, partial(open_payment, row)).props('dense').mark('withholding-payment-open')

    orders = {'Newest first': (lambda row: row.day or date.min, True),
              'Oldest first': (lambda row: row.day or date.max, False),
              'Account': (lambda row: row.account, False),
              'Investment': (lambda row: row.investment.casefold(), False),
              'Original amount': (lambda row: (row.currency, sort_amount(row.amount)), True),
              'Calculated GBP': (lambda row: (row.conversion is not None,
                                             row.conversion.exact_gbp if row.conversion else None), True),
              'Reporting year': (lambda row: row.period, True),
              'Needs review first': (lambda row: row.action != 'Review', False)}
    distribution_table(state.withholding_table, 'withholding-payment', 'Withholding payments',
                       ('Payment date', 'Account', 'Investment', 'Original amount', 'Calculated GBP',
                        'Treatment', 'Linked distribution', 'Reporting year', 'Review status', 'Action'),
                       rows, matches, orders, show_row,
                       ['All', *TAX_TREATMENTS.values(), 'Needs review', 'Saved decisions', 'Earlier-year corrections'],
                       amount_headers=('Original amount', 'Calculated GBP'))


def withholding_source_caption(inventory, ref):
    source = inventory.sources.get(ref, {})
    attrs = source.get('attrs', {})
    try:
        day = source_day(source).strftime('%d %b %Y')
    except (ValueError, KeyError):
        day = 'Date unavailable'
    return f'{label(attrs.get("type", "Source"))} · {day} · {attrs.get("amount", "—")} {attrs.get("currency", "")}'


def withholding_details(inventory, row, income):
    scope = row.scope
    audit = row.prior or {}
    group = audit.get('reconciliation') or (scope.reconciliation if scope else None)
    conversions = {c.source: c for c in income.conversions} if income else {}
    conversions.update((c.source, c) for c in audit.get('conversions', ()))
    legs = {leg.source: leg for leg in group.withholding} if group else {}
    group_refs = tuple(leg.source for leg in group.distributions + group.withholding) if group else ()
    refs = tuple(dict.fromkeys((row.source, *row.linked, *(scope.refs if scope else ()), *group_refs)))
    for ref in refs:
        note(withholding_source_caption(inventory, ref))
        source_detail(inventory, ref)
        attrs = inventory.sources.get(ref, {}).get('attrs', {})
        if attrs.get('description'):
            note(attrs['description'])
        for field, title in (('reportDate', 'Broker report date'), ('settleDate', 'Settlement date')):
            if attrs.get(field):
                note(f'{title} {attrs[field]}')
        if ref in conversions:
            fx = conversions[ref]
            note(f'Exact GBP {fx.exact_gbp} · GBP per unit {fx.gbp_per_unit} · {fx.fx_method} · '
                 f'{fx.fx_rate_date or fx.rate_month} · {fx.rate_provenance}')
        leg = legs.get(ref)
        if leg:
            note(label(leg.role))
            if leg.paired_source:
                note(f'Paired with source {leg.paired_source.canonical_id}, version {leg.paired_source.version_id}')
    if group:
        note(f'Reconciliation · {group.status} · signed GBP tax {group.event_date_gbp_net_withholding}')
        if group.adjustment_decision:
            note(f'{group.adjustment_decision.uk_period} · {group.adjustment_decision.fx_treatment}')
    if audit:
        note(f'{audit["decision_reference"]} · {audit["fx_treatment"]}')
        for review in audit.get('retained_fx_reviews', ()):
            note(f'Saved FX rate date {review.rate_date} for {review.event_date} · {review.decision_reference}')
    if scope and scope.saved and scope.refs != scope.saved_refs:
        note('Previously reviewed source versions')
        for ref in scope.saved_refs:
            source_detail(inventory, ref)
    for decision in (row.saved_tax, row.saved_cash, row.saved_fx, row.saved_group, row.decision):
        if decision:
            note(decision.decision_reference)
    for issue in row.requirements:
        note(issue.message)


def withholding_editor(state, income, rows, render, save):
    draft = state.withholding_draft
    row, edit = draft.payment, draft.edit
    inventory = state.funds_inventory
    disabled = state.saving or draft.stale
    scope = row.scope
    issues = {q.code for q in row.requirements}
    start, end = date(state.year, 4, 6), date(state.year + 1, 4, 5)

    def close():
        if state.saving:
            return
        if state.review_return:
            return state.return_to_review()
        current = next((p for p in rows if p.source == row.source), None)
        state.withholding_draft = (WithholdingDraft(inventory.revision, current, state.method)
                                   if edit and current else None)
        render()

    def begin(value):
        draft.edit = value
        render()

    def change(field, event):
        draft.edit = replace(draft.edit, **{field: event.value})

    ui.label(f'{row.investment} · {row.day or "Date unavailable"} · {row.amount} {row.currency}').classes(
        'pilot-strong').mark('withholding-payment-detail')
    note(f'{row.account} · {row.treatment} · {withholding_status(row, income is not None)}')
    if row.period:
        note(f'Reporting year {row.period}')
    if row.conversion:
        note(money(row.conversion.exact_gbp))
    if row.linked:
        note(withholding_link(row, inventory))
    advanced(partial(withholding_details, inventory, row, income))
    if draft.message:
        ui.label(draft.message).classes('pilot-warning').props('role=status').mark('withholding-edit-message')

    if edit is None:
        with ui.row():
            if row.selected and not row.prior and not disabled:
                if row.saved_tax:
                    button('Edit tax treatment', partial(begin, WithholdingEdit.from_saved('tax', row.saved_tax))).mark(
                        'withholding-edit-tax')
                elif not row.saved_cash and ('withholding_attribution' in issues or row.decision):
                    value = WithholdingEdit('tax', category=row.decision.category if row.decision else None)
                    button(('Review' if 'withholding_attribution' in issues else 'Override') + ' tax treatment',
                           partial(begin, value)).mark('withholding-edit-tax')
                if row.saved_cash:
                    button('Edit cash treatment', partial(begin, WithholdingEdit.from_saved('cash', row.saved_cash))).mark(
                        'withholding-edit-cash')
                elif 'income_prior_period_review' in issues or (
                        'withholding_attribution' in issues and not row.linked and row.day and start <= row.day <= end):
                    button('Review posting-year exclusion', partial(begin, WithholdingEdit('cash', category='excluded'))).mark(
                        'withholding-edit-cash')
                if state.method == 'ibkr_trade_date' and 'income_prior_period_review' not in issues:
                    if row.saved_fx:
                        button('Edit FX date', partial(begin, WithholdingEdit.from_saved('fx', row.saved_fx))).mark(
                            'withholding-edit-fx')
                    elif 'income_fx_value' in issues and row.currency != 'GBP':
                        button('Review FX date', partial(begin, WithholdingEdit('fx'))).mark('withholding-edit-fx')
                if scope and (scope.can_review and (scope.saved or 'income_correction_review' in issues)
                              or scope.saved and not income):
                    value = WithholdingEdit.from_saved('group', scope.saved) if scope.saved else WithholdingEdit('group')
                    button('Edit correction group' if scope.saved and scope.refs == scope.saved_refs
                           else 'Review correction group', partial(begin, value)).mark('withholding-edit-group')
            button('Back to withholding payments', close, disabled=state.saving).mark('withholding-close')
        return

    if edit.kind == 'group':
        ui.label('Review the complete correction group').classes('pilot-strong')
        note(f'Reporting year {scope.saved.uk_period if scope.saved else reporting_period(state.year)}')
        note(scope.saved.fx_treatment if scope.saved else ORIGINAL_FX)
        for ref in scope.refs:
            note(withholding_source_caption(inventory, ref))
    elif edit.kind == 'fx':
        note('Use an explicit date supported by an imported IBKR rate for this cash leg.')
        ui.input('FX rate date', value=edit.rate_date, on_change=partial(change, 'rate_date')).props(
            'outlined dense type=date stack-label').mark('withholding-rate-date').set_enabled(not disabled)
    elif edit.kind == 'tax':
        ui.select(TAX_TREATMENTS, label='Withholding treatment', value=edit.category,
                  on_change=partial(change, 'category')).props('outlined dense').mark(
                      'withholding-treatment').set_enabled(not disabled)
    elif row.saved_cash:
        ui.select(CASH_TREATMENTS, label='Cash treatment', value=edit.category,
                  on_change=partial(change, 'category')).props('outlined dense').mark(
                      'withholding-treatment').set_enabled(not disabled)
    else:
        note('Check that this payment belongs outside the selected reporting year.')
    ui.textarea('Supporting note (optional)', value=edit.reason, on_change=partial(change, 'reason')).props(
        'outlined dense').classes('pilot-full').mark('withholding-evidence').set_enabled(not disabled)
    confirmation = ('I reviewed every displayed distribution and withholding leg' if edit.kind == 'group'
                    else 'I confirm this decision for the displayed withholding source')
    ui.checkbox(confirmation, value=edit.confirmed, on_change=partial(change, 'confirmed')).mark(
        'withholding-confirmed').set_enabled(not disabled)
    with ui.row():
        button('Save', save, primary=True, disabled=disabled).mark('withholding-save')
        button('Cancel', close, disabled=state.saving).mark('withholding-cancel')


def withholding_section(state, navigate, render, save, income, issues):
    inventory = state.funds_inventory
    rows = withholding_payments(inventory, income, issues)
    if isinstance(state.token, tuple) and state.token[0] == 'withholding':
        _, ref, code = state.token
        state.token = None
        row = next((row for row in rows if row.source == ref), None)
        if row:
            edit = None
            if row.selected and not row.prior:
                if code in ('income_correction_review', 'income_correction_or_attribution') and row.scope and row.scope.can_review:
                    edit = WithholdingEdit.from_saved('group', row.scope.saved) if row.scope.saved else WithholdingEdit('group')
                elif code == 'income_fx_value' and state.method == 'ibkr_trade_date' and row.currency != 'GBP':
                    edit = WithholdingEdit.from_saved('fx', row.saved_fx) if row.saved_fx else WithholdingEdit('fx')
                elif code == 'income_prior_period_review':
                    edit = WithholdingEdit.from_saved('cash', row.saved_cash) if row.saved_cash else WithholdingEdit('cash', category='excluded')
                elif code == 'withholding_attribution' and row.linked and not row.saved_cash:
                    edit = WithholdingEdit.from_saved('tax', row.saved_tax) if row.saved_tax else WithholdingEdit(
                        'tax', category=row.decision.category if row.decision else None)
                elif code == 'withholding_attribution' and row.day and date(state.year, 4, 6) <= row.day <= date(state.year + 1, 4, 5):
                    edit = WithholdingEdit.from_saved('cash', row.saved_cash) if row.saved_cash else WithholdingEdit(
                        'cash', category='excluded')
            state.withholding_draft = WithholdingDraft(inventory.revision, row, state.method, edit)
    if state.withholding_draft:
        withholding_editor(state, income, rows, render, save)
        return
    if state.withholding_feedback:
        ui.label(state.withholding_feedback).classes('pilot-notice').props('role=status').mark('withholding-feedback')
    if income:
        totals = income.reporting_totals if income.reporting_totals is not None else income.provisional_reporting_totals
        period = reporting_period(state.year)
        selected = next((total for total in totals or () if total.uk_period == period), None)
        if income.reporting_totals is None and totals is not None:
            note('Provisional totals from recognised withholding sources')
        with ui.element('div').classes('pilot-result-grid'):
            for title, marker, attr in (('Foreign withholding', 'foreign', 'foreign_withholding_reporting_gbp'),
                                        ('UK PID tax', 'pid', 'pid_tax_gbp')):
                value = getattr(selected, attr) if selected else (exact_sum(()) if totals is not None else None)
                with ui.column().classes('pilot-metric').mark('withholding-total-' + marker):
                    note(title)
                    ui.label(money(value)).classes('pilot-value')
    else:
        _income_results_needed('withholding', issues)
    if issues:
        note(f'{len(issues)} outstanding withholding requirement{"s" if len(issues) != 1 else ""}')
        button('Open income requirements', partial(navigate, 'results', ('requirements', 'investment_income'))).mark('withholding-results-link')
    refs = {row.source for row in rows}
    other_issues = [q for q in issues if not refs.intersection(q.source_refs)]
    if other_issues:
        advanced(partial(review_items, inventory, other_issues, navigate), 'Other withholding requirements')
    if rows:
        withholding_table(state, rows, income is not None, render)
    elif income:
        note('No withholding findings in the current results.')


def income_view(state, navigate, render, save_distribution, save_interest, save_withholding, save_dds=None):
    inventory, result = state.funds_inventory, state.funds_result
    income_category = result.investment_income if result else None
    income = income_category.result if income_category else None
    requirements = income_requirements(inventory, income_category) if income_category else {}

    def distributions():
        issues = requirements.get('distribution', ())
        groups = grouped_distributions(inventory, income_category, issues, requirements.get('withholding', ()))
        by_source = {view.payment.source: (group, view) for group in groups for view in group.payments}
        if state.distribution_draft:
            payment = state.distribution_draft.payment
            group, view = by_source.get(payment.source, (None, None)) if payment else (None, None)
            distribution_editor(state, render, save_distribution, view, group)
            return
        if state.token is not None:
            ref, state.token = state.token[1] if isinstance(state.token, tuple) else state.token, None
            if ref in by_source:
                group, view = by_source[ref]
                state.distribution_investment = group.identity
                open_payment(state, view.payment, lambda: None)
                distribution_editor(state, render, save_distribution, view, group)
                return
        if state.distribution_feedback:
            ui.label(state.distribution_feedback).classes('pilot-notice').props('role=status').mark('distribution-feedback')
        if not income:
            blockers = income_category.requirements if income_category else ()
            _income_results_needed('distributions', blockers, getattr(income_category, 'technical_error', ''))
            if blockers:
                button('Open income requirements', partial(navigate, 'results', ('requirements', 'investment_income'))).mark('funds-results-needed')
            if groups:
                note('Showing payments with saved decisions.')
        selected = next((group for group in groups if group.identity == state.distribution_investment), None)
        if selected:
            distribution_payment_table(state, selected, income is not None, render)
            return
        if income:
            distribution_totals(income, navigate)
        other_issues = [question for question in issues if not set(question.source_refs).intersection(by_source)]
        if other_issues:
            advanced(lambda: review_items(inventory, other_issues, navigate), 'Other income requirements')
        if groups:
            distribution_investments(state, groups, income is not None, render)
        distribution_policy_list(state, render)

    def show_section(key, _tabs):
        sections[key]()

    sections = {'distributions': distributions, 'interest': partial(
        interest_section, state, navigate, render, save_interest, income, requirements.get('interest', ()), save_dds),
        'withholding': partial(withholding_section, state, navigate, render, save_withholding,
                               income, requirements.get('withholding', ()))}
    section_tabs(state, 'income_tab', (('distributions', 'Distributions & PIL'), ('interest', 'Interest'),
                                      ('withholding', 'Withholding')), show_section)
