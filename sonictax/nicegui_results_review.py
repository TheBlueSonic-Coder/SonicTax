# Copyright (C) 2026 TheBlueSonic-Coder
# SPDX-License-Identifier: GPL-3.0-only

"""Category requirements, source evidence and reviewed inputs in NiceGUI."""
import json
from datetime import date
from decimal import Context, Decimal, ROUND_HALF_UP, localcontext
from functools import partial
from secrets import token_urlsafe
from textwrap import shorten

from fastapi import HTTPException
from fastapi.responses import Response
from nicegui import app, run, ui

from application_review import affected_rows, issue_family
from cgt_db.income_reporting import TAXABLE_DIVIDEND, TAXABLE_FUND_INTEREST, UK_REIT_PID
from fund_notices import corporate_review_explanation, review_wording
from nicegui_investor_setup import input_text, rows_table
from results_review import (ReviewTarget, actionable_review_items, review_panel_items,
                            save_source_answer, transfer_requirement_records)
from sonictax_components import button
from application_presenter import CATEGORIES, money, plain


_COVERAGE_TITLES = {
    'provisional_share_period': 'Provisional statement coverage',
    'provisional_matching_coverage': 'Awaiting more statements for matching',
    'provisional_option_period': 'Provisional option coverage',
    'provisional_option_matching': 'Awaiting more statements for matching',
    'statement_coverage_waiting': 'Awaiting statements for annual figures',
    'observed_period': 'In-progress income coverage',
}
_AUTOMATIC_TREATMENT_TITLES = {
    'etf_assumption': 'Offshore ETF disposals treated as non-reporting',
    'fund_payment_assumption': 'Full-gross income treatment for fund payments',
}
_NOTE_SUMMARIES = {
    'etf_assumption': 'Some offshore ETF disposals use the non-reporting assumption. The fund status has not been independently verified.',
    'fund_payment_assumption': 'Some fund payments are counted in full under the automatic policy. For offshore funds, the 60% qualifying investments test remains unverified.',
    'income_prior_period': 'Withholding adjustments for earlier tax years are included in those years’ figures.',
    'treasury_bill_acquisition_date': 'The trade and settlement dates give the same taxable profit on the affected Treasury bills.',
    'historical_pool_pending': 'Earlier holdings remain under review. They had no affected disposals or corporate actions in this period.',
    'option_initial_history': 'The completeness of the starting option history has not been independently verified.',
    'option_unresolved_expiry': 'Some expired options still show a remaining balance in the broker records.',
}
_FUND_PAYMENT_CARDS = {
    TAXABLE_DIVIDEND: 'Dividends', TAXABLE_FUND_INTEREST: 'Interest', UK_REIT_PID: 'UK property income (gross)',
}
_REPORTING_CARDS = ('Dividends', 'Foreign tax withheld', 'UK property income (gross)', 'UK property income tax')
_INCOME_CARDS = (*_REPORTING_CARDS, 'Interest', 'Treasury bill DDS profit')
_CALCULATION_EVIDENCE_PREVIEW_CHARS = 12_000


def _categories(items):
    names = dict(CATEGORIES)
    categories = tuple(dict.fromkeys(name for name, _, _ in items))
    if categories == ('shares', 'offshore_income_gains'):
        return 'Shares and offshore income gains'
    return ' · '.join(names[name] for name in categories)


def _title_and_message(issue):
    _, title, message = review_wording(issue)
    if issue.code == 'ipo_execution_review':
        title = 'Confirm the IPO purchase'
    return _COVERAGE_TITLES.get(issue.code, title), message


def result_card_notes(result, totals):
    """Project existing calculation notes onto the Results cards that use them."""
    notes = {}
    labels = dict(CATEGORIES)
    income = result.investment_income.result
    payment_cards = {}
    if income is not None and result.investment_income.qualifications:
        included = {conversion.source for conversion in income.conversions} - set(income.reporting_exclusions)
        payment_cards = {decision.source: _FUND_PAYMENT_CARDS[decision.category]
                         for decision in income.reporting_decisions
                         if decision.source in included and decision.category in _FUND_PAYMENT_CARDS}

    for category, issue, qualified in review_panel_items(result):
        if not qualified:
            continue
        if category != 'investment_income':
            cards = (labels[category],)
        elif issue.code == 'fund_payment_assumption':
            cards = {payment_cards[ref] for ref in issue.source_refs if ref in payment_cards}
        elif issue.code == 'income_prior_period':
            cards = ('Foreign tax withheld',)
        elif issue.code == 'treasury_bill_acquisition_date':
            cards = ('Treasury bill DDS profit',)
        elif issue.code in ('observed_period', 'statement_coverage_waiting'):
            cards = _INCOME_CARDS
        else:
            continue
        observed = result.observed_through if issue.code == 'observed_period' else None
        if observed:
            summary = (f'Income received through {observed.day} {observed:%B %Y}. '
                       'Later statements will extend these figures.')
        else:
            summary = _NOTE_SUMMARIES.get(issue.code) or shorten(issue.message, width=180, placeholder='…')
        for card in cards:
            notes.setdefault(card, []).append(summary)
    if income is not None and income.reporting_totals is None and income.reporting_exclusions:
        for card, amount, status in totals:
            if card in _REPORTING_CARDS and amount is not None and status == 'qualified':
                notes.setdefault(card, []).append('This subtotal uses the available records. Other income or tax records are still under review.')
    return {card: tuple(dict.fromkeys(summaries)) for card, summaries in notes.items()}


def result_card_status(label, status, notes=()):
    if not notes:
        ui.label(status).classes('pilot-caption').mark('result-card-status')
        return
    control = ui.button(status, color=None).props('flat dense no-caps no-ripple icon-right=info_outline').classes(
        'pilot-caption pilot-result-note-trigger').mark('result-card-status', 'result-notes-trigger')
    control.props['aria-label'] = f'{label} · {status}'
    with ui.tooltip().props(f'target="#{control.html_id}"').classes('pilot-result-note-tooltip').mark('result-card-tooltip') as tooltip:
        if len(notes) == 1:
            ui.label(notes[0])
        else:
            with ui.element('ul'):
                for note in notes:
                    with ui.element('li'):
                        ui.label(note)
    # Quasar handles hover, focus and Escape. A click also opens the same tooltip on touchscreens.
    control.on('click', js_handler=f'() => {{ getHtmlElement({control.id}).focus({{preventScroll: true}}); '
                                   f'runMethod({tooltip.id}, "show", []); }}')


def _disclosure(title, draw, *, marker=None, opened=False, dense=False,
                panel_classes='pilot-full pilot-review-records'):
    loaded = False

    def reveal(event=None):
        nonlocal loaded
        if not loaded and (event is None or event.value):
            with content:
                draw()
            loaded = True

    with ui.expansion(title, value=opened, on_value_change=reveal).classes(panel_classes) as panel:
        content = ui.column().classes('pilot-full')
    if marker:
        panel.mark(marker)
    if dense:
        panel.props('dense')
    if opened:
        reveal()


def _reference(ref):
    return f'{ref.canonical_id}:{ref.version_id}'


def _requirement_details(items):
    grouped = {}
    for item in items:
        _, issue, qualified = item
        grouped.setdefault((issue, qualified), []).append(item)
    if grouped:
        rows_table([
            {'Category': _categories(group), 'Status': 'Calculation note' if qualified else 'Review item',
             'Explanation': issue.message, 'Account': getattr(issue, 'account_id', None) or '',
             'Broker references': ', '.join(_reference(ref) for ref in issue.source_refs)}
            for (issue, qualified), group in grouped.items()
        ], pagination=10).props('wrap-cells').mark('underlying-review-requirements')


def _affected_broker_records(items, evidence, income):
    refs = {ref for _, issue, _ in items for ref in issue.source_refs}
    if not refs:
        return
    rows = affected_rows(refs, {'sources': evidence.sources}) if evidence else []
    seen = {row['Source'] for row in rows}
    for event in getattr(getattr(income, 'ledger', None), 'events', ()):
        if event.source in refs and _reference(event.source) not in seen:
            rows.append({'Account': event.account_id, 'Investment': event.broker_symbol, 'Date': str(event.event_date),
                         'Type': event.broker_type, 'Currency': event.currency, 'Source amount': str(event.amount),
                         'Broker description': dict(event.attributes).get('description', ''), 'Broker action': event.action_id,
                         'Source': _reference(event.source)})
            seen.add(_reference(event.source))
    ui.label('Affected broker records').classes('pilot-strong')
    if rows:
        rows_table(rows, pagination=10).props('wrap-cells').mark('review-broker-records')
    other = sorted({_reference(ref) for ref in refs} - seen)
    if other:
        ui.label('Broker references · ' + ', '.join(other))


def _requirement_evidence(items, evidence, *, income=None):
    _affected_broker_records(items, evidence, income)
    _disclosure('Advanced details', partial(_requirement_details, items), marker='review-advanced-details')


def _review_groups(items, questions):
    # Equality includes each destination's exact token, including dates and source versions.
    groups = []
    for item in items:
        _, issue, _ = item
        links = questions.get(issue, ())
        for group, current_links in groups:
            if links == current_links and (links or group[0][1] == issue):
                group.append(item)
                break
        else:
            groups.append(([item], links))
    return groups


def _review_button(target, items, open_review, *extra_markers):
    name, issue, _ = items[0]
    if target.view == 'investments' and target.token == 'eri':
        markers = ['open-fund-periods']
    else:
        markers = ['resolve-' + code for code in dict.fromkeys(item[1].code for item in items)]
    if target.view == 'income' and target.token[0] == 'distributions':
        markers.append('results-distribution-review')
    return button(target.label, partial(open_review, (name, issue), target)).mark(*markers, *extra_markers)


def _transfer_reviews(items, state, questions, open_review):
    inventory = state.inventory if state.review_evidence else None
    records = {}
    if inventory is not None:
        for _, issue, _ in items:
            records.update((row.token, row) for row in transfer_requirement_records(issue, inventory))
        for pair in inventory.pairs:
            if any(row.token in records for row in pair):
                records.update((row.token, row) for row in pair)

    def draw_evidence():
        _requirement_evidence(items, state.review_evidence)
        if records:
            ui.label('Affected transfer records').classes('pilot-strong')
        for row in records.values():
            account = row.identity[1]
            label = ' · '.join((row.attributes.get('symbol') or 'Transfer', row.attributes['date'], account))
            _disclosure(label, lambda row=row: ui.code(json.dumps(plain({
                'Identity': row.identity, 'Version': row.version, 'Statement occurrences': row.occurrences,
                'Original broker attributes': dict(row.attributes),
            }), indent=2), language='json'), marker='transfer-broker-record')

    with ui.column().classes('pilot-panel pilot-full pilot-review-question').mark('transferred-cost-reviews'):
        ui.label('Transferred costs and ownership').classes('pilot-strong')
        ui.label(_categories(items)).classes('pilot-caption')
        ui.label('Review the original UK cost for each incoming investment and any outstanding transfer evidence.')
        destinations = {}
        for item in items:
            for target in questions.get(item[1], ()):
                destinations.setdefault(target, []).append(item)
        for target in sorted(destinations, key=lambda link: link.view != 'editor'):
            affected = destinations[target]
            row = records.get(target.token) if target.view == 'editor' else None
            if target.view == 'transfer_setup' and isinstance(target.token, tuple) and target.token[0] == 'transfer-review':
                row = records.get(target.token[1])
            if row is None:
                _review_button(target, affected, open_review)
                continue
            attrs = row.attributes
            with ui.row().classes('pilot-full items-center justify-between').mark('transferred-cost-investment'):
                ui.label(f"{attrs.get('symbol') or 'Transfer'} · {attrs['date']} · {attrs['quantity']} units · {row.identity[1]}")
                _review_button(target, affected, open_review, 'review-transferred-investment')
        _disclosure('Transfer requirements and broker evidence', draw_evidence, marker='transfer-review-evidence')


def _review_card(items, links, state, open_review):
    _, issue, qualified = items[0]
    date_issue = next((related for _, related, _ in items if related.code == 'saved_distribution_date'), None)
    title, message = _title_and_message(issue)
    evidence = state.review_evidence
    refs = {ref for _, related, _ in items for ref in related.source_refs}
    events = tuple(event for event in evidence.corporate_events if event['refs'] & refs) if evidence else ()
    if date_issue is not None:
        title, message = _title_and_message(date_issue)
        symbol = next((attrs['symbol'] for event in events for ref, attrs in event['legs']
                       if ref in date_issue.source_refs and attrs.get('symbol')), '')
        if symbol:
            title = f'{symbol} — {title}'
        explanations = [message]
    elif events and not qualified and issue_family(issue.code, issue.message)[0] != 'conflict':
        title = f"Review the {events[0]['kind'].lower()}" if len(events) == 1 else 'Review the corporate actions'
        explanations = [corporate_review_explanation(event) for event in events]
    elif issue.code == 'cash_treatment':
        title = 'Other cash movement' if len(refs) == 1 else 'Other cash movements'
        explanations = [issue_family(issue.code, issue.message)[2]]
    elif not qualified and message == issue.message and issue.code not in _COVERAGE_TITLES:
        _, _, guidance = issue_family(issue.code, issue.message)
        guidance = {
            'opening_positions': 'Confirm whether you held shares or funds at the start of your history. If you did, enter the quantities and supported UK costs and confirm the complete list.',
            'option_starting_positions': 'Check whether any options were still open when your option history began. Import their opening trades if needed, then save your starting position in Investor Information.',
            'ipo_execution_review': 'Check the broker confirmation to establish that you bought these shares through the initial public offering.',
            'income_country': 'Use the issuer or broker records to establish the country the payment came from.',
            'withholding_attribution': 'The broker recorded tax that SonicTax could not link to a payment. Check the payment evidence and the tax year it belongs to.',
            'income_correction_or_attribution': 'The broker recorded a payment or tax correction that SonicTax could not reconcile. Check which original payment each entry belongs to.',
            'interest_reporting': 'Use the broker or payer records to establish the source country and reporting category for this interest.',
            'fund_eri_conflict': 'The saved zero conflicts with the fund reporting evidence. Check the amount and reporting period that apply to this sale.',
            'fund_eri_period': 'Check the fund’s UK investor report for the share class, reporting dates and income that apply to this holding.',
            'treasury_bill_dds': 'Check the original issue terms and your purchase and redemption evidence so SonicTax can calculate the profit.',
        }.get(issue.code, guidance)
        rows = affected_rows(refs, {'sources': evidence.sources}) if evidence else ()
        context = tuple(dict.fromkeys(' · '.join(filter(None, (row['Investment'], row['Date']))) for row in rows))
        explanations = [*context[:2], guidance]
    else:
        explanations = [message]
    if issue.code == 'share_eri_basis':
        links = sorted(links, key=lambda target: target.view != 'source_answer')
    with ui.column().classes('pilot-panel pilot-full pilot-review-question').mark('review-question'):
        ui.label(_categories(items)).classes('pilot-caption')
        ui.label(title).classes('pilot-strong')
        for explanation in explanations:
            ui.label(explanation)
        for target in links:
            _review_button(target, items, open_review)
        label = 'Broker evidence' if refs else 'Review evidence'
        _disclosure(label,
                    partial(_requirement_evidence, items, state.review_evidence),
                    opened=any((name, issue) == state.review_focus for name, issue, _ in items),
                    marker='review-card-evidence')


def _qualification_disclosure(items, links, state, open_review):
    _, issue, _ = items[0]
    title, _ = _title_and_message(issue)
    if issue.code in _AUTOMATIC_TREATMENT_TITLES:
        title = _AUTOMATIC_TREATMENT_TITLES[issue.code]
    elif issue.code == 'treasury_bill_acquisition_date':
        title = 'Treasury bill profit is the same on either date'
    elif issue.code not in _COVERAGE_TITLES and issue_family(issue.code, issue.message)[0] == 'evidence':
        title = {
            'unsupported_instrument': 'Instruments outside the calculation',
            'reporting_policy': 'Tax reporting policy note',
        }.get(issue.code, f'{_categories(items)} calculation note')

    def details():
        ui.label(_categories(items)).classes('pilot-caption')
        for explanation in dict.fromkeys(_title_and_message(related)[1] for _, related, _ in items):
            ui.label(explanation)
        for target in links:
            _review_button(target, items, open_review)
        if any(related.source_refs or related.account_id for _, related, _ in items):
            _disclosure('Supporting evidence', partial(_requirement_evidence, items, state.review_evidence,
                        income=state.result.investment_income.result), marker='review-card-evidence', dense=True)

    _disclosure(title, details, marker='review-qualification', dense=True)


def _withholding_adjustment_rows(income, issues):
    if income is None:
        return []
    issue_sources = {frozenset(issue.source_refs) for issue in issues}
    events = {event.source: event for event in income.ledger.events}
    rows = []
    for attribution in income.prior_period_attributions:
        refs = frozenset(attribution['sources'])
        if refs not in issue_sources or not refs or not refs <= events.keys():
            continue
        records = [events[ref] for ref in refs]
        currency = attribution['group'][3]
        if not currency or any(record.currency != currency for record in records):
            continue
        symbols = sorted({record.broker_symbol for record in records if record.broker_symbol})
        with localcontext(Context(prec=200)):
            amount = sum((record.amount for record in records), Decimal(0))
        rows.append({'Investment': ', '.join(symbols) or 'Unidentified investment',
                     'Net broker adjustment': f'{currency} {amount:+,f}' if amount else f'{currency} 0',
                     'Attributed tax year': attribution['uk_period'], 'Broker records': len(refs)})
    return sorted(rows, key=lambda row: (row['Investment'], row['Attributed tax year']))


def _earlier_year_withholding(items, evidence, income):
    issues = {issue for _, issue, _ in items}
    group_count = len(issues)
    record_count = len({ref for issue in issues for ref in issue.source_refs})
    groups = f'{group_count} adjustment {"group" if group_count == 1 else "groups"}'
    records = f'{record_count} broker {"record" if record_count == 1 else "records"}'

    def details():
        ui.label('SonicTax applied these adjustments to the original UK tax years and excluded them from this year’s figures. '
                 'Any foreign tax credit claimed for an earlier year is reviewed separately.')
        rows = _withholding_adjustment_rows(income, issues)
        if rows:
            rows_table(rows, right_aligned=('Net broker adjustment', 'Broker records'), pagination=10).mark(
                'earlier-year-withholding-summary')
        if len(rows) < group_count:
            ui.label('Some adjustment groups only have supporting evidence available.').classes('pilot-caption')
        _disclosure(f'Supporting evidence · {records}', partial(_requirement_evidence, items, evidence, income=income),
                    marker='earlier-year-withholding-evidence', dense=True)

    _disclosure(f'Withholding attributed to earlier years · {groups} · {records}', details,
                marker='earlier-year-withholding', dense=True)


def _pending_capital_event(event, open_review):
    def details():
        ui.label(f'Effective date · {event.effective_date:%d %B %Y}')
        ui.label(f'Statements required through {event.required_through:%d %B %Y}')
        ui.label('This saved event is not yet included in the displayed figures.')
        button(event.target.label, partial(open_review, ('shares', event), event.target)).mark(
            'view-pending-capital-event')

    _disclosure(f'{event.investment} · {event.event_type}', details, marker='pending-capital-event', dense=True)


def review_requirements(state, open_review, on_expand, navigate):
    result, evidence = state.result, state.review_evidence
    pending = evidence.pending_capital_events if evidence and state.result_is_current else ()
    items = tuple(review_panel_items(result))
    income = result.investment_income.result
    actions = actionable_review_items(items)
    if state.result_is_current:
        fund_sales = {issue for name, issue in actions if name == 'shares' and issue.code == 'share_eri_basis'}
        other = {issue for _, issue in actions if issue not in fund_sales}
        cash_actions = {
            issue: link.token for issue in other if issue.code == 'cash_treatment'
            for link in evidence.questions.get(issue, ())
            if link.view == 'source_answer' and link.token.kind == 'cash' and link.token.additional_refs
        } if evidence else {}
        other_count = len({cash_actions.get(issue, issue) for issue in other})
        if fund_sales or other:
            with ui.column().classes('pilot-warning pilot-full').mark('results-review-summary'):
                if fund_sales:
                    sales = ('1 fund sale needs' if len(fund_sales) == 1
                             else f'{len(fund_sales)} fund sales need')
                    with ui.row().classes('items-center'):
                        ui.label(f'{sales} an excess reportable income review.').classes('pilot-strong')
                        button('Review fund sales', partial(navigate, 'results', ('requirements', 'shares'))).mark(
                            'results-review-fund-sales')
                if other:
                    qualifier = 'other ' if fund_sales else ''
                    noun = 'item' if other_count == 1 else 'items'
                    with ui.row().classes('items-center'):
                        ui.label(f'{other_count} {qualifier}{noun} to review.').classes('pilot-strong')
                        button('Open review items', partial(navigate, 'results', 'requirements')).mark(
                            'results-review-requirements')

    title = 'Calculation notes & review items'
    if pending:
        title += f' · {len(pending)} saved {"event" if len(pending) == 1 else "events"} awaiting statements'
    with ui.expansion(title, value=state.review_expanded,
                      on_value_change=on_expand).classes('pilot-panel pilot-full').mark('requirements-details'):
        if not state.review_expanded:
            return
        if state.result_is_current and evidence is None:
            requirements = {issue for _, issue, qualified in items if not qualified}
            qualifications = {issue for _, issue, qualified in items if qualified}
            ui.label(f'{len(requirements)} review items · {len(qualifications)} calculation notes').mark('calculated-review-counts')
            ui.label(state.review_error or 'Preparing calculation notes and review items…').props('role=status')
            return
        automatic = tuple(item for item in evidence.conflicts if item.automatic_version is not None) if (
            evidence and state.result_is_current) else ()

        action_set = set(actions)
        action_categories = {name for name, _ in actions}
        earlier = [item for item in items if item[2] and item[1].code == 'income_prior_period']
        treatments = [item for item in items if item[2] and item[1].code in _AUTOMATIC_TREATMENT_TITLES]
        other_qualifications = [item for item in items if item not in earlier and item not in treatments
                                and item[:2] not in action_set]
        errors = [(label, getattr(result, name).technical_error) for name, label in CATEGORIES
                  if getattr(result, name).technical_error]
        if not actions and state.result_is_current and not errors:
            ui.label('No outstanding investor actions.').classes('pilot-strong').mark('no-outstanding-review-actions')
        selection = None
        if actions:
            ui.label('Outstanding investor actions').classes('pilot-strong').mark('outstanding-review-actions')
            if len(action_categories) > 1:
                categories = {name: label for name, label in CATEGORIES if name in action_categories}
                selection = ui.select({'': 'All categories', **categories},
                                      value=state.review_category if state.review_category in categories else '',
                                      label='Filter outstanding actions',
                                      on_change=lambda: show_questions.refresh()).props('outlined dense').classes(
                                          'pilot-review-filter').mark('review-category-filter')

        @ui.refreshable
        def show_questions():
            selected = selection.value if selection else ''
            state.review_category = selected or None
            visible_actions = [item for item in items if item[:2] in action_set and (not selected or item[0] == selected)]
            transfers = [item for item in visible_actions if item[1].code == 'securities_transfer_history']
            fund_sales = [item for item in visible_actions if item[1].code == 'share_eri_basis']
            questions = evidence.questions if evidence and state.result_is_current else {}
            from partial_tax_summary import acknowledged_events
            acknowledged = acknowledged_events(state.service.directory, result) if state.result_is_current else ()
            seen_corporate = set()

            def show_groups(entries, *, informational=False):
                for grouped, targets in _review_groups(entries, questions):
                    links = []
                    for target in targets:
                        if target.corporate_event:
                            if target.token in seen_corporate or target.acknowledgement_only and target.token in acknowledged:
                                continue
                            seen_corporate.add(target.token)
                        links.append(target)
                    if informational:
                        _qualification_disclosure(grouped, links, state, open_review)
                    else:
                        _review_card(grouped, links, state, open_review)

            if fund_sales:
                ui.label('Excess reportable income').classes('pilot-strong').mark('review-fund-sales-heading')
                show_groups(fund_sales)
            if transfers:
                _transfer_reviews(transfers, state, questions, open_review)
            show_groups(item for item in visible_actions if item not in fund_sales and item not in transfers)

            if treatments:
                with ui.column().classes('pilot-full gap-1'):
                    ui.label('Automatic tax treatments').classes('pilot-strong')
                    show_groups(treatments, informational=True)
            if earlier or automatic:
                with ui.column().classes('pilot-full gap-1'):
                    ui.label('Automatic broker adjustments').classes('pilot-strong')
                    if earlier:
                        _earlier_year_withholding(earlier, evidence, income)
                    if automatic:
                        def comparisons():
                            for item in automatic:
                                label = ' · '.join(part for part in (item.label, item.date) if part)
                                button('View comparison · ' + label, partial(open_review, None,
                                    ReviewTarget('View comparison', 'source_answer', item.target)))

                        count = len(automatic)
                        _disclosure(f'Automatically resolved broker differences · {count} '
                                    f'{"record" if count == 1 else "records"}', comparisons,
                                    marker='automatic-results-conflicts', dense=True)
            if pending or other_qualifications:
                with ui.column().classes('pilot-full gap-1'):
                    ui.label('Statement coverage and other notes').classes('pilot-strong')
                    for event in pending:
                        _pending_capital_event(event, open_review)
                    show_groups(other_qualifications, informational=True)
            if errors:
                with ui.expansion('Calculation errors').classes('pilot-full'):
                    for label, error in errors:
                        ui.label(label).classes('pilot-strong')
                        ui.label(error).classes('pilot-error')

        show_questions()


def review_evidence_sections(state, open_review):
    result, evidence = state.result, state.review_evidence
    if result.observed_through:
        ui.label(f'Income observed through {result.observed_through:%d %B %Y}. Check each category for its coverage.')
    coverage = getattr(result.option_calculation, 'provisional', None)
    if coverage is not None:
        option_statement_evidence(coverage, result.tax_year_start, evidence)
    if evidence and state.result_is_current:
        transaction_evidence(state, evidence)
    if state.result_is_current:
        for row in getattr(result.investment_income.result, 'treasury_bill_redemptions', ()):
            target = ReviewTarget('View Treasury bill calculation', 'income',
                                  ('interest', row.redemption, 'treasury_bill_dds'))
            button(target.label, partial(open_review, None, target)).mark('results-dds-details')
    calculation_evidence(result)


def option_statement_evidence(coverage, year, evidence):
    sources = evidence.sources if evidence else {}

    def label(ref, fallback):
        return sources.get((int(ref.canonical_id), int(ref.version_id)), {}).get('attrs', {}).get('symbol') or fallback

    def source_label(ref):
        return f'{ref.canonical_id}:{ref.version_id}'

    with ui.expansion('Provisional option evidence').classes('pilot-panel pilot-full').mark('provisional-option-evidence'):
        ui.label(f'IBKR statements through {coverage.statement_through:%d %B %Y}')
        if coverage.purchased_matching_through >= date(year, 4, 6):
            ui.label(f'Purchased-option matching covered through {coverage.purchased_matching_through:%d %B %Y}')
        if coverage.pending_disposals:
            ui.label('Purchased disposals awaiting statements').classes('pilot-strong')
            rows_table([{'Contract': label(item.source, 'Purchased option'),
                         'Disposal date': item.disposal_date.isoformat(),
                         'Statements required through': item.required_through.isoformat(),
                         'Source': source_label(item.source)} for item in coverage.pending_disposals]).mark(
                             'pending-option-disposals')
        if coverage.open_positions:
            ui.label('Reconciled option positions with remaining contracts').classes('pilot-strong')
            rows_table([{'Contract': label(item.source_refs[0], item.contract.conid),
                         'Position': item.position_kind.title(),
                         'Remaining contracts': str(item.remaining_quantity),
                         'Expiry': item.contract.expiry.isoformat(),
                         'Status': 'Resolution evidence needed' if item.contract.expiry <= coverage.statement_through else 'Open',
                         'Sources': ', '.join(source_label(ref) for ref in item.source_refs)}
                        for item in coverage.open_positions], right_aligned=('Remaining contracts',)).mark(
                            'provisional-option-positions')


def transaction_evidence(state, evidence):
    loading, loaded = False, False

    async def reveal(event):
        nonlocal loading, loaded
        if not event.value or loading or loaded:
            return
        loading = True
        content.clear()
        with content:
            ui.label('Preparing transaction evidence…').props('role=status')
        try:
            transactions = await state.prepare_review_transactions(evidence)
        except Exception as error:
            if not content.is_deleted:
                content.clear()
                with content:
                    ui.label(str(error)).classes('pilot-warning').props('role=status')
            return
        finally:
            loading = False
        if not content.is_deleted:
            content.clear()
            with content:
                _transaction_table(evidence.accounts, transactions)
            loaded = True

    with ui.expansion('Inspect transactions', on_value_change=reveal).classes(
            'pilot-panel pilot-full').mark('result-transactions'):
        content = ui.column().classes('pilot-full')


def _transaction_table(accounts, transactions):
    if not transactions:
        ui.label('No transaction-level calculation facts are available yet.')
        return
    categories = sorted({row['Category'] for row in transactions})
    category = ui.select(categories, label='Category', clearable=True,
                         on_change=lambda: draw.refresh()).props('outlined dense').classes('pilot-transaction-filter')
    account = ui.select(list(accounts), label='Account', clearable=True,
                        on_change=lambda: draw.refresh()).props('outlined dense').classes('pilot-transaction-filter')
    search = input_text('Find an investment, description or source reference')
    search.props('debounce=250').on_value_change(lambda: draw.refresh())

    @ui.refreshable
    def draw():
        query = search.value.casefold().strip()
        filtered = [row for row in transactions if (not category.value or category.value == row['Category'])
                    and (not account.value or account.value in row['Accounts'].split(', '))
                    and (not query or query in ' '.join(str(value) for field, value in row.items()
                                                       if not field.startswith('_')).casefold())]
        ui.label(f'{len(filtered)} of {len(transactions)} transaction facts')
        if not filtered:
            return
        headings = ('Category', 'Investment', 'Accounts', 'Date', 'Description')
        displayed = []
        with localcontext(Context(prec=200, rounding=ROUND_HALF_UP)):
            for row in filtered:
                amount = row['Amount GBP (exact)']
                displayed.append({**{key: row[key] for key in headings},
                                  'Amount (GBP)': money(Decimal(amount)) if amount != 'Unavailable' else amount,
                                  'Source references': row['Source references']})
        table = rows_table(displayed, right_aligned=('Amount (GBP)',)).mark('result-transaction-table')
        table.selection = 'single'
        detail = ui.column().classes('pilot-full')

        def inspect(event):
            detail.clear()
            if event.selection:
                row = filtered[event.selection[0]['_row']]
                with detail:
                    explanation = row.get('_dissolution')
                    if explanation:
                        with ui.expansion('Self Assessment additional information (optional)').classes('pilot-full'):
                            ui.textarea('Dissolution explanation', value=explanation).props(
                                'readonly autogrow outlined').classes('pilot-full').mark('dissolution-explanation')
                            button('Copy explanation', lambda: ui.clipboard.write(explanation)).mark(
                                'copy-dissolution-explanation')
                    ui.label('Exact amounts, matching and source references').classes('pilot-strong')
                    ui.code(json.dumps(row['_audit'], indent=2), language='json').mark('result-transaction-audit')
        table.on_select(inspect)
    draw()


def _evidence_json(fields):
    return json.dumps(plain(fields), indent=2)


def _evidence_preview(fields):
    content = _evidence_json(fields)
    if len(content) <= _CALCULATION_EVIDENCE_PREVIEW_CHARS:
        return content, False
    return content[:_CALCULATION_EVIDENCE_PREVIEW_CHARS].rsplit('\n', 1)[0], True


def _download_evidence(client, fields, filename):
    # Keep the full audit out of the UI socket and expose it only for this download.
    path = f'/_sonictax/calculation-evidence/{token_urlsafe(32)}'
    available = True

    def remove_route():
        nonlocal available
        available = False
        app.remove_route(path)

    def response():
        return Response(_evidence_json(fields), media_type='application/json', headers={
            'Cache-Control': 'no-store',
            'Content-Disposition': f'attachment; filename="{filename}"',
        })

    @app.get(path, include_in_schema=False)
    async def download():
        if not available:
            raise HTTPException(404)
        remove_route()
        return await run.io_bound(response)

    client.on_delete(remove_route)
    ui.download.from_url(path, filename, 'application/json')


def calculation_evidence(result):
    income = getattr(result.investment_income, 'result', None)
    periods = {f.id: f for f in getattr(income, 'eri_periods', ())}
    if result.share_calculation:
        share_facts = result.share_calculation.calculation.database_result.eri_periods
        for f in share_facts:
            if date(result.tax_year_start, 4, 6) <= f.end <= date(result.tax_year_start+1, 4, 5):
                periods.setdefault(f.id, f)
    if periods:
        from nicegui_eri import arithmetic
        with ui.expansion('Fund reporting periods').classes('pilot-panel pilot-full'):
            for f in sorted(periods.values(), key=lambda p: (p.isin, p.end)):
                ui.label(f'{f.isin} · Period ended {f.end:%d %b %Y}')
                ui.label(arithmetic(f))
    with ui.expansion('Calculation evidence').classes('pilot-panel pilot-full'):
        ui.label('Database SHA-256 ' + result.database_sha256)
        selection = ui.select(dict(CATEGORIES), value='shares', label='Evidence category').props(
            'outlined dense').classes('pilot-evidence-filter').mark('calculation-evidence-category')
        detail = ui.column().classes('pilot-full')
        selection.on_value_change(lambda: detail.clear())

        async def inspect():
            key = selection.value
            fields = {'category': getattr(result, key), 'code_hashes': result.code_hashes}
            if key in ('shares', 'offshore_income_gains'):
                fields['share_calculation'] = result.share_calculation
            elif key in ('written_options', 'purchased_options'):
                fields['option_calculation'] = result.option_calculation
            fields['bridge_reconciliation_residuals'] = result.bridge_reconciliation_residuals
            detail.clear()
            selection.disable()
            inspect_button.disable()
            with detail:
                status = ui.label('Preparing calculation evidence…').props('role=status')
            try:
                preview = await run.io_bound(_evidence_preview, fields)
            finally:
                if not detail.is_deleted:
                    selection.enable()
                    inspect_button.enable()
                    status.delete()
            if detail.is_deleted:
                return
            content, truncated = preview
            with detail:
                if truncated:
                    ui.label('Preview of the exact evidence. Download the complete JSON for all records.')
                    year = result.tax_year_start
                    filename = f'sonictax-calculation-evidence-{year}-{year + 1}-{key}.json'
                    button('Download complete evidence (JSON)', partial(
                        _download_evidence, detail.client, fields, filename)).mark('download-calculation-evidence')
                ui.code(content, language='json').classes(
                    'pilot-full pilot-calculation-evidence').mark('calculation-evidence-preview')

        inspect_button = button('Inspect exact calculation evidence', inspect).mark('result-calculation-evidence')


_SOURCE_FIELDS = {
    'accountId': 'IBKR account', 'amount': 'Cash amount', 'assetCategory': 'Investment type',
    'buySell': 'Buy or sell', 'closePrice': 'Closing market price', 'conid': 'IBKR contract ID',
    'cost': 'Broker cost basis', 'currency': 'Currency', 'dateTime': 'Transaction date and time',
    'description': 'Broker description', 'exchange': 'Exchange', 'expiry': 'Option expiry',
    'fxRateToBase': 'Broker exchange rate to account currency', 'ibCommission': 'Broker commission',
    'ibCommissionCurrency': 'Commission currency', 'isin': 'ISIN', 'multiplier': 'Contract multiplier',
    'netCash': 'Net cash from the trade', 'notes': 'Broker transaction codes',
    'openCloseIndicator': 'Opening or closing trade', 'proceeds': 'Trade proceeds',
    'putCall': 'Put or call', 'quantity': 'Quantity', 'reportDate': 'Statement posting date',
    'rtn': 'Execution reference (rtn)', 'strike': 'Option strike price', 'symbol': 'Ticker',
    'tradeDate': 'Trade date', 'tradeMoney': 'Trade value before fees', 'tradePrice': 'Execution price',
    'transactionType': 'Transaction type', 'type': 'Broker activity type',
}


def source_answer_view(state, submit, cancel):
    target = state.token
    evidence = (state.version_review_evidence if target and target.kind == 'version' else state.review_evidence)
    if target is None or evidence is None:
        return
    tid, vid = int(target.ref.canonical_id), int(target.ref.version_id)
    attrs = evidence.sources[tid, vid]['attrs']
    titles = {
        'nil': 'Confirm zero undistributed income',
        'ipo': 'IPO purchase review',
        'fx': 'Review a cash exchange-rate date',
    }
    if target.kind not in ('version', 'cash'):
        ui.label(titles[target.kind]).classes('pilot-strong')
        ui.label(f'{attrs.get("symbol") or attrs.get("type") or "Broker record"} · Source {tid}:{vid}')
    if target.kind == 'nil':
        ui.label(f'Sale on {target.day:%d %B %Y}. Check the fund report and your holding dates. '
                 'If no excess reportable income applies to the units you sold, confirm zero below.')
        ui.label('If an amount applies, enter it under Investments & Funds → Excess reportable income. '
                 'Choose “Leave open” while you are waiting for the report.')
        choice = None
        confirmation = 'I confirm the adjustment for this sale is zero'
    elif target.kind == 'ipo':
        ui.label(f'{attrs.get("tradeDate")} · BUY {attrs.get("quantity")} shares · '
                 f'{attrs.get("currency")} {attrs.get("tradePrice")} per share · IBKR flags {attrs.get("notes")}')
        ui.label('Check the purchase, quantity and price against your IBKR trade confirmation. '
                 'SonicTax uses the imported amounts and matches this purchase with the existing share rules.')
        choice = None
        confirmation = 'I confirm this record is a purchase of the displayed shares at the imported price'
    elif target.kind == 'version':
        versions = {v: row['attrs'] for (t, v), row in evidence.sources.items() if t == tid}
        conflict = next(item for item in evidence.conflicts if item.target == target)
        automatic = conflict.automatic_version is not None
        ui.label('Automatically resolved broker difference' if automatic else 'Conflicting broker source versions').classes('pilot-strong')
        ui.label(' · '.join(part for part in (conflict.label, conflict.date, conflict.kind,
                                               f'Transaction {tid}') if part)).mark('source-conflict-transaction')
        if attrs.get('transactionID'):
            ui.label('IBKR transaction ' + attrs['transactionID']).classes('pilot-caption')
        ui.label(conflict.impact).mark('source-conflict-impact')
        if conflict.evidence_needed:
            ui.label(conflict.evidence_needed).mark('source-conflict-evidence-needed')
        columns = {v: f'Version {v}' for v in versions}
        rows_table([{'Version': columns[v], 'Statements': ', '.join(conflict.files[v]) or 'Imported statement'}
                    for v in versions]).mark('source-conflict-files')
        if conflict.changed_fields:
            ui.label('Changed fields').classes('pilot-strong')
            rows_table([{'Field': _SOURCE_FIELDS.get(key, f'Broker field ({key})'),
                         **{heading: ('Field absent' if key not in versions[v] else versions[v][key] or 'Blank')
                            for v, heading in columns.items()}}
                        for key in conflict.changed_fields]).mark('source-conflict-differences')
        with ui.expansion('All imported fields'):
            ui.code(json.dumps(versions, indent=2), language='json')
        back_label = 'Return to Import' if state.review_from_import else 'Cancel'
        if automatic:
            ui.label(f'SonicTax uses version {conflict.automatic_version} for calculations and keeps all the '
                     'imported versions and their statements.').mark('automatic-conflict-resolution')
            if state.review_from_import:
                button(back_label, cancel)
            return
        if state.review_from_import and not state.setup.profile:
            ui.label('Once you have broker evidence, set up investor information to record which version it confirms.')
            button(back_label, cancel)
            return
        with ui.expansion('Record a version confirmed by broker evidence').classes('pilot-full').mark('record-version-evidence'):
            ui.label('Identify the broker document or written confirmation and say which values it confirms. '
                     'Leave this review open if the evidence is still pending.')
            choice = ui.select(columns, label='Version supported by the evidence').props('outlined dense stack-label').style(
                'width: 28rem; max-width: 100%').mark('review-answer-version')
            note = input_text('Broker evidence and confirmed values', marker='review-answer-evidence')

            async def save_version():
                await submit(save_source_answer, evidence, target, state.year, reason=note.value, choice=choice.value)

            def enable_save(_):
                save_button.set_enabled(choice.value in versions and bool(note.value.strip()))

            save_button = button('Save evidenced resolution', save_version, primary=True, disabled=True).mark('review-answer-save')
            choice.on_value_change(enable_save)
            note.on_value_change(enable_save)
        button(back_label, cancel).mark('review-answer-cancel')
        return
    elif target.kind == 'fx':
        ui.label('Use a rate date supported by the imported broker evidence for this exact cash source.')
        choice = input_text('Rate date (YYYY-MM-DD)')
        confirmation = 'I confirm the rate date for this source only'
    else:
        multiple = bool(target.additional_refs)
        ui.label('Other cash movements' if multiple else 'Other cash movement').classes('pilot-strong')
        rows = affected_rows(target.refs, {'sources': evidence.sources})
        rows_table(sorted(rows, key=lambda row: row['Date']), right_aligned=('Source amount',), pagination=10).props(
            'wrap-cells').mark('cash-review-records')
        choice = ui.select({'excluded': 'Exclude from this income calculation',
                            'unresolved': 'Keep unresolved'}, label='Cash treatment').props(
                                'outlined dense stack-label').style('width: 23rem; max-width: 100%').mark('cash-review-treatment')
        confirmation = ('I confirm the treatment for all displayed cash movements' if multiple
                        else 'I confirm the treatment for this cash movement')

    if target.kind == 'cash':
        def source_details():
            raw = attrs if not target.additional_refs else {
                _reference(ref): evidence.sources[int(ref.canonical_id), int(ref.version_id)]['attrs']
                for ref in target.refs}
            ui.code(json.dumps(raw, indent=2), language='json')

        _disclosure('Imported fields', source_details)
    else:
        with ui.expansion('Source evidence'):
            ui.code(json.dumps(attrs, indent=2), language='json')
    reason = input_text('Supporting note (optional)', marker='review-answer-evidence')
    confirmed = ui.checkbox(confirmation).mark('review-answer-confirm')

    async def save():
        await submit(save_source_answer, evidence, target, state.year, reason.value, confirmed.value,
                     choice.value if choice else '')

    with ui.row():
        save_button = button('Save zero adjustment' if target.kind == 'nil' else 'Save review', save,
                             primary=True, disabled=target.kind == 'cash').mark('review-answer-save')
        button('Return to Import' if state.review_from_import else
               'Leave open' if target.kind == 'nil' else 'Cancel', cancel).mark('review-answer-cancel')

    if target.kind == 'cash':
        def enable_save(_):
            save_button.set_enabled(bool(choice.value) and confirmed.value)

        choice.on_value_change(enable_save)
        confirmed.on_value_change(enable_save)
