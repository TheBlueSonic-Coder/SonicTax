# Copyright (C) 2026 TheBlueSonic-Coder
# SPDX-License-Identifier: GPL-3.0-only

"""Informational PDFs over the current investment snapshot, without recalculation."""
from datetime import date
from decimal import Context, Decimal, ROUND_HALF_UP, localcontext
from html import escape
from io import BytesIO

from reportlab.lib import colors
from reportlab.lib.enums import TA_RIGHT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.platypus import LongTable, Paragraph, SimpleDocTemplate, Spacer, TableStyle

from application_presenter import FX_METHODS, exact_sum
from cgt_computation_pdf import _money, _quantity
from cgt_computation_workings import _option_label
from cgt_db.cash_ledger import FundIncomeEvent
from cgt_db.interest import ORDINARY_INTEREST, SECURITIES_LENDING_INTEREST
from cgt_matching.annual_runner import _refs
from cgt_matching.application_calculate import income_component_status
from interest_payments import interest_result
from share_export import ShareCsvUnavailable


def _year_label(year):
    return f'{year}/{(year + 1) % 100:02d}'


def _year_start(day):
    return day.year - (day < date(day.year, 4, 6))


def _gbp(amount):
    return f'-£{_money(amount.copy_abs())}' if amount < 0 else f'£{_money(amount)}'


def _contracts(quantity):
    with localcontext(Context(prec=200)):
        displayed = quantity.quantize(Decimal('0.000001'), rounding=ROUND_HALF_UP)
    return _quantity(displayed) if displayed else '<0.000001'


class _ReferencePdf:
    def __init__(self, title, result, cutoff):
        self.title = title
        self.story = []
        self.navy = colors.HexColor('#1C2D42')
        self.grey = colors.HexColor('#54677C')
        self.body = ParagraphStyle('reference_body', fontName='Helvetica', fontSize=9.5,
                                   leading=14, textColor=self.navy, spaceAfter=7)
        self.cell = ParagraphStyle('reference_cell', parent=self.body, fontSize=8.5, leading=12)
        self.number = ParagraphStyle('reference_number', parent=self.cell, alignment=TA_RIGHT)
        self.header = ParagraphStyle('reference_header', parent=self.cell, fontName='Helvetica-Bold',
                                     textColor=colors.white)
        title_style = ParagraphStyle('reference_title', parent=self.body, fontName='Helvetica-Bold',
                                     fontSize=21, leading=26, keepWithNext=True)
        self.story.append(Paragraph(title, title_style))
        year = result.tax_year_start
        fx = next(label for label, method in FX_METHODS.items() if method == result.fx_method)
        self.paragraph(f'{_year_label(year)} UK tax year  |  {fx}')
        self.paragraph(f'Statement evidence through {cutoff:%d %B %Y}.')
        if cutoff < date(year + 1, 4, 5):
            self.paragraph('Partial-year figures. Statement coverage stops before the end of the tax year.')

    @staticmethod
    def _text(value, style):
        return Paragraph(escape(str(value)).replace('\n', '<br/>'), style)

    def paragraph(self, text):
        self.story.append(self._text(text, self.body))

    def heading(self, text):
        style = ParagraphStyle('reference_section', parent=self.body, fontName='Helvetica-Bold',
                               fontSize=12, leading=16, spaceBefore=12, keepWithNext=True)
        self.story.append(self._text(text, style))

    def table(self, headers, rows, widths, numeric):
        cells = [[self._text(label, self.header) for label in headers]]
        cells.extend([self._text(value, self.number if i in numeric else self.cell)
                      for i, value in enumerate(row)] for row in rows)
        self.story.append(LongTable(cells, colWidths=widths, repeatRows=1, hAlign='LEFT',
            style=TableStyle([
                ('BACKGROUND', (0, 0), (-1, 0), self.navy),
                ('ROWBACKGROUNDS', (0, 1), (-1, -1), (colors.white, colors.HexColor('#F3F6F8'))),
                ('VALIGN', (0, 0), (-1, -1), 'TOP'),
                ('TOPPADDING', (0, 0), (-1, -1), 6),
                ('BOTTOMPADDING', (0, 0), (-1, -1), 6),
            ])))
        self.story.append(Spacer(1, 7))

    def build(self):
        def footer(canvas, doc):
            canvas.setFont('Helvetica', 8)
            canvas.setFillColor(self.grey)
            canvas.drawString(doc.leftMargin + 6, 22, 'SonicTax  |  ' + self.title)
            canvas.drawRightString(A4[0] - doc.rightMargin - 6, 22, f'Page {doc.page}')

        stream = BytesIO()
        doc = SimpleDocTemplate(stream, pagesize=A4, title=self.title, author='SonicTax',
                                leftMargin=34, rightMargin=34, topMargin=34, bottomMargin=39)
        doc.build(self.story, onFirstPage=footer, onLaterPages=footer)
        return stream.getvalue()


def written_option_refunds_pdf(result, sources):
    """List later-year buybacks and their allocated original grant-year costs."""
    options = result.option_calculation
    category = result.written_options
    if options is None or category.technical_error:
        raise ShareCsvUnavailable('A current written-option replay is needed. See Results & Review.')
    year = result.tax_year_start
    start, end = date(year, 4, 6), date(year + 1, 4, 5)
    pdf = _ReferencePdf('Written option tax refunds', result, options.evidence_cutoff)
    pdf.paragraph('Potential prior-year adjustments for written options bought back during this tax year. '
                  'The allocated net closing cost reduces the gain in the year the option was written '
                  'where the traded-option capital gains rules apply.')
    pdf.paragraph('Repayment amount undetermined. Check the original year’s capital treatment and '
                  'whether the filed figures already include the closing cost. Recalculate the original '
                  'year’s liability to establish any tax overpaid.')
    lifecycle = options.replay.writer_lifecycle
    if category.requirements or category.qualifications or lifecycle.exceptions:
        pdf.paragraph('The option replay has evidence limitations. Check Results & Review for outstanding items.')

    rows, reductions = [], {}
    for event in sorted(lifecycle.realisations, key=lambda e: (e.event_date, e.event_source)):
        if event.event_kind != 'closure' or event.approved_bridge_ids or not (
                start <= event.event_date <= min(end, options.evidence_cutoff)):
            continue
        for part in event.grant_adjustments:
            if part.grant_date >= start:
                continue
            attrs = sources.get((int(part.resolution_source.canonical_id),
                                 int(part.resolution_source.version_id)), {}).get('attrs', {})
            label = _option_label(attrs, '')
            written = _year_start(part.grant_date)
            reduction = part.closing_net_cash_gbp.copy_negate()
            reductions.setdefault(written, []).append(reduction)
            rows.append((f'{label}\n{event.contract.account_id} / conid {event.contract.conid}'
                         f'\nRefs {_refs((part.opening_source, part.resolution_source))}',
                         f'{_year_label(written)}\n{part.grant_date:%d/%m/%Y}',
                         f'{_year_label(year)}\n{part.resolution_date:%d/%m/%Y}',
                         _contracts(part.quantity), _gbp(part.opening_premium_gbp), _gbp(reduction)))

    pdf.heading('Potential gain reductions by original tax year')
    if rows:
        pdf.table(('Tax year written', 'Gain reduction'),
                  [(_year_label(written), _gbp(exact_sum(amounts)))
                   for written, amounts in sorted(reductions.items())], (186, 105), {1})
        pdf.heading('Matched buybacks')
        pdf.table(('Contract and source references', 'Written tax year / date', 'Closed tax year / date',
                   'Contracts', 'Net premium allocated', 'Gain reduction'),
                  rows, (170, 67, 67, 60, 73, 78), {3, 4, 5})
        pdf.paragraph('A buyback matched to several grants is shown by allocation. Source references '
                      'identify the grant first and the buyback second. GBP figures are rounded to pennies '
                      'and contract allocations are shown to six decimal places.')
    else:
        pdf.paragraph('No later-year buybacks were identified in the available written-option replay.')
    pdf.story.append(Paragraph('<link href="https://www.gov.uk/hmrc-internal-manuals/capital-gains-manual/cg55545" '
                               'color="#24567E">HMRC Capital Gains Manual CG55545</link> · TCGA 1992 section 148', pdf.body))
    return pdf.build()


def _interest_row(fact):
    return (f'{fact.event_date:%d/%m/%Y}', f'{fact.account_id}\nRef {_refs((fact.source,))}',
            fact.classification, f'{fact.source_currency} {_quantity(fact.source_amount)}', _gbp(fact.exact_gbp))


def interest_overview_pdf(result):
    """Summarise received cash interest and separately show non-deducted expenses."""
    category = result.investment_income
    income = category.result
    if income is None or category.technical_error:
        raise ShareCsvUnavailable('A current investment-income calculation is needed. See Results & Review.')
    interest = interest_result(income)
    pdf = _ReferencePdf('Interest income and expenses', result, income.evidence_cutoff)
    pdf.paragraph('Cash amounts from the investment calculation. The report includes cash fund payments '
                  'treated as savings income. Personal interest, excess reportable income and '
                  'Treasury bill discount profits are outside this cash summary.')
    pdf.paragraph('Use the annual tax summary for return boxes. GBP amounts are displayed to the nearest penny '
                  'and totals use the underlying amounts before rounding.')
    if income_component_status(category, 'interest') in ('awaiting_statements', 'needs_review', 'unavailable'):
        pdf.paragraph('Interest figures may be incomplete. See Results & Review for outstanding evidence or decisions.')
    if income.interest_exclusions:
        pdf.paragraph(f'{len(income.interest_exclusions)} interest source(s) awaiting treatment or conversion '
                      'are excluded from the figures below.')

    pdf.heading('Interest received')
    if interest is None:
        pdf.paragraph('Cash interest figures are currently unavailable.')
    else:
        noncash = {event.source for event in income.ledger.events if isinstance(event, FundIncomeEvent)}
        received = [fact for fact in interest.taxable_facts if fact.source not in noncash]
        receipts = {fact.source for fact in received}
        if any(receipts.intersection(note.source_refs) for note in income.fund_income_assumptions):
            pdf.paragraph('Some fund receipts use a configured income policy. The qualifying-investment test '
                          'for those payments remains unverified.')
        ordinary = exact_sum(fact.exact_gbp for fact in received if fact.category == ORDINARY_INTEREST)
        lending = exact_sum(fact.exact_gbp for fact in received if fact.category == SECURITIES_LENDING_INTEREST)
        pdf.table(('Receipts in the investment calculation', 'Amount (GBP)'), (
            ('Ordinary interest and cash fund savings income', _gbp(ordinary)),
            ('Securities lending (SYEP)', _gbp(lending)),
            ('Total receipts', _gbp(exact_sum((ordinary, lending)))),
        ), (329, 91), {1})
        if any(fact.category == SECURITIES_LENDING_INTEREST for fact in received):
            pdf.paragraph('Securities lending receipts are shown separately because their return treatment can differ.')
        if received:
            pdf.table(('Date received', 'Account and source', 'Classification', 'Source amount', 'GBP amount'),
                      [_interest_row(fact) for fact in received], (76, 104, 156, 97, 82), {3, 4})

    pdf.heading('Interest expenses · reference only')
    pdf.paragraph('These debit interest entries are excluded from the tax calculation. '
                  'Cash paid is shown as a negative amount.')
    if interest is None:
        pdf.paragraph('Cash expense figures are currently unavailable.')
    elif not interest.exclusions:
        pdf.paragraph('No debit interest was identified in the available calculation.')
    else:
        total = exact_sum(fact.exact_gbp for fact in interest.exclusions)
        pdf.paragraph(f'Total debit interest paid  {_gbp(total)}')
        pdf.table(('Date paid', 'Account and source', 'Classification', 'Source amount', 'GBP amount'),
                  [_interest_row(fact) for fact in interest.exclusions], (76, 104, 156, 97, 82), {3, 4})
    return pdf.build()
