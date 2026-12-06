# Copyright (C) 2026 TheBlueSonic-Coder
# SPDX-License-Identifier: GPL-3.0-only

"""Share-class reporting periods in Investments & Funds."""
from decimal import Context, localcontext
from functools import partial
import json
from pathlib import Path
import re

from nicegui import ui
from cgt_db.eri import hmrc_status, save_period, valid_isin
from hmrc_funds import check_now
from cgt_matching.fund_periods import accept_period_cost, preview_period
from sonictax_components import button


PROVIDERS = {
    'iShares': 'https://www.ishares.com/uk/individual/en/education/library?materialType=tax+information',
    'Vanguard': 'https://www.vanguardinvestor.co.uk/investing-explained/general-account-tax-information',
    'BlackRock': 'https://www.blackrock.com/uk/individual/en/resources/learn-more/reporting-fund-status',
    'Xtrackers': 'https://etf.dws.com/en-gb/',
    'State Street': 'https://www.ssga.com/uk/en_gb/institutional/resources/documents/announcements',
    'Invesco': 'https://www.invesco.com/uk/en/financial-products/etfs.html',
    'VanEck': 'https://www.vaneck.com/uk/en/fundlisting/',
    'HSBC': 'https://www.assetmanagement.hsbc.co.uk/en/intermediary/funds',
    'Legal & General': 'https://am.landg.com/en-uk/institutional/fundcentre/uk-reporting-funds/',
    'J.P. Morgan': 'https://am.jpmorgan.com/gb/en/asset-management/institutional/products/fund-documents/',
    'Leverage Shares': 'https://leverageshares.com/en-eu/',
}
ALIASES = {'Xtrackers': ('Xtrackers', 'DWS'), 'State Street': ('State Street','SPDR'),
           'Legal & General': ('Legal & General','L&G','LGIM'), 'J.P. Morgan': ('J.P. Morgan','JPMorgan','JP Morgan'),
           'Leverage Shares': ('Leverage Shares','Lever age Shares'), 'VanEck': ('VanEck','Van Eck')}
PRODUCT_PAGES = {
    'IE00B3XXRP09': ('Vanguard', 'https://www.vanguard.co.uk/professional/product/etf/equity/9503/IE00B3XXRP09'),
}

# English display names from CLDR, with ISO country codes from the IANA time zone database.
REPORT_CHOICES = json.loads(Path(__file__).with_name('eri_report_choices.json').read_text(encoding='utf-8'))
INCOME_TYPES = {'dividend': 'Dividend', 'interest': 'Interest', '': 'Not sure'}
FIELD = 'outlined dense stack-label'


def report_defaults(history, issuer_countries):
    """Suggest each field only when saved amounts for this exact share class agree."""
    values = {}
    origins = {}
    for field in ('currency', 'income_type', 'country'):
        recorded = {p[field] for p in history if p['state'] == 'amount' and p[field]}
        if len(recorded) == 1:
            values[field] = recorded.pop()
            origins[field] = 'From your saved reports for this share class.'
        elif field == 'country' and not recorded and len(issuer_countries) == 1:
            country = issuer_countries[0]
            if country in REPORT_CHOICES['countries']:
                values[field] = country
                origins[field] = 'Suggested from the issuer country in your broker statement.'
    return values, origins


def report_choice(label, group, value, marker):
    choices = {code: f'{name} ({code})' for code, name in
               sorted(REPORT_CHOICES[group].items(), key=lambda item: item[1])}
    if value and value not in choices:
        choices[value] = value  # Keep codes saved by earlier versions editable.
    picker = ui.select(choices, label=label, value=value or None, with_input=True, clearable=True)
    return picker.props(FIELD, remove='hide-selected fill-input').mark(marker)


def identify_provider(names):
    text = ' '.join(names).casefold()
    found = {p for p in PROVIDERS if any(re.search(r'(?<!\w)' + re.escape(alias.casefold()) + r'(?!\w)', text)
                                       for alias in ALIASES.get(p, (p,)))}
    if found == {'BlackRock', 'iShares'}:
        return 'iShares'
    return next(iter(found)) if len(found) == 1 else None


def arithmetic(fact):
    if fact.issue:
        return fact.issue
    if fact.state == 'zero':
        return 'Zero confirmed for this period.'
    if not fact.units:
        return 'No qualifying units at the reporting period end.'
    with localcontext(Context(prec=200)):
        native = fact.units * fact.per_unit
    return (f'{fact.units:f} units × {fact.currency} {fact.per_unit:f} = {fact.currency} {native:f}. '
            f'Income on {fact.received:%d %b %Y}: £{fact.gbp:f}. '
            f'Rate: £{fact.rate.gbp_per_unit:f} per {fact.currency} on {fact.rate.rate_date:%d %b %Y} '
            f'({fact.rate.source}).')


def fund_period_editor(inventory, state, submit, navigate):
    from nicegui_funds_income import broker_identifies_fund, investment_name
    saved = inventory.hmrc_list or {}
    with ui.row(align_items='center').classes('pilot-full justify-between'):
        ui.label(f"HMRC list published {saved.get('published') or '—'} · Last checked {saved.get('checked') or '—'}")
        button('Check HMRC list', partial(submit, check_now)).mark('eri-check-list')
    if saved.get('message') and 'unavailable' in saved['message']:
        ui.label(saved['message'])
    periods = inventory.eri_periods
    eligible = {row['security_key']: row for row in inventory.investments if row['security_key'] and (
        broker_identifies_fund(row) or row.get('hmrc_rows') or any(d['offshore_fund_status'] in
        ('reporting_fund','non_reporting_fund') for d in row['decisions']) or
        any(p['isin'] in row['isins'] for p in periods))}
    if not eligible:
        return
    ui.separator()
    ui.label('Use this form for a period shown in the fund report. To confirm zero for a single sale, '
             'open that sale’s “Check income” action in Results & Review.').classes('pilot-caption')
    with ui.row().classes('pilot-eri-layout'):
        with ui.column().classes('pilot-eri-fund'):
            ui.label('Find the fund report').classes('pilot-heading')
            selected = state.eri_fund if state.eri_fund in eligible else next(iter(eligible))
            selector = ui.select({key: investment_name(row) for key, row in eligible.items()},
                                 label='Fund share class', with_input=True, value=selected)
            selector.props(FIELD, remove='hide-selected fill-input').mark('eri-fund')
            fund_info = ui.column().classes('pilot-eri-fund-info')
        editor = ui.column().classes('pilot-eri-form')

    def fund_details(row, isin, history):
        if isin:
            ui.input('Share class ISIN', value=isin).props('readonly ' + FIELD).mark('eri-isin')
        day = inventory.display_date
        auto = hmrc_status(row, day)
        current = row['treatment']
        labels = {'reporting_fund':'Reporting', 'non_reporting_fund':'Non-reporting', 'unresolved':'Status needs checking'}
        if current and current.get('user_confirmed'):
            status = current['offshore_fund_status']
            ui.label(f"{labels.get(status, status)} · investor override from {current['effective_from']} "
                     f"to {current['effective_to'] or 'ongoing'}")
            if auto and auto != status:
                ui.label(f'HMRC list published {row.get("hmrc_edition") or "—"} · {labels[auto]} on {day}')
        elif auto == 'reporting_fund':
            ui.label(f'Verified reporting status · HMRC match on {day}')
        elif current and current.get('application_assumption'):
            ui.label(f'Non-reporting assumed under an established policy on {day}')
            ui.label(current['provenance'])
        else:
            ui.label('Status needs checking' if saved.get('published') else 'HMRC check unavailable')
            ui.label('Check the share class and fund status if the available evidence is insufficient for an automatic treatment.')
        override = current if current and current.get('user_confirmed') else None
        button('Change status', partial(navigate, 'investments', (selector.value, day, override, 'fund'))).mark('eri-change-status')
        known = next((p['provider'] for p in reversed(history) if p['provider'] in PROVIDERS), None)
        names = tuple(row['names']) + tuple(e[3] for e in row.get('hmrc_rows', ()))
        exact_provider, product_url = PRODUCT_PAGES.get(isin, (None, None))
        provider = ui.select(list(PROVIDERS), value=known or exact_provider or identify_provider(names),
                             label='Fund provider', clearable=True).props(FIELD).mark('eri-provider')

        @ui.refreshable
        def provider_link():
            if product_url and provider.value == exact_provider:
                ui.link('Open fund on ' + exact_provider, product_url, new_tab=True)
            elif provider.value in PROVIDERS:
                ui.link('Find fund on ' + provider.value, PROVIDERS[provider.value], new_tab=True)
        provider_link()
        provider.on_value_change(lambda _: provider_link.refresh())
        ui.label('Look for the UK report to investors. Match the ISIN above to the share class in the report.'
                 if isin else 'Look for the UK report to investors for your share class.').classes('pilot-caption')
        return provider

    def period_details(row, isin, history, provider):
        current = row['treatment']
        result = state.funds_result
        shares = result.share_calculation if result else None
        if shares:
            conflicts = {ref for q in result.shares.requirements if q.code == 'fund_eri_conflict' for ref in q.source_refs}
            facts = shares.calculation.database_result.eri_periods
            for ref, sale_date, _ in inventory.nil_reviews:
                if ref not in conflicts or (int(ref.canonical_id), int(ref.version_id)) not in row['sources']:
                    continue
                ids = tuple(f.id for f in facts if f.isin == isin and f.end < sale_date and f.gbp)
                ui.label(f'You previously confirmed zero for the sale on {sale_date:%d %b %Y}. '
                         'The saved fund periods now add to its cost.')
                button('Use the fund periods for this sale',
                       partial(submit, accept_period_cost, inventory.revision, ref, sale_date, ids))
        status = (current or {}).get('offshore_fund_status')
        previously_reporting = bool(row.get('hmrc_rows')) or any(
            d['offshore_fund_status'] == 'reporting_fund' for d in row['decisions'])
        if not history and status != 'reporting_fund' and not previously_reporting:
            ui.label('No ERI entry is needed for a non-reporting period.' if status == 'non_reporting_fund'
                     else 'Check the fund’s reporting status to see whether an ERI entry is needed.')
            return
        if not isin:
            ui.label('A single share-class ISIN is needed to enter a reporting period.')
            return
        ui.label('Enter income for a reporting period').classes('pilot-heading')
        if not history and status != 'reporting_fund':
            ui.label('Enter ERI for periods when this share class had reporting status.')
        choices = {'new':'Add reporting period'}
        labels = {'zero':'Zero confirmed for this period','amount':'Amount entered','open':'Awaiting report'}
        for p in reversed(history):
            choices[p['period_end']] = p['period_end'] + ' · ' + labels[p['state']]

        @ui.refreshable
        def fields(selected):
            old = next((p for p in history if p['period_end'] == selected), {})
            values, origins = (old, {}) if old else report_defaults(history, row['issuer_countries'])

            def suggestion(field, control):
                if field in origins:
                    ui.label(origins[field] + ' Check this report.').classes('pilot-caption').bind_visibility_from(
                        control, 'value', value=values[field])

            with ui.element('div').classes('pilot-eri-grid'):
                ui.select(choices, value=selected, label='Reporting period', on_change=lambda e: fields.refresh(e.value)
                          ).props(FIELD).mark('eri-period')
                with ui.column().classes('pilot-eri-field'):
                    end = ui.input('Period end date', value=old.get('period_end', '')).props(
                        'type=date ' + FIELD).mark('eri-end')
                    if old:
                        end.disable()
                    ui.label('Use the last day covered by the fund report.').classes('pilot-caption')

            with ui.element('div').classes('pilot-eri-grid'):
                with ui.column().classes('pilot-eri-field'):
                    amount = ui.input('Excess income per unit', value=old.get('per_unit') or '',
                                      placeholder='e.g. 0.125').props(FIELD + ' inputmode=decimal').mark('eri-amount')
                    ui.label('Copy the excess reportable income (ERI) for one unit. '
                             'Sonic Tax works out your total.').classes('pilot-caption')
                with ui.column().classes('pilot-eri-field'):
                    currency = report_choice('Report currency', 'currencies', values.get('currency'), 'eri-currency')
                    ui.label('Choose the currency beside the per-unit figure, for example US Dollar (USD).').classes(
                        'pilot-caption')
                    suggestion('currency', currency)
            with ui.element('div').classes('pilot-eri-grid'):
                with ui.column().classes('pilot-eri-field'):
                    country = report_choice('Source country', 'countries', values.get('country'), 'eri-country')
                    ui.label('Choose the country the fund income comes from. Search by name or code.').classes(
                        'pilot-caption')
                    suggestion('country', country)
                with ui.column().classes('pilot-eri-field'):
                    ui.label('How does the report describe the income?').classes('pilot-strong')
                    kind = ui.radio(INCOME_TYPES, value=values.get('income_type') or '').props(
                        'inline dense aria-label="Income type in the fund report"').classes('pilot-full').mark('eri-kind')
                    suggestion('income_type', kind)
            with ui.column().classes('pilot-eri-field'):
                standard = ui.checkbox('I can use the reported figure without adjusting it for my holding',
                                       value=bool(old.get('standard_terms'))).mark('eri-standard')
                ui.label('Equalisation is an adjustment for income that built up before you bought your units. '
                         'If the report calls for this or another adjustment to your figure, or you’re unsure, '
                         'leave the box unticked. You can still save the amount for review.').classes('pilot-caption')
            note = ui.input('Report link or note (optional)', value=old.get('note', '')).props(FIELD).mark('eri-note')
            saved = getattr(getattr(getattr(state.funds_result, 'investment_income', None), 'result', None), 'eri_periods', ())
            fact = next((f for f in saved if f.id == old.get('id')), None)
            explanation = ui.label(arithmetic(fact) if fact else '').props('role=status').mark('eri-preview-value')
            amount_button = None
            previewed = None

            def entered_amount():
                return (isin, end.value, 'amount', amount.value, currency.value, kind.value or '',
                        country.value, standard.value, '', '')

            def changed():
                nonlocal previewed
                previewed = None
                amount_button.set_text('Preview amount')
                explanation.set_text('')

            async def preview():
                nonlocal previewed
                values = entered_amount()
                try:
                    from cgt_db.eri import period_input
                    period_input(*values)
                except ValueError as exc:
                    explanation.set_text(str(exc))
                    return
                try:
                    projected = await state.worker(preview_period, state.service.directory, state.method, *values)
                    message = arithmetic(projected)
                except ValueError as exc:
                    message = str(exc)
                if values != entered_amount():
                    return
                explanation.set_text(message)
                previewed = values
                amount_button.set_text('Save amount')

            async def record(action):
                if action == 'amount' and previewed != entered_amount():
                    await preview()
                    return
                await submit(save_period, inventory.revision, row['security_key'], isin, end.value, action,
                             amount.value, currency.value, kind.value or '', country.value, standard.value,
                             provider.value or '', note.value)
            ui.label('If the report shows zero, confirm zero for this period. '
                     'If you’re waiting for the figure, enter the period end and choose Leave open.').classes(
                         'pilot-caption')
            with ui.row(align_items='center').classes('pilot-full'):
                amount_button = button('Preview amount', partial(record, 'amount'), primary=True).mark('eri-save')
                button('Confirm zero for this period', partial(record, 'zero')).mark('eri-zero')
                button('Leave open', partial(record, 'open')).mark('eri-open')
            for field in (end, amount, currency, kind, country, standard):
                field.on_value_change(lambda _: changed())
        fields(history[-1]['period_end'] if history else 'new')

    def details():
        row = eligible[selector.value]
        state.eri_fund = selector.value
        isin = row['isins'][0] if len(row['isins']) == 1 and valid_isin(row['isins'][0]) else ''
        history = [p for p in periods if p['isin'] == isin]
        fund_info.clear()
        editor.clear()
        with fund_info:
            provider = fund_details(row, isin, history)
        with editor:
            period_details(row, isin, history, provider)

    details()
    selector.on_value_change(lambda _: details())
