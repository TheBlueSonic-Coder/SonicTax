# Copyright (C) 2026 TheBlueSonic-Coder
# SPDX-License-Identifier: GPL-3.0-only

"""Cross-check supporting schedule totals against existing return entries."""
from decimal import Context, Decimal, localcontext

from cgt_matching.reporting_precision import REPORTING_TOLERANCE
from return_reporting import capital_return_sections, paper_box


MEASURES = ('Disposals', 'Proceeds', 'Allowable costs', 'Gross gains', 'Gross losses')
FIELDS = ('proceeds_gbp', 'total_cost_gbp', 'gross_gains_gbp', 'gross_losses_gbp')


def _control(box, measure, source, entry):
    annual = entry['exact']
    if source is None or annual is None:
        status = 'Pending'
    elif abs(source - annual) <= REPORTING_TOLERANCE:
        status = 'Matched'
    else:
        status = 'Difference'
    return dict(box=box, measure=measure, source=source, annual=annual, paper=entry['amount'],
                status=status)


def _source(schedules, field, verified_nil):
    if not schedules and verified_nil:
        return Decimal(0)
    values = [
        Decimal(0) if s['verified_nil'] else
        s['totals'][field] if field is not None else
        Decimal(len(s['rows'])) if s['available'] and s['canonical'] else None
        for s in schedules
    ]
    return None if not values or any(value is None for value in values) else sum(values, Decimal(0))


def return_bridge(model, report):
    """Compare exact amounts before display. Preserve pending reports and entries."""
    options, listed, unlisted, _ = capital_return_sections(report)
    categories = model['categories']
    sections = (
        ('Schedule A · Listed shares', [s for s in categories if s['sa108_population'] == 'listed'], listed, model['listed_nil']),
        ('Schedule A · Unlisted shares', [s for s in categories if s['sa108_population'] == 'unlisted'], unlisted, False),
        ('Schedules B, C and D · Options and futures',
         [s for s in categories if s['sa108_population'] == 'other'], options, False),
    )
    with localcontext(Context(prec=200)):
        capital = [(title, [_control('SA108 box ' + row['box'].rsplit(' ', 1)[-1], measure,
                                    _source(schedules, field, verified_nil), row)
                            for row, measure, field in zip(rows, MEASURES, (None, *FIELDS))])
                   for title, schedules, rows, verified_nil in sections if rows]
        oig_box = report.get('metadata', {}).get('oig_box')
        entry = next((row for row in report['sa106'] if row['box'] == oig_box), None)
        offshore = None
        if entry is not None:
            gains = model['offshore_gain_rows']
            total = sum((row['gain'] for row in gains), Decimal(0)) if model['offshore_available'] else None
            offshore = _control('SA106 ' + paper_box(oig_box), 'Offshore income gains', total, entry)
    unreconciled = (any(row['status'] == 'Difference' for _, rows in capital for row in rows)
                    or offshore is not None and offshore['status'] == 'Difference')
    return dict(capital=capital, offshore=offshore, unreconciled=unreconciled)
