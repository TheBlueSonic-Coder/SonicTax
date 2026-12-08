# Copyright (C) 2026 TheBlueSonic-Coder
# SPDX-License-Identifier: GPL-3.0-only

"""Settings for the selected year's liability and reporting policies."""

from copy import deepcopy
from functools import partial
import re

from nicegui import ui

from annual_policy_resolution import resolve_annual_policies
from annual_policy_store import (COMPONENTS, MAX_UPLOAD_BYTES, apply_policy, copy_policy, export_definition,
    parse_definition, read_store, restore_previous, restore_reviewed, selected_definition)
from cgt_matching.annual_policy_data import MODELS, bundled_years, catalogue_years, sa108_edition
from cgt_matching.sa108_reporting import SA108_CATEGORIES
from cgt_db.repository import StaleRevision
from nicegui_investor_setup import rows_table
from sonictax_components import button


NAMES = {'liability': 'Personal liability', 'reporting': 'Self Assessment reporting'}
LABELS = {
    'basic_limit': 'Top of basic rate band (£)',
    'higher_limit': 'Start of additional rate band (£)',
    'personal_allowance': 'Personal Allowance (£)',
    'taper_start': 'Personal Allowance taper starts (£)',
    'starting_savings': 'Starting rate for savings limit (£)',
    'dividend_allowance': 'Dividend allowance (£)',
    'income_rates': 'Income Tax rate',
    'dividend_rates': 'Dividend tax rate',
    'savings_allowances': 'Personal Savings Allowance (£)',
    'annual_exemption': 'Capital Gains Tax annual exemption (£)',
    'cgt_change': 'CGT rate change date (YYYY-MM-DD)',
    'cgt_before': 'CGT rate before the change or for the full year',
    'cgt_after': 'CGT rate after the change or for the full year',
    'gross_up': 'Relief at source gross-up multiplier',
    'pid_includes_reviewed_lending': 'Combine reviewed lending fees with property income distributions',
    'pid_description': 'Property income distribution reporting note',
    'dds_overseas_savings': 'Include supported Treasury bill profit in overseas savings',
    'rate_change_review_from': 'Rate change review date (YYYY-MM-DD)',
    'rate_change_adjustment_box': 'Rate adjustment box number',
    'fig_claim_box': 'Foreign income and gains claim box',
    'fig_regime_available': 'Form contains foreign income and gains claim boxes',
    'tax_year_start': 'Tax year start',
    'capital_page': 'Capital gains form page',
    'count_box': 'Disposal count box',
    'proceeds_box': 'Disposal proceeds box',
    'allowable_costs_box': 'Allowable costs box',
    'gains_box': 'Gains box',
    'losses_box': 'Losses box',
    'confirmed_ftcr': 'Confirmed foreign tax credit claim',
    'ftcr': 'Foreign tax credit relief',
    'pid': 'UK property income distributions',
    'pid_tax': 'Tax deducted from property income distributions',
    'group_treaty_tax': 'Treaty-limited tax by dividend group',
    'foreign_lending': 'Foreign securities-lending income',
    'disposal_value_filing_threshold': 'Disposal value filing threshold (£)',
    'annual_exempt_amount_individual': 'Individual annual exempt amount (£)',
    'annual_exempt_amount_most_trustees': 'Trustee annual exempt amount shown on form (£)',
}


def _label(key):
    return LABELS.get(key, str(key).replace('_', ' ').capitalize())


def _fields(values):
    """Yield only fields consumed by the supported models, with stable paths."""
    if 'parameters' in values:
        for key, value in values['parameters'].items():
            if isinstance(value, list):
                bands = ('Lower rate', 'Higher rate') if key.startswith('cgt_') else (
                    'Basic rate', 'Higher rate', 'Additional rate')
                for index, band in enumerate(bands):
                    yield 'Rates and allowances', ('parameters', key, index), f'{_label(key)} · {band}', value[index]
            else:
                yield 'Rates and allowances', ('parameters', key), _label(key), value
        return
    for key in ('pid_includes_reviewed_lending', 'pid_description', 'dds_overseas_savings'):
        yield 'Income reporting', (key,), _label(key), values[key]
    for key, row in values['entries'].items():
        if row is None:
            yield 'Income reporting', ('entries', key), f'{_label(key)} · Box', 'No verified box'
            continue
        for index, field in enumerate(('Box', 'Caption', 'Rounding')):
            yield 'Income reporting', ('entries', key, index), f'{_label(key)} · {field}', row[index]
    yield 'Capital gains', ('capital_page',), _label('capital_page'), values['capital_page']
    for category, page in values.get('capital_section_pages', {}).items():
        yield 'Capital gains', ('capital_section_pages', category), f'{_label(category)} page override', page
    for key, row in values['capital_fields'].items():
        for index, field in enumerate(('Caption', 'Rounding')):
            yield 'Capital gains', ('capital_fields', key, index), f'{_label(key)} · {field}', row[index]
    for index, row in enumerate(values['capital_loss_rows']):
        for field_index, field in enumerate(('Caption', 'Rounding')):
            yield 'Capital gains', ('capital_loss_rows', index, field_index), f'Losses row {index + 1} · {field}', row[field_index]
    if values['capital_adjustment'] is not None:
        for index, field in enumerate(('Page', 'Caption', 'Rounding')):
            yield 'Capital gains', ('capital_adjustment', index), f'Rate adjustment · {field}', values['capital_adjustment'][index]
    capital = values['sa108']
    for key in ('disposal_value_filing_threshold', 'annual_exempt_amount_individual', 'annual_exempt_amount_most_trustees',
                'fig_regime_available', 'rate_change_review_from', 'rate_change_adjustment_box'):
        yield 'Capital gains', ('sa108', key), _label(key), capital[key]
    for index, value in enumerate(capital['brought_forward_loss_boxes']):
        yield 'Capital gains', ('sa108', 'brought_forward_loss_boxes', index), f'Brought-forward losses box {index + 1}', value
    for index, section in enumerate(capital['sections']):
        for key, value in section.items():
            if key != 'category':
                yield _label(section['category']), ('sa108', 'sections', index, key), _label(key), value


def _editor(document):
    values = deepcopy(document['values'])
    reporting = document['component'] == 'reporting'
    if reporting:
        pages = values.get('capital_section_pages', {})
        values['capital_section_pages'] = {category: pages.get(category, '') for category in SA108_CATEGORIES}
        if values['entries'].get('foreign_lending') is None:
            values['entries']['foreign_lending'] = ['', '', 'down']
        ui.label('Leave the foreign securities-lending box and caption blank when the form has no verified destination.').classes('pilot-caption')
        if values['capital_adjustment'] is None:
            values['capital_adjustment'] = ['', '', 'down']
        codes = ui.textarea('HMRC country codes (one pair per line, such as GB=GBR)', value='\n'.join(
            f'{key}={value}' for key, value in sorted(values['country_codes'].items()))).classes('pilot-full')
    else:
        ui.label('Enter rates as decimal fractions. For example, 0.20 represents 20%.').classes('pilot-caption')
    groups = {}
    for group, path, label, value in _fields(values):
        groups.setdefault(group, []).append((path, label, value))
    controls = []
    for group, members in groups.items():
        with ui.expansion(group, value=not reporting).classes('pilot-full'):
            with ui.row().classes('items-start gap-3'):
                for path, label, value in members:
                    if isinstance(value, bool):
                        control = ui.checkbox(label, value=value)
                    elif label.endswith('Rounding'):
                        control = ui.select({'down': 'Down to whole pounds', 'up': 'Up to whole pounds'},
                                            value=value, label=label)
                    else:
                        control = ui.input(label, value='' if value is None else value)
                    control.classes('min-w-52').mark('policy-field-' + '-'.join(map(str, path)))
                    controls.append((path, control))
    with ui.expansion('Source and references').classes('pilot-full'):
        source = ui.input('Source label (optional)', value=document.get('source', '')).classes('pilot-full')
        refs = ui.textarea('References (optional, one per line)',
                           value='\n'.join(document.get('references', ()))).classes('pilot-full')

    def collect():
        updated = deepcopy(values)
        for path, control in controls:
            target = updated
            for part in path[:-1]:
                target = target[part]
            value = control.value
            target[path[-1]] = value.strip() if isinstance(value, str) else value
            if target[path[-1]] == '' and path[-1] in (
                    'cgt_change', 'rate_change_review_from', 'rate_change_adjustment_box', 'fig_claim_box'):
                target[path[-1]] = None
        if reporting:
            updated['capital_section_pages'] = {category: page for category, page in
                                                updated['capital_section_pages'].items() if page}
            if not updated['capital_section_pages'] and 'capital_section_pages' not in document['values']:
                del updated['capital_section_pages']
            if updated['pid_includes_reviewed_lending']:
                del updated['entries']['foreign_lending']
            elif updated['entries']['foreign_lending'][:2] == ['', '']:
                updated['entries']['foreign_lending'] = None
            if not updated['sa108']['rate_change_adjustment_box']:
                updated['capital_adjustment'] = None
            pairs = {}
            for line in codes.value.splitlines():
                if not line.strip():
                    continue
                key, separator, value = line.partition('=')
                key = key.strip()
                if not separator or not key or key in pairs:
                    raise ValueError('Enter each country code once, using the format GB=GBR.')
                pairs[key] = value.strip()
            updated['country_codes'] = pairs
        return dict(document, values=updated, source=source.value,
                    references=[line.strip() for line in refs.value.splitlines() if line.strip()])

    return collect


def _year_label(year):
    return f'{year}/{(year + 1) % 100:02d}'


def _selected_policy(folder, store, year, component):
    try:
        return selected_definition(folder, store, year, component), ''
    except (OSError, ValueError) as error:
        return None, str(error)


def tax_year_policies(state, use_year, *, show_policy_management):
    folder = state.service.directory
    generation = state.generation
    year = state.year
    status_year = year
    component = 'reporting' if state.token == 'annual-reporting-policy' else 'liability'
    store = candidate = policies = None
    busy = False
    message = ''

    def load_snapshot(target):
        snapshot = read_store(folder)
        return snapshot, resolve_annual_policies(folder, target, store=snapshot)

    async def load():
        nonlocal store, policies, message
        target = status_year
        try:
            snapshot, resolved = await state.worker(load_snapshot, target)
        except (ValueError, OSError) as error:
            snapshot = resolved = None
            if target == status_year:
                message = str(error)
        if state.generation == generation and target == status_year:
            store, policies = snapshot, resolved
            summary.refresh()
            if show_policy_management:
                render.refresh()

    async def select_status_year(event):
        nonlocal status_year, policies, message
        if busy:
            return
        status_year = event.value
        policies, message = None, ''
        summary.refresh()
        await load()

    async def save(expected, action, *args, feedback, success):
        nonlocal store, candidate, busy, message
        if busy or state.generation != generation:
            return
        busy = True
        try:
            store = await state.worker(action, folder, expected, *args)
        except StaleRevision as error:
            message = str(error)
            candidate = None
            await load()
            return
        except (ValueError, OSError) as error:
            feedback.set_text(str(error))
            return
        finally:
            busy = False
        candidate = None
        message = success
        if state.generation == generation:
            await load()

    def choose(new_year, kind):
        nonlocal year, component, candidate, message
        if busy:
            return
        try:
            start = int(new_year) if str(new_year).isascii() and str(new_year).isdigit() else 0
        except ValueError:
            start = 0
        candidate = None
        if not 2008 <= start <= 9998:
            message = 'Enter a tax-year start from 2008 to 9998.'
        else:
            year, component = start, kind
            message = ''
        render.refresh()

    @ui.refreshable
    def summary():
        if policies is None:
            ui.label(message or 'Checking annual policies…').classes('pilot-caption')
            return
        for part, label in (('liability', 'Liability policy'), ('reporting', 'Reporting policy')):
            status = getattr(policies, part + '_status')
            with ui.row().classes('pilot-full items-center justify-between'):
                ui.label(label)
                ui.label(status.label).classes('pilot-strong').mark(f'policy-summary-{part}')
            if status.detail:
                ui.label(status.detail).classes('pilot-caption')
            if status.publication is not None:
                ui.label(f'Revision {status.revision} · {MODELS[part]} · {status.publication.review}').classes(
                    'pilot-caption').mark(f'policy-revision-{part}')
            if status.local_entry is not None:
                if show_policy_management:
                    recovery(part, status.local_entry)
                else:
                    ui.label('Use SonicPolicy to recover this legacy policy selection.').classes('pilot-caption')
        if policies.liability is not None:
            values = policies.liability.values
            with ui.expansion('Rates and allowances').classes('pilot-full'):
                rows_table([{'Item': name, 'Value': value} for name, value in (
                    ('Personal Allowance', f'£{values.personal_allowance:,.0f}'),
                    ('Income Tax rates', ' / '.join(f'{rate:.2%}' for rate in values.income_rates)),
                    ('Dividend allowance', f'£{values.dividend_allowance:,.0f}'),
                    ('Dividend tax rates', ' / '.join(f'{rate:.2%}' for rate in values.dividend_rates)),
                    ('CGT annual exempt amount', f'£{values.annual_exemption:,.0f}'),
                )]).mark('policy-reviewed-rates')
        if message and not show_policy_management:
            ui.label(message).props('role=status').mark('policy-status')

    def recovery(part, entry):
        target, expected = status_year, store.version
        bundled = target in bundled_years(part)
        title = f'Restore reviewed {part} policy' if bundled else f'Stop using local {part} policy'
        success = 'Reviewed policy restored.' if bundled else 'Local policy deactivated.'
        with ui.dialog() as dialog, ui.card():
            ui.label(f'{title} for {_year_label(target)}?').classes('pilot-strong')
            ui.label('The current local policy will be kept as the previous selection.').classes('pilot-caption')
            feedback = ui.label().classes('pilot-error').props('role=alert')

            async def confirm():
                await save(expected, restore_reviewed, target, part, entry, feedback=feedback, success=success)
                if message == success:
                    dialog.close()

            with ui.row():
                button('Cancel', dialog.close)
                button('Confirm', confirm, primary=True).mark(f'policy-confirm-{part}')
        button(title, dialog.open).mark(f'policy-recover-{part}')

    @ui.refreshable
    def render():
        nonlocal candidate
        if message:
            ui.label(message).classes('pilot-notice').props('role=status').mark('policy-status')
        if store is None:
            if not message:
                ui.label('Loading tax-year policies…')
            return
        expected, target, kind = store.version, year, component
        years = {target, state.year, *(start for part in COMPONENTS for start in bundled_years(part))}
        years.update(int(key.rsplit('-', 1)[1]) for key in store.selections
                     if re.fullmatch(r'(?:liability|reporting)-[0-9]{4}', key))
        with ui.row().classes('items-center gap-3'):
            ui.select({start: _year_label(start) for start in sorted(years, reverse=True)},
                      label='Tax year', value=target, new_value_mode='add-unique',
                      on_change=lambda event: choose(event.value, kind)).mark('policy-year')
            button('Use this year in Results & Review', partial(use_year, target)).mark('policy-use-year')
        documents = {}
        overview = []
        for part in COMPONENTS:
            document, error = _selected_policy(folder, store, target, part)
            status = error or ('Installed' if document is not None else 'Missing')
            documents[part] = document
            overview.append({'Policy': NAMES[part], 'Status': status, 'Source': (document or {}).get('source', '')})
        rows_table(overview).mark('policy-overview')
        ui.select(NAMES, value=kind, label='Policy',
                  on_change=lambda event: choose(target, event.value)).mark('policy-component')
        document = documents[kind]

        with ui.expansion('Import policy').classes('pilot-full'):
            async def upload(event):
                nonlocal candidate
                if busy or state.generation != generation or (target, kind) != (year, component):
                    return
                try:
                    selected, _, _ = await state.worker(parse_definition, await event.file.read(), target, kind)
                except (ValueError, OSError) as error:
                    feedback.set_text(str(error))
                    return
                if state.generation == generation and (target, kind) == (year, component):
                    candidate = ('import', selected)
                    render.refresh()

            ui.upload(label='Choose policy JSON', auto_upload=True, on_upload=upload,
                      max_file_size=MAX_UPLOAD_BYTES).props('accept=.json').classes('pilot-full').mark('policy-import')
        feedback = ui.label().classes('pilot-error').props('role=alert').mark('policy-error')

        prior_year, template = None, None
        for earlier in sorted((start for start in years if start < target), reverse=True):
            try:
                template = selected_definition(folder, store, earlier, kind)
            except (OSError, ValueError):
                continue
            if template is not None:
                prior_year = earlier
                break

        def open_editor(mode, value):
            nonlocal candidate
            if not busy:
                candidate = (mode, value)
                render.refresh()

        async def download():
            try:
                payload, name = await state.worker(export_definition, document)
            except (ValueError, OSError) as error:
                feedback.set_text(str(error))
                return
            if state.generation == generation:
                ui.download(payload, name, 'application/json')

        with ui.row().classes('items-center gap-2'):
            if template is not None:
                button('Copy previous-year policy',
                       lambda: open_editor('copy', copy_policy(template, target))).mark('policy-copy')
            if document is not None:
                button('View / edit', lambda: open_editor('edit', document)).mark('policy-edit')
                button('Export policy', download).mark('policy-export')
            if store.can_restore(target, kind):
                button('Restore previous policy', partial(save, expected, restore_previous, target, kind,
                    feedback=feedback, success='Previous policy restored.')).mark('policy-restore')

        if candidate is not None:
            mode, edited = candidate
            with ui.column().classes('pilot-full'):
                ui.label(f'{NAMES[kind]} for {_year_label(target)}').classes('pilot-strong')
                if kind == 'reporting':
                    edition = sa108_edition(target)
                    ui.label(edition['form_name']).classes('pilot-caption')
                if mode == 'import':
                    if document is not None:
                        ui.label('This will replace the installed policy for this year and component.').classes('pilot-caption')
                    if edited.get('source'):
                        ui.label(edited['source']).classes('pilot-caption')
                    button('Apply policy', partial(save, expected, apply_policy, target, kind, edited,
                        feedback=feedback, success='Policy installed.')).mark('policy-apply')
                else:
                    if mode == 'copy':
                        ui.label(f'Copied from {_year_label(prior_year)}. Check the values and mappings for this year.').classes('pilot-caption')
                    collect = _editor(edited)

                    async def save_edit():
                        try:
                            updated = collect()
                        except ValueError as error:
                            feedback.set_text(str(error))
                            return
                        await save(expected, apply_policy, target, kind, updated,
                                   feedback=feedback, success='Policy saved and applied.')

                    button('Save and apply', save_edit).mark('policy-save')
                button('Cancel', cancel).mark('policy-cancel')

    def cancel():
        nonlocal candidate
        candidate = None
        render.refresh()

    with ui.column().classes('pilot-panel pilot-editor').style('gap: 8px'):
        ui.label('Tax-year policies').classes('pilot-strong')
        ui.select({start: _year_label(start) for start in sorted({year, *catalogue_years()}, reverse=True)},
                  label='Policy status year', value=year, on_change=select_status_year).mark('policy-status-year')
        with ui.element('div').classes('pilot-full').props('aria-live=polite'):
            summary()
        if show_policy_management:
            ui.separator().classes('pilot-full')
            with ui.expansion('Manage policies', value=state.token in ('annual-policies', 'annual-reporting-policy')).classes(
                    'pilot-full').mark('annual-policy-settings'):
                render()
        ui.timer(0, load, once=True)
