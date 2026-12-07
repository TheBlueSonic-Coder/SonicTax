# Copyright (C) 2026 TheBlueSonic-Coder
# SPDX-License-Identifier: GPL-3.0-only

"""Guarded local SonicTax application shell."""
import asyncio
from dataclasses import replace
from functools import partial
import hashlib
import json
import re
from datetime import date
from pathlib import Path
from sqlite3 import Error as SQLiteError
from urllib.parse import urlencode

from nicegui import app, run, ui

import investor_setup as setup
import application_export as exports
import partial_tax_summary as partial_summary
from rights_review import save_terms as save_rights_terms
from review_notes import editable_note
from share_export import ShareCsvUnavailable
from cgt_db.repository import StaleRevision
from holdings_pilot import PilotState, read_error
from investor_reset import CLEAR_INVESTMENTS, ResetRecoveryRequired
from corporate_action_history import retained_ownership, treasury_bill_reporting_year
from nicegui_investor_setup import continue_to_results, import_view, investor_view, opening_view, outstanding_holdings_actions, transfer_setup_view
from nicegui_funds_income import income_view, investments_view
from distribution_payments import PAYMENT_TREATMENTS, distribution_events, reporting_answers
from nicegui_results_review import (_disclosure, result_card_notes, result_card_status,
                                    review_evidence_sections, review_requirements, source_answer_view)
from nicegui_export import export_view
from nicegui_help import ABOUT_TITLE, HELP_TITLE, about_sonictax, help_view
from nicegui_settings import settings_view
from results_review import ReviewTarget, awaiting_matching_statements, ftcr_only, save_source_answer
from distribution_review import (CARRYOVER, CARRYOVER_CONFIRMATION, FOREIGN, UK,
                                  UNSURE as DISTRIBUTION_UNSURE, DistributionDecision, taxable_confirmation)
from merger_actions import NO_CASH, CASH, UNSURE, QUALIFYING, OTHER_TREATMENT, FINAL_DELIVERY
from removal_review import DISSOLUTION, DISSOLUTION_CONFIRMATION, RIGHTS, RIGHTS_CONFIRMATION, RemovalDecision
from fund_notices import corporate_review_explanation
from application_presenter import (
    CATEGORIES, has_futures_activity, money, plain, result_totals, tax_year_label,
)
from sonictax_components import (install_theme, sidebar_button, button,
    theme_mode, theme_controls, brand, select_navigation)


def marker(token):
    return 'transfer-' + hashlib.sha256(repr(token).encode()).hexdigest()[:16]


def caption(text):
    return ui.label(text).classes('pilot-caption')


def heading(text):
    return ui.label(text).classes('pilot-heading').props('role=heading aria-level=2')


def update_action_date_warning(warning, value, broker_day, field, *, event_date, broker_label='broker action date'):
    try:
        entered = date.fromisoformat(value or '')
    except ValueError:
        warning.set_visibility(False)
        return
    delta = (entered - broker_day).days
    timing = ('The entered date precedes the broker date.' if delta < 0 else
              'The entered date is more than 60 days after the broker date.' if delta > 60 else '')
    entered_year = entered.year - int(entered < date(entered.year, 4, 6))
    broker_year = broker_day.year - int(broker_day < date(broker_day.year, 4, 6))
    different_year = event_date and entered_year != broker_year
    entered_text = f'{entered.day} {entered:%B %Y}'
    broker_text = f'{broker_day.day} {broker_day:%B %Y}'
    if different_year:
        entered_text += f' (UK tax year {entered_year}/{(entered_year + 1) % 100:02d})'
        broker_text += f' (UK tax year {broker_year}/{(broker_year + 1) % 100:02d})'
    messages = [timing, 'The dates fall in different UK tax years.' if different_year else '']
    visible = any(messages)
    if visible:
        advice = ('Check the event date against your evidence.' if event_date else
                  'Valuation dates can legitimately differ. Check the date against your valuation evidence.')
        warning.set_text(' '.join(filter(None, (
            f'Entered {field} is {entered_text}. The {broker_label} is {broker_text}.', *messages, advice))))
    warning.set_visibility(visible)


def watch_action_date(control, broker_day, field, *, event_date=True, broker_label='broker action date'):
    warning = ui.label('').classes('pilot-warning pilot-full').props('role=status').mark('corporate-date-warning')
    update = partial(update_action_date_warning, warning, broker_day=broker_day, field=field,
                     event_date=event_date, broker_label=broker_label)
    control.on_value_change(lambda event: update(event.value))
    update(control.value)


def merger_form(state, day, save, discard):
    draft = state.corporate_draft()
    if draft is None:
        return

    def update(field, event):
        draft.choices = replace(draft.choices, **{field: event.value})
        if field in ('cash', 'treatment'):
            withdraw.value = False
        final.set_visibility(draft.choices.qualifying)
        unsupported.set_visibility(not draft.choices.qualifying)

    disabled = state.saving or draft.stale
    answers = draft.choices
    model = draft.model
    evidence = model.evidence
    original = model.choices
    ratio_changed = (answers.numerator, answers.denominator) != (original.numerator, original.denominator)
    ratio_needs_review = not evidence.shares_agree and (evidence.ratio is not None or model.saved is None)

    def question(field, label, choices):
        title = ui.label(label).classes('pilot-strong')
        ui.radio(choices, value=getattr(answers, field), on_change=partial(update, field)).props(
            f'aria-labelledby="{title.html_id}"').classes('pilot-share-review-choices').mark(
            'merger-' + field).set_enabled(not disabled)

    with ui.column().classes('pilot-panel pilot-editor pilot-share-review'):
        with ui.column().classes('pilot-full pilot-share-review-section'):
            heading('What information the investor needs to establish')
            question('cash', 'Did you receive any cash as part of the exchange, including cash in lieu of fractional shares?', {
                NO_CASH: 'I received shares only',
                CASH: 'I received cash as part of the exchange',
                UNSURE: 'I’m not sure whether I received cash',
            })
            question('treatment', 'What UK tax treatment does your evidence support?', {
                QUALIFYING: 'Qualifying share exchange. Carry over the original acquisition cost.',
                OTHER_TREATMENT: 'Taxable disposal or another UK tax treatment',
                UNSURE: 'I’m not sure about the UK tax treatment',
            })
            final = ui.checkbox(FINAL_DELIVERY, value=answers.final,
                                on_change=partial(update, 'final')).mark('merger-final')
            final.set_enabled(not disabled)
            final.set_visibility(answers.qualifying)
            with ui.column() as unsupported:
                caption('Cash payments and uncertain or other UK treatments keep the exchange open for review.')
                withdraw = ui.checkbox('Withdraw the previous qualifying decision', value=answers.withdraw,
                                       on_change=partial(update, 'withdraw')).mark('merger-withdraw')
                withdraw.set_visibility(model.saved is not None)
                withdraw.set_enabled(not disabled)
            unsupported.set_visibility(not answers.qualifying)
            with ui.expansion('Check or correct the exchange ratio', value=ratio_needs_review or ratio_changed).classes(
                    'pilot-full').mark('merger-ratio'):
                caption('Use the documented ratio from the issuer’s merger terms. If those terms differ from the broker '
                        'records, reconcile the broker records before saving.')
                with ui.element('div').classes('pilot-share-review-grid'):
                    for field, label in (('numerator', 'New shares in ratio'), ('denominator', 'Original shares in ratio')):
                        with ui.column().classes('pilot-share-review-field'):
                            title = ui.label(label).classes('pilot-strong')
                            ui.input(value=getattr(answers, field), on_change=partial(update, field)).props(
                                f'outlined dense inputmode=numeric aria-labelledby="{title.html_id}"').classes(
                                'pilot-full').mark('merger-' + field).set_enabled(not disabled)
            ui.textarea('Additional notes (optional)', value=answers.notes, on_change=partial(update, 'notes')).props(
                'outlined dense autogrow').classes('pilot-full').mark('merger-notes').set_enabled(not disabled)
        with ui.column().classes('pilot-full pilot-share-review-section'):
            heading('Where the investor can find that information')
            ui.label('Check the merger notice in IBKR Client Portal under Message Center → Inbox → Corporate Actions. '
                     'Compare it with the Corporate Actions and cash entries in your Activity Statement to confirm '
                     'the final share delivery and any cash paid for fractional shares.')
            ui.label('Look for the issuer’s merger circular, scheme document or shareholder tax guide. Find the section '
                     'for UK shareholders and check what it says about the exchange and any cash paid.')
            symbols = (attrs.get('symbol', '') for _, attrs in evidence.surrendered + evidence.received)
            tickers = dict.fromkeys(symbol for symbol in symbols if re.fullmatch(r'[A-Za-z0-9._-]+', symbol))
            query = urlencode({'q': ' '.join((*tickers, str(day.year), 'merger UK shareholder tax treatment'))})
            ui.link('Search for UK shareholder tax treatment', f'https://www.google.com/search?{query}',
                    new_tab=True).props('rel="noopener noreferrer"').mark('merger-tax-search')
        with ui.column().classes('pilot-full pilot-share-review-section'):
            heading('How the supplied information affects the calculation')
            ui.label('For a qualifying share-only exchange, SonicTax carries the full allowable acquisition cost of the '
                     'surrendered shares over to the replacement shares. That carried-over cost is used when you later '
                     'dispose of the replacement shares.')
        if draft.message:
            ui.label(draft.message).classes('pilot-warning').props('role=status')
        with ui.row():
            button('Save', save, primary=True, disabled=disabled).mark('merger-save')
            button('Cancel', partial(discard, 'corporate'), disabled=state.saving).mark('merger-cancel')
            if draft.stale:
                button('Reload saved decision', partial(discard, 'merger_edit')).mark('merger-reload')


def merger_details(state, model, event, navigate, save, discard):
    evidence = model.evidence
    with ui.column().classes('pilot-panel pilot-editor pilot-share-review-section'):
        heading('What SonicTax already knows')
        for label, legs in (('Surrendered', evidence.surrendered), ('Received', evidence.received)):
            for _, attrs in legs:
                security = attrs.get('symbol') or 'Security identifier unavailable'
                ui.label(f'{label} · {attrs["quantity"].removeprefix("-")} shares · {security}')
        if evidence.ratio:
            new, old = evidence.ratio
            ui.label(f'Broker exchange ratio · {new} new shares for {old} original shares')
        else:
            ui.label('Broker exchange ratio · Unavailable')
        if evidence.shares_agree:
            ui.label(f'Broker share quantities reconcile · {evidence.expected_quantity} new shares')
        elif evidence.ratio:
            ui.label('Broker share quantities do not match the documented ratio.')
        ui.label(f'Broker reconciliation · {evidence.status}')
        if evidence.status == 'Unsupported':
            caption(evidence.reasons[0])
        elif evidence.shares_agree and evidence.status == 'Needs evidence' and model.saved is None:
            caption('The imported share quantities alone cannot establish whether final settlement included cash.')
        if model.saved:
            ui.label('Saved investor decision').classes('pilot-strong')
            ui.label(model.choices.cash)
            ui.label(model.choices.treatment)
            ui.label('Final delivered shares confirmed without missing cash or fractional settlement.')
            if not evidence.ratio:
                ui.label(f'Saved exchange ratio · {model.choices.numerator} new shares for '
                         f'{model.choices.denominator} original shares')
            if model.choices.notes:
                ui.label(model.choices.notes)
    feedback = state.corporate_feedback.get(state.token)
    if feedback:
        ui.label(feedback).props('role=status')
    if state.view == 'merger_edit':
        merger_form(state, event['day'], save, discard)
    elif model.editable:
        button('Edit decision' if model.saved else 'Review merger',
               partial(navigate, 'merger_edit', state.token)).mark('merger-edit')
    else:
        caption('Editing is unavailable for this merger with the current reviewed inputs and broker evidence.')


def distribution_evidence_help(source):
    with ui.column().classes('pilot-full pilot-share-review-section').mark('distribution-evidence-help'):
        heading('Where the investor can find that information')
        ui.label('In IBKR Client Portal, check Message Center → Inbox → Corporate Actions for the notice. '
                 'For the recorded receipt, check Corporate Actions in your Activity Statement. '
                 'Ask IBKR Client Services if you cannot find an older notice.')
        with ui.row().classes('pilot-distribution-links'):
            ui.link('IBKR corporate action notices',
                    'https://ibkrguides.com/clientportal/messagecenter/viewingcorporateactions.htm', new_tab=True)
            ui.link('IBKR Activity Statement entries',
                    'https://www.interactivebrokers.com/support/faq/content/view-allocation-corporate-action-50646893',
                    new_tab=True)
        ui.label('Start with the issuer’s original notice or shareholder tax guide. Check what shareholders received '
                 'and whether the event qualifies for a UK cost split or is treated as a taxable dividend.')
        if source.parent_countries == {'US'}:
            ui.label('Look for the issuer’s completed US Form 8937. It may show the dates and per-share values.')
            issuer_search = ('Search for the issuer’s Form 8937', '"Form 8937"')
        else:
            ui.label('Look for the issuer’s shareholder tax guidance for the demerger or spin-off.')
            issuer_search = ('Search for shareholder tax guidance', '(demerger OR spin-off) shareholder tax guidance')
        ui.label('For a cost split, look for both share prices on the same qualifying date, often the ex-date, '
                 'in the same currency. For a taxable dividend, look for the new share’s value on the distribution date. '
                 'Check that the original issuer documents and any values you use are suitable for UK tax purposes.')
        parent, child = source.parent_label, source.attributes.get('symbol', '')
        if all(re.fullmatch(r'[A-Za-z0-9._-]+', symbol) for symbol in (parent, child)):
            event = f'{parent} {child} {source.day.year}'
            with ui.row().classes('pilot-distribution-links'):
                for label, topic in (issuer_search, ('Search for per-share values', 'spin-off market value per share')):
                    query = urlencode({'q': f'{event} {topic}'})
                    ui.link(label, f'https://www.google.com/search?{query}', new_tab=True).props('rel="noopener noreferrer"')


def distribution_technical_guidance():
    heading('HMRC technical guidance')
    with ui.row().classes('pilot-distribution-links'):
        ui.link('HMRC on splitting the original cost',
                'https://www.gov.uk/hmrc-internal-manuals/capital-gains-manual/cg51995', new_tab=True)
        ui.link('HMRC on UK distributions',
                'https://www.gov.uk/hmrc-internal-manuals/savings-and-investment-manual/saim5020', new_tab=True)
        ui.link('HMRC on foreign dividends',
                'https://www.gov.uk/hmrc-internal-manuals/savings-and-investment-manual/saim5210', new_tab=True)


def distribution_price_text(value):
    """Normalise the displayed decimal without rounding a quoted value."""
    match = re.fullmatch(r'([+-]?)([0-9]*)(?:\.([0-9]*))?', value)
    if not match:
        return value
    sign, whole, fraction = match.groups()
    if not (whole or fraction):
        return value
    return f"{sign}{whole or '0'}.{(fraction or '').rstrip('0').ljust(2, '0')}"


def distribution_form(state, save, discard):
    draft = state.corporate_draft()
    if draft is None:
        return
    answers = draft.choices
    source, saved = draft.model.source, draft.model.saved
    child = source.attributes.get('symbol') or 'New shares'
    parent = source.parent_label or 'Original shares'
    disabled = state.saving or draft.stale
    taxable_choices = (UK, FOREIGN)
    price_fields = ('market_value', 'parent_value', 'child_value')
    substantive = ('treatment', 'day', 'currency', *price_fields, 'friday')
    preview_timer = None
    preview_request = 0
    preview_lock = asyncio.Lock()

    async def show_preview(request, choices, method, generation):
        def current():
            return (request == preview_request and generation == state.generation and method == state.method
                    and not preview.is_deleted and not draft.stale and not state.saving
                    and state.corporate_draft() is draft)

        async with preview_lock:
            if not current():
                return
            try:
                result = await state.worker(state.service.preview_distribution, draft.model, choices, method)
            except StaleRevision:
                message = 'The records changed. Reopen this review to see the latest preview.'
            except (ValueError, OSError, SQLiteError) as error:
                message = read_error(error)
            else:
                if result.parent_cost is not None:
                    message = (f'For each £100 of original allowable cost\n'
                               f'{parent} keeps {money(result.parent_cost)} · {child} receives {money(result.child_cost)}\n'
                               'The actual adjustment uses the allowable cost calculated from your share history.')
                else:
                    message = (f'Dividend income {money(result.child_cost)}\n'
                               f'Acquisition cost of the new {child} shares {money(result.child_cost)}')
            if current():
                preview_message.set_text(message)

    def refresh_preview(choices):
        nonlocal preview_request, preview_timer
        preview_request += 1
        if preview_timer is not None:
            preview_timer.cancel()
            preview_timer = None
        carryover = choices.treatment == CARRYOVER
        taxable = choices.treatment in taxable_choices
        values = (choices.parent_value, choices.child_value) if carryover else (choices.market_value,)
        complete = not disabled and (carryover or taxable) and all((choices.day, choices.currency, *values))
        preview.set_visibility(complete)
        if complete:
            preview_message.set_text('Checking the valuation evidence…' if carryover else 'Checking the local FX evidence…')
            with preview:
                preview_timer = ui.timer(0.35, partial(show_preview, preview_request, choices, state.method,
                                                      state.generation), once=True)

    def refresh():
        choices = draft.choices
        carryover = choices.treatment == CARRYOVER
        taxable = choices.treatment in taxable_choices
        unsure = choices.treatment == DISTRIBUTION_UNSURE
        fields.set_visibility(carryover or taxable)
        confirmed.set_visibility(carryover or taxable)
        prices.set_visibility(carryover)
        market.set_visibility(taxable)
        valuation_note.set_visibility(carryover)
        withdraw.set_visibility(unsure and saved is not None)
        try:
            saturday = date.fromisoformat(choices.day).weekday() == 5
        except ValueError:
            saturday = False
        friday.set_visibility(taxable and saturday)
        day_label.set_text('Qualifying valuation date' if carryover else 'Distribution and valuation date')
        day.props['aria-label'] = day_label.text
        update_action_date_warning(date_warning, choices.day if carryover or taxable else '', source.day,
                                   'distribution date' if taxable else 'valuation date', event_date=taxable)
        note_label.set_text('Source for the treatment (optional)' if carryover else 'Treatment and valuation sources (optional)')
        note.props['aria-label'] = note_label.text
        confirmed.text = CARRYOVER_CONFIRMATION if carryover else taxable_confirmation(choices.treatment == UK)
        guidance.set_visibility(choices.treatment is not None)
        carryover_effect = ('SonicTax splits the original allowable cost between the original and new shares '
                            'using the two market values and the entitlement ratio.')
        taxable_effect = ('SonicTax converts the value of the new shares to GBP using the selected FX method. '
                          'The same amount is used for dividend income and the new shares’ acquisition cost.')
        if carryover:
            message = 'Enter both per-share market values on the qualifying date in one currency.'
            effect = carryover_effect
        elif taxable:
            message = 'Enter the distribution date and the evidenced market value per new share on that date.'
            effect = taxable_effect
        elif unsure:
            message = 'You can return when you have the evidence.'
            effect = ('The calculation uses the saved decision until you withdraw it.' if saved else
                      'This event stays unresolved until you confirm a treatment and valuation.')
        else:
            message = ''
            effect = (f'For a qualifying cost split, {carryover_effect} For a taxable share dividend, the value in GBP '
                      'sets both the dividend income and the new shares’ acquisition cost.')
        guidance.set_text(message)
        calculation_effect.set_text(effect)
        save_button.set_enabled(not disabled and (carryover or taxable or (unsure and bool(saved) and choices.withdraw)))
        cancel_button.set_text('Leave for later' if unsure and saved is None else 'Cancel')

    def update(field, event):
        choices = draft.choices
        value = event.value if event.value is not None or field == 'treatment' else ''
        previous = getattr(choices, field)
        if previous == value or (field in price_fields and distribution_price_text(previous) == value):
            return
        updated = replace(choices, **{field: value})
        if field in substantive:
            updated = replace(updated, confirmed=False)
            if field == 'day':
                updated = replace(updated, friday=False)
            if field == 'treatment':
                updated = replace(updated, withdraw=False)
                family = taxable_choices if value in taxable_choices else (CARRYOVER,)
                if value in family and choices.treatment not in family:
                    original = draft.model.choices
                    if original.treatment in family:
                        updated = replace(updated, day=original.day, currency=original.currency, friday=original.friday)
                    else:
                        updated = replace(updated, day='', currency=source.broker_currency, friday=False)
            draft.choices = updated
            day.value, currency.value, friday.value = updated.day, updated.currency, updated.friday
            confirmed.value, withdraw.value = updated.confirmed, updated.withdraw
            refresh()
            refresh_preview(updated)
        else:
            draft.choices = updated
            if field == 'withdraw':
                refresh()

    def text(field, label, *, props='', multiline=False):
        with ui.column().classes('pilot-share-review-field'):
            title = ui.label(label).classes('pilot-strong')
            widget = ui.textarea if multiline else ui.input
            value = getattr(answers, field)
            is_price = field in price_fields
            control = widget(value=distribution_price_text(value) if is_price else value,
                             on_change=partial(update, field))
            if is_price:
                control.on('blur', lambda: control.set_value(distribution_price_text(control.value or '')))
                props = 'inputmode=decimal'
            control.props(f'outlined dense {props}')
            control.props['aria-label'] = label
            control.classes('pilot-full').mark('distribution-' + field).set_enabled(not disabled)
        return title, control

    with ui.column().classes('pilot-panel pilot-editor pilot-share-review'):
        with ui.column().classes('pilot-full pilot-share-review-section'):
            heading('What information the investor needs to establish')
            ui.label('Choose the UK treatment your evidence supports. Enter the date and market values it supports, then confirm the decision.')
            cards = {
                CARRYOVER: ('Split the original share cost', 'If the spin-off qualifies, move part of the original share cost to the new shares.'),
                UK: (UK, 'Use the value received as UK dividend income and as the cost of the new shares.'),
                FOREIGN: (FOREIGN, 'Use the value received as foreign dividend income and as the cost of the new shares.'),
                DISTRIBUTION_UNSURE: ('I’m not sure', 'Leave this spin-off open for further review.'),
            }
            treatment = ui.radio({key: title for key, (title, _) in cards.items()}, value=answers.treatment,
                                 on_change=partial(update, 'treatment')).props(
                'aria-label="UK tax treatment"').classes('pilot-share-review-choices').mark(
                'distribution-treatment').set_enabled(not disabled)
            for index, (title, description) in enumerate(cards.values()):
                with treatment.add_slot(f'label-{index}'):
                    ui.label(title).classes('pilot-strong')
                    caption(description)
            guidance = caption('')
            with ui.column().classes('pilot-full') as fields:
                with ui.element('div').classes('pilot-share-review-grid'):
                    day_label, day = text('day', 'Valuation date', props='type=date')
                    _, currency = text('currency', 'Valuation currency')
                date_warning = ui.label('').classes('pilot-warning pilot-full').props('role=status').mark(
                    'corporate-date-warning')
                caption('Use the currency of your valuation evidence.')
                with ui.column().classes('pilot-distribution-single-price') as market:
                    text('market_value', 'Market value per new share on the distribution date')
                with ui.element('div').classes('pilot-share-review-grid') as prices:
                    text('parent_value', f'{parent} market value per share')
                    text('child_value', f'{child} market value per share')
                friday = ui.checkbox('Use the evidenced Friday FX rate for this Saturday distribution', value=answers.friday,
                                     on_change=partial(update, 'friday')).mark('distribution-friday').set_enabled(not disabled)
                note_label, note = text('note', 'Treatment and valuation sources (optional)', props='autogrow', multiline=True)
                with ui.column().classes('pilot-full') as valuation_note:
                    text('valuation_note', 'Source for the market values (optional)', props='autogrow', multiline=True)
            with ui.column().classes('pilot-warning pilot-full gap-2').mark('distribution-uk-tax-warning') as warning:
                with ui.row().classes('items-center gap-2'):
                    ui.icon('warning_amber').props('aria-hidden=true')
                    ui.label('Important — UK tax treatment').classes('pilot-strong')
                ui.label('A spin-off can be tax-free overseas and still be taxable as dividend income in the UK.')
                ui.label('Form 8937 may give useful dates and share values. Its cost allocation is for US tax purposes.')
                ui.label('Choose “Split the original share cost” only if your evidence supports that treatment under UK rules.')
            confirmed = ui.checkbox('', value=answers.confirmed, on_change=partial(update, 'confirmed')).mark(
                'distribution-confirmed').set_enabled(not disabled)
            confirmed.props['aria-describedby'] = warning.html_id
            withdraw = ui.checkbox('Withdraw the previous decision and return this action to review', value=answers.withdraw,
                                   on_change=partial(update, 'withdraw')).mark('distribution-withdraw').set_enabled(not disabled)
        distribution_evidence_help(source)
        with ui.column().classes('pilot-full pilot-share-review-section'):
            heading('How the supplied information affects the calculation')
            calculation_effect = ui.label('').mark('distribution-calculation-effect')
            with ui.column().classes('pilot-panel pilot-distribution-preview') as preview:
                ui.label('Acquisition cost preview').classes('pilot-strong')
                preview_message = ui.label('').props('role=status').mark('distribution-preview')
        if draft.message:
            ui.label(draft.message).classes('pilot-warning').props('role=status')
        with ui.row():
            save_button = button('Save', save, primary=True, disabled=disabled).mark('distribution-save')
            cancel_button = button('Cancel', partial(discard, 'corporate'), disabled=state.saving).mark('distribution-cancel')
            if draft.stale:
                button('Reload saved decision', partial(discard, 'distribution_edit')).mark('distribution-reload')
        refresh()
        refresh_preview(answers)


def distribution_details(state, model, navigate, save, discard):
    source = model.source
    with ui.column().classes('pilot-panel pilot-editor pilot-share-review-section'):
        heading('What SonicTax already knows')
        ui.label(f"{source.parent_label} → {source.attributes.get('symbol', '')}")
        ui.label(f"Broker action date {source.day:%d %b %Y} · Received {source.attributes['quantity']} shares")
        entitlement = source.entitlement
        if entitlement is not None:
            new, old = entitlement
            ui.label(f'IBKR entitlement · {new} new for every {old} original shares')
        if source.broker_currency:
            ui.label(f'IBKR action currency {source.broker_currency}')
        if source.parent_countries:
            countries = ', '.join(sorted(source.parent_countries))
            ui.label(f'IBKR lists the original issuer’s country as {countries}.' if len(source.parent_countries) == 1
                     else f'IBKR lists conflicting countries for the original issuer ({countries}).')
        if model.saved:
            ui.label('Saved investor decision').classes('pilot-strong')
            choices = model.choices
            ui.label(choices.treatment)
            if choices.treatment == CARRYOVER:
                ui.label(f'Qualifying valuation date {choices.day or "unavailable"}')
                ui.label(f'Parent {choices.currency} {choices.parent_value} · Child {choices.currency} {choices.child_value} per share')
            else:
                ui.label(f'Distribution date {choices.day} · Valuation date {model.saved.valuation_date}')
                ui.label(f'Market value {choices.currency} {choices.market_value} per share')
                ui.label(f'Daily FX reference date {model.saved.daily_fx_reference_date}')
                if choices.treatment == UK:
                    ui.label('UK dividend treatment explicitly confirmed.')
            if choices.note:
                ui.label(choices.note)
            if choices.valuation_note:
                ui.label(choices.valuation_note)
    feedback = state.corporate_feedback.get(state.token)
    if feedback:
        ui.label(feedback).props('role=status')
    if state.view == 'distribution_edit':
        distribution_form(state, save, discard)
    elif model.editable:
        button('Edit decision' if model.saved else 'Review distribution',
               partial(navigate, 'distribution_edit', state.token)).mark('distribution-edit')
    else:
        caption('Check the issuer terms and broker statements to establish the distribution and identify the original holding.')


def removal_form(state, save, discard):
    draft = state.corporate_draft()
    if draft is None:
        return
    dissolution = state.view == 'dissolution_edit'
    choices = draft.choices
    disabled = state.saving or draft.stale

    def update(field, event):
        draft.choices = replace(draft.choices, **{field: event.value})
        if dissolution and field in ('day', 'quantity', 'proceeds'):
            confirmed.value = False

    def text(field, label, *, day_input=False):
        control = ui.input(label, value=getattr(choices, field), on_change=partial(update, field))
        control.props('outlined dense' + (' type=date stack-label' if day_input else ''))
        control.style('width: min(100%, 350px)').mark('removal-' + field).set_enabled(not disabled)
        return control

    heading('Documented dissolution' if dissolution else 'Continued ownership review')
    with ui.column().classes('pilot-panel pilot-editor'):
        if dissolution:
            day = text('day', 'Documented dissolution date', day_input=True)
            watch_action_date(day, draft.model.day, 'dissolution date', broker_label='broker removal date')
            text('quantity', 'Remaining shares whose rights ended')
            text('proceeds', 'Reviewed dissolution proceeds in GBP')
            caption('Enter 0 only if zero proceeds are confirmed. The calculation checks the entire remaining holding.')
        evidence = 'Dissolution document or note (optional)' if dissolution else 'Note about continued ownership (optional)'
        ui.textarea(evidence, value=choices.evidence, on_change=partial(update, 'evidence')).props(
            'outlined dense').classes('pilot-full').mark('removal-evidence').set_enabled(not disabled)
        confirmation = DISSOLUTION_CONFIRMATION if dissolution else RIGHTS_CONFIRMATION
        confirmed = ui.checkbox(confirmation, value=choices.confirmed, on_change=partial(update, 'confirmed')).mark(
            'removal-confirmed').set_enabled(not disabled)
        if draft.message:
            ui.label(draft.message).classes('pilot-warning').props('role=status')
        with ui.row():
            button('Save', save, primary=True, disabled=disabled).mark('removal-save')
            button('Cancel', partial(discard, 'corporate'), disabled=state.saving).mark('removal-cancel')
            if draft.stale:
                button('Reload saved decision', partial(discard, state.view)).mark('removal-reload')


def removal_details(state, model, navigate, save, discard):
    ui.label(f'Broker removed {model.removed} shares on {model.day:%d %b %Y}.')
    caption('A broker removal alone does not establish a taxable disposal.')
    if model.rights and model.rights.confirmed is True:
        ui.label('Continued ownership rights reviewed. This broker removal leaves the tax holding and cost in place.')
    else:
        ui.label('Continued ownership rights need review.')
    heading('Subsequent dissolution')
    if model.dissolution:
        loss = model.dissolution
        ui.label(f'Documented dissolution recorded for {loss.effective_date:%d %b %Y} · '
                 f'{loss.quantity} shares · £{loss.proceeds_gbp} proceeds')
    else:
        caption('No separate dissolution decision saved.')
    if model.can_edit(DISSOLUTION) and state.view != 'dissolution_edit':
        button('Edit dissolution' if model.dissolution else 'Record documented dissolution',
               partial(navigate, 'dissolution_edit', state.token), primary=not model.dissolution,
               disabled=state.saving).mark('dissolution-edit')
    feedback = state.corporate_feedback.get(state.token)
    if feedback:
        ui.label(feedback).props('role=status')
    if state.editing_corporate:
        removal_form(state, save, discard)
    else:
        if model.can_edit(RIGHTS):
            button('Edit decision' if model.rights else 'Review continued ownership',
                   partial(navigate, 'removal_edit', state.token)).mark('removal-edit')
        if model.problem:
            caption('Check the broker removal and the evidence of continued ownership before recording a decision.')


def corporate_actions_view(state, navigate, render, save, discard, acknowledge_partial, save_terms):
    caption('Imported history across all available tax years.')
    events = state.corporate_rows
    selected = next((row for row in events if row[0]['id'] == state.token), None)
    if state.token is not None:
        button('← All corporate actions', partial(navigate, 'corporate',
               keep_review=bool(state.corporate_review_context))).mark('corporate-back')
        if selected is None:
            caption('This event is no longer available in the selected broker records.')
            return
        event, status, notes = selected
        treasury_bill = event['kind'] == 'Treasury bill maturity'
        heading(event['label'])
        ui.label(' · '.join(filter(None, (f"{event['day']:%d %b %Y}", event['kind'], status))))
        model = state.corporate_model
        if status in ('Needs review', 'Unsupported'):
            if treasury_bill or isinstance(model, DistributionDecision) and model.saved and not event['stale_review']:
                for note in notes:
                    caption(note).mark('corporate-review-explanation')
            elif event['route'] != 'merger' or model is None:
                caption(corporate_review_explanation(event, include_context=False)).mark('corporate-review-explanation')
            if event['stale_review']:
                caption('The saved decision used an earlier broker record. Check the current evidence before confirming again.')
        if event['facts']:
            ui.label('Reviewed · Saved investor decision')
        lapse = event.get('lapse_evidence')
        if lapse:
            heading('Rights lifecycle evidence')
            rights = event['rights']
            ui.label(f'{lapse["allocated"]:%d %b %Y} · IBKR allocated {rights.allocated} '
                     f'{rights.allocation.attrs.get("symbol", "")} right(s)')
            ui.label(f'{lapse["expiry"]:%d %b %Y} · Issuer expiry for unexercised rights')
            ui.label(f'{lapse["removed"]:%d %b %Y} · IBKR removed the expired rights')
            caption(f'Imported statements through {lapse["through"]:%d %b %Y} show no related subscription, '
                    'sale, cash receipt or share or warrant delivery.')
            for label, url in lapse['sources']:
                ui.link(label, url, new_tab=True)
            if lapse.get('mixed_subscription'):
                caption('Unpaid lapse verified. The issuer offered shares and warrants together. '
                        'No shares or warrants were delivered.')
        rights = event.get('rights')
        if rights and not lapse:
            heading('Rights lifecycle evidence')
            ui.label(f'Allocated {rights.allocated} · Sold {rights.sold} · Exercised {rights.exercised}'
                     f' · Lapsed {rights.lapsed} · Outstanding {rights.outstanding}')
        if (rights and event['review_candidate'] and status != 'Calculated'
                and not event.get('automatic_lapse_evidence')
                and not ((lapse or {}).get('mixed_subscription') and not event.get('rights_terms'))
                and not any(leg.role == 'warrant' for leg in rights.legs)):
            terms = event.get('rights_terms', {})
            if terms.get('expiry') and not lapse:
                caption(f'{terms["expiry"]:%d %b %Y} · Issuer expiry')
            if terms.get('effective'):
                caption(f'{terms["effective"]:%d %b %Y} · Reorganisation effective date')
            with ui.expansion('Issuer terms and treatment review', value=bool(state.review_return)).classes(
                    'pilot-panel pilot-full').mark('rights-review-form'):
                ordinary = ui.checkbox('Issuer and broker evidence confirms an ordinary nil-paid entitlement '
                                       'with no allowable cost attributable to the rights',
                                       value=terms.get('ordinary', False))
                part = (ui.checkbox('Request part-disposal treatment', value=terms.get('part_disposal', False))
                        if rights.sold or any(leg.role == 'cash' for leg in rights.legs) else None)
                evidence = ui.input('Issuer reference or note (optional)', value=editable_note(terms.get('evidence', '')))
                fields = {}

                def terms_date(field, label, value, legs, broker_label, *, event_date=True):
                    from cgt_matching.rights_treatment import broker_day
                    control = ui.input(f'{label} (YYYY-MM-DD)', value=str(value or '')).mark('rights-' + field)
                    fields[field] = control
                    days = []
                    for leg in legs:
                        try:
                            days.append(broker_day(leg))
                        except ValueError:
                            continue
                    if days:
                        watch_action_date(control, min(days), label.lower(), event_date=event_date,
                                          broker_label=broker_label)

                if rights.lapsed:
                    terms_date('expiry', 'Issuer expiry date', terms.get('expiry') or (lapse or {}).get('expiry'),
                               (leg for leg in rights.legs if leg.role == 'lapse'), 'first broker lapse date')
                if rights.exercised:
                    terms_date('effective', 'Reorganisation effective date', terms.get('effective'),
                               (leg for leg in rights.legs if leg.role == 'exercise'), 'first broker exercise date')
                    new, old = terms.get('ratio', (0, 0))
                    fields['new'] = ui.input('Shares delivered per ratio', value=str(new or ''))
                    fields['old'] = ui.input('Rights exercised per ratio', value=str(old or ''))
                if rights.sold or any(leg.role == 'cash' for leg in rights.legs):
                    sales = [leg for leg in rights.legs if leg.role == 'sale']
                    receipts = (leg for leg in rights.legs if leg.role == 'cash'
                                and not leg.attrs.get('amount', '').startswith('-'))
                    terms_date('valuation_date', 'Sale or distribution date for the valuation', terms.get('valuation_date'),
                               sales or receipts, 'first broker sale or distribution date', event_date=False)
                    fields['valuation'] = ui.input('Holding value immediately before the event (GBP)',
                                                  value=str(terms.get('valuation') or ''))

                async def save_issue_terms():
                    values = dict.fromkeys(('expiry', 'effective', 'new', 'old', 'valuation', 'valuation_date'), '')
                    values.update((key, field.value) for key, field in fields.items())
                    values.update(ordinary=ordinary.value, part_disposal=bool(part and part.value),
                                  evidence=evidence.value)
                    await save_terms(event['id'], state.corporate_revision, values)

                button('Save rights review', save_issue_terms).mark('save-rights-terms')
        partial_view = getattr(state, 'corporate_partial_view', None)
        if partial_view is not None:
            result = partial_view.result
            if any(item.event_id == event['id'] for item in partial_summary.current_exclusions(result)):
                if event['id'] in partial_summary.acknowledged_events(state.service.directory, result):
                    caption('Partial results acknowledged. UK treatment remains pending.')
                else:
                    button('Continue with partial results', partial(acknowledge_partial, result,
                           partial_view.inputs.database, event['id'])).mark('acknowledge-partial')
        if treasury_bill:
            ref = event['legs'][0][0]
            year = treasury_bill_reporting_year(event)
            if year is not None and status == 'Awaiting calculation':
                button(f'Open {tax_year_label(year)} results', partial(
                    navigate, 'results', tax_year=year, refresh_results=True)).mark('corporate-dds-results')
            elif year is not None:
                async def open_treasury_bill():
                    in_review = bool(state.corporate_review_context)
                    if in_review:
                        state.corporate_review_bill = event['id']
                    await navigate('income', ('interest', ref, 'treasury_bill_dds'), keep_review=in_review, tax_year=year)
                label = 'Open Treasury bill' if year == state.year else f'Open Treasury bill for {tax_year_label(year)}'
                button(label, open_treasury_bill).mark('corporate-dds-link')
        for note in notes:
            if status not in ('Needs review', 'Unsupported') or note.startswith('Saved dissolution'):
                caption(note)
        if state.corporate_error:
            caption(state.corporate_error)
        distribution = isinstance(model, DistributionDecision)
        removal = isinstance(model, RemovalDecision)
        if distribution:
            distribution_details(state, model, navigate, save, discard)
        elif removal:
            removal_details(state, model, navigate, save, discard)
        elif model:
            merger_details(state, model, event, navigate, save, discard)
        def show_evidence():
            if distribution:
                distribution_technical_guidance()
            if status in ('Needs review', 'Unsupported'):
                for detail in notes:
                    ui.label(detail).mark('corporate-technical-requirement')
            if (distribution or removal) and model.problem:
                ui.label(model.problem)
            split = event['share_split']
            option = event['option_split']
            if split:
                heading('Split evidence')
                ui.label(f'Broker ratio · {split.new_shares} for {split.old_shares}')
                if split.delivered_quantity is None:
                    ui.label('Delivery reconciles exactly.')
                else:
                    ui.label(f'Broker-delivered quantity · {split.delivered_quantity} shares')
                    caption('The calculation checks the rounded delivery against source precision and matching history.')
            elif option:
                (new, old), identity = option
                heading('Option adjustment evidence')
                ui.label(f'Broker ratio · {new} for {old}')
                caption(identity.reason)
            if rights and not lapse:
                for leg in rights.legs:
                    posted = leg.attrs.get('dateTime') or leg.attrs.get('tradeDate') or leg.attrs.get('reportDate')
                    caption(f'{leg.role.capitalize()} · {leg.attrs.get("symbol") or "Broker record"}'
                            f' · {posted or "Posting date unavailable"}')
                    if leg.role == 'sale':
                        caption(f'Original consideration {leg.attrs.get("tradeMoney", "")} '
                                f'{leg.attrs.get("currency", "")} · Commission {leg.attrs.get("ibCommission", "")} '
                                f'{leg.attrs.get("ibCommissionCurrency", "")}')
                    elif leg.role == 'cash':
                        caption(f'Broker amount {leg.attrs.get("amount", "")} {leg.attrs.get("currency", "")}')
                    elif leg.role in ('exercise', 'delivery', 'warrant'):
                        caption(f'Broker quantity {leg.attrs.get("quantity", "")}')
            heading('Broker records')
            for ref, attributes in event['legs']:
                ui.label(f'Broker source {ref.canonical_id}:{ref.version_id}')
                ui.code(json.dumps(attributes, ensure_ascii=False, indent=2), language='json').classes('pilot-full')
            for issue in event['issues']:
                ui.label(issue)
            if removal and model.transfers:
                heading('Related saved transfer reviews')
                for transfer in model.transfers:
                    ui.label(f'{transfer.kind} · {transfer.day} · {transfer.quantity} shares')
            if model and not (distribution or removal):
                for reason in model.evidence.reasons + model.evidence.save_blockers:
                    ui.label(reason)
            if event['facts']:
                heading('Saved investor decisions')
                for fact in event['facts']:
                    if model and hasattr(fact, 'provenance'):
                        ui.label(fact.provenance)
                    else:
                        ui.code(json.dumps(plain(fact), ensure_ascii=False, indent=2), language='json').classes('pilot-full')
        _disclosure('Advanced details', show_evidence, marker='corporate-evidence', panel_classes='pilot-panel pilot-full')
        return

    def change_filter(event):
        state.corporate_filter = event.value
        render()

    ui.label('Show corporate actions')
    ui.radio(['All', 'Retained holdings', 'Prepared', 'Awaiting calculation', 'Calculated', 'Needs review', 'Unsupported', 'Reviewed'],
             value=state.corporate_filter,
             on_change=change_filter).props('inline aria-label="Show corporate actions"').mark('corporate-filter')
    wanted = state.corporate_filter
    if state.corporate_review_context and state.corporate_review_changed:
        caption('Your decisions are saved. Return to Results & Review when you are ready to recalculate.').mark('corporate-recalculation-pending')
    if state.corporate_review_saved:
        events = tuple((event, 'Saved · awaiting calculation', notes) if event['id'] in state.corporate_review_saved
                       else (event, status, notes) for event, status, notes in events)
    visible = [row for row in events if wanted in ('All', row[1])
               or (wanted == 'Reviewed' and row[0]['facts'])
               or (wanted == 'Retained holdings' and retained_ownership(row[0]))]
    if wanted == 'Retained holdings':
        caption('Reviewed ownership after broker removal across all tax years, including subsequent dissolutions.')
    if not visible:
        caption('No corporate actions match this filter.')
        return
    if state.corporate_review_context:
        visible.sort(key=lambda row: not bool(row[0]['refs'] & state.corporate_review_refs))
    with ui.element('div').classes('pilot-transfer-list').props(
            'tabindex="0" role="region" aria-label="Corporate action events"'):
        with ui.element('div').classes('pilot-transfer-headings'):
            for label in ('Date', 'Investment', 'Action type', 'Status', 'Action'):
                caption(label)
        for event, status, notes in visible:
            for value in (event['day'].strftime('%d %b %Y'), event['ticker_label'], event['kind']):
                ui.label(value)
            with ui.column().classes('gap-0'):
                if status:
                    ui.label(status)
                if status in ('Calculated', 'Awaiting calculation'):
                    caption(notes[0])
                if event['facts']:
                    ui.label('Reviewed')
                if retained_ownership(event):
                    caption('Ownership retained after broker removal')
                if state.corporate_review_context:
                    caption('Linked to the selected results' if event['refs'] & state.corporate_review_refs
                            else 'Other imported event')
            control = button('View', partial(navigate, 'corporate', event['id'],
                             keep_review=bool(state.corporate_review_context))).mark(event['id'])
            control.props['aria-label'] = f"View {event['ticker_label']} on {event['day']:%d %b %Y}"


def make_page(service, *, guarded_preview=False):
    async def page():
        install_theme()
        ui.add_css(Path(__file__).with_name('nicegui_holdings.css').read_text(encoding='utf-8'))
        client = ui.context.client
        placeholder = ui.label('Loading SonicTax…').classes('pilot-startup')
        await client.connected()
        dark = theme_mode()
        tab = app.storage.tab
        state = tab.get('holdings_pilot')
        # Duplicated tabs may inherit storage values. Never share mutable state.
        if (not isinstance(state, PilotState) or state.tab_id != client.tab_id
                or state.store_epoch != service.store_epoch):
            state = PilotState(service, client.tab_id, run.io_bound, allow_unreviewed_policies=guarded_preview)
            tab['holdings_pilot'] = state
        placeholder.delete()

        async def navigate(view, token=None, *, retry=False, refresh_results=False, keep_review=False, tax_year=None):
            if service.resetting or service.reset_blocked or state.store_epoch != service.store_epoch:
                render()
                return
            if state.corporate_review_context and state.corporate_review_bill and view in ('corporate', 'results'):
                tax_year = state.corporate_review_context[0]
            if tax_year is not None:
                state.targeted_year = tax_year
                state.year = tax_year
            if view != 'source_answer':
                state.review_from_import = False
                state.version_review_evidence = None
            preserve_review = keep_review or (state.review_return and state.in_corporate and token == state.token
                              and view in ('corporate', 'merger_edit', 'distribution_edit',
                                           'removal_edit', 'dissolution_edit'))
            editing_review_bill = view == 'income' and keep_review and state.corporate_review_bill
            if state.corporate_review_context and (view == 'results' or not preserve_review
                    or not editing_review_bill and (state.year, state.method) != state.corporate_review_context):
                refresh_results |= view == 'results' and state.corporate_review_changed
                state.corporate_review_context = None
                state.corporate_review_refs = frozenset()
                state.corporate_review_saved.clear()
                state.corporate_review_changed = False
                state.corporate_review_bill = None
            if not preserve_review:
                state.review_return = None
            elif state.corporate_review_context and view == 'corporate' and token != state.token and state.in_corporate:
                state.review_focus = None
            if view != 'income':
                state.corporate_review_bill = None
            generation = state.begin(view, token)
            if view == 'results' and (token == 'requirements' or isinstance(token, tuple) and token[0] == 'requirements'):
                state.review_expanded = True
                state.review_focus = None
                state.review_category = token[1] if isinstance(token, tuple) else None
            if service.import_active:
                state.import_reload = True
                state.loading = False
                render()
                return
            refresh_setup = (state.import_reload or state.setup is None) and view not in ('import', 'investor', 'opening')
            state.import_reload = False
            render()
            await state.load(generation, retry=retry, refresh_results=refresh_results,
                             refresh_setup=refresh_setup)
            if not client.is_deleted:
                render()
            if state.view == 'results' and state.review_expanded and generation == state.generation:
                await finish_review_evidence(generation)

        async def finish_review_evidence(generation):
            await state.prepare_review_evidence()
            if generation == state.generation and not client.is_deleted:
                render()

        async def toggle_review(event):
            state.review_expanded = event.value
            generation = state.generation
            render()
            if event.value:
                state.review_error = ''
                await finish_review_evidence(generation)

        async def open_review(focus, target):
            generation = state.generation
            if not state.result_is_current or not await state.worker(
                    service.current, state.year, state.method, state.result):
                if generation == state.generation:
                    await navigate('results')
                return
            if generation == state.generation:
                if state.view == 'results' and target.view in ('corporate', 'merger_edit', 'distribution_edit',
                                                               'removal_edit', 'dissolution_edit'):
                    state.corporate_review_context = (state.year, state.method)
                    state.corporate_filter = 'Needs review'
                    state.corporate_review_refs = frozenset(
                        ref for name, _ in CATEGORIES for issue in getattr(state.result, name).requirements
                        for ref in issue.source_refs)
                state.review_from_import = False
                state.review_return = focus or True
                state.review_focus = focus
                state.review_expanded = bool(focus) or bool(state.corporate_review_context and state.review_expanded)
                if target.view == 'source_answer' and target.token.kind == 'version':
                    prepare_version_review(target.token, state.review_evidence)
                await navigate(target.view, target.token, keep_review=True)

        async def return_to_review(message=''):
            if state.review_return:
                state.notice = message
                await navigate('results')

        def prepare_version_review(target, evidence):
            state.version_review_evidence = evidence
            conflict = next(item for item in evidence.conflicts if item.target == target)
            if state.review_from_import and conflict.tax_year is not None:
                state.year = conflict.tax_year
                state.targeted_year = state.year

        async def open_import_conflict(target):
            state.review_from_import = True
            prepare_version_review(target, state.setup.conflicts)
            await navigate('source_answer', target, keep_review=True)

        async def return_from_source(message=''):
            if state.review_from_import:
                await navigate('import', keep_review=True)
                if message and state.view == 'import' and not state.error:
                    setup_feedback.set_text(message)
                    setup_feedback.set_visibility(True)
            else:
                await return_to_review(message)

        state.return_to_review = return_to_review

        async def run_editor_save(action, *, corporate=False):
            generation = state.generation
            task = asyncio.create_task(action())
            await asyncio.sleep(0)
            render()
            outcome = await task
            if generation == state.generation and outcome and outcome.status in ('saved', 'unchanged'):
                if corporate and state.corporate_review_context:
                    state.corporate_filter = 'Needs review'
                    await navigate('corporate', keep_review=True)
                    return
                if state.review_return:
                    await return_to_review(outcome.message)
                    return
            if not client.is_deleted:
                render()

        async def reset(keep_text=False):
            if state.review_return and not keep_text:
                draft = state.draft()
                if draft:
                    state.drafts.pop(state.draft_key(draft.model), None)
                await return_to_review()
                return
            try:
                await state.reset_draft(keep_text=keep_text)
            except Exception as error:
                state.error = str(error)
            render()

        async def save():
            await run_editor_save(state.save)

        async def save_corporate():
            await run_editor_save(state.save_corporate, corporate=True)

        async def save_classification():
            await run_editor_save(state.save_classification)

        async def save_distribution_payment():
            await run_editor_save(state.save_distribution_payment)

        async def save_treasury_bill():
            await run_editor_save(state.save_treasury_bill, corporate=bool(state.corporate_review_bill))

        async def save_interest_payment():
            await run_editor_save(state.save_interest_payment)

        async def save_withholding_payment():
            await run_editor_save(state.save_withholding_payment)

        async def discard_corporate(view):
            if state.saving:
                return
            token = state.token
            state.discard_corporate_draft()
            if state.review_return:
                await return_to_review()
            else:
                await navigate(view, token)

        def change_context():
            selected_year = year.value if year.value is not None else state.year
            if selected_year == state.year and method.value == state.method:
                return
            state.year, state.method = selected_year, method.value
            state.result_is_current = False
            if state.view in ('results', 'investor', 'export', 'settings') or state.in_funds_pages or state.in_corporate:
                view, token, generation = state.view, state.token, state.generation

                async def refresh_context():
                    if generation == state.generation:
                        await navigate(view, token, refresh_results=view == 'results')

                return refresh_context()

        async def view_retained_holdings():
            state.corporate_filter = 'Retained holdings'
            await navigate('corporate')

        async def use_policy_year(selected_year):
            state.result_is_current = False
            await navigate('results', refresh_results=True, tax_year=selected_year)

        async def reset_current_store(revision, mode):
            if service.resetting or service.reset_blocked or service.import_active or state.store_epoch != service.store_epoch:
                return
            service.start_reset()

            async def reset():
                try:
                    backup = await run.io_bound(service.reset, mode, revision)
                except ResetRecoveryRequired as error:
                    service.finish_reset(str(error), error=True, blocked=True)
                except Exception as error:
                    service.finish_reset(f'Could not reset the investor store. {error}', error=True)
                else:
                    message = ('Imported investment data cleared.' if mode == CLEAR_INVESTMENTS else 'All investor data reset.')
                    service.finish_reset(f'{message} Verified private backup: {backup}')

            await asyncio.shield(asyncio.create_task(reset()))

        async def save_setup(action, *args, **kwargs):
            from cgt_db.eri import save_period
            from cgt_matching.fund_periods import accept_period_cost
            from hmrc_funds import check_now as refresh_fund_list
            if state.saving or state.loading or service.import_active:
                return
            generation, feedback, reload_button = state.generation, setup_feedback, setup_reload
            evidence_change = action in (save_period, accept_period_cost, refresh_fund_list, exports.save_credit_rule,
                exports.save_treaty_setting, exports.save_credit_groups, exports.reopen_credit_group, exports.save_dividend_country)
            refresh_export = state.view == 'export' and evidence_change
            feedback.set_text('Saving locally…')
            feedback.set_visibility(True)
            try:
                result = await state.save_setup(action, *args, **kwargs)
            except Exception as error:
                if generation == state.generation and not client.is_deleted:
                    feedback.set_text(str(error))
                    feedback.classes(add='pilot-error', remove='pilot-notice')
                    if isinstance(error, StaleRevision):
                        reload_button.set_visibility(True)
                return
            if generation == state.generation and not client.is_deleted:
                message = {
                    save_period: 'Fund period saved.',
                    accept_period_cost: 'Fund periods confirmed for this sale.',
                    refresh_fund_list: result if action is refresh_fund_list else '',
                    setup.save_investor_information: 'Investor information saved.',
                    setup.save_opening: 'Starting-holding list saved.',
                    setup.save_opening_set: 'Starting-set confirmation saved.',
                    setup.save_gaps: 'Empty statement intervals saved.',
                    setup.save_batch: 'Transferred costs saved.',
                    setup.save_transfer_ownership: 'Transfer ownership saved.',
                    setup.save_isa_transfer: 'ISA withdrawal review saved.',
                    setup.save_fund_assumptions: 'Fund treatment settings saved. Update Results & Review to use them.',
                    save_source_answer: 'Source-bound review saved.',
                    exports.save_personal_form: 'Personal information saved for ' + tax_year_label(state.year) + '.',
                    exports.save_tax_basis: 'Tax basis saved for ' + tax_year_label(state.year) + '.',
                    exports.save_credit_rule: 'Treaty evidence saved.',
                    exports.save_treaty_setting: 'Treaty evidence saved.',
                    exports.save_credit_groups: 'Source eligibility review saved.',
                    exports.reopen_credit_group: 'Source eligibility reopened.',
                    exports.save_dividend_country: 'Dividend source country saved.',
                }[action]
                if action is save_source_answer and args[1].kind == 'nil':
                    message = 'Zero adjustment saved for this sale.'
                if action is save_source_answer and state.review_from_import and not state.error:
                    await return_from_source(message)
                    return
                basis_only = action is setup.save_investor_information and not result
                if (state.review_return and not basis_only and action not in (setup.save_opening,
                        exports.save_personal_form, exports.save_tax_basis)
                        or evidence_change) and not state.error:
                    if not refresh_export:
                        try:
                            await state.worker(service.request_results, state.year, state.method)
                        except Exception:
                            message += ' Select Update results to recalculate.'
                    if generation == state.generation:
                        if state.review_return and action is not save_period:
                            await return_to_review(message)
                            return
                render()
                if not state.error:
                    setup_feedback.set_text(message)
                    setup_feedback.set_visibility(True)

        async def acknowledge_partial(result, revision, event_id):
            generation = state.generation
            try:
                await state.worker(partial_summary.acknowledge, service.directory, state.year, state.method,
                                   result, revision, event_id)
            except (StaleRevision, ShareCsvUnavailable, OSError) as error:
                if generation == state.generation:
                    state.corporate_error = str(error)
            if generation == state.generation:
                render()

        async def save_terms(event_id, revision, values):
            generation = state.generation
            try:
                await state.worker(save_rights_terms, service.directory, revision, event_id, values)
                service.saved_change()
                if generation == state.generation and state.corporate_review_context:
                    state.corporate_review_saved.add(event_id)
                    state.corporate_review_changed = True
                    state.notice = 'Rights review saved.'
                    state.corporate_filter = 'Needs review'
                    await navigate('corporate', keep_review=True)
                    return
                await state.load_corporate(generation)
            except (ValueError, OSError) as error:
                if generation == state.generation:
                    state.corporate_error = str(error)
            if generation == state.generation:
                render()

        async def download(model, kind):
            generation, feedback = state.generation, setup_feedback
            feedback.set_text('Preparing the download…')
            feedback.set_visibility(True)
            try:
                data, filename, media_type = await state.worker(exports.download_report, service.directory, model, kind)
            except (ValueError, ImportError, OSError) as error:
                if generation == state.generation and not feedback.is_deleted:
                    feedback.set_text(str(error))
                    feedback.classes(add='pilot-error', remove='pilot-notice')
                    setup_reload.set_visibility(True)
                return
            if generation == state.generation and not feedback.is_deleted and not client.is_deleted:
                if model is not state.export_model and kind in ('summary', 'partial', 'figures', 'cgt'):
                    feedback.set_text('Saved reporting inputs changed. Use the updated Export page.')
                    return
                ui.download(data, filename, media_type)
                feedback.set_text('Download prepared.')

        with ui.element('aside').classes('pilot-sidebar'):
            brand(dark, avatar=True)
            heading('Manage information')
            caption('Revisit saved answers without changing your workflow.')
            corporate_nav = sidebar_button('Corporate Actions',
                partial(navigate, 'corporate')).mark('corporate-nav')
            holdings_nav = sidebar_button('Holdings & Transfers',
                partial(navigate, 'holdings')).mark('holdings-nav')
            funds_nav = sidebar_button('Investments & Funds', partial(navigate, 'investments')).mark('funds-nav')
            income_nav = sidebar_button('Income', partial(navigate, 'income')).mark('income-nav')
            investor_nav = sidebar_button('Investor Information',
                partial(navigate, 'investor')).mark('investor-nav')
            settings_nav = sidebar_button('Settings', partial(navigate, 'settings')).mark('settings-nav')
            about_nav = sidebar_button(ABOUT_TITLE, partial(navigate, 'about')).mark('about-nav')
            help_nav = sidebar_button(HELP_TITLE, partial(navigate, 'help')).mark('help-nav')
        with ui.column().classes('pilot-main'):
            with ui.row().classes('pilot-masthead'):
                brand(dark).mark('sonictax-logo')
                theme_controls(dark)
            ui.label('UK Investment Tax Calculator').classes('pilot-title').props('role=heading aria-level=1')
            if guarded_preview:
                ui.label('DEVELOPMENT · Disposable investor store').classes('pilot-warning').style(
                    'align-self: stretch; font-weight: 700').mark('development-banner')
            with ui.row().classes('pilot-workflow'):
                import_nav = button('Import', partial(navigate, 'import')).mark('import-nav')
                results_nav = button('Results & Review', partial(navigate, 'results')).mark('results-nav')
                export_nav = button('Export', partial(navigate, 'export')).mark('export-nav')
            with ui.row().classes('pilot-header pilot-panel'):
                with ui.column().classes('pilot-header-title'):
                    title = heading('')
                    subtitle = caption('Saved facts for your investor history.')
                year = ui.select({}, label='UK tax year', on_change=change_context).props(
                    'outlined dense').classes('pilot-year').mark('tax-year')
                method = ui.select({'ibkr_trade_date': 'IBKR daily rates', 'hmrc_monthly': 'HMRC monthly rates'},
                    value=state.method, label='Exchange-rate method', on_change=change_context).props(
                        'outlined dense').classes('pilot-fx').mark('fx-method')
            content = ui.column().classes('pilot-content')

        def render():
            nonlocal setup_feedback, setup_reload
            if client.is_deleted:
                return
            if service.resetting or service.reset_blocked:
                content.clear()
                with content:
                    if service.reset_blocked:
                        ui.label(service.reset_blocked).classes('pilot-error').props('role=alert')
                    else:
                        ui.label('Resetting SonicTax. Verifying the private backup before changing the investor store…').classes(
                            'pilot-notice').props('role=status')
                return
            if state.store_epoch != service.store_epoch:
                with client:
                    ui.navigate.reload()
                return
            titles = {'results': 'Your investment results', 'investments': 'Investments & Funds',
                      'income': 'Income', 'settings': 'Settings', 'about': ABOUT_TITLE, 'help': HELP_TITLE,
                      'import': 'Import IBKR statements',
                      'investor': 'Investor Information', 'opening': 'Opening holdings',
                      'transfer_setup': 'Transfer costs and ownership', 'source_answer': 'Review broker evidence',
                      'export': 'Tax reports and downloads'}
            title.set_text('Corporate Actions' if state.in_corporate else titles.get(state.view, 'Holdings & Transfers'))
            in_holdings = state.view in ('holdings', 'editor', 'opening', 'transfer_setup')
            in_guidance = state.view in ('about', 'help')
            subtitle.set_visibility(in_holdings or state.view == 'results')
            method.set_enabled(not state.review_return and not service.import_active)
            for nav, active in ((import_nav, state.view == 'import'), (export_nav, state.view == 'export'),
                                (results_nav, not in_guidance and state.view not in ('import', 'export'))):
                nav.classes(add='sonic-workflow-active' if active else None,
                            remove=None if active else 'sonic-workflow-active')
                nav.props['aria-current'] = 'step' if active else 'false'
            select_navigation(corporate_nav, state.in_corporate)
            select_navigation(holdings_nav, in_holdings)
            select_navigation(funds_nav, state.view == 'investments')
            select_navigation(income_nav, state.view == 'income')
            select_navigation(investor_nav, state.view == 'investor')
            select_navigation(settings_nav, state.view == 'settings')
            select_navigation(about_nav, state.view == 'about')
            select_navigation(help_nav, state.view == 'help')
            years = set(state.statement_years)
            if state.year == state.targeted_year and (years or state.view != 'import'):
                years.add(state.year)
            year.set_options({y: tax_year_label(y) for y in sorted(years)},
                             value=state.year if state.year in years else None)
            year.set_enabled(bool(years) and not state.review_return and not service.import_active)
            year.props['hint'] = 'Import statements to choose a year.' if not years and not state.loading else ''
            content.clear()
            with content:
                if service.reset_notice and state.view in ('import', 'settings'):
                    message, error = service.reset_notice
                    ui.label(message).classes('pilot-error' if error else 'pilot-notice').style(
                        'overflow-wrap: anywhere').props('role=alert' if error else 'role=status').mark('reset-result')
                job = service.statement_import
                if service.import_active:
                    with ui.row().classes('pilot-loading').props('role=status aria-live=polite').mark('statement-import-progress'):
                        ui.spinner(size='sm')
                        ui.label(job.phase)
                    if not in_guidance:
                        return
                elif job and not in_guidance:
                    if state.import_reload or (state.loading and state.view == 'import'):
                        ui.label('Refreshing saved information…').props('role=status').mark('statement-import-refresh')
                        return
                    if job.error:
                        ui.label('Import processing stopped. Check the saved statements. ' + job.error).classes(
                            'pilot-error').props('role=alert').mark('statement-import-result')
                    elif state.view == 'import':
                        imported = sum(report['Status'] == 'Imported' for report in job.reports)
                        duplicates = sum(report['Status'] == 'Already imported' for report in job.reports)
                        failed = len(job.reports) - imported - duplicates
                        with ui.row().classes('pilot-warning' if failed else 'pilot-notice').props(
                                'role=status aria-live=polite').mark('statement-import-result'):
                            ui.label('Import finished.')
                            ui.label(f'{imported} imported · {duplicates} already imported · {failed} failed')
                if state.view == 'about':
                    about_sonictax()
                    return
                if state.view == 'help':
                    help_view(navigate)
                    return
                if state.loading and state.view != 'results':
                    with ui.row().classes('pilot-loading').props('role=status aria-live=polite'):
                        ui.spinner(size='sm')
                        loading = {'investments': 'Loading investments and funds…', 'income': 'Loading income…',
                                   'export': 'Loading Export…'}.get(
                            state.view, 'Loading corporate actions…' if state.in_corporate else 'Loading holdings…')
                        ui.label(loading)
                    return
                if state.error:
                    ui.label('This operation could not finish. ' + state.error).classes('pilot-error').props('role=alert')
                    button('Try again', partial(navigate, state.view, state.token))
                    if state.view != 'editor':
                        return
                setup_views = {'import': partial(import_view, open_conflict=open_import_conflict), 'investor': investor_view,
                               'opening': opening_view, 'transfer_setup': transfer_setup_view,
                               'source_answer': source_answer_view,
                               'settings': partial(settings_view, use_year=use_policy_year, reset_store=reset_current_store,
                                                   show_policy_management=guarded_preview),
                               'export': partial(export_view, download=download, open_review=open_review)}
                if state.view in setup_views or state.view == 'investments':
                    setup_feedback = caption('').props('role=status aria-live=polite').classes('pilot-notice').mark('setup-feedback')
                    setup_feedback.set_visibility(False)
                    setup_reload = button('Reload saved information', return_from_source if state.view == 'source_answer'
                                          else partial(navigate, state.view, state.token, keep_review=True))
                    setup_reload.set_visibility(False)
                    generation = state.generation

                    async def submit(action, *args, **kwargs):
                        if generation == state.generation:
                            await save_setup(action, *args, **kwargs)

                    async def start_import(files):
                        async def read_uploads():
                            return [(file.name, await file.read()) for file in files]

                        if generation == state.generation:
                            await state.import_statements(read_uploads)

                    if state.view == 'investments':
                        investments_view(state, navigate, render, save_classification, submit)
                        return
                    if state.review_return and state.view != 'source_answer':
                        imported = state.view == 'import' and any(report['Status'] in ('Imported', 'Already imported')
                                                                  for report in state.import_reports)
                        if not imported:
                            button('Cancel', return_to_review).mark('cancel-linked-setup')
                    setup_views[state.view](state, start_import if state.view == 'import' else submit,
                                            return_from_source if state.view == 'source_answer' else navigate)
                    return
                if state.in_corporate:
                    corporate_actions_view(state, navigate, render, save_corporate, discard_corporate,
                                           acknowledge_partial, save_terms)
                    return
                if state.view == 'income':
                    income_view(state, navigate, render, save_distribution_payment, save_interest_payment,
                                save_withholding_payment, save_treasury_bill)
                    return
                if state.view == 'results':
                    if state.notice:
                        caption(state.notice)
                    if state.loading:
                        caption('Checking saved inputs…')
                        return
                    if state.investor_setup_required:
                        ui.label('Set up investor information before calculating results. Confirm which accounts '
                                 'are taxable, your UK residence and where your investment history starts.').classes(
                                     'pilot-warning').props('role=status').mark('results-setup-required')
                        button('Set up investor information', partial(navigate, 'investor'), primary=True).mark('results-investor')
                        return
                    button('Update results', partial(navigate, 'results', retry=True), primary=True).mark('update-results')
                    totals = result_totals(state.result) if state.result is not None else ()
                    has_figures = any(amount is not None for _, amount, _ in totals)
                    if state.calculation_status in ('queued', 'running'):
                        with ui.row().classes('pilot-loading').props('role=status aria-live=polite'):
                            ui.spinner(size='sm')
                            ui.label(('Recalculating' if has_figures else 'Calculating') +
                                     ' in the background. You can keep using the app.').mark('calculation-running')
                    elif state.calculation_error:
                        ui.label('The calculation could not finish. Select Update results to retry.').classes(
                            'pilot-error').props('role=alert').mark('calculation-failed')
                        ui.label(state.calculation_error).classes('pilot-error')
                    if not state.result_is_current and not has_figures:
                        if state.calculation_status in ('idle', 'superseded'):
                            ui.label('Results are unavailable because this tax year and exchange-rate method have not been calculated. Select Update results.').classes('pilot-warning')
                    else:
                        if not state.result_is_current:
                            ui.label('Previous figures — OUT OF DATE. These do not reflect the latest saved inputs.').classes('pilot-warning').props('role=status aria-live=polite').mark('outdated-results')
                        else:
                            caption('Figures match the saved inputs.' if has_figures else
                                    'The calculation checked the saved inputs. Open Calculation notes & review items for details.').mark('current-results')
                        caption(tax_year_label(state.year) + ' · ' + ('IBKR daily rates' if state.method == 'ibkr_trade_date' else 'HMRC monthly rates') + ' · rounded display, exact amounts retained')
                        share_window = getattr(state.result, 'provisional_share_window', None)
                        awaiting_shares = state.result.share_disposals_awaiting_matching if state.result_is_current else 0
                        option_coverage = getattr(state.result.option_calculation, 'provisional', None)
                        excluded = tuple(dict.fromkeys(
                            label for item in state.result.partial_exclusions if item.affects_current_year_capital
                            for label in partial_summary.exclusion_labels(item)))
                        waiting = {label for name, label in CATEGORIES
                                   if awaiting_matching_statements(getattr(state.result, name))}
                        names = {label: name for name, label in CATEGORIES}
                        notes_by_card = result_card_notes(state.result, totals)
                        with ui.element('div').classes('pilot-result-grid' + ('' if state.result_is_current else ' pilot-outdated')).mark('results-figures'):
                            for label, amount, status in totals:
                                notes = notes_by_card.get(label, ())
                                with ui.column().classes('pilot-panel pilot-result'):
                                    caption(label)
                                    if label == 'Shares' and awaiting_shares:
                                        noun = 'Disposal' if awaiting_shares == 1 else 'Disposals'
                                        with ui.element('div').classes('pilot-share-figures').mark('share-disposals-awaiting-matching'):
                                            with ui.column().classes('gap-0'):
                                                ui.label(money(amount)).classes('pilot-value')
                                                if amount is not None:
                                                    caption('Calculated gain/loss')
                                            with ui.column().classes('gap-0'):
                                                ui.label(str(awaiting_shares)).classes('pilot-value')
                                                caption(f'{noun} awaiting matching')
                                    else:
                                        ui.label(money(amount)).classes('pilot-value')
                                    if option_coverage is not None and label in ('Written options', 'Purchased options'):
                                        if amount is not None:
                                            result_card_status(label, 'Provisional', notes)
                                        caption(f'Statements through {option_coverage.statement_through:%d %b %Y}')
                                        if amount is not None and status != 'needs_review':
                                            continue
                                    if amount is not None and label in ('Shares', 'Offshore income gains'):
                                        if excluded:
                                            result_card_status(label, 'Partial · excludes ' + ', '.join(excluded),
                                                               notes if not share_window else ())
                                        if share_window:
                                            cutoff, evidence = share_window
                                            result_card_status(label, f'Provisional · disposals through {cutoff:%d %b %Y}', notes)
                                            caption(f'Statements through {evidence:%d %b %Y}')
                                        if (excluded or share_window) and status != 'needs_review':
                                            continue
                                    if status in ('calculated', 'qualified') and amount is not None:
                                        result_card_status(label, 'Calculated with notes' if notes else 'Calculated', notes)
                                    elif status == 'technical_failure':
                                        result_card_status(label, 'Calculation failed')
                                    elif status == 'awaiting_statements' or label in waiting:
                                        result_card_status(label, 'Awaiting statements')
                                    else:
                                        result_card_status(label, 'Provisional' if amount is not None and status != 'needs_review'
                                                           else 'Needs review')
                                    if amount is None and state.result_is_current:
                                        name = names.get(label, 'investment_income')
                                        category = getattr(state.result, name)
                                        if category.technical_error:
                                            caption(category.technical_error)
                                        elif any(not ftcr_only(issue) for issue in category.requirements):
                                            button('Open review items', partial(navigate, 'results', ('requirements', name)))
                        caption('Capital figures are gains/losses, not personal tax due. Withholding is tax deducted, not an approved claim.')
                        review_requirements(state, open_review, toggle_review, navigate)
                        futures = getattr(state.result, 'futures', None)
                        if has_futures_activity(futures):
                            button('View futures positions and evidence', partial(navigate, 'investments', 'futures')).mark('results-futures')
                        if state.result_is_current and state.review_evidence and state.review_evidence.corporate_events:
                            button('Review corporate actions', partial(open_review, None,
                                   ReviewTarget('Review corporate actions', 'corporate'))).mark('results-corporate-reviews')
                        review_evidence_sections(state, open_review)
                        reviews = state.review_evidence.income_reviews if state.result_is_current and state.review_evidence else None
                        payment_events = distribution_events(state.result.investment_income.result) if reviews else {}
                        answers = reporting_answers(reviews) if reviews else {}
                        saved = [(payment_events[ref], answer) for ref, answer in answers.items() if ref in payment_events]
                        if saved:
                            with ui.expansion('Saved distribution and PIL decisions').classes('pilot-panel pilot-full'):
                                for event, answer in saved:
                                    with ui.row().classes('items-center'):
                                        caption(f'{event.broker_symbol} · {event.event_date} · {event.broker_type} · '
                                                f'{PAYMENT_TREATMENTS[answer.category]} · {answer.decision_reference}')
                                        button('Open decision', partial(open_review, None,
                                               ReviewTarget('Open decision', 'income', event.source))).mark('results-distribution-decision')
                    return
                inventory = state.inventory
                if inventory is None:
                    return
                profile = inventory.profile
                pending = {r.token: reason for r, reason in inventory.problems}
                confirmed = setup.opening_holdings_confirmed(profile)
                reconciled = sum(not any(r.token in pending for r in pair) for pair in inventory.pairs)
                with ui.element('div').classes('pilot-metrics'):
                    for label, value in (('Opening holdings', 'Confirmed' if confirmed else 'Needs review'),
                        ('External transfers', str(len(inventory.incoming)) + ' imported'),
                        ('Recognised matched pairs', f'{reconciled} of {len(inventory.pairs)} reconciled'),
                        ('Questions requiring attention', str(len(inventory.problems) + int(not confirmed)))):
                        with ui.column().classes('pilot-metric'):
                            caption(label)
                            ui.label(value).classes('pilot-value')
                if state.view == 'editor':
                    if profile:
                        continue_to_results(navigate)
                    button('← Holdings & Transfers overview', partial(navigate, 'holdings')).mark('overview-back')
                    draft = state.draft()
                    if draft is None:
                        return
                    model = draft.model
                    heading('Review transferred cost')
                    ui.label('Transferred holdings: UK costs carried in').classes('pilot-strong')
                    caption('These reviews apply across tax years. Transfer prices, position values and broker costs are not verified UK acquisition costs.')
                    ui.label(f'{model.symbol} · Arrival date: {model.date} · Transferred quantity: {model.quantity}').mark('transfer-summary')
                    with ui.column().classes('pilot-panel pilot-editor'):
                        heading('Edit one transferred holding')
                        ui.label(f'Transfer date: {model.date} | Quantity: {model.quantity}')
                        caption('Total reviewed UK tax cost for the whole holding, not a per-share price or transfer market value. The transfer brings in an existing pool balance; it is not a new purchase.')
                        feedback = [None]
                        def edit_text(event):
                            draft.text = event.value
                            if draft.status == 'invalid' and not draft.stale:
                                draft.status, draft.message = '', ''
                                if feedback[0] is not None:
                                    feedback[0].set_visibility(False)
                        cost = ui.input('Total UK cost carried in (GBP)', value=draft.text,
                            on_change=edit_text).props('outlined dense inputmode=decimal').classes('pilot-full').mark('cost-input')
                        cost.props['autocomplete'] = 'off'
                        if draft.message:
                            feedback[0] = ui.label(draft.message).classes('pilot-error' if draft.status in ('invalid', 'stale', 'failed') or draft.stale else 'pilot-notice').props('role=status aria-live=polite').mark('save-outcome')
                        with ui.row():
                            button('Saving…' if state.saving else 'Save transferred cost', save, primary=True,
                                disabled=state.saving or draft.stale).mark('save-cost')
                            button('Cancel', partial(reset, False), disabled=state.saving).mark('cancel-cost')
                            if draft.stale:
                                button('Review latest saved value', partial(reset, True), disabled=state.saving).mark('review-latest')
                        if state.saving:
                            cost.disable()
                    caption('Saved changes start recalculation in the background. Unsaved text stays in this tab when you return to the overview.')
                    with ui.expansion('Advanced details').classes('pilot-panel pilot-full'):
                        ui.label('Source binding: ' + repr(model.token))
                        ui.label('Investor scope: ' + repr(model.scope))
                        if model.problem:
                            ui.label(model.problem)
                    return
                if profile:
                    outstanding_holdings_actions(inventory, confirmed, navigate)
                    continue_to_results(navigate)
                caption('Recognised matched pairs are account-to-account transfers with matching broker entries. Unmatched transfers in your taxable scope appear under Outstanding investor actions.')
                with ui.expansion('Opening holdings').classes('pilot-panel pilot-full').mark('holdings-opening-details'):
                    if profile:
                        ui.label(f'Saved history start: {profile.history_start} · ' + ('Confirmed: no holdings' if profile.zero_holdings_confirmed else 'Review saved starting set') + f' · {len(profile.opening_positions)} recorded opening investments')
                        if profile.opening_positions:
                            ui.table(columns=[{'name': name, 'label': label, 'field': name, 'align': 'left'} for name, label in
                                (('investment', 'Investment'), ('date', 'Date'), ('quantity', 'Quantity'), ('cost', 'Original UK cost (GBP)'))],
                                rows=[{'investment': p.key.company_id, 'date': str(p.as_of), 'quantity': str(p.quantity) if p.quantity is not None else 'Missing',
                                       'cost': str(p.cost) if p.cost is not None else 'Missing'} for p in profile.opening_positions]).props('flat bordered dense hide-bottom').classes('pilot-full')
                    caption('This initial balance is separate from investments transferred into your accounts later. Statement coverage is checked separately.')
                    with ui.row():
                        button('Edit opening holdings', partial(navigate, 'opening')).mark('opening-nav')
                        button('Edit account and history information', partial(navigate, 'investor')).mark('holdings-investor')
                        button('Find holdings retained after broker removal', view_retained_holdings).mark('retained-holdings-nav')
                with ui.expansion('External transfers').classes('pilot-panel pilot-full').mark('holdings-external-details'):
                    caption('Original UK costs are reused from saved reviews. Broker transfer values are not acquisition costs.')
                    button('Batch costs and transfer ownership', partial(navigate, 'transfer_setup')).mark('transfer-setup-nav')
                    editors = {m.token: m for m in inventory.editors}
                    with ui.element('div').classes('pilot-transfer-list').props(
                            'tabindex="0" role="region" aria-label="External transfers"'):
                        with ui.element('div').classes('pilot-transfer-headings'):
                            for label in ('Date', 'Investment', 'Quantity', 'Original acquisition cost', 'Action'):
                                ui.label(label).classes('pilot-strong')
                        for row in sorted(inventory.incoming, key=lambda r: (r.token not in pending, r.attributes['date'], r.token)):
                            model = editors.get(row.token)
                            for value in (row.attributes['date'], row.attributes.get('symbol', 'Investment details missing'),
                                          row.attributes['quantity'], 'Saved £' + model.cost_text if model and model.cost_text else 'Original cost needed'):
                                ui.label(value)
                            edit = button('Review' if row.token in pending else 'Edit', partial(navigate, 'editor', row.token), disabled=model is None).mark(marker(row.token))
                            edit.props['aria-label'] = ('Edit ' + row.attributes.get('symbol', 'investment') + ' transferred cost')
                            if row.token in pending:
                                ui.label(pending[row.token]).classes('pilot-row-note pilot-caption')
                    if not inventory.incoming:
                        caption('No external securities arrivals in the current review inventory.')
                with ui.expansion('Internal transfers').classes('pilot-panel pilot-full'):
                    if inventory.pairs:
                        ui.table(columns=[{'name': name, 'label': label, 'field': name, 'align': 'left'} for name, label in
                            (('date', 'Date'), ('investment', 'Investment'), ('quantity', 'Quantity'), ('accounts', 'Accounts'), ('status', 'Status'))],
                            rows=[{'date': pair[0].attributes['date'], 'investment': pair[0].attributes.get('symbol', ''),
                                   'quantity': pair[0].attributes['quantity'], 'accounts': ' → '.join(r.identity[1] for r in pair),
                                   'status': 'Review account ownership' if any(r.token in pending for r in pair) else 'Reconciled'}
                                  for pair in inventory.pairs]).props('flat bordered dense hide-bottom').classes('pilot-full')
                    for row, reason in inventory.problems:
                        ui.label(f'{row.attributes.get("symbol", "Investment")} · {reason}')
                    if profile:
                        ui.label(f'Saved transfer decisions: {len(profile.securities_transfer_reviews)}')

        setup_feedback = setup_reload = None
        checking = False
        async def check_current():
            nonlocal checking
            if (state.loading or state.saving or client.is_deleted or checking or service.resetting
                    or service.reset_blocked or service.import_active or state.store_epoch != service.store_epoch):
                return
            if state.import_reload:
                view, token = state.view, state.token
                if view == 'source_answer':
                    view, token = ('import' if state.review_from_import else 'results'), None
                await navigate(view, token, keep_review=True)
                return
            checking = True
            generation = state.generation
            try:
                if await state.revalidate() and generation == state.generation:
                    render()
                    if state.view == 'results' and state.review_expanded:
                        await finish_review_evidence(generation)
            except Exception as error:
                if generation != state.generation:
                    return
                state._poll_marker = None
                state.result_is_current = False
                state.funds_result = None
                state.funds_results = ()
                message = ('Could not check the current corporate-action records.'
                           if state.in_corporate else read_error(error))
                if state.error != message:
                    state.error = message
                    render()
            finally:
                checking = False

        state.on_change = render
        client.on_connect(check_current)
        ui.timer(1.0, check_current)
        await navigate(state.view, state.token)

    return page
