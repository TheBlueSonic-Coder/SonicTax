# Copyright (C) 2026 TheBlueSonic-Coder
# SPDX-License-Identifier: GPL-3.0-only

"""A4 investor summary of the already-built UI-4E report; no tax computation."""
from datetime import date
from decimal import Context, Decimal, localcontext
from io import BytesIO
from pathlib import Path
from xml.sax.saxutils import escape

import foreign_income_presentation as foreign
from personal_tax_inputs import ARISING_BASIS_NOTE
from cgt_db.pension_relief import ANNUAL_ALLOWANCE_NOTE
from return_reporting import capital_return_sections, ftcr_box_label, pension_relief_rows

ZERO=Decimal(0)
COMPONENTS=(('imported_uk_dividends','Imported UK company dividends'),
    ('external_uk_dividends','UK company dividends outside imports'),
    ('imported_uk_interest','Imported untaxed UK interest'),
    ('external_untaxed_uk_interest','Untaxed UK interest outside imports'),
    ('external_taxed_uk_interest','Taxed UK interest received after tax'),
    ('external_uk_interest','Previously saved UK interest (unclassified)'),
    ('pid','UK REIT property income distributions (PID)'),
    ('syep','Securities-lending (SYEP) income'),
    ('combined_other','PID plus SYEP subtotal'),('pid_tax','UK tax deducted from PID'))


def money(value):
    return 'Unavailable' if value is None else '£{:,.2f}'.format(value)


def return_amount(row):
    if row.get('not_required'):
        return 'Leave blank'
    return 'Unanswered / unavailable' if row['amount'] is None else format(row['amount'],',.0f')


def outstanding(report):
    adjustment_box = report['reporting_capital']['adjustment_box']
    items=[r['description']+' ('+r['box']+')' for r in report['sa100'] if r['amount'] is None]
    options, shares, unlisted, losses = capital_return_sections(report)
    for label,rows in (('Listed-share entries', shares), ('Unlisted-share entries', unlisted),
            ('Standalone-option entries', options),
            ('Losses / box ' + adjustment_box if adjustment_box else 'Capital losses', losses)):
        if any(r['amount'] is None for r in rows):items.append(label)
    if report['sa106'][1]['amount'] is None:items.append('Offshore fund disposal gains (SA106 '+report['sa106'][1]['box']+')')
    if report.get('fund_payment_limitation'):
        items.append('Unresolved fund payment classifications')
    elif not report.get('fund_savings_tax_review') and any(
             row['amount'] is None and row['box'] == report['reporting_entries']['overseas_savings_total'][0]
             for row in report['sa106']):
        items.append('Overseas savings entries')
    if report.get('fund_savings_tax_review'):
        items.append('Foreign tax on fund savings')
    if report.get('unmapped_foreign_lending'):
        items.append('Reporting treatment for foreign securities-lending fees')
    if report.get('unmapped_taxed_uk_interest'):
        items.append('Reporting box for taxed UK interest')
    if report.get('automatic_ftcr'):
        if report['calculated_credit'] is None:
            items.append('Foreign Tax Credit Relief calculation')
    elif report['ftcr_choice'] is None:
        items.append('FTCR reporting choice - Confirmation required')
    if report['countries']:
        filing, total = foreign.dividend_filing(report)
        for row in filing:
            if 'Pending' in row.values():
                items.append('Foreign dividend entries for ' + row['Country'])
        if total.endswith('Pending'):
            items.append('Total taxable foreign dividends')
    for r in report['dividend_entries']:
        if r['rate'] is None and r['actual_tax']['exact']!=ZERO:
            items.append('Treaty-rate choice for '+r['name'])
        if r['hmrc_code'] is None:items.append('Verified online country selection for '+r['name'])
    liability=report['liability']
    if liability is None or liability.get('total_liability_gbp') is None:
        items.append('Personal tax liability unavailable' if report.get('liability_unavailable') else
                     'Estimated tax - incomplete inputs or unsupported credit allocation')
    return list(dict.fromkeys(items))


def capital_references(rows, *, full_page_references=False):
    boxes = [row['box'].split(' ', 1)[1] for row in rows]
    runs = []
    for box in boxes:
        if runs and box.isdecimal() and runs[-1][-1].isdecimal() and int(box) == int(runs[-1][-1]) + 1:
            runs[-1].append(box)
        else:
            runs.append([box])
    ranges = [run[0] if len(run) == 1 else f'{run[0]}-{run[-1]}' for run in runs]
    group = ' and '.join((', '.join(ranges[:-1]), ranges[-1])) if len(ranges) > 1 else ranges[0]
    labels = ('Disposals', 'Proceeds', 'Costs', 'Gains', 'Losses')
    details = [row['box'] for row in rows] if full_page_references else boxes
    return group, '; '.join(f'{label} {box}' for label, box in zip(labels, details, strict=True))


def summary_pdf(report, generated_on=None):
    """Render only existing exact/rounded reporting values; accept drafts."""
    from return_reporting import GIFT_AID_NOTE, ftcr_filing_instruction, ftcr_ordering_notes, gift_aid_rows, paper_box
    if report is None:raise ValueError('A supported annual return report is required.')
    metadata = report.get('metadata')
    revision = report.get('reporting_identity')
    if not metadata or not revision or revision['tax_year_start'] != report['year']:
        raise ValueError('The return report metadata does not match its tax year.')
    entries = report['reporting_entries']
    ftcr_box = entries['ftcr'][0]
    claim_label = ftcr_box_label(ftcr_box)
    label=metadata['year_label']
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    from reportlab.pdfgen.canvas import Canvas
    from reportlab.platypus import (SimpleDocTemplate,Paragraph,Spacer,Table,
        TableStyle,PageBreak,CondPageBreak,KeepTogether)
    import reportlab
    fonts=Path(reportlab.__file__).parent/'fonts'
    for name,filename in (('SummaryRegular','Vera.ttf'),('SummaryBold','VeraBd.ttf')):
        if name not in pdfmetrics.getRegisteredFontNames():
            pdfmetrics.registerFont(TTFont(name,str(fonts/filename)))
    pdfmetrics.registerFontFamily('SummaryRegular',normal='SummaryRegular',bold='SummaryBold')
    navy=colors.HexColor('#173B50'); pale=colors.HexColor('#F1F5F8')
    styles={name:ParagraphStyle(name,fontName='SummaryRegular',fontSize=size,leading=leading,
        textColor=navy if name in ('title','heading') else colors.HexColor('#253746'),
        spaceAfter=space) for name,size,leading,space in (
            ('title',19,24,9),('heading',13,17,7),('body',8.5,12,6),('small',8,11,5))}
    styles['white']=ParagraphStyle('white',parent=styles['small'],textColor=colors.white,fontName='SummaryBold')
    styles['numeric']=ParagraphStyle('numeric',parent=styles['small'],alignment=2)
    styles['bold']=ParagraphStyle('bold',parent=styles['small'],fontName='SummaryBold')
    styles['numeric_bold']=ParagraphStyle('numeric_bold',parent=styles['numeric'],fontName='SummaryBold')
    styles['white_numeric']=ParagraphStyle('white_numeric',parent=styles['white'],alignment=2)
    def p(text,style='body'):
        return Paragraph(escape(str(text)).replace('\n','<br/>'),styles[style])
    story=[]
    def heading(text):story.extend([Spacer(1,7),p(text,'heading')])
    def table(headers,rows,widths,numeric=False,bold_last=False,keep_together=False):
        values=[[p(h,'white_numeric' if numeric and i else 'white') for i,h in enumerate(headers)]]
        for row_index,row in enumerate(rows):
            bold=bold_last and row_index==len(rows)-1
            values.append([p(v,('numeric_bold' if bold else 'numeric') if numeric and i else
                'bold' if bold else 'small') for i,v in enumerate(row)])
        item=Table(values,colWidths=widths,repeatRows=1,hAlign='LEFT')
        item.setStyle(TableStyle([('BACKGROUND',(0,0),(-1,0),navy),
            ('ROWBACKGROUNDS',(0,1),(-1,-1),[colors.white,pale]),
            ('VALIGN',(0,0),(-1,-1),'TOP'),('LEFTPADDING',(0,0),(-1,-1),6),
            ('RIGHTPADDING',(0,0),(-1,-1),6),('TOPPADDING',(0,0),(-1,-1),4),
            ('BOTTOMPADDING',(0,0),(-1,-1),4),
            ('LINEBELOW',(0,0),(-1,0),0.5,navy)]))
        group = [item, Spacer(1,7)]
        story.extend([KeepTogether(group)] if keep_together else group)
    generated_on=generated_on or date.today()
    missing=outstanding(report)
    story.extend([p('Self Assessment Tax Summary — '+label,'title'),
        p('{} {} - {} {} | Generated {}'.format(metadata['period_start'].day,metadata['period_start'].strftime('%B %Y'),metadata['period_end'].day,metadata['period_end'].strftime('%B %Y'),generated_on.strftime('%d %B %Y')),'small')])
    reference = report.get('computation_reference')
    if reference:
        story.append(p(f'Computation reference {reference}', 'small'))
    if report.get('example'):story.append(p('EXAMPLE - synthetic demonstration data','small'))
    story.append(p(ARISING_BASIS_NOTE, 'small'))
    if missing:
        story.append(p('Draft - entries requiring completion','heading'))
        story.append(p('Complete: '+'; '.join(missing)+'.','small'))
    pension_error = report.get('pension_relief_unavailable')
    if report.get('development_policy_draft'):
        story.append(p('Development preview · Annual tax policy requires review', 'heading'))
    for note in report.get('policy_qualifications', ()):
        story.append(p(note, 'small'))
    liability_unavailable_reason = report.get('liability_unavailable') or pension_error
    draft_only = liability_unavailable_reason or report.get('development_policy_draft')
    story.append(p('Draft annual reporting figures. Amounts are in GBP and require review before filing.' if draft_only else
                   'A filing aid for HMRC Self Assessment. All figures are in GBP. This is not a complete or HMRC-approved return.','small'))
    heading('A. Investment figures for HMRC reporting')
    table(['Investment income on SA100','Paper reference','Return entry','Calculation'],
        [[r['description'],'SA100 '+r['box'],return_amount(r),money(r['exact'])] for r in report['sa100']],
        [230,82,105,106])
    heading('Breakdown of the combined income figures')
    separated_subtotal = ('PID and SYEP subtotal across SA100/SA106' if 'foreign_lending' in entries
                          else 'PID and SYEP calculation subtotal')
    table(['Component','Calculation'],
        [[separated_subtotal if key=='combined_other'
           and not report['pid_includes_reviewed_lending'] else label,
          money(report['components'].get(key))] for key,label in COMPONENTS
         if key != 'external_uk_interest' or report['components'].get(key) is not None],[400,123])

    if not report.get('liability_unavailable') or pension_error:
        heading('B. Other personal income used in tax calculations')
        values = [(r['description'], money(r['exact'])) for r in report['personal_inputs']]
        values[0] = ('Gross taxable income', values[0][1])
        values.append(('Pension payment basis', report['pension_payment_basis'] or 'Unanswered'))
        if len(values) % 2:
            values.append(('', ''))
        table(['Calculation input','GBP','Calculation input','GBP / basis'],
            [list(left + right) for left, right in zip(values[::2], values[1::2], strict=True)],[165,96,165,97])
        region = report.get('taxpayer_region')
        if region:
            story.append(p(f'UK tax region: {region}.', 'small'))
        story.append(p('Gross taxable income combines employment, pensions and other ordinary income. Use your own records for the separate employment and pension income entries.', 'small'))
        story.append(p('Use those same records to allocate the combined UK tax deducted to the applicable return entries.', 'small'))
    if report.get('personal_reliefs'):
        heading('Personal relief references')
        table(['Paper reference', 'Relief', 'Calculation'],
              [[box, label, money(value)] for box, label, value in report['personal_reliefs']], [105, 310, 108])
        story.append(p('Check these amounts against your pension and charity records, including any one-off payments or Gift Aid elections.', 'small'))
    story.append(p('External dividends/interest are already included in the combined investment figures above, where supported. Use your own records for HMRC personal-income sections.','small'))
    if report.get('outside_uk_interest_note'):
        story.append(p(report['outside_uk_interest_note'], 'small'))
    for note in report['notes']:
        if any(term in note for term in ('company-versus-fund','Dividend country attribution','Imported interest needs')):
            story.append(p(note,'small'))
    if report['reporting_capital'].get('full_page_references'):
        story.append(p('Whole-pound entries use the selected form’s rounding rules. Exact calculation amounts are shown alongside them.', 'small'))
    else:
        story.append(p('Return entries reuse rounding: income and gains down; costs, losses, relief payments and tax paid up.','small'))

    story.append(CondPageBreak(96))
    heading('2. Foreign income details')
    if report.get('fund_classification_notes'):
        heading('Fund classification evidence')
        for note in report['fund_classification_notes']:
            story.append(p(note, 'small'))
    if report.get('fund_payment_limitation'):
        story.append(p(report['fund_payment_limitation']))
    if report.get('fund_savings_tax_review'):
        story.append(p(report['fund_savings_tax_review']))
    if report.get('unmapped_foreign_lending'):
        story.append(p(report['unmapped_foreign_lending']))
    categories=[]
    if report['foreign_interest']:categories.append('Interest and other income from overseas savings')
    if report['countries']:categories.append('Dividends from foreign companies')
    oig=report['sa106'][1]
    lending = entries.get('foreign_lending')
    nontrade = next((r for r in report['sa106'] if r['box'] == lending[0]), None) if lending else None
    if (oig['exact'] is None or oig['exact']!=ZERO or
            nontrade is not None and (nontrade['exact'] is None or nontrade['exact']!=ZERO)):
        categories.append('Any other overseas income and gains')
    story.append(p('Select the applicable categories under Foreign income details: '+('; '.join(categories) if categories else 'none identified in the available figures')+'.'))
    def records(rows, widths):
        table(list(rows[0]), [list(row.values()) for row in rows], widths)

    if report['countries']:
        heading(foreign.DIVIDEND_TITLE)
        story.append(p(foreign.dividend_note(report), 'small'))
        rows, total = foreign.dividend_filing(report)
        records(rows, [100, 56, 95, 72, 69, 62, 69] if total else [125, 68, 135, 95, 100])
        if total:
            story.append(p(total, 'bold'))
    if report['foreign_interest']:
        heading('Reviewed foreign savings income')
        table(['Country','Paper reference','Gross £ entry','Calculation £*'],
            [[r['name'],'SA106 '+r['gross']['box'],return_amount(r['gross']),money(r['gross']['exact'])]
             for r in report['foreign_interest']],[230,82,105,106])
        if report.get('foreign_savings_code_note'):
            story.append(p(report['foreign_savings_code_note'], 'small'))
    if report.get('treasury_bill_dds'):
        heading('Deeply discounted securities')
        table(['US Treasury bill', 'Sterling acquisition', 'Sterling redemption', 'Taxable profit'],
            [[f'{r.cusip} · {r.maturity_date}', 'See scenarios below' if r.qualification else money(r.acquisition_gbp),
              money(r.redemption_gbp), money(r.taxable_profit_gbp)] for r in report['treasury_bill_dds']],
            [199,108,108,107])
        for bill in report['treasury_bill_dds']:
            if bill.qualification:
                for scenario in bill.acquisition_scenarios:
                    story.append(p(f'{bill.cusip} · {scenario.acquisition_date} · Acquisition {money(scenario.cost_gbp)} · '
                                   f'Sterling difference {money(scenario.difference_gbp)}'))
    from return_reporting import treasury_bill_limitations
    dds_limitations = treasury_bill_limitations(report)
    if dds_limitations:
        heading('Unresolved Treasury bills')
        for limitation in dds_limitations:
            story.append(p(limitation))
    savings_box = next((item for item in report['sa106'] if item['box'] == entries['overseas_savings_total'][0]), None)
    if savings_box is not None:
        story.append(p(f"SA106 {paper_box(savings_box['box'])} overseas savings: " + return_amount(savings_box)))
    from ftcr_choice import APPLICATION, ONLINE
    choice = report['ftcr_choice']
    automatic = report.get('automatic_ftcr', False)
    if automatic:
        heading('Foreign Tax Credit Relief')
        table(['Actual foreign withholding', 'Calculated FTCR claim', f'SA106 {paper_box(ftcr_box)} entry £'],
              [[money(report['actual_foreign_tax']), money(report['calculated_credit']), return_amount(report['sa106'][0])]],
              [172, 176, 175])
        filing_instruction = ftcr_filing_instruction(report)
        if filing_instruction:
            story.append(p(filing_instruction, 'small'))
        ordering_notes = ftcr_ordering_notes(report)
        if ordering_notes:
            status, comparison, income_base = ordering_notes
            story.extend((p(f'{status} {comparison}', 'small'), p(income_base, 'small')))
        if report['ftcr_unavailable_reason']:
            story.append(p(report['ftcr_unavailable_reason']))
    else:
        heading('Foreign Tax Credit Relief reporting choice')
        statement=('Confirmed application-calculated claim: '+money(report['approved_claim']) if choice==APPLICATION and report['approved_claim'] is not None else
            f'HMRC online calculation selected. Complete the online foreign-income and FTCR questions; paper SA106 {claim_label} is intentionally blank.' if choice==ONLINE else
            'Confirmation required. No valid current FTCR decision is saved; no application claim is approved.')
        story.append(p(statement))
        tax=report['actual_foreign_tax']
        table(['Actual foreign withholding','Calculated UK credit','Confirmed application claim',f'SA106 {paper_box(ftcr_box)} entry £'],
            [[money(tax),money(report['calculated_credit']),
              'Not applicable - HMRC online' if choice==ONLINE else 'Confirmation required' if report['approved_claim'] is None else money(report['approved_claim']),
              return_amount(report['sa106'][0])]],
            [132,130,143,118])
    heading('Any other overseas income and gains')
    overseas_rows=[['Gains on disposals of holdings in offshore funds',oig['box'].replace(' ',' box '),return_amount(oig),money(oig['exact'])]]
    misc_filing = foreign.miscellaneous_filing(report)
    for row in misc_filing:
        overseas_rows.append(list(row.values()))
    table(['Income','SA106','Return entry £','Calculation'],
        overseas_rows,
        [230,82,105,106])
    breakdown = foreign.miscellaneous_breakdown(report, misc_filing)
    if breakdown:
        heading('Foreign miscellaneous income by country')
        records(breakdown, [230, 140, 153])
    story.append(p('Non-reporting offshore fund disposal gains are income. They are excluded from the capital gains figures.','small'))
    if reference and report.get('supporting_computation_scope'):
        story.append(p('See the supporting capital gains computation with the same reference for the offshore disposal workings.', 'small'))
    gift_restriction = (report.get('liability') or {}).get('gift_aid', {}).get('ftcr_restriction_gbp')
    details = foreign.dividend_calculations(report)
    if details:
        heading(foreign.DETAIL_TITLE)
        records(details, [128, 82, 82, 72, 78, 81])
        story.append(p(foreign.DETAIL_NOTE, 'small'))
        if gift_restriction:
            story.append(p(foreign.gift_aid_credit_note(report), 'small'))
    if report.get('ftcr_reconciliation'):
        table(['Withholding to allowable credit', 'Amount', 'Reduction'],
              [[stage, money(amount), money(reduction) if reduction is not None else '']
               for stage, amount, reduction in report['ftcr_reconciliation']], [315, 104, 104],
              keep_together=bool(gift_restriction))

    story.append(CondPageBreak(175) if gift_restriction else PageBreak())
    heading('3. Capital gains')
    options, shares, unlisted, losses = capital_return_sections(report)
    def capital_value(row,count=False):
        if row['amount'] is None:return 'Unavailable'
        value=format(abs(row['amount']),',.0f')
        return value if count else ('-' if row['amount']<ZERO else '')+'£'+value
    def exact_net(rows):
        # Use exact reporting facts, never the separately rounded paper boxes.
        if rows[3]['exact'] is None or rows[4]['exact'] is None:return 'Unavailable'
        with localcontext(Context(prec=200)):
            value=rows[3]['exact']-rows[4]['exact']
            return ('-' if value<ZERO else '')+money(abs(value))
    other_assets = 'Options and futures' if reference else 'Standalone options'
    capital_groups = [('Listed shares', shares), (other_assets, options)]
    if unlisted:
        capital_groups.insert(1, ('Unlisted shares', unlisted))
    capital_rows = [[row['description'], *(capital_value(rows[i], i == 0) for _, rows in capital_groups)]
                    for i, row in enumerate(shares)]
    capital_rows.append(['Net gain / loss (exact)', *(exact_net(rows) for _, rows in capital_groups)])
    widths = [175, 116, 116, 116] if unlisted else [243, 140, 140]
    table(['Description', *(label for label, _ in capital_groups)], capital_rows, widths, numeric=True, bold_last=True)
    full_references = report['reporting_capital'].get('full_page_references', False)
    share_range, share_boxes = capital_references(shares, full_page_references=full_references)
    option_range, option_boxes = capital_references(options, full_page_references=full_references)
    story.append(p(f'Listed shares: SA108 boxes {share_range} {share_boxes} - Net gain/loss uses exact calculations, no rounding ','small'))
    if unlisted:
        unlisted_range, unlisted_boxes = capital_references(unlisted, full_page_references=full_references)
        story.append(p(f'Unlisted shares: SA108 boxes {unlisted_range} {unlisted_boxes}. Net gain/loss uses exact calculations.','small'))
    story.append(p(f'{other_assets}: boxes {option_range} {option_boxes}. Net gain/loss uses exact calculations, no rounding','small'))
    if reference and report.get('supporting_computation_scope'):
        story.append(p('In the supporting computation with the same reference, Schedule A covers listed and unlisted shares. '
                       'Schedules B and C cover purchased and written options. Schedule D covers futures where applicable.', 'small'))
    liability=report['liability']; capital=liability.get('capital_gains_tax') if liability else None
    with localcontext(Context(prec=200)):
        taxable=(capital['taxable_pre_30_october_gbp']+capital['taxable_post_30_october_gbp']) if capital else None
        extra=[['Net capital gain - calculation',money(capital['net_gains_gbp'] if capital else None)],
            ['Annual Exempt Amount used - calculation',money(capital['annual_exemption_used_gbp'] if capital else None)],
            ['Taxable capital gains - calculation',money(taxable)]]
        extra.extend([r['description']+' ('+r['box']+')',return_amount(r)+'; calculation '+money(r['exact'])] for r in losses)
    table(['Capital summary','GBP / return figure'],extra,[350,173])
    story.append(p(report['box51']['reason'],'small'))
    story.append(p('Counts use consolidated standalone disposals. Assignment/exercise transfers and offshore income gains are excluded. The detailed capital gains computation remains a separate download.','small'))
    heading('4. Estimated tax calculation')
    if liability is None:
        story.append(p(liability_unavailable_reason or 'Unavailable - complete the saved personal amounts and existing calculation requirements. The return figures above remain available as a draft.'))
    else:
        tax=liability['income_tax']
        with localcontext(Context(prec=200)):
            taxable_income=sum((tax[k] for k in ('taxable_non_savings','taxable_savings','taxable_dividends','dividend_allowance_used')),ZERO)
        confirmed=choice==APPLICATION and report['approved_claim'] is not None
        provisional='' if automatic or confirmed else 'Provisional '
        charge = liability.get('gift_aid', {}).get('additional_charge_gbp')
        gift_charge = [['Additional Gift Aid tax charge', money(charge)]] if charge else []
        table(['Existing calculation','Calculation Ammounts'],[
            ['Total income',money(tax['total_income'])],['Personal Allowance used',money(tax['personal_allowance_used'])],
            ['Taxable income after Personal Allowance',money(taxable_income)],
            ['Income Tax before FTCR',money(liability['income_tax_before_ftcr_gbp'])],
            ['Capital Gains Tax',money(capital['cgt_gbp'])],
            *gift_charge,
            ['Calculated FTCR claim' if automatic else 'Confirmed application FTCR' if confirmed else 'Provisionally calculated FTCR - HMRC calculation / confirmation pending',money(liability['ftcr_gbp'])],
            [provisional+'estimated total liability',money(liability['total_liability_gbp'])],
            ['Tax deducted outside imported records',money(liability['paye_gbp'])],
            ['Tax deducted from UK interest',money(liability.get('uk_interest_tax_deducted_gbp', ZERO))],
            ['Other recognised UK tax deducted (PID)',money(liability['uk_pid_tax_deducted_gbp'])],
            [provisional+'estimated balance before payments on account',money(liability['balance_after_supported_deductions_gbp'])]],
            [365,158])
        gift = gift_aid_rows(liability)
        pension = pension_relief_rows(liability)
        if pension:
            story.append(CondPageBreak(130))
            heading('Pension relief at source')
            table(['Pension relief figure', 'Amount'], [[label, money(value)] for label, value in pension],
                  [365, 158], numeric=True)
            story.append(p(ANNUAL_ALLOWANCE_NOTE, 'small'))
        if gift:
            story.append(CondPageBreak(145))
            heading('Gift Aid')
            story.append(p(GIFT_AID_NOTE, 'small'))
            table(['Gift Aid figure', 'Amount'], [[label, money(value)] for label, value in gift],
                  [365,158], numeric=True)
    story.append(p('Loss and credit entries that depend on the personal calculation remain pending.' if liability_unavailable_reason else
                   'Development preview. Use a reviewed annual policy for filing figures.' if draft_only else
        'These are existing exact-ledger estimates, displayed to pennies, not HMRC final liability. Payments on account, National Insurance and other unsupported charges/reliefs are excluded. Retained history/coverage qualifications still apply.','small'))
    output=BytesIO()
    def footer(canvas,doc):
        canvas.saveState();canvas.setStrokeColor(colors.HexColor('#CBD6DD'))
        canvas.line(36,34,A4[0]-36,34);canvas.setFont('SummaryRegular',7)
        canvas.setFillColor(navy);canvas.drawString(36,22,('Draft annual reporting - ' if draft_only else 'Self Assessment filing aid - ')+label)
        if reference:
            canvas.drawCentredString(A4[0] / 2 + 35, 22, reference)
        canvas.drawRightString(A4[0]-36,22,'Page '+str(doc.page));canvas.restoreState()
    doc=SimpleDocTemplate(output,pagesize=A4,leftMargin=36,rightMargin=36,topMargin=32,bottomMargin=45,
        title='Self Assessment Tax Summary - '+label,author='UK CGT Calculator',
        keywords=('Policy SHA256: '+(report.get('policy_snapshot') or {}).get('sha256','not recorded')
                  + '; Reporting policy SHA256: '+revision['sha256']))
    doc.build(story,onFirstPage=footer,onLaterPages=footer,
        canvasmaker=lambda *a,**kw:Canvas(*a,**dict(kw,invariant=1)))
    return output.getvalue()
