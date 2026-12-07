# Copyright (C) 2026 TheBlueSonic-Coder
# SPDX-License-Identifier: GPL-3.0-only

"""Saved calculation settings and investor-store reset controls."""
from functools import partial

from nicegui import ui

from application_export import save_treaty_setting
from investor_reset import CLEAR_INVESTMENTS, RESET_ALL
from investor_setup import save_fund_assumptions
from nicegui_annual_policies import tax_year_policies
from nicegui_export import credit_rule_form
from sonictax_components import button


def _reset_controls(store, reset_store, *, expanded, show_policy_management):
    retained_references = ('Both options keep installed annual liability and Self Assessment reporting policies, '
                           'their active selections, HMRC reference data and bundled defaults.')

    async def confirm(mode, dialog):
        dialog.close()
        await reset_store(mode)

    with ui.expansion('Reset SonicTax', value=expanded).classes('pilot-panel pilot-full').mark('reset-sonictax'):
        for mode, label, description in (
            (CLEAR_INVESTMENTS, 'Clear imported investment data',
             'Removes imported statements and transactions, calculated results and reviews tied to the evidence. '
             'Keeps personal tax information, independent investor facts and general treaty settings.'),
            (RESET_ALL, 'Reset all investor data',
             'Removes imported investment data, calculated results, reviews, personal tax information, investor facts and saved treaty settings.'),
        ):
            with ui.column().classes('pilot-full').style('gap: 6px'):
                ui.label(label).classes('pilot-strong')
                ui.label(description).classes('pilot-caption')
                with ui.dialog() as dialog, ui.card().classes('pilot-panel pilot-editor').style('max-width: min(34rem, 90vw)'):
                    ui.label(label).classes('pilot-heading').props('role=heading aria-level=2')
                    ui.label(description)
                    ui.label(retained_references)
                    ui.label('SonicTax will verify a private backup before resetting this investor store.')
                    ui.label(store).classes('pilot-caption').style('overflow-wrap: anywhere')
                    with ui.row():
                        button('Cancel', dialog.close)
                        button('Confirm ' + label.lower(), partial(confirm, mode, dialog)).mark('confirm-reset-' + mode)
                button(label, dialog.open).mark('open-reset-' + mode)
        ui.label(retained_references).classes('pilot-caption')
        external_files_note = 'External statement files, downloaded reports and existing backups are kept.'
        if show_policy_management:
            external_files_note = ('Use Tax-year policies → Manage policies to change or restore an annual policy. '
                                   + external_files_note)
        ui.label(external_files_note).classes('pilot-caption')


def settings_view(state, submit, navigate, use_year, reset_store, *, show_policy_management):
    model = state.app_settings
    if model is None:
        return
    tax_year_policies(state, use_year, show_policy_management=show_policy_management)
    with ui.column().classes('pilot-panel pilot-editor').mark('automatic-fund-policies'):
        ui.label('Automatic fund treatments').classes('pilot-strong')
        ui.label('SonicTax labels eligible automatic treatments as assumptions. Saved fund decisions take precedence.')
        sales = ui.checkbox('Assume non-reporting treatment for eligible offshore ETF disposals',
                            value='sales' not in model.etf_opt_outs).mark('automatic-etf-sales')
        payments = ui.checkbox('Assume dividend treatment for eligible fund payments',
                               value='payments' not in model.etf_opt_outs).mark('automatic-etf-payments')

        async def save_assumptions():
            await submit(save_fund_assumptions, model, sales.value, payments.value)

        button('Save fund treatments', save_assumptions, disabled=not model.profile_saved).mark('save-fund-assumptions')
    treaty_focus = state.token[1:] if isinstance(state.token, tuple) and state.token[0] == 'treaty-override' else ()
    with ui.expansion('Advanced settings', value=bool(treaty_focus)).classes('pilot-panel pilot-full').mark('advanced-treaty-settings'):
        if not model.profile_saved:
            ui.label('Save investor information before managing treaty rules.')
            button('Open Investor Information', partial(navigate, 'investor'))
        else:
            save_rule = partial(submit, save_treaty_setting, model)
            country, payment = treaty_focus or ('', 'portfolio_dividend')
            with ui.expansion('Treaty limit override', value=bool(treaty_focus)).classes('pilot-full').mark('ftcr-treaty-override'):
                credit_rule_form(model.treaty_settings, state.year, save_rule, country=country, payment=payment)
            if model.treaty_settings.get('treaty_context'):
                with ui.expansion('Manage saved treaty eligibility').classes('pilot-full').mark('manage-treaty-eligibility'):
                    credit_rule_form(model.treaty_settings, state.year, save_rule, condition=True, existing_only=True)
    _reset_controls(model.revision.store, partial(reset_store, model.revision), expanded=state.token == 'reset-sonictax',
                    show_policy_management=show_policy_management)
