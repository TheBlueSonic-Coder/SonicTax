# Copyright (C) 2026 TheBlueSonic-Coder
# SPDX-License-Identifier: GPL-3.0-only

"""Local statement import and investor setup forms."""
import json
from functools import partial

from nicegui import ui

import investor_setup as setup
from cgt_matching.models import PoolKey
from holdings_actions import outstanding_transfers, transfer_review_counts
from sonictax_components import STATIC_DIR, button
from review_notes import editable_note
from application_presenter import plain


def input_text(label, value='', marker=None):
    field = ui.input(label, value=value).props('outlined dense').classes('pilot-full')
    if marker:
        field.mark(marker)
    return field


def rows_table(rows, *, right_aligned=(), pagination=None):
    columns = [{'name': key, 'label': key, 'field': key, 'align': 'right' if key in right_aligned else 'left'}
               for key in rows[0]]
    return ui.table(columns=columns, rows=[dict(row, _row=index) for index, row in enumerate(rows)],
                    row_key='_row', pagination=pagination).props('flat bordered dense').classes('pilot-full')


def import_view(state, start_import, navigate, *, open_conflict):
    model = state.setup
    if model is None:
        return
    data = model.data
    ui.label(f"{len(data['accounts'])} accounts · {data['files']} statement files · {data['transactions']} transactions")
    ui.label('Choose IBKR Activity Flex XML files, then select Upload to import them locally.')

    async def upload(event):
        if event.files:
            await start_import(event.files)

    ui.upload(label='IBKR Flex XML statements', multiple=True,
              on_multi_upload=upload).props('accept=.xml').classes('pilot-full').mark('statement-upload')
    with ui.expansion('Try a fictional sample statement').classes('pilot-panel pilot-full').mark('sample-flex'):
        ui.link('Download sample Flex statement (XML)', '/static/demo/sonictax-transfer-demo.xml').props(
            'download="sonictax-transfer-demo.xml"').mark('download-sample-flex')
        ui.markdown((STATIC_DIR / 'demo' / 'transfer-demo-walkthrough.md').read_text(encoding='utf-8')).classes('pilot-full')
    if state.import_reports:
        ui.label('Last import').classes('pilot-strong')
        rows_table([{key: report.get(key, '') for key in ('File', 'Status', 'New transactions',
                    'Existing transactions matched', 'Equivalent versions', 'Conflicting records', 'Securities transfer records', 'Error')}
                    for report in state.import_reports]).mark('import-reports')
        with ui.expansion('Import diagnostics'):
            ui.code(json.dumps(plain([report['audit'] for report in state.import_reports]), indent=2), language='json')
    reviewed = model.conflicts.conflicts if model.conflicts else ()
    conflicts = tuple(item for item in reviewed if item.automatic_version is None)
    automatic = tuple(item for item in reviewed if item.automatic_version is not None)
    if conflicts:
        ui.label('IBKR statements disagree on these records. Compare the versions and check the broker evidence for the affected figures.').classes(
            'pilot-warning').mark('import-conflict-warning')
        if len(conflicts) == 1:
            item, = conflicts
            ui.label(' · '.join(part for part in (item.label, item.date, item.kind) if part))
            button('Review conflicting records', partial(open_conflict, item.target)).mark('review-import-conflicts')
        else:
            with ui.expansion('Review conflicting records').classes('pilot-full').mark('review-import-conflicts'):
                for item in conflicts:
                    label = ' · '.join(part for part in (item.label, item.date, item.kind) if part)
                    button(label, partial(open_conflict, item.target)).mark('review-import-conflict')
    if automatic:
        with ui.expansion('Automatically resolved broker differences').classes('pilot-full').mark('automatic-import-conflicts'):
            for item in automatic:
                label = ' · '.join(part for part in (item.label, item.date) if part)
                button('View comparison · ' + label, partial(open_conflict, item.target)).mark('view-automatic-conflict')
    if any(report['audit'].get('transfer_conflicts') for report in state.import_reports):
        ui.label('Conflicting securities transfer records need corrected broker evidence.').classes('pilot-warning')
        button('Review transfer costs and ownership', partial(navigate, 'transfer_setup'))
    ui.label('Statement coverage by account').classes('pilot-strong')
    if data['coverage']:
        rows_table(data['coverage'])
        button('Set up investor information', lambda: navigate('investor')).mark('import-investor')
    else:
        ui.label('No statements imported yet.')


def continue_to_results(navigate, *, primary=False):
    button('Continue to Results & Review', partial(navigate, 'results'), primary=primary).mark('continue-results')


def outstanding_holdings_actions(inventory, confirmed, navigate):
    costs, pairs, other = outstanding_transfers(inventory)
    isa_tokens = {row.token for row in setup.isa_transfer_reviews(inventory)}
    accounts = set(inventory.profile.taxable_accounts)
    if confirmed and not (costs or pairs or other):
        return
    with ui.column().classes('pilot-panel pilot-editor').mark('outstanding-holdings-actions'):
        ui.label('Outstanding investor actions').classes('pilot-strong')
        if not confirmed:
            if setup.starting_holdings_answer(inventory.profile) == 'unconfirmed':
                button('Confirm starting holdings', partial(navigate, 'investor'))
            else:
                button('Review opening holdings', partial(navigate, 'opening'))
        if costs:
            investments = 'investment' if len(costs) == 1 else 'investments'
            button(f'Enter original acquisition costs for {len(costs)} {investments}',
                   partial(navigate, 'transfer_setup'), primary=True).mark('outstanding-batch-costs')
        if pairs or other:
            count = len(pairs) + len(other)
            ui.label(f'Review {count} additional ' + ('transfer' if count == 1 else 'transfers')).classes('pilot-strong')
        for pair in pairs:
            first, last = pair
            ui.label(f"{first.attributes.get('symbol') or first.identity[2]} · {first.attributes['date']} · "
                     f"{first.attributes['quantity']} units · {first.identity[1]} → {last.identity[1]}")
            ui.label('This matched pair needs confirmation of common ownership and taxable capacity.')
            if all(row.identity[1] in accounts for row in pair):
                button('Review transfer ownership', partial(navigate, 'transfer_setup',
                       ('ownership', tuple(row.token for row in pair)))).mark('outstanding-ownership')
            else:
                _transfer_scope_guidance(navigate)
        for row, _ in other:
            ui.label(_transfer_description(row)).mark('additional-transfer-record')
            action = button('Review this transfer', partial(navigate, 'transfer_setup',
                            ('transfer-review', row.token)))
            action.mark('review-isa-transfer' if row.token in isa_tokens else 'review-exceptional-transfer')


def _transfer_description(row):
    attrs = row.attributes
    return f"{attrs.get('symbol') or row.identity[2]} · {attrs['date']} · {attrs['quantity']} units"


def _transfer_scope_guidance(navigate):
    ui.label('Check the account scope in Investor Information. If the account belongs outside your taxable history, use the broker records to establish ownership and the investment’s historical cost basis.')
    button('Open Investor Information', partial(navigate, 'investor')).mark('transfer-account-scope')


def _next_step(inventory, navigate, *, opening_needed=False):
    if inventory is None or inventory.profile is None:
        return
    costs, ownership, other = transfer_review_counts(inventory)
    transfers_pending = bool(costs or ownership or other)
    with ui.column().classes('pilot-panel pilot-editor').mark('investor-next-step'):
        ui.label('Next step').classes('pilot-strong')
        if opening_needed:
            ui.label('Enter and confirm the investments you held at the start of your history.')
            button('Open opening holdings', partial(navigate, 'opening'), primary=True).mark('setup-opening')
        elif not setup.opening_holdings_confirmed(inventory.profile):
            ui.label('Confirm your starting holdings in Investor Information.')
        if transfers_pending:
            reviews = ownership + other
            parts = []
            if costs:
                parts.append('1 transferred investment that requires its original acquisition cost' if costs == 1 else
                             f'{costs} transferred investments that require their original acquisition costs')
            if reviews:
                transfer = 'additional transfer' if costs else 'transfer'
                parts.append(f'1 {transfer} that needs reviewing' if reviews == 1 else
                             f'{reviews} {transfer}s that need reviewing')
            ui.html(f"SonicTax has identified {' and '.join(parts)}. "
                    'Select <strong>Open Holdings &amp; Transfers</strong> to complete this information.').mark('transfer-next-counts')
        with ui.row().classes('pilot-next-step-actions'):
            if transfers_pending:
                button('Open Holdings & Transfers', partial(navigate, 'holdings'), primary=not opening_needed).mark('setup-transfers')
            continue_to_results(navigate, primary=not (opening_needed or transfers_pending))


def investor_view(state, submit, navigate):
    model = state.setup
    if model is None:
        return
    profile, options = model.profile, model.options
    data = model.data
    if not data['coverage']:
        ui.label('Import an IBKR statement to identify accounts and statement dates.')
        button('Open Import', lambda: navigate('import'))
        return
    with ui.column().classes('pilot-panel pilot-editor'):
        with ui.element('div').classes('pilot-investor-grid'):
            with ui.column().classes('pilot-full'):
                ui.label('Accounts and residence').classes('pilot-strong')
                accounts = ui.select(list(data['accounts']), multiple=True, label='Taxable accounts',
                    value=list(profile.taxable_accounts if profile else data['accounts'])).props(
                        'outlined dense use-chips').classes('pilot-full').mark('taxable-accounts')
                ui.label('Deselect any imported accounts outside your taxable investment history.').classes('pilot-caption')
                all_accounts = ui.checkbox('All relevant accounts are included', value=bool(
                    profile and profile.all_accounts_included)).mark('all-accounts-confirmed')
                resident = ui.checkbox('I was UK resident throughout this history', value=bool(
                    profile and profile.uk_resident_confirmed)).mark('residence-confirmed')

            with ui.column().classes('pilot-full'):
                ui.label('Investment history and starting holdings').classes('pilot-strong')

                def earliest():
                    return min((left for account in accounts.value for left, _ in data['periods'].get(account, ())), default=None)

                first = earliest()
                start = input_text('Investment history starts (YYYY-MM-DD)',
                                   str(profile.history_start) if profile else str(first or ''), 'history-start')
                imported_date = ui.label().classes('pilot-caption').mark('earliest-statement-date')
                suggestion = str(first or '')

                def show_imported_date():
                    first = earliest()
                    imported_date.set_text(f'Earliest selected statement starts {first:%d %B %Y}.' if first else
                                           'Select an account to see its earliest imported statement date.')

                show_imported_date()
                date_check = None
                if profile is None:
                    ui.label('Check or amend the suggested date. Statement dates alone do not establish complete investment history.').classes('pilot-caption')
                    date_check = ui.checkbox('I confirm my investment history start date').mark('confirm-history-start')
                    start.on_value_change(lambda _: date_check.set_value(False))

                def update_suggestion(_):
                    nonlocal suggestion
                    show_imported_date()
                    if date_check is not None and not date_check.value and start.value == suggestion:
                        suggestion = str(earliest() or '')
                        start.set_value(suggestion)

                accounts.on_value_change(update_suggestion)
                opening = ui.radio({'unconfirmed': 'Starting holdings still to confirm',
                                    'none': 'I held no shares or funds at the start',
                                    'held': 'I already held shares or funds at the start'},
                                   value=setup.starting_holdings_answer(profile)).mark('starting-answer')
                if profile and profile.opening_positions:
                    opening.disable()

                ui.label('Option starting position').classes('pilot-strong')
                ui.label('Import earlier opening trades for any options already open at the start. Leave the separate date blank to use your investment history start.').classes('pilot-caption')
                option_start = input_text('Separate option history start (YYYY-MM-DD, optional)',
                                          str(options.history_start) if options else '', 'option-history-start')
                saved_scope = ((str(options.history_start), tuple(sorted(options.zero_position_accounts)))
                               if options and options.zero_positions_confirmed else None)

                def option_scope():
                    return option_start.value.strip() or start.value.strip(), tuple(sorted(accounts.value))

                current_scope = option_scope()
                zero = ui.checkbox('No option positions were open at the option history start in the selected taxable accounts',
                                   value=current_scope == saved_scope).mark('option-zero')

                def show_option_confirmation(_):
                    nonlocal current_scope
                    scope = option_scope()
                    if scope != current_scope:
                        current_scope = scope
                        zero.set_value(scope == saved_scope)

                option_start.on_value_change(show_option_confirmation)
                accounts.on_value_change(show_option_confirmation)
                start.on_value_change(show_option_confirmation)

        fees = None
        if isinstance(state.token, tuple) and state.token[0] == 'source-fees':
            ui.label('Non-ordinary investment fees').classes('pilot-strong')
            for ref in state.token[1]:
                attrs = data['sources'][int(ref.canonical_id), int(ref.version_id)]['attrs']
                ui.label(' · '.join(filter(None, (attrs.get('symbol'), attrs.get('tradeDate'),
                                                f'Source {ref.canonical_id}:{ref.version_id}'))))
            ui.label('Check whether the recorded fees are allowable. This confirmation applies to recorded commissions and supported GBP transaction taxes on non-ordinary investments in your saved history.').classes('pilot-caption')
            fees = ui.checkbox('I confirm the recorded source fees are allowable', value=profile.use_source_fees).mark('source-fees')

        async def save():
            fee_answer = {'use_source_fees': fees.value} if fees is not None else {}
            await submit(setup.save_investor_information, model, None, None,
                         history_confirmed=bool(date_check and date_check.value), taxable_accounts=accounts.value,
                         option_history_start=option_start.value.strip(), option_zero=zero.value,
                         history_start=start.value.strip(), uk_resident_confirmed=resident.value,
                         all_accounts_included=all_accounts.value, starting_holdings_answer=opening.value, **fee_answer)

        button('Save investor information', save, primary=True).mark('save-accounts')

    _next_step(state.inventory, navigate, opening_needed=(setup.starting_holdings_answer(profile) == 'held'
                                                          and not setup.opening_holdings_confirmed(profile)))
    if model.coverage_through:
        ui.label(f'Continuous coverage for saved taxable accounts through {model.coverage_through:%d %B %Y}.')
    elif profile and profile.taxable_accounts:
        ui.label('Statements do not yet establish continuous coverage from the saved history start.')
    with ui.expansion('Verified IBKR statement coverage by account', value=profile is None).classes(
            'pilot-panel pilot-full').mark('verified-statement-coverage'):
        rows_table(data['coverage'])

    if state.setup_gaps:
        with ui.column().classes('pilot-panel pilot-editor'):
            ui.label('Uncovered statement dates').classes('pilot-strong')
            rows_table([{'Account': account, 'From': str(start), 'Through': str(end)}
                        for account, intervals in state.setup_gaps.items() for start, end in intervals])
            reason = input_text('Note about the statement gaps (optional)')
            confirmed = ui.checkbox('I confirm no activity is omitted in these intervals')

            async def save_gaps():
                await submit(setup.save_gaps, model, state.year, reason.value, confirmed.value)

            button('Save empty-interval confirmation', save_gaps).mark('save-statement-gaps')


def opening_view(state, submit, navigate):
    model = state.setup
    if model is None:
        return
    profile = model.profile
    button('Back to Holdings & Transfers', lambda: navigate('holdings'))
    if profile is None:
        ui.label('Save account and history answers before entering opening holdings.')
        button('Edit account and history information', lambda: navigate('investor'))
        return
    ui.label(f'Enter only investments held at the start of your complete history on {profile.history_start}.')
    choices, keys = {}, {}
    for item in model.data['items']:
        key = item['security_key']
        if item['asset_category'] != 'STK' or not key:
            continue
        identity = json.loads(key)
        if len(identity) != 4 or identity[:3] != ['IBKR', 'STK', 'conid']:
            continue
        pool = profile.pool_mappings.get(identity[3], ('IBKR:conid:' + identity[3], 'ordinary'))
        keys[key] = PoolKey(profile.owner_id, profile.capacity, *pool)
        choices[key] = f"{item['label']} · {item['isins'][0] if len(item['isins']) == 1 else identity[3]}"
    labels = {key: choices[identity] for identity, key in keys.items()}
    if profile.opening_positions:
        rows_table([{'Investment': labels.get(row.key, row.key.company_id), 'Date': str(row.as_of),
                     'Quantity': str(row.quantity), 'Cost (GBP)': str(row.cost), 'Evidence': row.provenance}
                    for row in profile.opening_positions])
        complete = ui.checkbox('These reviewed holdings are my complete starting set',
                               value=profile.opening_positions_complete_confirmed).mark('complete-opening-set')

        async def save_complete():
            await submit(setup.save_opening_set, model, complete.value)

        button('Save starting-holdings completeness', save_complete).mark('save-opening-set')
    else:
        ui.label('No starting holdings have been entered.')

    if setup.opening_holdings_confirmed(profile):
        _next_step(state.inventory, navigate)

    if not choices:
        ui.label('Import a statement identifying the investment before entering an opening holding.')
        return
    with ui.column().classes('pilot-panel pilot-editor'):
        selected = ui.select(choices, label='Starting investment', value=next(iter(choices)),
                             on_change=lambda: fields.refresh()).props('outlined dense').classes('pilot-full')

        @ui.refreshable
        def fields():
            key = selected.value
            existing = next((row for row in profile.opening_positions if row.key == keys[key]), None)
            qty = input_text('Starting quantity', str(existing.quantity) if existing else '', 'opening-quantity')
            cost = input_text('Total starting UK tax cost (GBP)', str(existing.cost) if existing else '', 'opening-cost')
            reason = input_text('Source or note (optional)', editable_note(existing.provenance) if existing else '', 'opening-evidence')
            confirmed = ui.checkbox('I confirm this starting-holding change').mark('confirm-opening')

            async def save_row(remove=False):
                await submit(setup.save_opening, model, key, qty.value, cost.value, reason.value,
                             confirmed.value, remove=remove)

            button('Save starting holding', save_row, primary=True).mark('save-opening-holding')
            if existing:
                async def remove_row():
                    await save_row(remove=True)
                button('Remove this starting holding', remove_row).mark('remove-opening-holding')

        fields()


def transfer_setup_view(state, submit, navigate):
    inventory = state.inventory
    if inventory is None:
        return
    button('Back to Holdings & Transfers', lambda: navigate('holdings'))
    if not inventory.profile:
        button('Set up investor information', lambda: navigate('investor'))
        return
    continue_to_results(navigate)
    if isinstance(state.token, tuple) and state.token[0] == 'transfer-review':
        _, _, other = outstanding_transfers(inventory)
        item = next(((row, reason) for row, reason in other if row.token == state.token[1]), None)
        if item is not None:
            _exceptional_transfer_review(inventory, *item, submit, navigate)
        return
    if inventory.editors:
        with ui.column().classes('pilot-panel pilot-editor'):
            ui.label('Batch transferred costs').classes('pilot-strong')
            ui.label('Enter the total reviewed UK cost for each holding. Blank rows leave saved values intact.')
            costs = {}
            for row in sorted(inventory.editors, key=lambda editor: not editor.problem):
                costs[row.token] = input_text(f'{row.symbol} · {row.date} · {row.quantity} units · cost (GBP)',
                                              row.cost_text, 'batch-cost')

            async def save_costs():
                await submit(setup.save_batch, inventory, {token: field.value for token, field in costs.items()})

            button('Save costs', save_costs, primary=True).mark('save-batch-costs')
    accounts = set(inventory.profile.taxable_accounts)
    pairs = [pair for pair in inventory.pairs if all(row.identity[1] in accounts for row in pair)]
    if pairs:
        with ui.column().classes('pilot-panel pilot-editor'):
            ui.label('Internal transfer ownership').classes('pilot-strong')
            ui.label('Use this review for a matched pair when you can confirm both legs share the same beneficial ownership and taxable capacity.')
            choices = {i: f"{a.attributes.get('symbol', a.identity[2])} · {a.attributes['date']} · "
                       f"{a.identity[1]} → {b.identity[1]}" for i, (a, b) in enumerate(pairs)}
            target = state.token[1] if isinstance(state.token, tuple) and state.token[0] == 'ownership' else ()
            initial = next((i for i, pair in enumerate(pairs) if tuple(row.token for row in pair) == target), 0)
            selected = ui.select(choices, value=initial, label='Internal transfer pair').props('outlined dense').classes('pilot-full').mark('transfer-ownership-pair')
            reason = input_text('Supporting note (optional)', marker='transfer-ownership-evidence')
            confirmed = ui.checkbox('I confirm both legs belong to this investor in the same taxable capacity').mark(
                'confirm-transfer-ownership')

            async def save_ownership():
                tokens = tuple(row.token for row in pairs[selected.value])
                await submit(setup.save_transfer_ownership, inventory, tokens, reason.value, confirmed.value)

            button('Save transfer ownership', save_ownership).mark('save-transfer-ownership')
    if not inventory.editors and not pairs:
        ui.label('No transfers in the saved taxable account scope can be edited here.')


def _exceptional_transfer_review(inventory, row, reason, submit, navigate):
    unmatched = reason.startswith('Unmatched or ambiguous internal transfer')
    accounts = inventory.profile.taxable_accounts
    choices = {}
    if any(candidate.token == row.token for candidate in setup.isa_transfer_reviews(inventory)):
        choices['isa'] = 'The holding came from my ISA'
    if (unmatched and row.attributes.get('account') not in accounts
            or 'ownership' in reason or 'ISA withdrawal' in reason):
        choices['scope'] = 'I need to check the account scope or ownership'
    if unmatched or 'statement' in reason or 'broker evidence' in reason:
        choices['broker'] = 'I need to check or obtain broker records'

    with ui.column().classes('pilot-panel pilot-editor').mark('exceptional-transfer-review'):
        ui.label('Review this transfer').classes('pilot-strong')
        ui.label(_transfer_description(row))
        ui.label('SonicTax could not identify a unique matching entry in the other account.' if unmatched else reason)
        if choices:
            circumstances = ui.radio(choices, on_change=lambda: next_action.refresh()).mark('transfer-circumstances')

            @ui.refreshable
            def next_action():
                if circumstances.value == 'isa':
                    _isa_transfer_fields(inventory, row, submit)
                elif circumstances.value == 'scope':
                    _transfer_scope_guidance(navigate)
                elif circumstances.value == 'broker':
                    ui.label('Compare the dates, quantities and references in the broker evidence. Ask the broker to clarify inconsistent records. Import the missing or corrected statement when you have it.')
                    button('Open Import', partial(navigate, 'import')).mark('transfer-import')
            next_action()
        with ui.expansion('Broker evidence').classes('pilot-full').mark('transfer-broker-evidence'):
            rows_table([{'Field': name, 'Broker value': value}
                        for name, value in sorted(row.attributes.items())], pagination=10)


def _isa_transfer_fields(inventory, row, submit):
    with ui.column().classes('pilot-full').mark('isa-transfer-review'):
        ui.label('Check the ISA origin, quantity and date against the broker evidence, then enter the evidenced total market value in GBP at withdrawal.')
        value = input_text('Total market value at withdrawal (GBP)', marker='isa-transfer-value')
        evidence = input_text('ISA origin and withdrawal-date valuation evidence', marker='isa-transfer-evidence')
        confirmed = ui.checkbox('I confirm the ISA origin and the reviewed withdrawal-date market valuation').mark('isa-transfer-confirm')

        async def save():
            await submit(setup.save_isa_transfer, inventory, row.token, value.value, evidence.value, confirmed.value)

        button('Save ISA withdrawal review', save, primary=True).mark('save-isa-transfer')
