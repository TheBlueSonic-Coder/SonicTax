# Copyright (C) 2026 TheBlueSonic-Coder
# SPDX-License-Identifier: GPL-3.0-only

"""Offline guidance on using SonicTax and what it covers."""
from functools import partial

from nicegui import ui

from fund_notices import FUND_PAYMENT_EVIDENCE, FUND_SALE_EVIDENCE
from personal_tax_inputs import ARISING_BASIS_NOTE
from sonictax_components import button


HELP_TITLE = 'Help & Getting Started'
ABOUT_TITLE = 'How SonicTax works'

STEPS = (
    ('Prepare IBKR Flex statements',
     'In IBKR Client Portal, open <strong>Performance &amp; Reports → Flex Queries</strong>. '
     'Create or run an <strong>Activity Flex Query</strong> in <strong>XML</strong> format for each relevant account. '
     'Include Trades (executions), Cash Transactions and Corporate Actions, even when a section is empty. '
     'Include currency conversion rates if you plan to use IBKR daily rates. Keep the original XML files.', None),
    ('Import historical statements',
     'In <strong>Import</strong>, add the XML files under <strong>IBKR Flex XML statements</strong> and select '
     '<strong>Upload</strong>. Check <strong>Last import</strong> and <strong>Statement coverage by account</strong>. '
     'Import the acquisition history for investments that affect your selected year, including purchases from earlier years. '
     'Aim for continuous statement coverage and add any later statements required for matching. '
     'You can use SonicTax for the selected year without completing earlier tax returns. '
     '<p>Choose <strong>Set up investor information</strong>, enter your taxable accounts, history start, residence and '
     'starting holdings. Check or amend the suggested history start and confirm the date. Record your '
     '<strong>Option starting position</strong> in the same form, using a separate option history date if needed. '
     'Select <strong>Save investor information</strong>.</p>', ('Open Import', 'import')),
    ('Follow your next step after saving',
     'If you already held investments at the start of your history, open <strong>Opening holdings</strong> '
     'to enter and confirm your complete starting set. If transfers need original UK costs or ownership review, '
     'the saved setup shows the outstanding counts and links to <strong>Holdings &amp; Transfers</strong>.'
     '<p>Select <strong>Continue to Results &amp; Review</strong> when you are ready. You can continue with '
     'transfer reviews outstanding and come back to them later. Opening holdings and Holdings &amp; Transfers '
     'also offer a route to Results &amp; Review after review.</p>', None),
    ('Select the tax year and exchange rates',
     'Choose the <strong>UK tax year</strong> in the header. Use the adjacent <strong>Exchange-rate method</strong> '
     'selector to choose <strong>IBKR daily rates</strong> or '
     '<strong>HMRC monthly rates</strong>.'
     '<p>You do not need to calculate every previous tax year. SonicTax uses the relevant imported investment history '
     'when calculating your selected year.</p>', None),
    ('Calculate results',
     'In <strong>Results &amp; Review</strong>, select <strong>Update results</strong>. '
     'Wait for the background calculation, then check the status of the figures.'
     '<p><strong>Current</strong> means the figures match the saved inputs. A current result can still be provisional or incomplete.</p>'
     '<p><strong>Provisional</strong> figures use the evidence available so far and may change when more statements arrive '
     'or a review is resolved.</p>'
     '<p><strong>Incomplete</strong> means missing or unresolved information leaves a partial figure or no figure for a category. '
     'Check <strong>Requirements &amp; qualifications</strong> for the reason.</p>',
     ('Open Results & Review', 'results')),
    ('Resolve outstanding review requirements',
     'Open <strong>Requirements &amp; qualifications</strong> in <strong>Results &amp; Review</strong>. '
     'Follow each relevant review action and save the answer or import the requested evidence. '
     'If figures are marked out of date, select <strong>Update results</strong> again.',
     ('Open review requirements', 'results', 'requirements')),
    ('Complete personal tax information',
     'In <strong>Export → Personal tax information</strong>, enter the selected year’s income, tax deducted, '
     'reliefs and unused earlier losses as applicable, and select your <strong>UK tax region</strong>. '
     'Use <strong>Open Investor Information</strong> and <strong>Save investor information</strong> to record the year’s tax basis. '
     'Return to <strong>Export</strong> and select <strong>Save personal information</strong>.',
     ('Open Personal tax information', 'export', 'personal-tax')),
    ('View the tax calculation and breakdown',
     'In <strong>Export</strong>, check <strong>Tax calculation and breakdown</strong> for Income Tax, Capital Gains Tax, '
     'foreign tax credit and the estimated balance. Review <strong>Allowances, losses &amp; deductions</strong> for the detail. '
     'Complete any requested treaty or eligibility confirmation in <strong>Foreign Tax Credit Relief</strong> in Export. '
     'If a figure is unavailable, read the reason and follow the action shown.', None),
    ('Review Self Assessment figures and export documents',
     'In <strong>Export</strong>, check <strong>Self Assessment return figures</strong> and '
     '<strong>Qualifications &amp; HMRC guidance</strong>. Under <strong>Reports and supporting computations</strong>, '
     'download the available Self Assessment tax summary, supporting CGT computation PDF and detailed computation CSVs.',
     ('Open Export', 'export')),
)


def about_sonictax():
    with ui.column().classes('pilot-panel pilot-editor').mark('sonictax-about'):
        sections = (
            ('Reports', 'SonicTax estimates investment tax from IBKR evidence and saved investor answers. '
             'It provides selected Self Assessment figures and supporting computations. '
             'SonicTax provides tax calculation assistance only. Professional tax advice is outside its scope. '
             'You are responsible for reviewing your figures and completing your tax return, including any other income or gains.'),
            ('Investor circumstances', 'Annual liability covers individual UK residents taxed on the arising basis '
             'in England, Wales and Northern Ireland, for years with a supported liability policy. Scottish Income Tax, '
             'other residence or tax bases and some reliefs and charges are outside the annual calculation.'),
            ('Tax basis', ARISING_BASIS_NOTE + ' If your tax treatment differs or you are unsure, flag the year in Export '
             'to view a draft estimate. Treaty eligibility for Foreign Tax Credit Relief has its own confirmation.'),
            ('Investments and income', 'Supported cases include ordinary shares, qualifying ADRs and UK REITs, offshore '
             'funds, standard listed equity options, evidenced futures close-outs, dividends and payments in lieu, '
             'broker interest, securities-lending income and supported Treasury bill redemptions. '
             'Contracts for difference (CFDs) and cryptocurrency are outside the current scope.'),
            ('US Treasury bills', 'For a supported Treasury bill held to full redemption, SonicTax checks the original auction '
             'terms, broker records and spot exchange rates. If the trade and settlement dates are the only possible '
             'acquisition dates and both give exactly the same reportable taxable profit before rounding, SonicTax shows '
             'a calculated result with a qualification. Both calculations are in the evidence under Income → Interest. '
             'If the amounts differ or evidence is missing or conflicts, SonicTax asks for a review. Your saved '
             'acquisition-date decisions still apply to their reviewed broker records.'),
            ('Fund classification evidence', FUND_SALE_EVIDENCE + ' ' + FUND_PAYMENT_EVIDENCE),
            ('Recorded commissions and transaction taxes', 'SonicTax uses recorded broker commission and supported GBP '
             'transaction taxes automatically for routine share and supported fund trades. Missing commissions, '
             'unsupported charges and transaction taxes that need separate GBP evidence require review.'),
            ('Evidence and limits', 'Calculations depend on complete statement coverage, reliable costs, exchange rates '
             'and supported tax treatments. Earlier or outside-IBKR history, complex corporate actions, adjusted options '
             'and unusual payments may need review. Foreign tax credit depends on linked withholding, eligibility, '
             'treaty limits and the UK tax on the same income.'),
        )
        for title, description in sections:
            with ui.column().classes('pilot-full').style('gap: 2px'):
                ui.label(title).classes('pilot-strong').props('role=heading aria-level=3')
                ui.label(description).classes('pilot-caption')
        with ui.column().classes('pilot-full').style('gap: 2px').mark('sonictax-licence'):
            ui.label('Licence').classes('pilot-strong').props('role=heading aria-level=3')
            ui.label('Copyright (C) 2026 TheBlueSonic-Coder').classes('pilot-caption')
            ui.label('SonicTax is licensed under GNU GPL version 3 only (GPL-3.0-only). '
                     'You may redistribute it under that licence. It is provided without warranty.').classes('pilot-caption')
            ui.link('Read the full licence', 'https://github.com/TheBlueSonic-Coder/SonicTax/blob/main/LICENSE',
                    new_tab=True).mark('sonictax-licence-text')


def help_view(navigate):
    with ui.column().classes('pilot-panel pilot-editor').mark('help-walkthrough'):
        with ui.element('ol').classes('pilot-help-steps pilot-full'):
            for title, description, action in STEPS:
                with ui.element('li'):
                    ui.label(title).classes('pilot-help-heading').props('role=heading aria-level=3')
                    ui.html(description).classes('pilot-help-description')
                    if action is not None:
                        label, *target = action
                        button(label, partial(navigate, *target))
        with ui.column().classes('pilot-full').style('gap: 6px'):
            ui.label('Reset SonicTax').classes('pilot-help-heading').props('role=heading aria-level=3')
            ui.label('In Settings → Reset SonicTax, you can clear imported investment data or reset all investor data. '
                     'Both options keep installed annual liability and Self Assessment reporting policies, '
                     'their active selections, HMRC reference data and bundled defaults.')
            button('Open reset settings', partial(navigate, 'settings', 'reset-sonictax')).mark('open-reset-settings')
