# Copyright (C) 2026 TheBlueSonic-Coder
# SPDX-License-Identifier: GPL-3.0-only

"""Local annual tax reporting and investment downloads."""
import json
from datetime import date, timedelta
from decimal import Decimal
from functools import partial

from nicegui import ui
import foreign_income_presentation as foreign

from fund_notices import review_wording
from application_export import (DOWNLOADS, reopen_credit_group, save_credit_groups,
                                save_credit_rule, save_dividend_country, save_personal_form, save_tax_basis)
from partial_tax_summary import can_download_figures, current_exclusions, exclusion_labels, investment_figures
from cgt_db.income_reporting import FOREIGN_WITHHOLDING
from cgt_db.treaty_defaults import COUNTRIES
from cgt_matching.application_income import _group
from cgt_matching.sa108_reporting import LISTED_SHARES, OTHER_ASSETS, UNLISTED_SHARES
from nicegui_investor_setup import input_text, rows_table
from results_review import review_issues
from review_notes import editable_note
from sonictax_components import button
from income_review import PAYMENT_LABELS, ftcr_question_reason, reporting_questions
from personal_tax_inputs import (ARISING_BASIS_NOTE, BASIS, BASES, NIL_CONFIRMATION, REGIONS,
                                 EARNINGS_LABEL, GROSS, RESIDENCE_BASES, SUPERSEDED_INCOME,
                                 TAX_BASIS_REVIEW_NOTE, UK_INTEREST_TAX_HELP, VISIBLE_FIELDS,
                                 amounts_equal, pension_form_requirements)
from cgt_db.annual_liability import outside_uk_interest
from cgt_db.pension_relief import (ANNUAL_ALLOWANCE_NOTE, PENSION_AMOUNT, PENSION_CONFIRMED,
                                  PENSION_SCOPE, RELEVANT_EARNINGS)
from application_presenter import CATEGORIES, exact_sum, money, plain, tax_year_label
from return_reporting import (GIFT_AID_NOTE, capital_return_sections, ftcr_filing_instruction,
                              ftcr_ordering_notes, gift_aid_rows, pension_relief_rows)
from section_104_pdf import year_end_option_replay, year_end_share_audit


def tax_basis_form(state, submit):
    model = state.export_model
    generation = state.generation
    basis, selected = state.export_drafts.get(save_tax_basis, (model.tax_basis, model.tax_basis_needs_review))
    original = basis.value == RESIDENCE_BASES[1]
    year = tax_year_label(basis.year)
    with ui.column().classes('pilot-panel pilot-full pilot-result').mark('export-tax-basis'):
        ui.label(f'Tax basis for {year} · UK arising basis').classes('pilot-strong')
        ui.label(ARISING_BASIS_NOTE).classes('pilot-caption')
        if model.tax_basis_needs_review:
            ui.label(TAX_BASIS_REVIEW_NOTE).classes('pilot-warning').mark('export-basis-draft')
        if basis.error:
            return
        if basis.raw != model.personal_raw:
            ui.label('Saved personal information changed in another tab. Reload before saving the tax basis.').classes('pilot-warning')
        with ui.row().classes('items-center'):
            needs_review = ui.checkbox('My tax treatment differs or I’m unsure', value=selected).mark(
                'export-basis-review')

            def remember(event):
                if generation != state.generation:
                    return
                if event.value == original:
                    state.export_drafts.pop(save_tax_basis, None)
                else:
                    state.export_drafts[save_tax_basis] = basis, event.value

            needs_review.on_value_change(remember)

            async def save():
                if needs_review.value != original:
                    await submit(save_tax_basis, basis, RESIDENCE_BASES[1] if needs_review.value else '')

            button('Save tax basis preference', save).bind_enabled_from(
                needs_review, 'value', lambda value: value != original).mark('export-basis-save')


def personal_inputs(state, submit):
    model = state.export_model
    generation = state.generation
    draft = state.export_drafts.get(save_personal_form)
    original, edits, nil_selected = draft or (model, {}, False)
    values = dict(original.display, **edits)
    earnings_edited = RELEVANT_EARNINGS in edits
    confirmed_payment = (values[PENSION_AMOUNT], values[BASIS]) if edits.get(PENSION_CONFIRMED) == 'yes' else None
    original_confirmation = edits.get(PENSION_CONFIRMED) != '' and original.display[PENSION_CONFIRMED] == 'yes'
    updating_confirmation = False
    expanded = state.export_personal_expanded.get(
        model.year, draft is not None or not model.has_saved_personal_inputs or bool(model.personal_error))

    def remember_expansion(event):
        state.export_personal_expanded[model.year] = event.value

    with ui.expansion('Personal tax information', value=expanded, on_value_change=remember_expansion).classes(
            'pilot-panel pilot-full').mark('annual-personal-information'):
        if original.personal_error:
            ui.label('Saved personal information is unavailable. ' + original.personal_error).classes('pilot-warning')
            return
        if original.personal_raw != model.personal_raw:
            message = 'Saved personal information changed in another tab. Reload to review it before saving.'
            ui.label(message).classes('pilot-warning').mark('export-personal-stale')
        ui.label('Include taxable pension income received in gross taxable income. '
                 f'Gross income excludes gains, dividends, savings interest and imported broker income. {UK_INTEREST_TAX_HELP}')
        with ui.element('div').classes('pilot-result-grid'):
            fields = {name: input_text(label, values[name], 'personal-' + name)
                      for name, label in VISIBLE_FIELDS}
            fields['paye_tax_deducted_gbp'].tooltip(UK_INTEREST_TAX_HELP)
        previous_interest, _, _ = outside_uk_interest(original.personal)
        if previous_interest is not None:
            ui.label(f'Previously saved UK interest: {money(previous_interest)}. Enter the taxed and untaxed amounts '
                     'to replace it, using 0 where appropriate. If the old Tax deducted amount includes tax on this '
                     'interest, remove that part when entering taxed interest.').classes('pilot-warning').mark('legacy-uk-interest')
        with ui.column().style('width: 25rem; max-width: 100%'):
            for name, label, options, marker in (
                (BASIS, 'Pension contribution basis', BASES, 'personal-basis'),
                ('taxpayer_region', 'UK tax region', REGIONS, 'personal-region'),
            ):
                fields[name] = ui.select(list(options), value=values[name] or None,
                                         label=label, clearable=True).props('outlined dense stack-label').classes(
                                             'pilot-full').mark(marker)
            ui.label('Annual tax liability is unavailable for Scotland because Scottish Income Tax is unsupported.').classes(
                'pilot-warning').mark('scotland-liability-limitation').bind_visibility_from(
                    fields['taxpayer_region'], 'value', lambda region: region == 'Scotland')
        with ui.column().classes('pilot-full').mark('pension-eligibility') as pension_details:
            ui.label(PENSION_SCOPE).classes('pilot-caption')
            eligibility = ui.checkbox('I confirm these relief-at-source payments meet these conditions',
                                      value=values[PENSION_CONFIRMED] == 'yes').mark('personal-pension-eligible')
            legacy_note = ui.label().classes('pilot-caption')
            supersede = ui.checkbox('The saved income breakdown no longer applies',
                                   value=values[SUPERSEDED_INCOME] == 'yes').mark('personal-pension-replace-legacy')
            earnings = input_text(EARNINGS_LABEL, values[RELEVANT_EARNINGS], 'personal-' + RELEVANT_EARNINGS)
            earnings.tooltip('Use qualifying UK earnings for the tax year. Exclude pension income, dividends and savings interest.')
            earnings_review = ui.label('Re-enter the relevant earnings to confirm the amount still applies to the revised income.').classes('pilot-caption')
            ui.label(ANNUAL_ALLOWANCE_NOTE).classes('pilot-caption')
        ui.label('Enter GBP amounts. A blank is unanswered. Enter 0 to replace an earlier amount with nil.')
        ui.label('For losses from earlier years, enter the unused balance available for this year after accounting for '
                 'any losses used outside SonicTax. Current-year investment losses are included automatically.')
        confirm_nil = ui.checkbox(NIL_CONFIRMATION, value=nil_selected).mark('personal-confirm-nil')

        def current_fields():
            current = {name: (field.value or '').strip() for name, field in fields.items()}
            current[SUPERSEDED_INCOME] = 'yes' if supersede.value else ''
            current[RELEVANT_EARNINGS] = (earnings.value or '').strip()
            return current

        def current_payment():
            amount = (fields[PENSION_AMOUNT].value or '').strip()
            if not amount and confirm_nil.value:
                amount = original.display[PENSION_AMOUNT] or '0'
            return amount, fields[BASIS].value or ''

        def matches_payment(payment):
            if payment is None:
                return False
            amount, basis = current_payment()
            return basis == payment[1] and amounts_equal(amount, payment[0])

        def changes():
            current = current_fields()
            changed = {name: value for name, value in current.items() if value != original.display[name]}
            if earnings_edited:
                changed[RELEVANT_EARNINGS] = current[RELEVANT_EARNINGS]
            if matches_payment(confirmed_payment):
                changed[PENSION_CONFIRMED] = 'yes'
            elif not original_confirmation and original.display[PENSION_CONFIRMED] == 'yes':
                changed[PENSION_CONFIRMED] = ''
            return changed

        def refresh_pension():
            nonlocal updating_confirmation
            draft_values = dict(values, **current_fields())
            saved_payment = (original.display[PENSION_AMOUNT], original.display[BASIS])
            confirmed = matches_payment(confirmed_payment) or (original_confirmation and matches_payment(saved_payment))
            updating_confirmation = True
            eligibility.value = confirmed
            updating_confirmation = False
            resolved = model.annual_policies.liability if model.annual_policies else None
            policy = resolved.values if resolved else None
            contribution, needs_earnings, legacy = pension_form_requirements(draft_values, policy)
            if not original.display[SUPERSEDED_INCOME] and supersede.value:
                _, _, legacy = pension_form_requirements(dict(draft_values, **{SUPERSEDED_INCOME: ''}), policy)
            pension_details.set_visibility(contribution)
            earnings.set_visibility(needs_earnings)
            gross = draft_values[GROSS]
            if not gross and confirm_nil.value:
                gross = original.display[GROSS] or '0'
            earnings_review.set_visibility(needs_earnings and bool(original.display[RELEVANT_EARNINGS]) and
                                           not earnings_edited and not amounts_equal(gross, original.display[GROSS]))
            supersede.set_visibility(legacy is not None)
            legacy_note.set_visibility(legacy is not None and not supersede.value)
            legacy_note.set_text(f'Saved employment earnings used for this check: {money(legacy)}.' if legacy is not None else '')

        def remember(_event):
            if generation != state.generation:
                return
            refresh_pension()
            changed = changes()
            if changed or confirm_nil.value:
                state.export_drafts[save_personal_form] = original, changed, confirm_nil.value
            else:
                state.export_drafts.pop(save_personal_form, None)

        def pension_confirmation_changed(event):
            nonlocal confirmed_payment, original_confirmation
            if updating_confirmation:
                return
            confirmed_payment = current_payment() if event.value else None
            if not event.value:
                original_confirmation = False
            remember(event)

        def earnings_changed(event):
            nonlocal earnings_edited
            earnings_edited = True
            remember(event)

        for field in fields.values():
            field.on_value_change(remember)
        earnings.on_value_change(earnings_changed)
        eligibility.on_value_change(pension_confirmation_changed)
        for field in (supersede, confirm_nil):
            field.on_value_change(remember)
        refresh_pension()

        async def save():
            await submit(save_personal_form, original, changes(), confirm_nil.value)

        button('Save personal information', save, primary=True).mark('personal-save')


def _liability_reason(model):
    reason = model.liability_error
    if reason.startswith('Choose a supported tax region'):
        return ('SonicTax does not calculate Scottish Income Tax.' if model.personal.get('taxpayer_region') == 'Scotland'
                else 'Choose your UK tax region in Personal tax information.')
    return model.report.get('liability_unavailable') or reason


def _liability_action(model, navigate):
    if model.annual_policies and model.annual_policies.liability is None:
        button('Open tax-year policies', partial(navigate, 'settings', 'annual-policies'))
        return
    reason = _liability_reason(model)
    if model.report.get('pension_relief_unavailable') or reason.startswith((
            'Save personal information', 'Complete each personal amount', 'Choose your UK tax region')):
        button('Open Personal tax information', partial(navigate, 'export', 'personal-tax'))
    elif reason.startswith('Confirm UK residence'):
        button('Open Investor Information', partial(navigate, 'investor'))
    elif 'statement' in reason.lower() or 'cash coverage' in reason.lower():
        button('Open Import for statements', partial(navigate, 'import'))
    elif model.result is None or any(word in reason for word in ('incomplete', 'excluded holdings')):
        button('Open Results & Review requirements', partial(navigate, 'results', 'requirements'))


def _credit_warning(model, navigate, message, marker=None, *, show_action=True):
    with ui.column().classes('pilot-warning pilot-full'):
        primary = model.credit_questions[0] if model.liability is not None and model.credit_questions else None
        label = ui.label(ftcr_question_reason(primary) if primary else _liability_reason(model) or message)
        if marker:
            label.mark(marker)
        if primary:
            _affected_withholding(primary)
            if len(model.credit_questions) > 1:
                ui.label(f'{len(model.credit_questions) - 1} other foreign tax credit questions are open.')
            if show_action and (marker != 'ftcr-status' or primary['code'] != 'ftcr_conditions'):
                view, token = ftcr_question_target(primary) if len(model.credit_questions) == 1 else ('export', 'credit')
                button('Resolve foreign tax credit', partial(navigate, view, token)).mark(
                    'resolve-annual-ftcr' if marker == 'annual-ftcr-blocker' else 'resolve-ftcr')
        else:
            _liability_action(model, navigate)


def liability_view(model, navigate):
    with ui.expansion('Tax calculation and breakdown', value=True).classes('pilot-panel pilot-full'):
        view = model.liability
        if view is None:
            ui.label(_liability_reason(model)).mark('annual-liability-unavailable')
            _liability_action(model, navigate)
            return
        if model.annual_policies and model.annual_policies.liability_status.detail:
            ui.label(model.annual_policies.liability_status.detail).classes('pilot-warning').mark('liability-policy-qualification')
        tax, capital = view['income_tax'], view['capital_gains_tax']
        metrics = (
            ('Income Tax', view['income_tax_before_ftcr_gbp']),
            ('Capital Gains Tax', capital['cgt_gbp']),
        )
        charge = view.get('gift_aid', {}).get('additional_charge_gbp')
        if charge:
            metrics += (('Additional Gift Aid tax charge', charge),)
        metrics += (('Total tax before credits', view['total_before_ftcr_gbp']),)
        if model.tax_basis_needs_review:
            ui.label('Draft UK tax estimate before foreign tax credit').classes('pilot-strong')
        else:
            metrics += (
                ('Foreign Tax Credit Relief', view['ftcr_gbp']),
                ('Tax after foreign tax credit', view['total_liability_gbp']),
                ('Estimated balance after deductions', view['balance_after_supported_deductions_gbp']),
            )
        with ui.element('div').classes('pilot-result-grid').mark('annual-liability'):
            for label, value in metrics:
                with ui.column().classes('pilot-metric'):
                    ui.label(label)
                    ui.label(money(value)).classes('pilot-value')
        if view['credit_limitation']:
            _credit_warning(model, navigate, view['credit_limitation'], 'annual-ftcr-blocker')
        pension = pension_relief_rows(view)
        if pension:
            with ui.expansion('Pension relief at source', value=True).classes('pilot-full'):
                rows_table([{'Figure': label, 'Amount (GBP)': money(value)} for label, value in pension]
                           ).props('wrap-cells').mark('annual-pension-breakdown')
                ui.label(ANNUAL_ALLOWANCE_NOTE).classes('pilot-caption')
        gift = gift_aid_rows(view)
        if gift:
            with ui.expansion('Gift Aid', value=True).classes('pilot-full'):
                ui.label(GIFT_AID_NOTE).classes('pilot-caption')
                rows_table([{'Figure': label, 'Amount (GBP)': money(value)} for label, value in gift]
                           ).props('wrap-cells').mark('annual-gift-aid-breakdown')
        with ui.expansion('Allowances, losses & deductions', value=True).classes('pilot-full').mark(
                'annual-liability-allowances'):
            rows_table([{'Figure': label, 'Amount (GBP)': money(value)} for label, value in (
                ('Total income', tax['total_income']), ('Personal Allowance used', tax['personal_allowance_used']),
                ('Income tax relief from pension and Gift Aid', view['income_tax_relief_gbp']),
                ('Net gains before losses and exemption', capital['net_gains_gbp']),
                ('Current-year losses used', capital['current_year_losses_used_gbp']),
                ('Earlier losses used', capital['brought_forward_losses_used_gbp']),
                ('Unused current-year capital losses', capital['unused_losses_gbp']),
                ('Total capital losses available to carry forward', exact_sum((capital['unused_losses_gbp'],
                    capital['brought_forward_losses_remaining_gbp']))),
                ('Annual Exempt Amount used', capital['annual_exemption_used_gbp']),
                ('Tax deducted outside imports', view['paye_gbp']),
                ('Tax deducted from UK interest', view.get('uk_interest_tax_deducted_gbp', 0)),
                ('Imported UK property income tax', view['uk_pid_tax_deducted_gbp']),
            )]).props('wrap-cells').mark('annual-liability-breakdown')
            for qualification in view['qualifications']:
                ui.label(qualification).style('overflow-wrap: anywhere')
        with ui.expansion('Calculation evidence & audit trail').classes('pilot-full').mark('annual-liability-evidence'):
            audit = ui.code(json.dumps(plain(view), indent=2), language='json').classes('pilot-full').mark(
                'annual-liability-audit')
            audit.markdown.style('max-height: min(28rem, 60vh); overflow: auto').props(
                'tabindex="0" role="region" aria-label="Calculation evidence and audit trail"')


def _new_treaty_dates(year, rules, payment_dates):
    start, end = date(year, 4, 6), date(year + 1, 4, 5)
    periods = [(date.fromisoformat(row['effective_from']), date.fromisoformat(row['effective_to'])
                if row['effective_to'] else date.max) for row in rules]
    day = next((day for day in sorted(payment_dates) if start <= day <= end
                and not any(left <= day <= right for left, right in periods)), start)
    one_day = timedelta(days=1)
    start = max((right + one_day for _, right in periods if start <= right < day), default=start)
    next_start = min((left for left, _ in periods if day < left), default=None)
    return str(start), str(min(end, next_start - one_day)) if next_start else ''


def credit_rule_form(settings, year, save_rule, *, condition=False, country='', payment='portfolio_dividend',
                     existing_only=False, saved_basis='', payment_dates=()):
    kind = 'treaty_context' if condition else 'treaty_overrides'
    rules = settings.get(kind, [])
    options = {} if existing_only else {0: 'New dated confirmation' if condition else 'New dated rule'}
    options.update({n: f'{row.get("country_name") or "Treaty eligibility"} · {row["effective_from"]} to '
                    f'{row["effective_to"] or "ongoing"}' for n, row in enumerate(rules, 1)})
    selected = (ui.select(options, value=next(iter(options)), label='Confirmation to edit' if condition else 'Rule to save',
                          on_change=lambda: fields.refresh()).props('outlined dense') if rules or not condition else None)

    @ui.refreshable
    def fields():
        old = rules[selected.value - 1] if selected and selected.value else None
        start_value, end_value = str(date(year, 4, 6)), ''
        if old:
            start_value, end_value = old['effective_from'], old['effective_to'] or ''
        elif condition:
            start_value, end_value = _new_treaty_dates(year, rules, payment_dates)
        if condition:
            if saved_basis:
                ui.label(f'Saved tax basis for {tax_year_label(year)} · {saved_basis}').classes('pilot-caption')
            ui.label('Confirm that you were UK resident for treaty purposes and held the investments personally as the beneficial owner.')
            ui.label('The payments must be from portfolio investments, with no more than a 10% interest in any pooled investment vehicle. '
                     'Confirm that no connected overseas permanent establishment, conduit or treaty-shopping arrangement, '
                     'special exemption or contrary treaty condition applied.')
            ui.label('For any dates outside the saved tax year, confirm that the income was fully taxable as it arose.'
                     if saved_basis == RESIDENCE_BASES[0]
                     else 'Confirm that the income was fully taxable as it arose for the dates covered.')
        with ui.element('div').classes('pilot-treaty-form'):
            if not condition:
                code = input_text('Two-letter country code', old['country'] if old else country, 'credit-treaty-country')
                name = input_text('Country name', old['country_name'] if old else COUNTRIES.get(country, ''))
                payment_type = ui.select(PAYMENT_LABELS, value=old['payment_type'] if old else payment,
                                         label='Payment type').props('outlined dense')
                rate = input_text('Withholding limit (%)', str(Decimal(old['rate']).scaleb(2)) if old else '')
            start = input_text('Effective from (YYYY-MM-DD)', start_value, 'credit-rule-start')
            end = input_text('Effective through (blank for ongoing)', end_value, 'credit-rule-end')
        if condition and not old and end_value:
            ui.label('This suggested period ends before the next saved confirmation. Check that the facts apply '
                     'throughout these dates before saving.').classes('pilot-caption')
        evidence = input_text('Supporting note (optional)', editable_note(old['evidence']) if old else '')
        approved = ui.checkbox('I confirm these treaty eligibility facts for the dates shown' if condition else
                               'I confirm this rule applies for the dates shown').mark('credit-rule-confirm')

        async def save():
            record = dict(effective_from=start.value.strip(), effective_to=end.value.strip() or None,
                          evidence=evidence.value.strip())
            if not condition:
                record.update(country=code.value.strip().upper(), country_name=name.value.strip(),
                              payment_type=payment_type.value, rate=rate.value.strip())
            await save_rule(kind, record, old, approved.value)

        label = 'Save treaty eligibility' if condition else 'Save treaty limit override'
        save_button = button(label, save, primary=condition).mark('credit-rule-save')
        if condition:
            save_button.bind_enabled_from(approved, 'value')
    fields()


def _credit_group_form(model, submit, question, members, income):
    groups = list(dict.fromkeys(_group(e) for e in members))
    country = (question['scope'][0] if question['code'] == 'ftcr_pil' else
               next((row.country_code for row in income.ftcr_items
                     if question['refs'].intersection(row.distribution_sources)), '') or
               next((row.country_code for row in income.source_facts
                     if row.source in question['refs'] and row.country_code), ''))
    labels = {i: ' · '.join((group[0], group[1], group[2], group[3])) for i, group in enumerate(groups)}
    chosen = ui.select(labels, value=[], label='Action groups reviewed', multiple=True).props('outlined dense')
    status = ui.select({'qualifying_candidate': 'Qualifying candidate', 'excluded': 'Excluded',
                        'pending_review': 'Needs review'}, label='Credit eligibility').props('outlined dense')
    reason = input_text('Supporting note (optional)')
    confirmed = ui.checkbox('I reviewed every entry in the selected groups and confirm their credit eligibility')

    async def save():
        await submit(save_credit_groups, model, question, {groups[i] for i in chosen.value},
                     country or '', status.value, reason.value, confirmed.value)

    button('Save source eligibility review', save).mark('credit-group-save')


def _reporting_questions(model, submit, focus):
    income = model.result.investment_income.result if model.result else None
    if income is None:
        return
    for question in reporting_questions(income, scope='income'):
        if question['code'] != 'income_country':
            continue
        with ui.expansion('Review dividend source country', value=bool(focus.intersection(question['refs']))).classes(
                'pilot-full').mark('dividend-source-country'):
            for message in sorted(question['messages']):
                ui.label(message)
            country = input_text('Two-letter source country code')
            evidence = input_text('Supporting note (optional)')
            confirm = ui.checkbox('I confirm the source country for this group')

            async def save(question=question, country=country, evidence=evidence, confirm=confirm):
                await submit(save_dividend_country, model, question, country.value.strip().upper(),
                             evidence.value, confirm.value)
            button('Save source country', save)


def _treaty_rules(model, submit, navigate, income):
    if income is None:
        ui.label('Treaty evidence awaits a current investment calculation.')
        return
    for fact in model.settings.get('treaty_context', ()):
        ui.label(f"Saved treaty facts · {fact['effective_from']} to {fact['effective_to'] or 'ongoing'} · "
                 f"{fact['evidence']}").style('overflow-wrap: anywhere')
    countries = {**COUNTRIES, **{row['country']: row['name'] for row in model.report['countries']},
                 **{row['country']: row['country_name'] for row in model.settings.get('treaty_overrides', ())}}
    limits = {}
    for use in model.report.get('treaty_policy_uses', ()):
        policy = use['policy']
        period = (f"{policy['effective_from']} to {policy.get('effective_to') or 'ongoing'}"
                  if policy.get('effective_from') else 'reviewed payment scope')
        scope = policy.get('payment_type', '').replace('_', ' ') or 'source-specific review'
        country = policy.get('country_name') or countries.get(policy['country'], policy['country'])
        limit = f"{country} · {scope} · {Decimal(policy['rate']).scaleb(2):f}% · {period}"
        limits[(limit, policy.get('evidence', ''))] = None
    for limit, evidence in limits:
        ui.label(f'{limit} · {evidence}' if evidence else limit).style('overflow-wrap: anywhere')
    with ui.column().classes('pilot-full'):
        button('Treaty limit override', partial(navigate, 'settings', ('treaty-override', '', 'portfolio_dividend')))
        if model.saved_eligibility:
            choices = {n: f'{r.account_id} · {r.action_id} · {r.conid} · {countries.get(r.country_code, r.country_code)}'
                       for n, r in enumerate(model.saved_eligibility)}
            selected = ui.select(choices, label='Saved eligibility decision').props('outlined dense')
            confirm = ui.checkbox('Reopen only the selected source group')

            async def reopen():
                if selected.value is not None:
                    await submit(reopen_credit_group, model, model.saved_eligibility[selected.value], confirm.value)

            button('Reopen saved eligibility for review', reopen)


def _affected_withholding(question):
    amount = question['withholding_gbp']
    text = (f'Net withholding affected · {money(amount)}' if amount is not None else
            'The amount of withholding affected is unverified in the available records.')
    ui.label(text).mark('ftcr-affected-withholding')


def ftcr_question_target(question):
    code = question['code']
    if code == 'ftcr_treaty':
        return 'settings', ('treaty-override', *question['scope'])
    if code == 'income_country':
        return 'export', ('income-country', tuple(sorted(question['refs'])))
    if code in ('withholding_attribution', 'income_correction_review', 'income_correction_or_attribution'):
        sources = sorted(question['withholding_sources'])
        if sources:
            return 'income', ('withholding', sources[0], code)
        return 'results', 'requirements'
    return 'export', ('credit', code, question['scope'])


def _ftcr_question_forms(model, submit, navigate, income, focus):
    if not model.credit_questions:
        return
    with ui.column().classes('pilot-full').mark('ftcr-resolution'):
        ui.label('Foreign tax credit requirements').classes('pilot-strong')
        for question in sorted(model.credit_questions, key=lambda item: item['code'] != 'ftcr_conditions'):
            code = question['code']
            view, token = ftcr_question_target(question)
            single_question = focus == 'credit' and len(model.credit_questions) == 1
            treaty_confirmation = code == 'ftcr_conditions'
            if treaty_confirmation:
                panel = ui.column().classes('pilot-panel pilot-full').mark('ftcr-treaty-confirmation')
            else:
                panel = ui.expansion(ftcr_question_reason(question), value=token == focus or single_question).classes('pilot-full')

            with panel:
                members = [event for event in income.ledger.events if event.source in question['refs']]
                if treaty_confirmation:
                    ui.label('Confirm treaty residence and beneficial ownership').classes('pilot-strong')
                    distributions = {ref for item in income.ftcr_items for ref in item.distribution_sources}
                    credit_rule_form(model.settings, model.year, partial(submit, save_credit_rule, model),
                                     condition=True, saved_basis=model.display['residence_basis'],
                                     payment_dates={event.event_date for event in members if event.source in distributions})
                elif code in ('ftcr_pil', 'ftcr_eligibility'):
                    _credit_group_form(model, submit, question, members, income)
                else:
                    label = ('Open treaty limit override' if code == 'ftcr_treaty' else
                             'Review dividend source country' if code == 'income_country' else 'Review withholding evidence')
                    button(label, partial(navigate, view, token)).mark('open-ftcr-requirement')
                with ui.expansion('Supporting broker evidence', value=False).classes('pilot-full').mark('ftcr-broker-evidence'):
                    _affected_withholding(question)
                    if members:
                        rows_table([{'Date': str(event.event_date), 'Investment': event.broker_symbol,
                                     'Account': event.account_id, 'Broker action': event.action_id, 'Type': event.broker_type,
                                     'Original amount': f'{event.amount} {event.currency}',
                                     'Source': f'{event.source.canonical_id}:{event.source.version_id}'}
                                    for event in members], pagination=10).mark('ftcr-broker-records')


def _withholding_evidence(model, income, historical):
    rows = {row['Source']: dict(row, **{'FX rate (GBP per unit)': 'Unavailable'})
            for row in historical['records']} if historical else {}
    if income is None:
        return list(rows.values())
    refs = {decision.source for decision in income.reporting_decisions if decision.category == FOREIGN_WITHHOLDING}
    for group in income.reconciliations:
        if refs.intersection(leg.source for leg in group.withholding):
            refs.update(leg.source for leg in group.distributions + group.withholding)
    for item in income.ftcr_items:
        refs.update(item.distribution_sources + item.withholding_sources)
    for question in model.credit_questions:
        refs.update(question['refs'])
    roles = {leg.source: leg for group in income.reconciliations for leg in group.withholding}
    conversions = {c.source: c for c in income.conversions}
    end = date(model.year + 1, 4, 5)
    for event in income.ledger.events:
        source = f'{event.source.canonical_id}:{event.source.version_id}'
        if event.source not in refs and source not in rows:
            continue
        conversion = conversions.get(event.source)
        leg = roles.get(event.source)
        paired = leg.paired_source if leg else None
        row = rows.setdefault(source, {
            'Source': source, 'Investment': event.broker_symbol, 'Account': event.account_id, 'Action': event.action_id,
            'Selected UK year': f'{model.year}/{str(model.year + 1)[-2:]}', 'Date': str(event.event_date),
            'Type': event.broker_type, 'Role': leg.role if leg else
                'unreconciled tax' if event.broker_type == 'Withholding Tax' else 'distribution',
            'Amount': str(event.amount), 'Currency': event.currency,
            'Exact GBP': str(conversion.exact_gbp) if conversion else 'Unavailable',
            'FX date': str(conversion.fx_rate_date or conversion.rate_month) if conversion else 'Unavailable',
            'FX evidence': conversion.rate_provenance if conversion else 'Unavailable',
            'Paired source': f'{paired.canonical_id}:{paired.version_id}' if paired else '',
            'Later correction': event.broker_type == 'Withholding Tax' and event.event_date > end,
        })
        row['FX rate (GBP per unit)'] = str(conversion.gbp_per_unit) if conversion else 'Unavailable'
    return list(rows.values())


def credit_view(model, submit, navigate, focus=None):
    category = model.result.investment_income if model.result else None
    income = category.result if category else None
    with ui.expansion('Foreign Tax Credit Relief', value=True).classes('pilot-panel pilot-full pilot-ftcr').mark('annual-ftcr'):
        historical = model.comparison
        credit = model.report['calculated_credit']
        breakdown = foreign.credit_breakdown(model.report, getattr(income, 'ftcr_items', ()))
        ordering_notes = ftcr_ordering_notes(model.report)
        with ui.element('div').classes('pilot-metrics pilot-ftcr-metrics').mark('ftcr-comparison'):
            for label, value in (
                ('Foreign tax withheld', money(model.report.get('actual_foreign_tax'))),
                ('Calculated FTCR claim', money(credit)),
            ):
                with ui.column().classes('pilot-metric'):
                    ui.label(label).classes('pilot-caption')
                    ui.label(value).classes('pilot-value')
        if ordering_notes:
            ui.label(ordering_notes[0]).classes('pilot-caption').mark('ftcr-ordering-status')
        if breakdown and breakdown[0][1] > credit:
            difference = money(exact_sum((breakdown[0][1], -credit)))
            ui.label(f'{difference} of withholding did not reduce UK tax. See Advanced FTCR details for the breakdown.').classes(
                'pilot-caption').mark('ftcr-credit-difference')
        dds_issues = tuple(q for q in category.requirements if q.code == 'treasury_bill_dds') if category and credit is None else ()
        if credit is None:
            if model.tax_basis_needs_review:
                ui.label('Review your UK tax basis before using a Foreign Tax Credit Relief claim.').classes(
                    'pilot-warning').mark('ftcr-status')
            else:
                _credit_warning(model, navigate, model.report['ftcr_unavailable_reason'], 'ftcr-status', show_action=not focus)
        candidates = getattr(income, 'treasury_bill_candidates', ())
        for issue in dds_issues:
            ref = next((bill.redemption for bill in candidates if bill.redemption in issue.source_refs), None)
            with ui.row().classes('items-center'):
                ui.label(issue.message)
                button('Review Treasury bill', partial(navigate, 'income', ('interest', ref, issue.code))).mark('ftcr-dds-review')

        if credit is None and income is not None:
            _ftcr_question_forms(model, submit, navigate, income, focus)
        with ui.expansion('Advanced FTCR details').classes('pilot-full').mark('ftcr-advanced'):
            for note in ordering_notes[1:]:
                ui.label(note).classes('pilot-caption')
            if breakdown:
                ui.label('How the credit was calculated').classes('pilot-strong')
                rows_table([{'Step': label, 'Reduction': '—' if reduction is None else money(reduction),
                             'Amount remaining': money(amount)} for label, amount, reduction in breakdown],
                           right_aligned=('Reduction', 'Amount remaining')).props('wrap-cells').mark('ftcr-credit-breakdown')
                ui.label('The credit for each payment is limited to the foreign tax after treaty limits or the UK tax on that payment, whichever is lower. '
                         'The table shows the differences between the displayed amounts. The calculation uses exact amounts.').classes('pilot-caption')
            if historical:
                with ui.expansion('Historical claim and withholding corrections').classes('pilot-full'):
                    ui.label('Previously recorded claim · ' + money(historical['saved_claim']))
                    ui.label('Change in calculated credit · ' + money(historical['difference']))
                    for reason in historical['dependencies']:
                        ui.label(reason)
            with ui.expansion('Withholding and FX evidence').classes('pilot-full').mark('ftcr-source-evidence'):
                records = _withholding_evidence(model, income, historical)
                if records:
                    rows_table(records).mark('ftcr-source-transactions')
                else:
                    ui.label('No withholding and exchange-rate evidence is available for this view.')
            if not (model.credit_questions or model.report['sa106'] and not model.report.get('scoped_partial')):
                return
            with ui.expansion('Treaty rules and overrides').classes('pilot-full').mark('ftcr-treaty-rules'):
                _treaty_rules(model, submit, navigate, income)


def _return_guidance(report, issues, errors):
    with ui.expansion('Qualifications & HMRC guidance').classes('pilot-full').mark('return-qualifications'):
        ui.label('Important qualifications').classes('pilot-strong').mark('return-important-heading')
        for note in dict.fromkeys([review_wording(issue)[2] for issue in issues] + errors + report['descriptions'] + report['notes']):
            if note not in report.get('fund_classification_notes', ()) and note != report.get('fund_savings_tax_review'):
                ui.label(note)

        if report['metadata']['references']:
            ui.label('Policy references').classes('pilot-strong')
            with ui.column().classes('pilot-full').mark('return-policy-references'):
                for reference in report['metadata']['references']:
                    ui.label(reference).classes('break-all')

        with ui.expansion('Exact calculation evidence').classes('pilot-full').mark('return-evidence'):
            evidence = {key: report[key] for key in ('sa100', 'sa106', 'sa108', 'box51', 'components',
                        'countries', 'foreign_interest', 'foreign_miscellaneous', 'treaty_policy_uses')}
            if 'treasury_bill_dds' in report:
                evidence['treasury_bill_dds'] = report['treasury_bill_dds']
            sources = [dict(message=issue.message, source_refs=issue.source_refs) for issue in issues if issue.source_refs]
            if sources:
                evidence['qualification_sources'] = sources
            ui.code(json.dumps(plain(evidence), indent=2), language='json').classes(
                'pilot-full pilot-return-audit').mark('return-audit')


def _return_box_table(rows, marker, missing):
    rows_table([{'Box': row['box'], 'Description': row['description'],
                 'GBP': 'Leave blank' if row.get('not_required') else
                 missing if row['amount'] is None else format(row['amount'], ',.0f')}
                for row in rows], right_aligned=('GBP',)).props('wrap-cells').classes('pilot-return-boxes').mark(marker)


def return_view(model, review_targets=None, open_review=None, navigate=None):
    report = model.report
    with ui.expansion('Self Assessment return figures', value=True).classes('pilot-panel pilot-full pilot-return-figures'):
        if report.get('tax_basis_needs_review') or not report.get('sa106'):
            if report.get('tax_basis_needs_review'):
                ui.label('Review your UK tax basis to see the Self Assessment return entries.').mark('return-basis-review')
            else:
                for note in report['notes']:
                    ui.label(note)
                if navigate and model.annual_policies and model.annual_policies.reporting is None:
                    button('Open tax-year policies', partial(navigate, 'settings', 'annual-reporting-policy'))
                elif navigate and model.result is not None:
                    button('Open Results & Review requirements', partial(navigate, 'results', 'requirements'))
            figures = investment_figures(model.result)
            if figures:
                ui.label('Calculated investment figures').classes('pilot-strong')
                rows_table([{'Category': label, 'GBP': money(amount),
                             'Status': 'Subtotal with review outstanding' if status == 'needs_review' else 'Calculated'}
                            for label, amount, status in figures], right_aligned=('GBP',)).mark('return-investment-figures')
            return
        if report.get('development_policy_draft'):
            ui.label('Development preview · Do not use these figures for filing.').classes('pilot-warning').mark('reporting-policy-draft')
        scope = 'available boxes only' if report.get('scoped_partial') else 'paper return figures'
        ui.label(f"{report['metadata']['year_label']} · {scope} in whole pounds")
        for note in report.get('fund_classification_notes', ()):
            ui.label(note).classes('pilot-caption').mark('return-fund-classification')
        issues, errors, requirements = {}, [], {}
        if model.result:
            for name, _ in CATEGORIES:
                category = getattr(model.result, name)
                issues.update(dict.fromkeys(review_issues(category, name)))
                if category.technical_error:
                    errors.append(category.technical_error)
                for issue in category.requirements:
                    requirements.setdefault(issue, name)
            for issue in getattr(model.result.investment_income.result, 'reporting_requirements', ()):
                requirements.setdefault(issue, 'investment_income')
        for message in dict.fromkeys(issue.message for issue in issues if issue.code == 'unsupported_instrument'):
            ui.label(message).mark('return-limitation')
        if review_targets and open_review:
            for issue, name in requirements.items():
                targets = review_targets.get(issue, ())
                if targets:
                    with ui.row().classes('items-center'):
                        ui.label(review_wording(issue)[2])
                        for target in targets:
                            button(target.label, partial(open_review, (name, issue), target)).mark('return-review')
        lending = report['reporting_entries'].get('foreign_lending')
        missing = 'Pending' if report.get('scoped_partial') else 'Unavailable'
        ui.label('SA100 · Investment income').classes('pilot-heading pilot-return-heading').props('role=heading aria-level=3')
        _return_box_table(report['sa100'], 'return-sa100', missing)
        if report.get('personal_reliefs'):
            rows_table([{'SA100': box.removeprefix('SA100 '), 'Description': label, 'Exact amount': money(value)}
                        for box, label, value in report['personal_reliefs']]).mark('return-sa100-reliefs')
        ui.label('SA106 · Foreign income and offshore gains').classes(
            'pilot-heading pilot-return-heading').props('role=heading aria-level=3')
        _return_box_table([row for row in report['sa106'] if not lending or row['box'] != lending[0]],
                          'return-sa106', missing)
        if report.get('fund_savings_tax_review'):
            ui.label(report['fund_savings_tax_review']).classes('pilot-caption').mark('return-fund-savings-tax-review')
        filing_instruction = ftcr_filing_instruction(report)
        if filing_instruction:
            ui.label(filing_instruction).classes('pilot-caption').mark('return-ftcr-filing-instruction')
        ordering_notes = ftcr_ordering_notes(report)
        if ordering_notes:
            ui.label(ordering_notes[0]).classes('pilot-caption')
        ui.label('SA108 · Capital gains and losses').classes(
            'pilot-heading pilot-return-heading').props('role=heading aria-level=3')
        other, listed, unlisted, losses = capital_return_sections(report)
        labels = report['reporting_capital']['section_labels']
        for title, rows, marker in (
                (labels[OTHER_ASSETS], other, 'return-sa108-other'),
                (labels[LISTED_SHARES], listed, 'return-sa108-listed'),
                (labels[UNLISTED_SHARES], unlisted, 'return-sa108-unlisted'),
                ('Losses and adjustments', losses, 'return-sa108-losses')):
            if rows:
                ui.label(title).classes('pilot-strong pilot-return-subheading').props('role=heading aria-level=4')
                _return_box_table(rows, marker, missing)
        if report['countries']:
            ui.label(foreign.DIVIDEND_TITLE).classes('pilot-strong')
            ui.label(foreign.dividend_note(report)).classes('pilot-caption')
            rows, total = foreign.dividend_filing(report)
            rows_table(rows, right_aligned=[key for key in rows[0] if key.endswith('£')]).props(
                'wrap-cells').mark('return-dividend-entries')
            if total:
                ui.label(total).classes('pilot-strong')
            details = foreign.dividend_calculations(report)
            if details:
                with ui.expansion(foreign.DETAIL_TITLE).classes('pilot-full'):
                    rows_table(details, right_aligned=tuple(details[0])[1:]).props('wrap-cells').mark('return-ftcr-groups')
                    ui.label(foreign.DETAIL_NOTE).classes('pilot-caption')
                    if (report.get('liability') or {}).get('gift_aid', {}).get('ftcr_restriction_gbp'):
                        ui.label(foreign.gift_aid_credit_note(report)).classes('pilot-caption')
        if report['foreign_interest']:
            ui.label('Foreign savings income').classes('pilot-strong')
            rows_table([{'Country': r['name'], 'HMRC code': r['hmrc_code'] or 'Unavailable',
                         'Gross GBP': foreign.whole(r['gross']['amount'])} for r in report['foreign_interest']],
                       right_aligned=('Gross GBP',)).props('wrap-cells')
        if lending or report['foreign_miscellaneous']:
            ui.label('Foreign miscellaneous income').classes('pilot-strong')
            filing = foreign.miscellaneous_filing(report)
            if filing:
                rows_table(filing, right_aligned=('Return entry £', 'Calculation')).props('wrap-cells').mark('return-misc-income')
            if report.get('unmapped_foreign_lending'):
                ui.label(report['unmapped_foreign_lending'])
            breakdown = foreign.miscellaneous_breakdown(report, filing)
            if breakdown:
                rows_table(breakdown, right_aligned=('Calculation',)).props('wrap-cells')
        if report.get('treasury_bill_dds'):
            ui.label('Deeply discounted securities').classes('pilot-strong')
            rows_table([{'CUSIP': row.cusip, 'Redemption': row.maturity_date.isoformat(),
                         'Sterling difference': 'See both scenarios' if row.qualification else money(row.difference_gbp),
                         'Taxable profit GBP': money(row.taxable_profit_gbp)}
                        for row in report['treasury_bill_dds']], right_aligned=('Taxable profit GBP',))
        _return_guidance(report, issues, errors)


def export_view(state, submit, navigate, download, open_review):
    model = state.export_model
    if model is None:
        return
    tax_basis_form(state, submit)
    if model.result is None:
        if state.investor_setup_required:
            ui.label('Complete Investor Information to calculate this tax year.').mark('export-setup-required')
            button('Open Investor Information', partial(navigate, 'investor'))
            personal_inputs(state, submit)
            return
        if state.calculation_status in ('queued', 'running'):
            with ui.row().classes('pilot-loading').props('role=status aria-live=polite'):
                ui.spinner(size='sm')
                ui.label(f'Updating the tax and foreign tax credit figures for {tax_year_label(model.year)}…').mark(
                    'export-calculation-running')
            personal_inputs(state, submit)
            return
        if state.calculation_status in ('failed', 'superseded'):
            message = ('Saved inputs changed during the calculation.' if state.calculation_status == 'superseded'
                       else 'The calculation could not finish.')
            ui.label(message).classes('pilot-error').props('role=alert').mark('export-calculation-failed')
            if state.calculation_error:
                ui.label(state.calculation_error).classes('pilot-error')
            button('Retry calculation', partial(navigate, 'export', state.token, retry=True)).mark('export-retry-calculation')
            personal_inputs(state, submit)
            return
        ui.label('Investment downloads are unavailable until Results & Review has a current calculation for this year.').mark('export-outdated')
    focus = state.token[1] if isinstance(state.token, tuple) and state.token[0] == 'income-country' else ()
    credit_focus = state.token if state.token == 'credit' or isinstance(state.token, tuple) and state.token[0] == 'credit' else None
    credit_first = bool(credit_focus or focus)
    if credit_first:
        _reporting_questions(model, submit, set(focus))
        credit_view(model, submit, navigate, credit_focus)
    personal_inputs(state, submit)
    liability_view(model, navigate)
    if not credit_first:
        credit_view(model, submit, navigate)
    evidence = state.review_evidence
    review_targets = (evidence.questions if evidence and state.result_is_current and state.result is model.result
                      and evidence.revision == model.revision else None)
    return_view(model, review_targets, open_review, navigate)
    if not credit_first:
        _reporting_questions(model, submit, set())
    with ui.expansion('Reports and supporting computations', value=True).classes('pilot-panel pilot-full'):
        ui.label('Export your calculations in various formats for record keeping and to help with HMRC reporting.')
        partial_pools = getattr(model.result, 'partial_share_pools', False)
        year_end_pools = (year_end_share_audit(model.result) is not None
                          or year_end_option_replay(model.result) is not None)
        provisional_options = getattr(getattr(model.result, 'option_calculation', None), 'provisional', None)
        pending = current_exclusions(model.result)
        if partial_pools:
            for item in model.result.partial_exclusions:
                label = 'Pending holdings' if item in pending else 'Historical holdings under review'
                ui.label(label + ' · ' + ', '.join(exclusion_labels(item)))
            if pending and not model.partial_summary_available:
                ui.label('Acknowledge the pending events in Corporate Actions to download a partial tax summary.')
                button('Open Corporate Actions', partial(navigate, 'corporate'))
        if provisional_options is not None:
            ui.label('Option downloads need broker statements through the year-end and matching dates shown in Results & Review.')
            button('Open Import for statements', partial(navigate, 'import'))
        with ui.element('div').classes('pilot-download-grid').mark('export-downloads'):
            for kind, (label, _, _) in DOWNLOADS.items():
                if kind == 'futures':
                    futures = getattr(getattr(model.result, 'futures', None), 'result', None)
                    if not futures or not (futures.events or futures.positions or futures.requirements):
                        continue
                if kind == 'partial' and not pending:
                    continue
                if kind == 'figures' and not can_download_figures(model.result, model.report):
                    continue
                if kind == 'summary' and (not model.report.get('sa106') or model.report.get('scoped_partial')):
                    continue
                if kind == 'summary' and model.tax_basis_needs_review:
                    label = 'Download draft arising-basis estimate PDF'
                button(label, partial(download, model, kind),
                       disabled=(model.result is None or (partial_pools and kind in ('shares', 'cgt'))
                                 or (kind == 'section-104' and not year_end_pools)
                                 or (provisional_options is not None and kind in ('written', 'purchased'))
                                 or (kind == 'partial' and not model.partial_summary_available))).mark(f'download-{kind}')
        if model.result is not None and not year_end_pools:
            ui.label('A year-end share or purchased-option calculation is needed for the Section 104 PDF. See Results & Review.')
        with ui.column().classes('pilot-full pilot-download-disclaimer').mark('export-disclaimer'):
            ui.label('Not tax advice').classes('pilot-strong').props('role=heading aria-level=3')
            ui.label('The guides and figures are for information only. Tax, financial and legal advice are outside the scope of SonicTax. '
                     'Some exceptions in tax law fall outside the app’s coverage. See How SonicTax works in the left menu for documentation '
                     'and limits. You are responsible for the figures you submit to HMRC. If in doubt, consult a qualified tax adviser.').classes(
                         'pilot-caption')
