# Copyright (C) 2026 TheBlueSonic-Coder
# SPDX-License-Identifier: GPL-3.0-only

"""Personal information for Export; local JSON, never liability-engine inputs."""
import json
import os
import tempfile
from decimal import Context, Decimal, InvalidOperation, localcontext
from pathlib import Path

from cgt_db.personal_inputs import load_reviewed_personal_inputs
from cgt_matching.runner import _object, _no_number


EDITABLE = (
    ('employment_income_gbp', 'Employment income (£)'),
    ('other_taxable_income_gbp', 'Other taxable income (£)'),
    ('paye_tax_deducted_gbp', 'PAYE tax deducted (£)'),
    ('other_uk_company_dividends_gbp', 'UK dividends outside imported records (£)'),
    ('other_uk_interest_gbp', 'UK interest outside imported records (£)'),
    ('pensions_and_state_benefits_gbp', 'Taxable pension and State Pension income (£)'),
    ('personal_pension_contributions_gbp', 'Contributions paid into a personal pension (£)'),
    ('gift_aid_donations_gbp', 'Gift Aid donations — amount actually paid (£)'),
    ('available_brought_forward_capital_losses_gbp', 'Losses from earlier years (£)'),
)
GROSS = 'gross_taxable_income_gbp'
INCOME_PARTS = ('employment_income_gbp', 'other_taxable_income_gbp', 'pensions_and_state_benefits_gbp')
INCOME_FIELDS = ((GROSS, 'Gross taxable income (£)'),
    ('paye_tax_deducted_gbp', 'Tax deducted (£)'),
    ('other_uk_company_dividends_gbp', 'UK dividends outside imported records (£)'),
    ('other_uk_interest_gbp', 'UK interest outside imported records (£)'))
VISIBLE_FIELDS = INCOME_FIELDS + EDITABLE[6:]
BASIS = 'personal_pension_payment_basis'
BASES = ('Actual amount paid', 'Gross amount including provider tax relief')
REGIONS = ('England', 'Wales', 'Northern Ireland', 'Scotland')
RESIDENCE_BASES = ('UK resident — arising basis', 'Other or unsure')
ARISING_BASIS_NOTE = ('SonicTax calculates annual tax estimates on the UK arising basis. It assumes your foreign '
                      'investment income and gains are taxable in the UK when they arise.')
TAX_BASIS_REVIEW_NOTE = ('Draft estimate. Review how your foreign income and gains are taxed before using these '
                         'figures for Self Assessment.')
CONTEXT_FIELDS = ('taxpayer_region', 'residence_basis')
NIL_CONFIRMATION = 'Confirm unanswered optional amounts are zero'
REPORTING_FIELDS = (
    ('state_pension_in_combined_total_gbp', 'State Pension included in the combined pension total (£)'),
    ('private_pension_tax_in_paye_gbp', 'Tax deducted from private pensions included in PAYE (£)'),
)


AMOUNT_FIELDS = EDITABLE + REPORTING_FIELDS + ((GROSS, 'Gross taxable income (£)'),)


def personal_path(directory, year):
    return Path(directory) / 'personal-inputs' / '{}-{}.json'.format(year, year + 1)


def empty_record(year):
    return dict(format_version=5, tax_year_start=year,
        values=dict([(name, '') for name, label in AMOUNT_FIELDS] +
            [(name, '') for name in (BASIS,) + CONTEXT_FIELDS]))


def read_record(raw, year):
    """Read UI records or retain every field of an existing reviewed record."""
    if raw is None:
        return empty_record(year)
    record = json.loads(raw.decode('utf8'), object_pairs_hook=_object,
        parse_float=_no_number, parse_constant=_no_number)
    if not isinstance(record, dict) or type(record.get('tax_year_start')) is not int or record['tax_year_start'] != year:
        raise ValueError('Personal information belongs to a different tax year')
    legacy_format=record.get('format_version') in (1,2,3,4)
    if record.get('format_version') == 1:
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'personal.json'
            path.write_bytes(raw)
            load_reviewed_personal_inputs(path, year)
        legacy = record
        record = empty_record(year)
        record['legacy_personal_inputs'] = legacy
        record['values']['taxpayer_region'] = legacy['taxpayer_region']
        for name, label in EDITABLE:
            if name in legacy and name != 'gift_aid_donations_gbp':
                record['values'][name] = legacy[name]
    elif type(record.get('format_version')) is not int or record['format_version'] not in (2, 3, 4, 5):
        raise ValueError('Unsupported personal information format')
    if record['format_version'] in (2, 3):
        if isinstance(record.get('values'), dict):
            if record['format_version'] == 2:
                for name in CONTEXT_FIELDS:
                    record['values'].setdefault(name, '')
            for name, label in REPORTING_FIELDS:
                record['values'].setdefault(name, '')
        record['format_version'] = 4
    if record['format_version'] == 4:
        if isinstance(record.get('values'), dict):
            record['values'].setdefault(GROSS, '')
        record['format_version'] = 5
    if set(record) not in ({'format_version', 'tax_year_start', 'values'},
            {'format_version', 'tax_year_start', 'values', 'legacy_personal_inputs'}):
        raise ValueError('Unexpected personal information fields')
    values = record.get('values')
    if not isinstance(values, dict) or set(values) != {name for name, label in AMOUNT_FIELDS} | {BASIS} | set(CONTEXT_FIELDS):
        raise ValueError('Personal information fields are missing or unknown')
    for name, label in AMOUNT_FIELDS:
        raw_amount = values[name]
        if not isinstance(raw_amount, str) or raw_amount != raw_amount.strip():
            raise ValueError('Use an exact GBP amount or leave unanswered: ' + label)
        if raw_amount == '':
            continue
        try:
            amount = Decimal(raw_amount)
        except InvalidOperation:
            raise ValueError('Enter a valid GBP amount: ' + label)
        if not amount.is_finite() or amount < 0:
            raise ValueError('Enter a nonnegative GBP amount: ' + label)
    # Retired pension allocations remain compatibility data, not active inputs.
    if values[BASIS] not in ('',) + BASES:
        raise ValueError('Choose the pension payment basis')
    if values['taxpayer_region'] not in ('',) + REGIONS or values['residence_basis'] not in ('',) + RESIDENCE_BASES:
        raise ValueError('Invalid tax region or residence/basis status')
    if 'legacy_personal_inputs' in record and not isinstance(record['legacy_personal_inputs'], dict):
        raise ValueError('Invalid retained personal information')
    if legacy_format and values[GROSS]=='':
        total=legacy_income_total(values)
        if total is not None:values[GROSS]=str(total)
    return record


def legacy_income_total(values, complete=True):
    amounts=[values[name] for name in INCOME_PARTS]
    if (complete and any(v=='' for v in amounts)) or not any(v!='' for v in amounts):
        return None
    with localcontext(Context(prec=200)):
        return sum((Decimal(v) for v in amounts if v!=''), Decimal(0))


def personal_view(record):
    values = record['values']
    result = {name: Decimal(values[name]) if values[name] != '' else None for name, label in AMOUNT_FIELDS}
    old_total=legacy_income_total(values)
    gross=result[GROSS]
    if gross is None:
        result.update((name,None) for name in INCOME_PARTS)
    elif old_total is None or gross!=old_total:
        # An unsplit ordinary-income total is not evidence of employment earnings.
        result.update(employment_income_gbp=Decimal(0), pensions_and_state_benefits_gbp=Decimal(0),
                      other_taxable_income_gbp=gross)
    result[BASIS] = values[BASIS]
    result.update((name, values[name]) for name in CONTEXT_FIELDS)
    if 'legacy_personal_inputs' in record:
        result['legacy_personal_inputs'] = dict(record['legacy_personal_inputs'])
    return result


def read_personal_bytes(raw, year):
    return personal_view(read_record(raw, year))


def save_personal(directory, year, original, changes):
    """First save creates an unanswered record; later saves retain legacy data."""
    if set(changes) != {name for name, label in AMOUNT_FIELDS} | {BASIS} | set(CONTEXT_FIELDS):
        raise ValueError('Only personal information fields may be edited')
    record = read_record(original, year)
    record['values'].update(changes)
    raw = json.dumps(record, indent=2).encode('utf8')
    checked = read_record(raw, year)
    if checked['values']['personal_pension_contributions_gbp'] != '' and Decimal(checked['values']['personal_pension_contributions_gbp']) > 0 and not checked['values'][BASIS]:
        raise ValueError('Choose whether personal pension payments are actual paid or gross amounts')
    write_personal_bytes(personal_path(directory, year), raw)
    return personal_view(checked)


def write_personal_bytes(path, raw):
    """Replace a validated personal record or restore its exact prior bytes."""
    path.parent.mkdir(exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=str(path.parent), delete=False) as handle:
            temporary = Path(handle.name)
            handle.write(raw)
        os.replace(str(temporary), str(path))
    finally:
        if temporary is not None and temporary.exists():
            temporary.unlink()


def confirmed_nil_amounts(changes, saved_values):
    """Complete only optional blanks after explicit UI confirmation."""
    completed = dict(changes)
    for name, label in VISIBLE_FIELDS:
        if completed[name] == '':
            completed[name] = saved_values[name] or '0'
    return completed
