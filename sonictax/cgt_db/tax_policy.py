"""Offline statutory liability policy. Only explicitly supported years exist."""
from dataclasses import dataclass, fields
from datetime import date
from decimal import Decimal as D, InvalidOperation
import re
from typing import Optional
from cgt_matching.annual_policy_data import (bundled_years, bundled_policy, definition_parts, load_bundled_policies,
                                             published_revision, require_fields, verify_bundled_resource)


@dataclass(frozen=True)
class LiabilityPolicy:
    year: int
    personal_allowance: D
    taper_start: D
    basic_limit: D
    higher_limit: D
    starting_savings: D
    dividend_allowance: D
    savings_allowances: tuple
    income_rates: tuple
    dividend_rates: tuple
    annual_exemption: D
    # None means one period; cgt_before and cgt_after then contain the same rates.
    cgt_change: Optional[date]
    cgt_before: tuple
    cgt_after: tuple
    gross_up: D
    pension_minimum_earnings_limit: D
    pension_standard_annual_limit: D
    references: tuple


RATE_FIELDS = {'income_rates': 3, 'dividend_rates': 3, 'cgt_before': 2, 'cgt_after': 2}
TUPLE_FIELDS = dict(RATE_FIELDS, savings_allowances=3)
AMOUNTS = {f.name for f in fields(LiabilityPolicy)} - set(TUPLE_FIELDS) - {'year','cgt_change','references'}


def _amount(value, name):
    if not isinstance(value, str) or value != value.strip() or not value:
        raise ValueError('Use exact decimal strings for policy values: ' + name)
    try:
        amount = D(value)
    except InvalidOperation as error:
        raise ValueError('Invalid policy amount: ' + name) from error
    if not amount.is_finite() or amount < 0:
        raise ValueError('Policy amounts must be finite and nonnegative: ' + name)
    return amount


def parse_liability_values(values):
    """Shared validation for bundled values and existing version 1 overrides."""
    if not isinstance(values, dict) or set(values) != {f.name for f in fields(LiabilityPolicy)}:
        raise ValueError('Policy values have missing or unknown fields')
    if type(values['year']) is not int or not 1900 <= values['year'] <= 9998:
        raise ValueError('Invalid policy tax year')
    parsed = dict(values)
    for name in AMOUNTS:
        parsed[name] = _amount(values[name], name)
    for name, count in TUPLE_FIELDS.items():
        if not isinstance(values[name], list) or len(values[name]) != count:
            raise ValueError('Invalid policy rate/allowance structure: ' + name)
        parsed[name] = tuple(_amount(v, name) for v in values[name])
    for name in RATE_FIELDS:
        rates = parsed[name]
        if any(v > 1 for v in rates) or tuple(sorted(rates)) != rates:
            raise ValueError('Policy rates must be ordered fractions between 0 and 1')
    if parsed['basic_limit'] > parsed['higher_limit'] or parsed['gross_up'] < 1:
        raise ValueError('Invalid policy thresholds or gross-up factor')
    if tuple(sorted(parsed['savings_allowances'], reverse=True)) != parsed['savings_allowances']:
        raise ValueError('Savings allowances must be in basic/higher/additional order')
    refs = values['references']
    if (not isinstance(refs, list)
            or any(not isinstance(v, str) or not v.strip() for v in refs)):
        raise ValueError('Policy source references are required')
    parsed['references'] = tuple(refs)
    change = values['cgt_change']
    if change is not None:
        if not isinstance(change, str):
            raise ValueError('Invalid CGT change date')
        change = date.fromisoformat(change)
        if not date(values['year'], 4, 6) <= change <= date(values['year'] + 1, 4, 5):
            raise ValueError('CGT change date is outside the policy tax year')
    parsed['cgt_change'] = change
    before, after = parsed['cgt_before'], parsed['cgt_after']
    if change is None and before != after:
        raise ValueError('A single-period policy requires identical CGT rate pairs')
    if change is not None and (after[1] < before[1] or before[1] - before[0] < after[1] - after[0]):
        raise ValueError('CGT rate ordering is outside the supported allocation rules')
    return LiabilityPolicy(**parsed)


def _bundled_liability(year):
    return liability_from_definition(*bundled_policy('liability', year))


def liability_from_definition(identity, definition):
    require_supported_liability_year(identity.tax_year_start)
    require_fields(definition, ('parameters',), 'Liability definition')
    values = definition['parameters']
    require_fields(values, AMOUNTS | TUPLE_FIELDS.keys() | {'cgt_change'}, 'Liability parameters')
    policy = parse_liability_values(dict(values, year=identity.tax_year_start, references=[]))
    if any(not re.fullmatch(r'[0-9]*\.[0-9]+|[0-9]+', amount)
           for key in AMOUNTS | TUPLE_FIELDS.keys()
           for amount in (values[key] if key in TUPLE_FIELDS else (values[key],))):
        raise ValueError('Use plain decimal strings for liability policy values.')
    return policy


def require_supported_liability_year(year):
    if year >= 2027:
        raise ValueError('Personal tax liability is unavailable. The current model does not support the separate savings rates and '
                         'allowance ordering from 2027/28. A calculation engine update is required.')


def historical_liability_policy(year, revision):
    return liability_from_definition(*definition_parts(published_revision('liability', year, revision)))


POLICIES = load_bundled_policies('liability', _bundled_liability)


def liability_policy(year):
    if type(year) is int:
        require_supported_liability_year(year)
    if type(year) is not int or year not in POLICIES:
        if type(year) is int and year in bundled_years('liability'):
            raise ValueError('The bundled personal liability policy is incompatible for this tax year.')
        raise ValueError('Personal tax liability is unavailable for this tax year. A supported personal liability policy is required.')
    verify_bundled_resource('liability', year)
    return POLICIES[year]


def uk_interest_withholding_rate(policy):
    """ITA 2007 s874 uses the UK basic rate through 2026/27."""
    # From 2027/28 the legislation refers to the savings basic rate. The
    # current annual model has no separate savings-rate bands for those years.
    rate = policy.income_rates[0]
    if policy.year > 2026 or not 0 <= rate < 1:
        raise ValueError('The selected annual policy has no supported UK interest withholding rate.')
    return rate
