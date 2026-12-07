# Copyright (C) 2026 TheBlueSonic-Coder
# SPDX-License-Identifier: GPL-3.0-only

"""Independent release checks using the bundled fictional Flex statement."""

import csv
from decimal import Decimal
from io import BytesIO, StringIO

from pypdf import PdfReader

from application_export import download_report, load_export, save_personal_form
from cgt_db.application import open_application
from holdings_actions import load_holdings, submit_transfer_cost
from holdings_pilot import PilotService
from ibkr_flex.importer import import_flex_bytes
from investor_setup import load_setup, save_investor_information
from personal_tax_inputs import GROSS
from sonictax_components import STATIC_DIR


YEAR = 2024
METHOD = 'ibkr_trade_date'


def pdf_text(directory, model, report):
    data, filename, mime = download_report(directory, model, report)
    assert filename.endswith('.pdf')
    assert mime == 'application/pdf'
    return ' '.join(' '.join(page.extract_text().split())
                    for page in PdfReader(BytesIO(data)).pages)


def test_fictional_statement_reaches_calculations_and_downloads_from_empty_store(tmp_path):
    directory = tmp_path / 'fictional-investor'
    directory.mkdir()
    assert not tuple(directory.iterdir())
    demo = STATIC_DIR / 'demo' / 'sonictax-transfer-demo.xml'

    db = open_application(directory)
    try:
        initial = load_setup(directory)
        assert initial.profile is None
        assert not initial.data['periods']
        import_flex_bytes(db, demo.read_bytes(), demo.name)
    finally:
        db.close()

    setup = load_setup(directory)
    assert setup.data['periods']
    assert save_investor_information(
        directory, setup, None, None, history_confirmed=True, option_history_start='',
        option_zero=True, taxable_accounts=['U90000001'], all_accounts_included=True,
        history_start='2024-04-06', uk_resident_confirmed=True, starting_holdings_answer='none',
    )
    editor, = load_holdings(directory).editors
    assert editor.symbol == 'DMOA'
    outcome = submit_transfer_cost(directory, editor.token, editor.revision, editor.scope, '400')
    assert outcome.status == 'saved'

    service = PilotService(directory)
    try:
        result = service.results(YEAR, METHOD)
        assert not (result.shares.requirements or result.investment_income.requirements)
        assert result.shares.result.net_gain_gbp == Decimal('79')
        income, = result.investment_income.result.reporting_totals
        assert income.taxable_dividends_gbp == Decimal('10')
        pools = result.share_calculation.calculation.database_result.calculation.closing_pools
        assert {(pool.quantity, pool.cost) for pool in pools} == {(Decimal(30), Decimal(300)), (Decimal(20), Decimal(101))}
        assert result.written_options.result.net_gain_gbp == Decimal('58')
        assert result.purchased_options.result.net_gain_gbp == Decimal('53')
        assert result.investment_income.result.interest.ordinary_interest_gbp == Decimal('7.50')
        assert (income.pid_gross_gbp, income.pid_tax_gbp) == (Decimal('12'), Decimal('2.40'))

        export = load_export(directory, YEAR, METHOD, result, service.revision())
        save_personal_form(directory, export, {GROSS: '20000', 'taxpayer_region': 'England'}, True)
        export = load_export(directory, YEAR, METHOD, result, service.revision())
        reference = export.report['computation_reference']
        assert reference.startswith('STC1-')
        exact = {item['box']: item['exact'] for item in export.report['sa108']}
        assert [exact[f'CG2 {box}'] for box in range(23, 27)] == [1, 180, 101, 79]

        summary = pdf_text(directory, export, 'summary')
        supporting = pdf_text(directory, export, 'cgt')
        assert reference in summary and reference in supporting
        assert '£79.00' in supporting and '£10.00' in summary

        shares, filename, mime = download_report(directory, export, 'shares')
        assert mime == 'text/csv' and filename.endswith('.csv')
        rows = csv.reader(StringIO(shares.decode('utf-8-sig')))
        assert any('DMOA' in row for row in rows)
    finally:
        service.close(wait=True)
