"""Reviewed personal income inputs, without allowance or liability calculation."""
import json
from decimal import Decimal, InvalidOperation
from pathlib import Path

from cgt_matching.runner import RunnerError, _object, _no_number


MONEY_FIELDS = ('pensions_and_state_benefits_gbp', 'other_uk_company_dividends_gbp',
    'other_taxable_income_gbp', 'gift_aid_donations_gbp',
    'personal_pension_contributions_gbp',
    'other_current_year_capital_losses_outside_existing_calculations_gbp',
    'available_brought_forward_capital_losses_gbp')
BOOL_FIELDS = ('other_uk_company_dividends_exclude_separately_calculated_ibkr_uk_dividends',
    'uk_tax_resident', 'preserve_existing_calculated_gross_losses_and_statutory_allowances',
    'reviewed')
TEXT_FIELDS = ('taxpayer_region', 'additional_reliefs_declared',
    'relevant_tax_charges_declared', 'other_capital_disposals_declared',
    'approval_provenance')


def load_reviewed_personal_inputs(path, tax_year):
    """Read exact confirmed facts; absent inputs never become assumed zeroes."""
    payload = json.loads(Path(path).read_text(encoding='utf8'),
        object_pairs_hook=_object, parse_float=_no_number, parse_constant=_no_number)
    return validate_reviewed_personal_inputs(payload, tax_year)


def validate_reviewed_personal_inputs(payload, tax_year):
    """Validate a standalone reviewed record or its retained copy."""
    expected = set(MONEY_FIELDS + BOOL_FIELDS + TEXT_FIELDS) | {'format_version','tax_year_start'}
    if (not isinstance(payload, dict) or set(payload) != expected or
            type(payload['format_version']) is not int or payload['format_version'] != 1 or
            type(payload['tax_year_start']) is not int or payload['tax_year_start'] != tax_year):
        raise RunnerError('Personal inputs have unknown/missing fields or another tax year')
    result = dict(payload)
    for name in MONEY_FIELDS:
        raw = payload[name]
        if not isinstance(raw, str) or not raw or raw != raw.strip():
            raise RunnerError('Personal income amounts must be exact decimal strings: ' + name)
        try:
            value = Decimal(raw)
        except InvalidOperation:
            raise RunnerError('Invalid personal income amount: ' + name)
        if not value.is_finite() or value < 0:
            raise RunnerError('Personal income amounts must be finite and nonnegative: ' + name)
        result[name] = value
    if any(type(payload[name]) is not bool for name in BOOL_FIELDS):
        raise RunnerError('Personal confirmations must be explicit booleans')
    if (payload['reviewed'] is not True or
            payload['other_uk_company_dividends_exclude_separately_calculated_ibkr_uk_dividends'] is not True or
            payload['preserve_existing_calculated_gross_losses_and_statutory_allowances'] is not True):
        raise RunnerError('Personal inputs require review, separate external dividends and preserved engine losses/allowances')
    if any(not isinstance(payload[name], str) or not payload[name].strip() for name in TEXT_FIELDS):
        raise RunnerError('Personal input provenance and declarations must be explicit')
    return result


def personal_income_view(personal, income, ordinary_interest, syep_income):
    """Present confirmed inputs alongside broker facts; SYEP stays distinct."""
    from decimal import Context, localcontext
    dividends = income.uk_taxable_dividends_gbp if income is not None else None
    with localcontext(Context(prec=200)):
        combined = personal['other_uk_company_dividends_gbp'] + dividends if dividends is not None else None
    return {'pensions_and_state_benefits_gbp': personal['pensions_and_state_benefits_gbp'],
        'non_ibkr_uk_company_dividends_gbp': personal['other_uk_company_dividends_gbp'],
        'ibkr_uk_taxable_dividends_gbp': dividends,
        'combined_uk_dividends_gbp': combined,
        'ibkr_foreign_taxable_dividends_gbp': income.foreign_taxable_dividends_gbp if income is not None else None,
        'ibkr_pid_gross_gbp': income.pid_gross_gbp if income is not None else None,
        'ordinary_cash_interest_gbp': ordinary_interest,
        'syep_foreign_securities_lending_income_gbp': syep_income,
        'other_taxable_income_gbp': personal['other_taxable_income_gbp'],
        'liability_calculated': False,
        'scope_note': 'Confirmed personal inputs plus broker facts. SYEP is separate from dividends and ordinary cash interest; no allowance or liability treatment is inferred.'}
