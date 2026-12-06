# Copyright (C) 2026 TheBlueSonic-Coder
# SPDX-License-Identifier: GPL-3.0-only

"""Read and review the current source-linked futures calculation in NiceGUI."""
from datetime import date
import json

from nicegui import ui

from cgt_matching.futures import _source_label, _trade_date
from cgt_matching.futures_reviews import FuturesReview, TREATMENTS, save_futures_review
from sonictax_components import button
from application_presenter import money, plain


def futures_view(state, navigate):
    result = state.funds_result
    category = getattr(result, 'futures', None)
    if category is None or category.result is None:
        if category and category.technical_error:
            ui.label(category.technical_error).classes('pilot-warning')
        ui.label('Open Results & Review to calculate futures for this year.')
        return

    data = category.result
    ui.label('Futures').classes('pilot-strong').mark('futures-view')
    if data.rows or not category.requirements:
        count = len(data.rows)
        label = 'disposal' if count == 1 else 'disposals'
        ui.label(f'{count} {label} · {money(data.net_gain_gbp)} net gain or loss')
    else:
        ui.label('Verified futures disposal figures are pending.')
    for issue in category.requirements + category.qualifications:
        ui.label(issue.message).classes('pilot-warning').mark('futures-requirement')
    if data.positions:
        ui.label('Open positions').classes('pilot-strong')
        for lot in data.positions:
            ui.label(f'{lot.contract.symbol} · {lot.contract.account} · {lot.quantity} · {lot.day:%d %B %Y}')
    if data.rows:
        symbols = {event.disposal_key: event.contract.symbol for event in data.events if event.disposal_key}
        with ui.expansion('Futures disposals').classes('pilot-full'):
            for fact in data.rows:
                ui.label(f'{fact.tax_date:%d %B %Y} · {symbols[fact.disposal_id]} · '
                         f'{fact.quantity} · {money(fact.gain_gbp)}')
    if data.events:
        with ui.expansion('Lifecycle and cash evidence').classes('pilot-full').mark('futures-evidence'):
            with ui.element('div').classes('pilot-full pilot-evidence-scroll').props(
                    'tabindex="0" role="region" aria-label="Futures lifecycle and cash evidence"').mark('futures-evidence-scroll'):
                ui.code(json.dumps(plain(data.events), indent=2), language='json').classes('pilot-full')
    if not data.events and not data.positions and not category.requirements:
        ui.label('No futures activity in this calculation.')
    if data.review_sources:
        futures_review_form(state, result, data, navigate)


def futures_review_form(state, result, data, navigate):
    inventory = state.funds_inventory

    def source_label(source):
        try:
            day = _trade_date(source).isoformat()
        except ValueError:
            day = 'Date unavailable'
        return (f'{_source_label(source)} · {source.account} · {day} · {source.kind}'
                f' · {source.ref.canonical_id}:{source.ref.version_id[:12]}')

    rows = {source.ref: source_label(source) for source in data.review_sources}
    links = dict(rows)
    for ref, source in inventory.sources.items():
        attrs = source['attrs']
        if source['kind'] == 'trade' and attrs.get('assetCategory') == 'STK':
            links[ref] = f'{attrs.get("symbol")} · {source["account"]} · {attrs.get("tradeDate")} · Delivery asset'
    cash = {ref: f'{attrs.get("symbol")} · {account} · {attrs.get("date")} · '
                 f'{attrs.get("currency")} {attrs.get("amount")} · {attrs.get("activityDescription", "")}'
            for ref, (account, attrs) in data.cash_sources}
    with ui.expansion('Review futures evidence').classes('pilot-full').mark('futures-review'):
        source = ui.select(rows, label='Broker event', with_input=True).classes('pilot-full').mark('futures-source')
        kind = ui.select(TREATMENTS, label='Reviewed treatment').classes('pilot-full').mark('futures-treatment')
        related = ui.select(links, label='Related opening, transfer, option or delivery sources', multiple=True,
                            with_input=True).classes('pilot-full').mark('futures-related')
        evidence = ui.select(cash, label='Statement of Funds evidence', multiple=True,
                             with_input=True).classes('pilot-full').mark('futures-cash')
        with ui.row():
            tax = ui.input('Tax event date').props('type=date stack-label').mark('futures-tax-date')
            cash_date = ui.input('Cash date').props('type=date stack-label').mark('futures-cash-date')
        reason = ui.textarea('Evidence and reason for the treatment').classes('pilot-full').mark('futures-reason')
        confirm = ui.checkbox('I confirm this decision against the selected evidence').mark('futures-confirm')
        feedback = ui.label('').props('role=status')

        async def save():
            if not source.value or not kind.value or not confirm.value:
                feedback.set_text('Select the event and treatment and confirm the evidence.')
                return
            try:
                day = date.fromisoformat(tax.value)
                review = FuturesReview(source.value, kind.value, day, date.fromisoformat(cash_date.value or tax.value),
                                       tuple(related.value or ()), tuple(evidence.value or ()), reason.value)
                if not await state.worker(state.service.current, state.year, state.method, result):
                    raise ValueError('The calculation changed. Refresh Results & Review before saving.')
                await state.worker(save_futures_review, state.service.directory, inventory.revision.digest,
                                   result.futures_reviews_revision, review)
            except (ValueError, OSError) as error:
                feedback.set_text(str(error))
                return
            state.service.saved_change()
            await navigate('results', refresh_results=True)

        button('Save futures review', save, primary=True).mark('save-futures-review')
