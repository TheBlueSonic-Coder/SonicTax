# Copyright (C) 2026 TheBlueSonic-Coder
# SPDX-License-Identifier: GPL-3.0-only

"""Personal information for Export; local JSON, never liability-engine inputs."""
import json
import os
import tempfile
from decimal import Context, Decimal, InvalidOperation, localcontext
from pathlib import Path

from cgt_db.annual_liability import LEGACY_UK_INTEREST, TAXED_UK_INTEREST, UNTAXED_UK_INTEREST
from cgt_db.pension_relief import (BASES, BASIS, LEGACY_EARNINGS, PENSION_AMOUNT, PENSION_CONFIRMED,
                                  RELEVANT_EARNINGS, gross_contribution, usable_employment_earnings)
from cgt_db.personal_inputs import validate_reviewed_personal_inputs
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
UK_INTEREST_FIELDS = (
    (UNTAXED_UK_INTEREST, 'Untaxed UK interest outside imported records (£)'),
    (TAXED_UK_INTEREST, 'Taxed UK interest received after tax (£)'),
)
INCOME_FIELDS = ((GROSS, 'Gross taxable income (£)'),
    ('paye_tax_deducted_gbp', 'Tax deducted (£)'),
    ('other_uk_company_dividends_gbp', 'UK dividends outside imported records (£)'))
VISIBLE_FIELDS = INCOME_FIELDS + UK_INTEREST_FIELDS + EDITABLE[6:]
UK_INTEREST_TAX_HELP = ('Exclude UK tax taken off interest entered in Taxed UK interest received after tax. '
                        'SonicTax calculates that deduction separately.')
REGIONS = ('England', 'Wales', 'Northern Ireland', 'Scotland')
RESIDENCE_BASES = ('UK resident — arising basis', 'Other or unsure')
ARISING_BASIS_NOTE = ('SonicTax calculates annual tax estimates on the UK arising basis. It assumes your foreign '
                      'investment income and gains are taxable in the UK when they arise.')
TAX_BASIS_REVIEW_NOTE = ('Draft estimate. Review how your foreign income and gains are taxed before using these '
                         'figures for Self Assessment.')
CONTEXT_FIELDS = ('taxpayer_region', 'residence_basis')
NIL_CONFIRMATION = 'Confirm unanswered optional amounts are zero'
EARNINGS_LABEL = 'Relevant UK earnings for pension relief (£)'
SUPERSEDED_INCOME = 'legacy_income_breakdown_superseded'
CONFIRMATION_FIELDS = (PENSION_CONFIRMED, SUPERSEDED_INCOME)
REPORTING_FIELDS = (
    ('state_pension_in_combined_total_gbp', 'State Pension included in the combined pension total (£)'),
    ('private_pension_tax_in_paye_gbp', 'Tax deducted from private pensions included in PAYE (£)'),
)


AMOUNT_FIELDS = EDITABLE + UK_INTEREST_FIELDS + REPORTING_FIELDS + (
    (GROSS, 'Gross taxable income (£)'), (RELEVANT_EARNINGS, EARNINGS_LABEL))
VALUE_FIELDS = {name for name, label in AMOUNT_FIELDS} | {BASIS, *CONTEXT_FIELDS, *CONFIRMATION_FIELDS}


def personal_path(directory, year):
    return Path(directory) / 'personal-inputs' / '{}-{}.json'.format(year, year + 1)


def empty_record(year):
    return dict(format_version=7, tax_year_start=year,
        values=dict.fromkeys(sorted(VALUE_FIELDS), ''))


def _amount(raw, label):
    if not isinstance(raw, str) or raw != raw.strip():
        raise ValueError('Use an exact GBP amount or leave unanswered: ' + label)
    if raw == '':
        return None
    try:
        value = Decimal(raw)
    except InvalidOperation:
        raise ValueError('Enter a valid GBP amount: ' + label) from None
    if not value.is_finite() or value < 0:
        raise ValueError('Enter a nonnegative GBP amount: ' + label)
    # Leave precision for aggregation and rate operations in the 200-digit engine.
    if value.adjusted() >= 96 or not -96 <= value.as_tuple().exponent < 96:
        raise ValueError('GBP amount is outside the supported decimal range: ' + label)
    return value


def read_record(raw, year):
    """Read UI records or retain every field of an existing reviewed record."""
    if raw is None:
        return empty_record(year)
    record = json.loads(raw.decode('utf8'), object_pairs_hook=_object,
        parse_float=_no_number, parse_constant=_no_number)
    if not isinstance(record, dict) or type(record.get('tax_year_start')) is not int or record['tax_year_start'] != year:
        raise ValueError('Personal information belongs to a different tax year')
    legacy_format=record.get('format_version') in (1,2,3,4)
    migrate_interest = record.get('format_version') in (1, 2, 3, 4, 5)
    if record.get('format_version') == 1:
        validate_reviewed_personal_inputs(record, year)
        legacy = record
        record = empty_record(year)
        record['legacy_personal_inputs'] = legacy
        record['values']['taxpayer_region'] = legacy['taxpayer_region']
        for name, label in EDITABLE:
            if name in legacy and name != 'gift_aid_donations_gbp':
                record['values'][name] = legacy[name]
    elif type(record.get('format_version')) is not int or record['format_version'] not in (2, 3, 4, 5, 6, 7):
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
    if record['format_version'] == 5:
        if isinstance(record.get('values'), dict):
            for name, label in UK_INTEREST_FIELDS:
                record['values'].setdefault(name, '')
        record['format_version'] = 6
    if record['format_version'] == 6:
        if isinstance(record.get('values'), dict):
            for name in (RELEVANT_EARNINGS, *CONFIRMATION_FIELDS):
                record['values'].setdefault(name, '')
        record['format_version'] = 7
    if set(record) not in ({'format_version', 'tax_year_start', 'values'},
            {'format_version', 'tax_year_start', 'values', 'legacy_personal_inputs'}):
        raise ValueError('Unexpected personal information fields')
    values = record.get('values')
    if not isinstance(values, dict) or set(values) != VALUE_FIELDS:
        raise ValueError('Personal information fields are missing or unknown')
    for name, label in AMOUNT_FIELDS:
        _amount(values[name], label)
    if migrate_interest and values[LEGACY_UK_INTEREST] and Decimal(values[LEGACY_UK_INTEREST]) == 0:
        values.update((name, values[LEGACY_UK_INTEREST]) for name, label in UK_INTEREST_FIELDS)
    # Retired pension allocations remain compatibility data, not active inputs.
    if values[BASIS] not in ('',) + BASES:
        raise ValueError('Choose the pension payment basis')
    if values['taxpayer_region'] not in ('',) + REGIONS or values['residence_basis'] not in ('',) + RESIDENCE_BASES:
        raise ValueError('Invalid tax region or residence/basis status')
    if any(values[name] not in ('', 'yes') for name in CONFIRMATION_FIELDS):
        raise ValueError('Invalid personal information confirmation')
    if 'legacy_personal_inputs' in record:
        validate_reviewed_personal_inputs(record['legacy_personal_inputs'], year)
    if legacy_format and values[GROSS]=='':
        total = legacy_income_total(values)
        if total is not None:
            values[GROSS] = str(total)
            _amount(values[GROSS], 'Gross taxable income (£)')
    return record


def legacy_income_total(values):
    amounts = [values[name] for name in INCOME_PARTS]
    if any(value == '' for value in amounts):
        return None
    with localcontext(Context(prec=200)):
        return sum((Decimal(value) for value in amounts), Decimal(0))


def legacy_employment_earnings(values):
    gross = _amount(values[GROSS], 'Gross taxable income (£)')
    if gross is not None and not values[SUPERSEDED_INCOME] and gross == legacy_income_total(values):
        return Decimal(values['employment_income_gbp'])
    return None


def pension_form_requirements(values, policy):
    """Return whether a contribution is entered, whether earnings are needed, and any saved earnings."""
    try:
        amount = _amount(values[PENSION_AMOUNT], 'Personal pension contributions (£)')
        legacy = legacy_employment_earnings(values)
    except ValueError:
        return False, False, None
    if not amount or policy is None or values[BASIS] not in BASES:
        return bool(amount), False, None
    gross = gross_contribution(amount, values[BASIS], policy)
    if gross <= policy.pension_minimum_earnings_limit:
        return True, False, None
    if values[RELEVANT_EARNINGS] != '':
        return True, True, None
    legacy = usable_employment_earnings(legacy, Decimal(values['other_taxable_income_gbp'] or '0'), gross)
    return True, legacy is None, legacy


def personal_view(record):
    values = record['values']
    result = {name: Decimal(values[name]) if values[name] != '' else None for name, label in AMOUNT_FIELDS}
    legacy_earnings = legacy_employment_earnings(values)
    gross=result[GROSS]
    if gross is None:
        result.update((name,None) for name in INCOME_PARTS)
    elif legacy_earnings is None:
        # An unsplit ordinary-income total is not evidence of employment earnings.
        result.update(employment_income_gbp=Decimal(0), pensions_and_state_benefits_gbp=Decimal(0),
                      other_taxable_income_gbp=gross)
    result[BASIS] = values[BASIS]
    result[LEGACY_EARNINGS] = legacy_earnings
    result[PENSION_CONFIRMED] = values[PENSION_CONFIRMED] == 'yes'
    result.update((name, values[name]) for name in CONTEXT_FIELDS)
    if 'legacy_personal_inputs' in record:
        result['legacy_personal_inputs'] = dict(record['legacy_personal_inputs'])
    return result


def read_personal_bytes(raw, year):
    return personal_view(read_record(raw, year))


def save_personal(directory, year, original, changes, *, check_pension_basis=True,
                  confirmed_pension_edit=False, confirmed_earnings_edit=False):
    """First save creates an unanswered record; later saves retain legacy data."""
    if set(changes) != VALUE_FIELDS:
        raise ValueError('Only personal information fields may be edited')
    record = read_record(original, year)
    previous = dict(record['values'])
    record['values'].update(changes)
    checked = read_record(json.dumps(record).encode('utf8'), year)
    values = checked['values']
    for name, label in AMOUNT_FIELDS:
        if values[name] != previous[name] and '_' in values[name]:
            raise ValueError('Enter a valid GBP amount: ' + label)
    gross_changed = not amounts_equal(values[GROSS], previous[GROSS])
    if previous[SUPERSEDED_INCOME] or (legacy_income_total(previous) is not None and gross_changed):
        values[SUPERSEDED_INCOME] = 'yes'
    if gross_changed and values[RELEVANT_EARNINGS] == previous[RELEVANT_EARNINGS] and not confirmed_earnings_edit:
        values[RELEVANT_EARNINGS] = ''
    if (values[LEGACY_UK_INTEREST] and Decimal(values[LEGACY_UK_INTEREST]) > 0
            and all(values[name] != '' for name, label in UK_INTEREST_FIELDS)):
        values[LEGACY_UK_INTEREST] = ''
    amount = _amount(values[PENSION_AMOUNT], 'Personal pension contributions (£)')
    payment_changed = (not amounts_equal(values[PENSION_AMOUNT], previous[PENSION_AMOUNT]) or
                       values[BASIS] != previous[BASIS])
    if not amount or (payment_changed and values[PENSION_CONFIRMED] == previous[PENSION_CONFIRMED]
                      and not confirmed_pension_edit):
        values[PENSION_CONFIRMED] = ''
    if check_pension_basis and amount and not values[BASIS]:
        raise ValueError('Choose whether personal pension payments are actual paid or gross amounts')
    raw = json.dumps(checked, indent=2).encode('utf8')
    write_personal_bytes(personal_path(directory, year), raw)
    return personal_view(checked)


def amounts_equal(left, right):
    try:
        return _amount(left, 'GBP amount') == _amount(right, 'GBP amount')
    except ValueError:
        return False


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
    interest_names = {name for name, label in UK_INTEREST_FIELDS}
    previous = saved_values[LEGACY_UK_INTEREST]
    keep_unclassified = False
    if previous and Decimal(previous) > 0:
        try:
            replacements = [Decimal(completed[name] or saved_values[name] or '0') for name in interest_names]
            keep_unclassified = not any(amount.is_finite() and amount > 0 for amount in replacements)
        except InvalidOperation:
            keep_unclassified = True  # The usual save validation explains invalid input.
    for name, label in VISIBLE_FIELDS:
        if completed[name] == '' and not (keep_unclassified and name in interest_names):
            completed[name] = saved_values[name] or '0'
    return completed
