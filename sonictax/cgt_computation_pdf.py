# Copyright (C) 2026 TheBlueSonic-Coder
# SPDX-License-Identifier: GPL-3.0-only

"""Supporting CGT presentation only: existing snapshot -> CSV facts -> PDF."""
import csv
import io
import re
from decimal import Context, Decimal, ROUND_HALF_UP, localcontext
from html import escape

from share_export import share_computation_csv, validate_snapshot, ShareCsvUnavailable
from option_export import option_computation_csv
from futures_export import futures_rows
from application_presenter import FX_METHODS, documented_dissolutions, money
from cgt_computation_workings import disposal_workings
from cgt_return_bridge import return_bridge
from computation_provenance import computation_snapshot
from return_reporting import fund_classification_notes
from cgt_matching.sa108_reporting import (
    LISTED_SHARES, OFFSHORE_INCOME_GAIN, UNLISTED_SHARES, has_sa108_policy)


WARNING = 'DRAFT \u2014 NOT VERIFIED FOR HMRC FILING'
QUALIFIED_NOTICE = 'COMPUTATION WITH QUALIFICATIONS'
FIELDS = ('proceeds_gbp', 'total_cost_gbp', 'gross_gains_gbp', 'gross_losses_gbp', 'gain_loss_gbp')
LABELS = ('Proceeds £', 'Allowable costs £', 'Gross gains £', 'Gross losses £', 'Net £')
PENNY = Decimal('0.01')


def _number(value):
    return None if value in (None, '') else Decimal(str(value))


def _rounded(value):
    if value is None:
        return None
    with localcontext(Context(prec=200)):
        return value.quantize(PENNY, rounding=ROUND_HALF_UP)


def _money(value):
    return '' if value is None else format(_rounded(value), ',.2f')


def _quantity(value):
    if value in (None, ''):
        return ''
    digits = format(_number(value), 'f')
    return digits.rstrip('0').rstrip('.') if '.' in digits else digits


def _date(value):
    parts = str(value or '').split(';')
    return ', '.join(
        date[8:10] + '/' + date[5:7] + '/' + date[2:4]
        if re.fullmatch(r'\d{4}-\d{2}-\d{2}', date) else date
        for date in map(str.strip, parts) if date
    )


def _matched(row, rule):
    quantity = _number(row.get(rule + '_quantity'))
    cost = _number(row.get(rule + '_cost_gbp'))
    return f'{_quantity(quantity)} / {_money(cost)}' if quantity or cost else ''


def _qualification_text(message):
    """Keep the calculation qualification without its inline audit identifiers."""
    message = re.sub(r'^(\d+ disposal\(s\) excluded from capital shares): .*', r'\1.', message)
    message = re.sub(r'(Uncalculated non-share instrument: [A-Z]+) contract \d+ \([^)]*\)', r'\1', message)
    message = re.sub(r'\b[Cc]ontract \d+ \(([^)]*)\)', r'\1', message)
    message = re.sub(r'\b([Cc]ontract) \d+\b', r'\1', message)
    message = re.sub(r"SourceRef\(canonical_id='\d+', version_id='\d+'\)", 'source evidence', message)
    message = re.sub(r'\s*\[(?:\d+:\d+)(?:;\s*\d+:\d+)*\]', '', message)
    return message.strip()


def _reviewer_text(value):
    """Translate report text and omit references that only the application can resolve."""
    text = str(value if value is not None else '')
    text = re.sub(r'\b(?:PoolKey|SourceRef|OptionContractIdentity)\([^)]*\)', 'broker record', text)
    text = re.sub(r'\s*\[(?:\d+:\d+)(?:;\s*\d+:\d+)*\]', '', text)
    text = re.sub(r'\b(?:source|source record|version)\s*[:#]?\s*\d+:\d+\b',
                  'broker record', text, flags=re.IGNORECASE)
    text = re.sub(r'\bIBKR:[\w:.-]+', 'the broker record', text)
    text = re.sub(r'\b(?:conid|canonical[ _-]?id|version[ _-]?id|source[ _-]?id)\s*[:=#]?\s*\d+\b',
                  'broker record', text, flags=re.IGNORECASE)
    text = re.sub(r'\b(?:Database\s+)?SHA-?256\s*[:=]?\s*[a-f\d]{64}\b', '', text, flags=re.IGNORECASE)
    text = re.sub(r'\b\d+\s+v\d+\b|(?<![\w:/])\d{3,}:\d{3,}(?![\w:/])', '', text)
    text = re.sub(r'\s*(?:See|Open|Go to) (?:Results & Review|Investor Information|Advanced Settings)\b[^.]*\.?', '',
                  text, flags=re.IGNORECASE)
    for original, replacement in (
        ('replay computation only', 'calculation based on the available option transactions'),
        ('Canonical reporting facts unavailable', 'Full reporting details are unavailable'),
        ('bridge transfer', 'transfer of option cost or premium'),
        ('broker source versions', 'broker records'),
        ('source versions', 'broker records'),
        ('source evidence', 'broker records'),
        ('standalone disposals', 'separate disposals'),
        ('scope cutoff', 'end of the period covered'),
        ('Uncalculated non-share instrument: BILL', 'Treasury bill calculation unavailable'),
        ('broker conid', 'broker record'),
        ('See the detailed share computation CSV.', ''),
    ):
        text = text.replace(original, replacement)
    return text.strip()


def _sum_available(values):
    return None if any(v is None for v in values) else sum(values, Decimal(0))


def _row_value(row, field):
    gain = _number(row.get('gain_loss_gbp'))
    if field == 'gross_gains_gbp':
        return None if gain is None else max(gain, Decimal(0))
    if field == 'gross_losses_gbp':
        return None if gain is None else max(-gain, Decimal(0))
    return _number(row.get(field))


def _schedule(key, label, letter, rows, has_transfers, category, notes, canonical, *,
              non_blocking=(), verified_nil=False):
    known_empty = (has_transfers or verified_nil) and canonical and not rows
    available = bool(rows) or known_empty
    totals = {f: _sum_available([_row_value(r, f) for r in rows]) if available else None for f in FIELDS}
    notes = list(dict.fromkeys(_qualification_text(note) for note in notes))
    if verified_nil:
        notes = [note for note in notes if not note.startswith((
            'No classified capital share disposals are available to export.',
            f'No {key} option computation rows are available.'))]
    incomplete = (category.requirements or category.technical_error or not canonical
        or any(v is None for v in totals.values()) or any(
            r.get('contracts') in (None, '') for r in rows if key != 'shares'))
    if not available:
        status = 'Unavailable'
    elif incomplete:
        status = 'Provisional / partially excluded'
    elif notes:
        status = 'Available with qualifications'
    else:
        status = 'Available and complete calculations'
    draft = not available or bool(incomplete) or any(note not in non_blocking for note in notes)
    return dict(key=key, label=label, letter=letter, rows=rows, totals=totals,
        status=status, notes=notes, available=available, canonical=canonical, draft=draft, verified_nil=verified_nil)


def computation_model(directory, year, method, result, sources, *, annual_report=None):
    """Keep exact exported facts; sum existing amounts, never derive a gain."""
    validate_snapshot(directory, year, method, result)
    if annual_report is not None and (annual_report['year'] != year or
            annual_report.get('computation_snapshot') != computation_snapshot(result)):
        raise ShareCsvUnavailable('The annual summary and supporting calculation use different snapshots.')
    if getattr(result, 'partial_share_pools', False):
        raise ShareCsvUnavailable('The combined CGT computation requires resolution of the excluded holdings.')
    categories = []
    listed_nil = False
    saved_assumption_notes = set()
    dissolutions = documented_dissolutions(result, sources)
    with localcontext(Context(prec=200)):
        for key, label, letter in (('shares', 'Listed shares', 'A'),
                ('purchased', 'Purchased / holder options', 'B'), ('written', 'Written options', 'C')):
            category = getattr(result, 'shares' if key == 'shares' else key + '_options')
            notes = [q.message for q in category.requirements + category.qualifications]
            if category.technical_error:
                notes.append(category.technical_error)
            exported = []
            try:
                raw = (share_computation_csv(directory, year, method, result, sources) if key == 'shares'
                    else option_computation_csv(directory, year, method, result, sources, key))
                exported = list(csv.DictReader(io.StringIO(raw.decode('utf-8-sig'))))
            except ShareCsvUnavailable as error:
                notes.append(str(error))
            # CSV boilerplate is not itself an unresolved calculation question.
            for row in exported:
                notes.extend(n for n in row.get('qualifications', '').split(' | ')
                    if n and not n.startswith(('Available capital share disposals only;', 'Available standalone ',
                                                'Assignment/exercise bridge transfers are excluded from standalone gains;')))
            rows = [r for r in exported if r.get('row_type') != 'bridge_exclusion']
            if key == 'shares':
                non_blocking = {_qualification_text(q.message) for q in category.qualifications
                                if q.code == 'etf_assumption'}
                share = result.share_calculation
                saved_assumptions = {use['source'] for use in getattr(share, 'decision_uses', ())
                                     if use.get('classification_state') == 'assumed' and use.get('user_confirmed')}
                saved_assumption_notes = {_qualification_text(q.message) for q in category.qualifications
                                          if q.code == 'etf_assumption' and q.source_refs
                                          and set(q.source_refs) <= saved_assumptions}
                exclusions = share.reporting.exclusions if share is not None else ()
                if exclusions and all(e.tax_treatment == OFFSHORE_INCOME_GAIN for e in exclusions):
                    # Each disposal and its treatment are shown in the separate disclosure.
                    disclosure = f'{len(exclusions)} disposal(s) excluded from capital shares.'
                    notes = [note for note in notes if _qualification_text(note) != disclosure]
                listed = [r for r in rows if r.get('sa108_category') == LISTED_SHARES]
                unlisted = [r for r in rows if r.get('sa108_category') == UNLISTED_SHARES]
                omitted = len(rows) - len(listed) - len(unlisted)
                if omitted:
                    notes.append(f'{omitted} capital disposal(s) outside the listed and unlisted share categories. '
                                 'See the detailed share computation CSV.')
                listed_nil = (share is not None and not category.requirements and not category.technical_error
                              and not any(f.category == LISTED_SHARES for f in share.reporting.disposals))
                if listed or not unlisted:
                    schedule = _schedule(key, label, letter, listed, False, category, notes, True,
                                         non_blocking=non_blocking, verified_nil=listed_nil)
                    schedule['sa108_population'] = 'listed'
                    categories.append(schedule)
                if unlisted:
                    schedule = _schedule(key, 'Unlisted shares', letter, unlisted, False,
                                         category, notes, True, non_blocking=non_blocking)
                    schedule['sa108_population'] = 'unlisted'
                    categories.append(schedule)
            else:
                canonical = result.option_calculation is not None and result.option_calculation.reporting is not None
                transfers = len(exported) - len(rows)
                verified_nil = (
                    canonical and result.option_calculation.provisional is None
                    and category.result is not None and not category.requirements and not category.technical_error
                    and not any(f.asset_kind == key + '_option' for f in result.option_calculation.reporting.disposals))
                schedule = _schedule(key, label, letter, rows, bool(transfers), category, notes, canonical,
                                     verified_nil=verified_nil)
                schedule['sa108_population'] = 'other'
                if transfers:
                    if key == 'purchased':
                        event = 'exercise transfer' if transfers == 1 else 'exercise transfers'
                        explanation = 'The associated option cost is included in the cost of the shares acquired.'
                    else:
                        event = 'assignment transfer' if transfers == 1 else 'assignment transfers'
                        explanation = 'The associated premium is included in the cost or proceeds of the related share transaction.'
                    schedule['transfer_explanation'] = (
                        f'{transfers} {event} omitted from the separate option figures. {explanation}')
                categories.append(schedule)
        futures = getattr(result, 'futures', None)
        exempt_contracts = sorted({event.contract.symbol for event in futures.result.events if event.exempt}) if (
            futures and futures.result) else []
        if futures and (futures.result is None or futures.requirements or futures.technical_error or futures.qualifications or
                        exempt_contracts or futures.result and futures.result.rows):
            notes = [q.message for q in futures.requirements + futures.qualifications]
            if exempt_contracts:
                notes.append('Reviewed exempt futures: ' + ', '.join(exempt_contracts) + '.')
            if futures.technical_error:
                notes.append(futures.technical_error)
            verified_nil = (
                futures.result is not None and not futures.result.rows and not futures.requirements
                and not futures.technical_error and not futures.qualifications)
            schedule = _schedule('futures', 'Futures', 'D', list(futures_rows(futures)),
                                 False, futures, notes, True, verified_nil=verified_nil)
            schedule['sa108_population'] = 'other'
            categories.append(schedule)
        included = [c for c in categories if c['available']]
        for schedule in included:
            if schedule['key'] == 'shares' and schedule['rows']:
                category = schedule['rows'][0]['sa108_category']
                schedule['dissolutions'] = tuple(item.explanation() for item in dissolutions.values()
                                                 if item.fact.category == category)
        combined = {f: _sum_available([c['totals'][f] for c in included]) if included else None for f in FIELDS}
        draft = any(c['draft'] for c in categories) or not has_sa108_policy(year)
        model = dict(year=year, year_label='{}/{}'.format(year, str(year + 1)[-2:]), method=method,
            categories=categories, combined=combined, listed_nil=listed_nil,
            included=[c['label'] for c in included], draft=draft,
            saved_assumption_notes=saved_assumption_notes,
            fund_classification_notes=fund_classification_notes(result, include_income=False))
        disposal_workings(model, result, sources)
        if annual_report is not None:
            model['computation_reference'] = annual_report.get('computation_reference')
            model['policy_qualifications'] = annual_report.get('policy_qualifications', ())
            model['companion_annual_summary'] = annual_report.get('companion_annual_summary')
            if not annual_report.get('tax_basis_needs_review'):
                bridge = model['return_bridge'] = return_bridge(model, annual_report)
                model['draft'] = model['draft'] or bridge['unreconciled']
    validate_snapshot(directory, year, method, result)
    return model


def render_computation(model):
    """Render compact financial schedules from the existing calculation facts."""
    from pathlib import Path

    import reportlab
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_RIGHT
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    from reportlab.platypus import CondPageBreak, LongTable, PageBreak, Paragraph, SimpleDocTemplate, Spacer, TableStyle

    fonts = Path(reportlab.__file__).parent / 'fonts'
    for name, filename in (('CGT', 'Vera.ttf'), ('CGT-Bold', 'VeraBd.ttf')):
        if name not in pdfmetrics.getRegisteredFontNames():
            pdfmetrics.registerFont(TTFont(name, str(fonts / filename)))

    navy = colors.HexColor('#1C2D42')
    grey = colors.HexColor('#617082')
    pale = colors.HexColor('#EAF0F5')
    line = colors.HexColor('#DCE2E8')
    red = colors.HexColor('#A12C26')
    styles = {
        'heading': ParagraphStyle('cgt_h', fontName='CGT-Bold', fontSize=16,
                                  leading=19, spaceAfter=8, textColor=navy, keepWithNext=True),
        'sub': ParagraphStyle('cgt_s', fontName='CGT-Bold', fontSize=10,
                              leading=13, spaceAfter=5, textColor=navy, keepWithNext=True),
        'body': ParagraphStyle('cgt_b', fontName='CGT', fontSize=8,
                               leading=11, spaceAfter=5, textColor=navy),
        'cell': ParagraphStyle('cgt_c', fontName='CGT', fontSize=7, leading=9, textColor=navy),
        'head': ParagraphStyle('cgt_hd', fontName='CGT-Bold', fontSize=7, leading=9, textColor=navy),
        'num': ParagraphStyle('cgt_n', fontName='CGT', fontSize=7, leading=9,
                              alignment=TA_RIGHT, textColor=navy, splitLongWords=False),
        'sumcell': ParagraphStyle('cgt_sc', fontName='CGT', fontSize=9, leading=12, textColor=navy),
        'sumhead': ParagraphStyle('cgt_sh', fontName='CGT-Bold', fontSize=9, leading=12, textColor=navy),
        'sumnum': ParagraphStyle('cgt_sn', fontName='CGT', fontSize=9, leading=12,
                                 alignment=TA_RIGHT, textColor=navy, splitLongWords=False),
        'warning': ParagraphStyle('cgt_w', fontName='CGT-Bold', fontSize=10,
                                  leading=13, spaceAfter=8, textColor=red),
    }

    def p(value, style='body'):
        text = _reviewer_text(value)
        return Paragraph(escape(text).replace('\n', '<br/>'), styles[style])

    def numeric_cell(value, style, width):
        text = _reviewer_text(value)
        settings = styles[style]
        longest = max((pdfmetrics.stringWidth(word, settings.fontName, settings.fontSize)
                       for word in text.split()), default=0)
        if longest > width:
            settings = settings.clone('cgt_fitted_number', fontSize=settings.fontSize * width / longest)
        return Paragraph(escape(text).replace('\n', '<br/>'), settings)

    def with_cost_notes(label, row):
        lines = [label or '']
        for reason, amount, detail in row.get('cost_notes', ()):
            sign = '-' if amount < 0 else '+' if reason.startswith('Option premium adjustment') else ''
            lines.append(' · '.join(filter(None, (f'{reason} {sign}£{_money(amount.copy_abs())}', detail))))
        return '\n'.join(lines)

    width, height = landscape(A4)
    margin = 29
    usable = width - 2 * (margin + 6)  # SimpleDocTemplate adds frame padding.

    def section(title, introduction='', *, style='heading', gap=8, table_space=60, new_page=False):
        heading = p(title, style)
        heading.keepWithNext = False
        paragraphs = [heading] + ([p(introduction)] if introduction else [])
        if new_page:
            return [PageBreak(), *paragraphs]
        leading = sum(item.wrap(usable, height)[1] + item.getSpaceAfter() for item in paragraphs)
        # Reserve the column headings and initial rows without keeping the whole table together.
        return [CondPageBreak(gap + leading + table_space), Spacer(1, gap), *paragraphs]

    def table(headers, rows, weights, numeric, *, total=None, summary=False, caption=None):
        head, cell, number = ('sumhead', 'sumcell', 'sumnum') if summary else ('head', 'cell', 'num')
        widths = [usable * weight / sum(weights) for weight in weights]

        def cells(values, text_style):
            return [numeric_cell(value, number, widths[i] - 6.1) if i in numeric else p(value, text_style)
                    for i, value in enumerate(values)]

        data = [[p(heading, head) for heading in headers]]
        data.extend(cells(values, cell) for values in rows)
        if total is not None:
            data.append(cells(total, head))
        header = 1 if caption else 0
        if caption:
            data.insert(0, [p(caption, 'sub')] + [''] * (len(headers) - 1))
        t = LongTable(data, colWidths=widths, repeatRows=header + 1, hAlign='LEFT')
        commands = [
            ('BACKGROUND', (0, header), (-1, header), pale),
            ('LINEBELOW', (0, header), (-1, header), .65, navy),
            ('LINEBELOW', (0, header + 1), (-1, -1), .2, line),
            ('VALIGN', (0, 0), (-1, -1), 'TOP'),
            ('LEFTPADDING', (0, 0), (-1, -1), 3),
            ('RIGHTPADDING', (0, 0), (-1, -1), 3),
            ('TOPPADDING', (0, 0), (-1, -1), 5 if summary else 2),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 5 if summary else 2),
        ]
        if caption:
            commands.append(('SPAN', (0, 0), (-1, 0)))
        if total is not None:
            commands.extend([
                ('BACKGROUND', (0, -1), (-1, -1), pale),
                ('LINEABOVE', (0, -1), (-1, -1), .6, navy),
                ('NOSPLIT', (0, -2), (-1, -1)),
            ])
            if len(headers) > 6 and total[0].startswith('Total ('):
                commands.append(('SPAN', (0, -1), (2, -1)))
        t.setStyle(TableStyle(commands))
        return t

    categories = model['categories']
    summary_weights = [2.5, 1.2, 1.2, 1.2, 1.2, 1.2]
    summary_numeric = {1, 2, 3, 4, 5}

    def amounts(values):
        return [_money(values[field]) for field in FIELDS]

    output = io.BytesIO()
    method_label = next((label for label, code in FX_METHODS.items() if code == model['method']), 'GBP conversion')
    doc = SimpleDocTemplate(output, pagesize=(width, height), leftMargin=margin, rightMargin=margin,
                            topMargin=38, bottomMargin=30, title='Supporting CGT Computation ' + model['year_label'],
                            author='UK Investment Tax Calculator')
    story = [p('Supporting Capital Gains Computation', 'heading'),
             p(f"UK tax year {model['year_label']}  |  Exchange rates: {method_label}", 'sub')]
    reference = model.get('computation_reference')
    if reference:
        story.append(p(f'Computation reference {reference}'))
    for note in model.get('policy_qualifications', ()):
        story.append(p(note, 'warning'))
    if model.get('companion_annual_summary'):
        story.append(p('Use the annual tax summary with the same reference for the corresponding return entries.'))
    saved_assumption_notes = model.get('saved_assumption_notes', ())
    qualified = any(c['status'] == 'Available with qualifications' and
                    any(note not in saved_assumption_notes for note in c['notes']) for c in categories)
    if model['draft']:
        story.append(p(WARNING, 'warning'))
    elif qualified:
        story.append(p(QUALIFIED_NOTICE, 'sub'))
    bridge = model.get('return_bridge')
    if bridge and bridge['unreconciled']:
        story.append(p('The source schedules and annual return entries contain a reconciliation difference.', 'warning'))
    summary_rows = [[c['label'] + '\n' + c['status'], *amounts(c['totals'])] for c in categories]
    combined_label = 'Combined available categories' if len(model['included']) == len(categories) else 'PARTIAL COMBINED'
    story += [p('Annual capital gains summary', 'sub'),
              table(['Component / calculation status', *LABELS], summary_rows, summary_weights, summary_numeric,
                    total=[combined_label, *amounts(model['combined'])], summary=True),
              Spacer(1, 8)]
    if len(model['included']) != len(categories):
        story.append(p('Combined includes: ' + (', '.join(model['included']) or 'no available categories') + '.'))
    if model.get('fund_classification_notes'):
        story.append(p('Fund disposal classification', 'sub'))
        story.extend(p(note) for note in model['fund_classification_notes'])
    story += [
        p('Notes on this computation', 'sub'),
        p('Disposal references link the matching quantities and costs to the supporting workings. '
          'Fees are included in total allowable costs. Premium adjustments and rebates are already reflected in '
          'the figures shown. Offshore income gains are outside the capital gain totals.'),
        p('GBP amounts are shown to the nearest penny. Totals use the amounts before rounding. '
          'Blank amounts indicate an unavailable figure or no allocation in that matching column.'),
        p('Share costs or proceeds include relevant option assignment and exercise amounts. '
          'Written option results appear in the original grant year.'),
    ]

    notes = {}
    for c in categories:
        for note in c['notes']:
            if model.get('share_exclusions') and re.fullmatch(r'\d+ disposal\(s\) excluded from capital shares\.', note):
                continue
            notes.setdefault(note, []).append(c['label'])
    for note, labels in notes.items():
        story.append(p(f"{' / '.join(labels)} - {note}"))
    explanations = [f"{c['label']} - {c['transfer_explanation']}" for c in categories
                    if c.get('transfer_explanation')]
    if explanations:
        story += [*section('Option transfers reflected in shares', style='sub', gap=4, table_space=25),
                  *(p(explanation) for explanation in explanations)]
    if model.get('share_exclusions'):
        story += [*section('Disposals outside the capital shares schedules', style='sub', gap=4),
                  table(['Date sold', 'Investment', 'Quantity', 'Reason'], [
                      [_date(day), investment, _quantity(quantity), reason]
                      for day, investment, quantity, reason in model['share_exclusions']],
                      [90, 260, 110, 310], {2})]

    if bridge and (bridge['capital'] or bridge['offshore'] or model['offshore_gain_rows']):
        story += section('Source-to-return reconciliation',
                         'The check uses the amounts before rounding. Calculation amounts are displayed to pennies. '
                         'Use the paper column for the mapped whole-pound entries. Existing coverage and filing qualifications apply.',
                         new_page=True)

        def control_row(row):
            count = row['measure'] == 'Disposals'
            figures = ['Pending' if row[key] is None else
                       f"{row[key]:,.0f}" if count or key == 'paper' else money(row[key])
                       for key in ('source', 'annual', 'paper')]
            return [row['box'], row['measure'], *figures, row['status']]

        headings = ['Return box', 'Measure', 'Source calculation', 'Annual calculation', 'Paper entry', 'Check']
        weights = [120, 155, 120, 120, 100, 95]
        for title, rows in bridge['capital']:
            story += [*section(title, style='sub', gap=3, table_space=38),
                      table(headings, [control_row(row) for row in rows], weights, {2, 3, 4})]
        offshore = bridge['offshore']
        if offshore or model['offshore_gain_rows']:
            story += section('Offshore income gains outside SA108', style='sub', gap=4, table_space=38)
            if model['offshore_gain_rows']:
                story.append(table(['Disposal date', 'Investment', 'Quantity', 'Proceeds £', 'Allowable costs £', 'Income gain £'],
                    [[_date(row['day']), row['investment'], _quantity(row['quantity']),
                      money(row['proceeds']), money(row['cost']), money(row['gain'])]
                     for row in model['offshore_gain_rows']], [100, 230, 85, 105, 100, 95], {2, 3, 4, 5}))
                story.append(Spacer(1, 5))
            if offshore:
                story.append(table(headings, [control_row(offshore)], weights, {2, 3, 4}))
            else:
                story.append(p('The offshore gain return entry is unavailable for this calculation.'))
        if model.get('companion_annual_summary'):
            story.append(Spacer(1, 6))
            story.append(p('The matching annual tax summary shows the foreign income and withholding by treatment, '
                           'the foreign tax credit limits and the applicable SA106 entries.'))
    elif reference:
        story.append(p('A source-to-return reconciliation is pending because annual return entries are unavailable.'))

    previous_letter = None
    for c in categories:
        letter = c['letter']
        story += section(f"Schedule {letter} - {c['label']}", c['status'],
                         table_space=60 if c['rows'] or c['available'] else 18,
                         new_page=letter != previous_letter)
        previous_letter = letter
        if not c['rows']:
            story.append(p('No standalone disposals.' if c['available']
                           else 'No financial rows available. See Notes on this computation for qualifications.'))
            if c['available']:
                story += [Spacer(1, 5), table(['Category', *LABELS], [], summary_weights, summary_numeric,
                                            total=['Total (0 rows)', *amounts(c['totals'])], summary=True)]
            continue

        totals = c['totals']
        row_count = len(c['rows'])
        count = f"Total ({row_count} {'row' if row_count == 1 else 'rows'})"
        if c['key'] == 'futures':
            headers = ['Ref', 'Disposal date', 'Contract', 'Quantity', 'Proceeds £', 'Other cash cost £',
                       'Commission £', 'Allowable costs £', 'Gain / loss £']
            weights = [35, 68, 140, 65, 82, 82, 77, 95, 88]
            numeric = {3, 4, 5, 6, 7, 8}
            rows = [[row.get('reference'), _date(row['disposal_date']), row['contract'], _quantity(row['contracts']),
                     _money(row['proceeds_gbp']), _money(row.get('acquisition_cost_gbp')),
                     _money(row.get('disposal_fees_gbp')), _money(row['total_cost_gbp']), _money(row['gain_loss_gbp'])]
                    for row in c['rows']]
            total = [count, '', '', '', _money(totals['proceeds_gbp']), '', '', _money(totals['total_cost_gbp']),
                     _money(totals['gain_loss_gbp'])]
        elif c['key'] == 'written':
            headers = ['Ref', 'Grant date', 'Resolution', 'Option series', 'Contracts', 'Premium £',
                       'Closing cost £', 'Grant and closing fees £', 'Total cost £', 'Gain / loss £', 'Event']
            weights = [37, 63, 64, 134, 48, 72, 67, 63, 68, 70, 84]
            numeric = {4, 5, 6, 7, 8, 9}
            rows = [[
                row.get('reference'), _date(row.get('grant_date')), _date(row.get('resolution_dates')),
                with_cost_notes(row.get('display_name') or row.get('option_series'), row),
                _quantity(row.get('contracts')), _money(_number(row.get('standalone_grant_premium_gbp'))),
                _money(_number(row.get('closing_costs_excluding_fees_gbp'))), _money(_number(row.get('disposal_fees_gbp'))),
                _money(_number(row.get('total_cost_gbp'))), _money(_number(row.get('gain_loss_gbp'))),
                (row.get('event_type') or '').replace('_adjustment', '').replace('_', ' ').replace(';', ' / '),
            ] for row in c['rows']]
            total = [count, '', '', '', '', _money(totals['proceeds_gbp']), '', '', _money(totals['total_cost_gbp']),
                     _money(totals['gain_loss_gbp']), '']
        else:
            shares = c['key'] == 'shares'
            headers = ['Ref', 'Disposal date', 'Investment / option series', 'Quantity' if shares else 'Contracts',
                       'Proceeds £', 'Same-day matching\nQty / cost £', '30-day matching\nQty / cost £',
                       'Section 104 matching\nQty / cost £']
            weights = [32, 53, 83 if shares else 128, 54, 62, 88, 82, 97]
            if shares:
                headers.append('Later acquisition\nQty / cost £')
                weights.append(79)
            headers += ['Disposal fees £', 'Total allowable\ncost £', 'Gain / loss £']
            weights += [60, 78, 68]
            numeric = set(range(3, len(headers)))
            rows = [[
                row.get('reference'), _date(row.get('disposal_date')),
                with_cost_notes(row.get('display_name') or (row.get('ticker') if shares else row.get('option_series')), row),
                _quantity(row.get('quantity' if shares else 'contracts')), _money(_number(row.get('proceeds_gbp'))),
                _matched(row, 'same_day'), _matched(row, 'thirty_day'), _matched(row, 'section_104'),
                *([_matched(row, 'subsequent_acquisition')] if shares else []),
                _money(_number(row.get('disposal_fees_gbp'))),
                _money(_number(row.get('total_cost_gbp'))), _money(_number(row.get('gain_loss_gbp'))),
            ] for row in c['rows']]
            total = [count, '', '', '', _money(totals['proceeds_gbp']), *([''] * (5 if shares else 4)),
                     _money(totals['total_cost_gbp']), _money(totals['gain_loss_gbp'])]
        story.append(table(headers, rows, weights, numeric, total=total))
        if c.get('dissolutions'):
            story += [Spacer(1, 10), p('Documented dissolutions', 'sub')]
            story.extend(p(explanation) for explanation in c['dissolutions'])

    if model.get('allocations'):
        story += [*section('Disposal cost workings',
                    'The references identify disposals in the main schedules. For pooled matches, allocated cost uses '
                    'the matched quantity divided by the pool quantity, applied to the pool cost. '
                    'Any excess reportable income allocated specifically to the disposal is shown separately. '
                    'The Section 104 appendix shows the dated pool movements.', new_page=True),
                  table(['Ref', 'Matching rule', 'Acquisition date', 'Matched quantity', 'Pool quantity before',
                         'Pool cost before £', 'Allocated cost £'], [
                      [a['reference'], with_cost_notes(a['rule'], a), ', '.join(_date(day) for day in a['days'] if day),
                       _quantity(a['quantity']), _quantity(a['pool_quantity']),
                       _money(a['pool_cost']) + (f"\n+ {_money(a['specific_cost'])} excess reportable income"
                                                if a['specific_cost'] else ''),
                       _money(a['cost'])]
                      for a in model['allocations']], [48, 200, 98, 87, 90, 130, 110], {3, 4, 5, 6})]
    if model.get('share_pools') or model.get('option_pools'):
        story += section('Section 104 supporting appendix',
                         'Earlier movements support the opening balance carried from the previous tax year. '
                         'Where quantities have been restated for a share split, the split is shown with the investment.',
                         new_page=True)
        if model.get('corporate_actions'):
            story += [*section('Linked corporate actions', style='sub', gap=0),
                      table(['Ref', 'Date', 'Event', 'Original investment', 'Investment received'], [
                          [ref, _date(day), kind, original, received]
                          for ref, day, kind, original, received in model['corporate_actions']],
                          [58, 90, 126, 250, 250], set()), Spacer(1, 8)]
        for label, pools in (('Share pools', model['share_pools']), ('Purchased-option pools', model['option_pools'])):
            if not pools:
                continue
            introduction = ('Dated option balances follow recorded acquisitions, disposals and transfers. '
                            'The disposal workings show the pool cost used for each match.'
                            if label == 'Purchased-option pools' else '')
            story += section(label, introduction, style='sub', gap=0, table_space=75)
            for pool in pools:
                caption = '\n'.join([pool['label'], *(f'{_date(day)} — {new} for {old} share split, quantities restated'
                                      for day, new, old in pool['splits'])])
                story += [table(['Date', 'Pool movement', 'Quantity change', 'Cost change £', 'Running quantity',
                                 'Running cost £', 'Ref'], [
                    [_date(m['day']), with_cost_notes(m['kind'], m), _quantity(m['quantity_change']), _money(m['cost_change']),
                     _quantity(m['quantity']), _money(m['cost']), m['evidence']] for m in pool['lines']],
                    [73, 251, 96, 96, 105, 105, 50], {2, 3, 4, 5}, caption=caption), Spacer(1, 7)]
    if model.get('cash_costs'):
        story += [*section('Futures cash costs', style='sub'),
                  table(['Ref', 'Cash date', 'Type', 'Amount £'], [
                      [ref, _date(day), kind, _money(amount)]
                      for ref, day, kind, amount in model['cash_costs']],
                      [75, 125, 455, 115], {3})]

    def footer(canvas, document):
        canvas.saveState()
        canvas.setFillColor(grey)
        canvas.setFont('CGT', 7)
        canvas.drawString(margin, height - 20, f"Supporting CGT computation | {model['year_label']} | {method_label}")
        if reference:
            canvas.drawRightString(width - margin, height - 20, reference)
        canvas.drawRightString(width - margin, 14, 'Page ' + str(document.page))
        if model['draft']:
            canvas.setFillColor(red)
            canvas.drawString(margin, 14, WARNING)
        elif qualified:
            canvas.drawString(margin, 14, QUALIFIED_NOTICE)
        canvas.restoreState()

    doc.build(story, onFirstPage=footer, onLaterPages=footer)
    return output.getvalue()


def supporting_cgt_pdf(directory, year, method, result, sources, *, annual_report=None):
    model = computation_model(directory, year, method, result, sources, annual_report=annual_report)
    payload = render_computation(model)
    validate_snapshot(directory,year,method,result)
    return payload
