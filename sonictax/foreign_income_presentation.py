# Copyright (C) 2026 TheBlueSonic-Coder
# SPDX-License-Identifier: GPL-3.0-only

"""SA106 filing figures and their supporting schedules for both Export views."""
from decimal import Context, Decimal, localcontext

from application_presenter import money
from ftcr_choice import APPLICATION, ONLINE
from return_reporting import entry, ftcr_box_label, paper_box


DIVIDEND_TITLE = 'Dividends from foreign companies · SA106 return entries'
DETAIL_TITLE = 'Supporting FTCR calculation'
DETAIL_NOTE = ('Amounts are shown to two decimal places. Withholding is shown net of linked broker corrections. '
               'Use the return-entry table above for filing.')


def dividend_note(report):
    entries = report['reporting_entries']
    return ('Enter each tax treatment on its own row. Dividends without withholding carry no FTCR claim. '
            f"For the paper return, round gross income {entries['foreign_dividends'][2]} and "
            f"treaty-limited foreign tax {entries['treaty_tax'][2]} after adding amounts within each treatment.")


def gift_aid_credit_note(report):
    box = ftcr_box_label(report['reporting_entries']['ftcr'][0])
    return ('The UK credit limits by source are before the Gift Aid restriction. '
            f'The SA106 {box} entry uses the aggregate credit after the restriction.')


def whole(amount):
    return 'Pending' if amount is None else f'{amount:,.0f}'


def rate_text(rate):
    value = format(rate * 100, 'f')
    return (value.rstrip('0').rstrip('.') if '.' in value else value) + '%'


def _amount_for_entry(exact, mapping):
    box, label, rounding = mapping
    return entry(box, label, exact, rounding)['amount']


def _filing_groups(report, country, details):
    mapping = report['reporting_entries']
    if not details or any(r.get('filing_unverified') for r in details):
        yield 'Treatment pending', None, 'Pending', 'Pending'
        return
    untaxed = []
    for row in details:
        actual = row['actual_tax']['exact']
        limited = row['treaty_tax']['exact']
        if row['paid_without_withholding'] and actual == limited == 0:
            untaxed.append(row['gross']['exact'])
            continue
        treatment = rate_text(row['rate']) + ' treaty rate' if row['rate'] is not None else 'Rate pending'
        if country['tax']['exact'] is None:
            limited = None
        tax = _amount_for_entry(limited, mapping['treaty_tax'])
        claim = _claim_mark(report, limited, row['credit'], row['rate'] is not None)
        tax_entry = 'Leave blank' if actual == limited == 0 else whole(tax)
        yield treatment, row['gross']['amount'], tax_entry, claim
    if untaxed:
        with localcontext(Context(prec=200)):
            gross = _amount_for_entry(sum(untaxed, Decimal(0)), mapping['foreign_dividends'])
        yield 'No withholding', gross, 'Leave blank', 'Leave blank'


def _claim_mark(report, tax, credit, known_rates):
    if tax == 0:
        return 'Leave blank'
    if report.get('automatic_ftcr'):
        claiming = report['calculated_credit'] is not None and credit is not None and credit > 0
    else:
        claiming = (report['ftcr_choice'] == APPLICATION and report['approved_claim'] is not None
                    or report['ftcr_choice'] == ONLINE)
    if (known_rates and tax is not None and tax > 0 and claiming
            and (credit is None or credit > 0)):
        return 'X'
    return 'Pending'


def dividend_filing(report):
    """Read the annual report's aggregates. Only distinct evidenced treatments need separate entries."""
    entries = report['reporting_entries']
    gross_box, tax_box = (entries[key][0] for key in ('foreign_dividends', 'treaty_tax'))
    columns = report.get('filing_layout', {}).get('foreign_dividends')
    rows = []
    taxable_entries = []
    for country in report['countries']:
        details = [r for r in report['dividend_entries'] if r['country'] == country['country']]
        for treatment, gross, tax_entry, claim in _filing_groups(report, country, details):
            row = {'Country': country['name'], 'HMRC code': country['hmrc_code'] or 'Pending',
                   'Treatment': treatment, f'{gross_box} gross £': whole(gross),
                   f'{tax_box} tax £': tax_entry}
            if columns:
                taxable = gross if claim != 'Pending' and country['hmrc_code'] else None
                row.update({f"{columns['claim']} claim": claim, f"{columns['taxable']} taxable £": whole(taxable)})
                taxable_entries.append(taxable)
            rows.append(row)
    total = ''
    if rows and columns:
        complete = (report['foreign_dividend_population_complete'] and
                    all(amount is not None for amount in taxable_entries))
        value = f'£{sum(map(int, taxable_entries)):,}' if complete else 'Pending'
        total_box, total_label = columns['total']
        total = f'SA106 {paper_box(total_box)} · {total_label} · {value}'
    return rows, total


def _calculation_row(label, gross, actual, rate, limited, credit):
    return {'Country / group': label, 'Gross dividends': money(gross),
            'Foreign tax withheld': money(actual), 'Reviewed rate': rate,
            'Treaty limit': money(limited), 'UK credit limit': money(credit)}


def credit_breakdown(report, items):
    """Reconcile displayed withholding to the existing HS263 result in pennies."""
    withheld = report.get('actual_foreign_tax')
    credit = report.get('calculated_credit')
    liability = report.get('liability') or {}
    schedule = liability.get('hs263')
    if withheld is None or credit is None or not schedule or not (withheld or credit):
        return ()
    by_id = {item.item_id: item for item in items}
    if any(row['item_id'] not in by_id for row in schedule['rows']):
        return ()
    with localcontext(Context(prec=200)):
        in_scope = sum((by_id[row['item_id']].net_foreign_tax_gbp for row in schedule['rows']), Decimal(0))
        stages = (
            ('Foreign tax withheld', withheld),
            ('Withholding covered by the credit calculation', in_scope),
            ('After applying treaty limits', schedule['treaty_limited_candidate_gbp']),
            ('After limiting credit to UK tax on the same income', schedule['permitted_credit_gbp']),
        )
        restriction = liability.get('gift_aid', {}).get('ftcr_restriction_gbp')
        if restriction:
            stages += (('Credit before Gift Aid at whole pennies', credit + restriction),
                       ('After the Gift Aid restriction', credit))
        else:
            stages += (('Allowable credit at whole pennies', credit),)
        # Subtract the displayed balances so the shown adjustments reconcile.
        rows = []
        previous = None
        for index, (label, exact) in enumerate(stages):
            amount = exact.quantize(Decimal('0.01'))
            if index in (0, len(stages) - 1) or amount != previous:
                rows.append((label, amount, previous - amount if previous is not None else None))
            previous = amount
    return tuple(rows)


def dividend_calculations(report):
    rows = []
    for country in report['countries']:
        groups = [r for r in report['dividend_entries'] if r['country'] == country['country']]
        for group in groups:
            actual = group['actual_tax']['exact']
            limited = group['treaty_tax']['exact']
            credit = group['credit']
            label = group['name'] + ' (' + (group['hmrc_code'] or 'code pending') + ')'
            if group['rate'] is not None:
                rate = rate_text(group['rate'])
            elif actual == limited == 0:
                label += '\nNo foreign tax withheld'
                rate = 'Not required'
                credit = 0 if credit is None else credit
            else:
                rate = 'Unavailable - depends on dividend type'
            rows.append(_calculation_row(label, group['gross']['exact'], actual, rate, limited, credit))
        if len(groups) > 1:
            rows.append(_calculation_row(country['name'] + ' total', country['gross']['exact'],
                                         country['actual_tax'], '—', country['tax']['exact'], country['calculated_credit']))
    return rows


def miscellaneous_filing(report):
    """One annual non-trade box, even when several countries contributed."""
    mapping = report['reporting_entries'].get('foreign_lending')
    if mapping is None:
        return []
    item = next(r for r in report['sa106'] if r['box'] == mapping[0])
    return [{'Income': item['description'], 'SA106': paper_box(item['box']),
             'Return entry £': whole(item['amount']), 'Calculation': money(item['exact'])}]


def miscellaneous_breakdown(report, filing):
    countries = report['foreign_miscellaneous']
    if len(countries) == 1 and filing and report['components']['syep'] is not None:
        return []
    return [{'Country': r['name'], 'HMRC code': r['hmrc_code'] or 'Pending',
             'Calculation': money(r['exact'])} for r in countries]
