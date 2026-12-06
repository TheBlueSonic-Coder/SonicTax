# Copyright (C) 2026 TheBlueSonic-Coder
# SPDX-License-Identifier: GPL-3.0-only

"""Present year-end shares and purchased options from the current calculation."""
import re
from collections import defaultdict
from datetime import date, timedelta
from html import escape
from io import BytesIO

from application_presenter import FX_METHODS
from cgt_computation_pdf import _money, _quantity
from cgt_matching.database import _day, _timestamp_day, _verify_files
from cgt_matching.models import SourceRef
from cgt_matching.option_year_end import purchased_option_pools


def year_end_share_audit(result):
    """Use the annual share audit only when it covers the requested year end."""
    if (getattr(result, 'share_calculation', None) is None or result.partial_share_pools
            or result.shares.technical_error):
        return None
    share = result.share_calculation.calculation
    end = date(result.tax_year_start + 1, 4, 5)
    if share.tax_year_start == result.tax_year_start and share.database_result.calculation.disposals_through == end:
        return share.database_result
    return None


def year_end_option_replay(result):
    options = getattr(result, 'option_calculation', None)
    if options is None or options.provisional is not None or result.purchased_options.technical_error:
        return None
    end = date(result.tax_year_start + 1, 4, 5)
    if options.tax_year_start == result.tax_year_start and options.evidence_cutoff >= end + timedelta(days=30):
        return options.replay
    return None


def _source_index(sources):
    return {SourceRef(str(tid), str(vid)): record for (tid, vid), record in sources.items()}


def _share_symbol(attrs):
    symbol = attrs.get('symbol', '').strip()
    # Some corporate-action legs use a timestamp-prefixed temporary symbol.
    return symbol if attrs.get('assetCategory') == 'STK' and not re.match(r'^\d{14}', symbol) else ''


def share_pool_labels(db, audit, sources):
    """Resolve labels from dated, exact identities, including transfer-only pools."""
    if audit is None:
        return {}
    source_index = _source_index(sources)
    end = audit.calculation.disposals_through
    labels = defaultdict(list)
    for transactions in (audit.source_transactions, audit.calculation.inputs):
        for transaction in transactions:
            record = source_index.get(transaction.source)
            if record is not None and transaction.trade_date <= end:
                symbol = _share_symbol(record['attrs'])
                if symbol:
                    labels[transaction.key].append((transaction.trade_date, symbol))
    conid_keys = {pool.key.company_id.removeprefix('IBKR:conid:'): pool.key
                  for pool in audit.closing_pools_in_cutoff_units
                  if pool.quantity and pool.key not in labels and pool.key.company_id.startswith('IBKR:conid:')}
    if conid_keys:
        # Primary and supporting records are display evidence only. They are
        # never used to add positions, value cost, or change pool identity.
        for ref in audit.selected_versions:
            record = source_index.get(ref)
            if record is None:
                continue
            attrs = record['attrs']
            key, symbol = conid_keys.get(attrs.get('conid')), _share_symbol(attrs)
            if key is None or not symbol or record['kind'] not in ('trade', 'corporate_action'):
                continue
            try:
                day = (_day(attrs.get('tradeDate'), 'trade') if record['kind'] == 'trade'
                       else _timestamp_day(attrs.get('dateTime'), 'corporate action'))
            except ValueError:
                continue
            if day <= end:
                labels[key].append((day, symbol))
        accounts = {row[0] for row in db.execute('SELECT broker_account_id FROM accounts')}
        _, documents, _ = _verify_files(db, accounts)
        for document in documents.values():
            for statement in document.statements:
                for row in statement.ancillary_records:
                    if row.tag not in ('Transfer', 'OpenPosition'):
                        continue
                    attrs = row.attributes
                    key, symbol = conid_keys.get(attrs.get('conid')), _share_symbol(attrs)
                    if key is None or not symbol:
                        continue
                    raw_date = (attrs.get('date') if row.tag == 'Transfer'
                                else attrs.get('reportDate') or statement.attributes.get('toDate'))
                    try:
                        day = _day(raw_date, row.tag)
                    except ValueError:
                        continue
                    if day <= end:
                        labels[key].append((day, symbol))
    result = {}
    for key, evidence in labels.items():
        latest = max(day for day, _ in evidence)
        result[key] = ' / '.join(sorted({symbol for day, symbol in evidence if day == latest}))
    return result


def _share_rows(audit, labels):
    last_changes = {}
    end = audit.calculation.disposals_through
    for movement in audit.calculation.pool_movements:
        if movement.trade_date <= end and (movement.quantity_change or movement.cost_change):
            last_changes[movement.key] = max(movement.trade_date, last_changes.get(movement.key, date.min))
    for split in audit.quantity_basis_splits:
        if split.effective_date <= end and split.new_shares != split.old_shares:
            last_changes[split.key] = max(split.effective_date, last_changes.get(split.key, date.min))

    rows = []
    for pool in audit.closing_pools_in_cutoff_units:
        if pool.as_of != end or not pool.quantity:
            continue
        key = pool.key
        identity = ('IBKR conid ' + key.company_id.removeprefix('IBKR:conid:')
                    if key.company_id.startswith('IBKR:conid:') else key.company_id)
        label = labels.get(key, identity)
        if key.share_class != 'ordinary':
            label = f'{label} ({key.share_class})'
        last_change = last_changes.get(key)
        rows.append((label, f'{last_change:%d/%m/%Y}' if last_change else '-',
                     _quantity(pool.quantity), f'£{_money(pool.cost)}'))
    return sorted(rows, key=lambda row: row[0].casefold())


def _option_rows(replay, end, sources):
    pools, notes = purchased_option_pools(replay.holder_lifecycle, replay.reconciliation, end)
    source_index = _source_index(sources)
    symbols, underlying = {}, {}
    for event in replay.reconciliation.events:
        if event.position_kind != 'purchased' or event.event_date > end:
            continue
        contract = event.reconciliation_contract or event.contract
        attrs = source_index.get(event.source, {}).get('attrs', {})
        if event.contract == contract and attrs.get('symbol'):
            symbols[contract] = attrs['symbol']
        if event.contract.underlying_conid == contract.underlying_conid and attrs.get('underlyingSymbol'):
            underlying[contract] = attrs['underlyingSymbol']
    rows = []
    for pool in pools:
        contract = pool.contract
        label = symbols.get(contract)
        if not label:
            name = underlying.get(contract, f'IBKR option {contract.conid}')
            kind = 'Call' if contract.put_call == 'C' else 'Put'
            label = f'{name} {contract.expiry:%d/%m/%Y} {kind} {_quantity(contract.strike)} {contract.currency}'
        rows.append((label, f'{pool.last_change:%d/%m/%Y}',
                     _quantity(pool.quantity), f'£{_money(pool.cost_gbp)}', contract))
    counts = defaultdict(int)
    for label, *_ in rows:
        counts[label] += 1
    rows.sort(key=lambda row: (row[0].casefold(), row[-1]))
    return [((f'{label} ({contract.account_id}, IBKR conid {contract.conid})' if counts[label] > 1 else label),
             day, quantity, cost) for label, day, quantity, cost, contract in rows], notes


def section_104_pdf(result, audit, option_replay, sources, share_labels):
    """Render the two year-end schedules and any calculation qualifications."""
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_RIGHT
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.platypus import LongTable, Paragraph, SimpleDocTemplate, Spacer, TableStyle

    title = 'End of Tax Year Section 104 Status'
    navy = colors.HexColor('#1D355B')
    grey = colors.HexColor('#4D5B6F')
    line = colors.HexColor('#CFD9E5')
    heading = ParagraphStyle('pool_heading', fontName='Helvetica-Bold', fontSize=21,
                             leading=25, textColor=navy, spaceAfter=9)
    body = ParagraphStyle('pool_body', fontName='Helvetica', fontSize=10,
                          leading=14, textColor=grey, spaceAfter=6)
    subheading = ParagraphStyle('pool_subheading', parent=body, fontName='Helvetica-Bold',
                                textColor=navy, fontSize=13, leading=17, keepWithNext=True)
    cell = ParagraphStyle('pool_cell', fontName='Helvetica', fontSize=10, leading=13)
    number = ParagraphStyle('pool_number', parent=cell, alignment=TA_RIGHT)
    end = date(result.tax_year_start + 1, 4, 5)
    page_size = landscape(A4)
    start = date(result.tax_year_start, 4, 6)
    fx_label = next(label for label, method in FX_METHODS.items() if method == result.fx_method)
    story = [
        Paragraph(title, heading),
        Paragraph(f'{start.day} {start:%B %Y} to {end.day} {end:%B %Y} | {fx_label}', body),
        Paragraph('GBP pooled cost is the remaining acquisition cost for tax matching.', body),
        Spacer(1, 8),
    ]
    def schedule(label, name_header, qty_header, rows, empty):
        if not rows:
            story.append(Paragraph(label, subheading))
            story.append(Paragraph(empty, body))
            return
        story.append(LongTable(
            [[Paragraph(label, subheading), '', '', ''],
             [name_header, 'Last pool change', qty_header, 'Pooled cost (GBP)']] +
            [[Paragraph(escape(name), cell), day, Paragraph(quantity, number), Paragraph(cost, number)]
             for name, day, quantity, cost in rows],
            colWidths=(364, 113, 116, 164), repeatRows=2, hAlign='LEFT',
            style=TableStyle([
                ('SPAN', (0, 0), (-1, 0)),
                ('BACKGROUND', (0, 1), (-1, 1), navy),
                ('TEXTCOLOR', (0, 1), (-1, 1), colors.white),
                ('FONTNAME', (0, 1), (-1, 1), 'Helvetica-Bold'),
                ('ALIGN', (2, 1), (-1, -1), 'RIGHT'),
                ('VALIGN', (0, 0), (-1, -1), 'TOP'),
                ('TOPPADDING', (0, 0), (-1, -1), 6),
                ('BOTTOMPADDING', (0, 0), (-1, -1), 6),
                ('LEFTPADDING', (0, 0), (-1, 0), 0),
                ('TOPPADDING', (0, 0), (-1, 0), 0),
                ('LINEBELOW', (0, 2), (-1, -1), 0.4, line),
            ])))

    schedule('Shares', 'Name / ticker', 'Shares', _share_rows(audit, share_labels) if audit else [],
             'No open share pools at the end of this tax year.' if audit else
             'A full year-end share calculation is unavailable. See Results & Review.')
    story.append(Spacer(1, 14))
    option_rows, option_notes = _option_rows(option_replay, end, sources) if option_replay else ([], ())
    option_category = result.purchased_options
    option_notes += tuple(note.message for note in option_category.requirements + option_category.qualifications)
    if option_replay is None:
        option_empty = 'A year-end purchased-option calculation is unavailable. See Results & Review.'
    elif option_notes:
        option_empty = 'No open purchased-option pools are available from the supported calculation.'
    else:
        option_empty = 'No open purchased-option pools at the end of this tax year.'
    schedule('Purchased options', 'Option series', 'Contracts', option_rows, option_empty)

    notes = dict.fromkeys([note.message
                           for category in (result.shares, result.offshore_income_gains)
                           for note in category.requirements + category.qualifications
                           if note.code not in ('reporting_policy', 'unsupported_instrument')] + list(option_notes))
    if notes:
        story.extend([Spacer(1, 12), Paragraph('Calculation qualifications',
                      ParagraphStyle('pool_notes', parent=body, fontName='Helvetica-Bold', keepWithNext=True))])
        story.extend(Paragraph(escape(note), body) for note in notes)

    def footer(canvas, doc):
        canvas.setFillColor(grey)
        canvas.setFont('Helvetica', 8)
        canvas.drawString(doc.leftMargin + 6, 26, f'SonicTax  |  Section 104 status  |  {end:%d/%m/%Y}')
        canvas.drawRightString(page_size[0] - doc.rightMargin - 6, 26, f'Page {doc.page}')

    output = BytesIO()
    doc = SimpleDocTemplate(output, pagesize=page_size, title=title, author='SonicTax',
                            leftMargin=36, rightMargin=36, topMargin=36, bottomMargin=43)
    doc.build(story, onFirstPage=footer, onLaterPages=footer)
    return output.getvalue()
