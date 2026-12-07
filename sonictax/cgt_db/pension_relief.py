# Copyright (C) 2026 TheBlueSonic-Coder
# SPDX-License-Identifier: GPL-3.0-only

"""Earnings-based relief for supported member contributions made at source."""
from decimal import Context, Decimal, localcontext

from cgt_matching.runner import RunnerError


PENSION_AMOUNT = 'personal_pension_contributions_gbp'
BASIS = 'personal_pension_payment_basis'
BASES = ('Actual amount paid', 'Gross amount including provider tax relief')
RELEVANT_EARNINGS = 'relevant_uk_earnings_gbp'
PENSION_CONFIRMED = 'pension_relief_at_source_confirmed'
LEGACY_EARNINGS = 'legacy_pension_employment_earnings_gbp'
PENSION_SCOPE = (
    'Include eligible member payments made under relief at source, including eligible payments made '
    'on your behalf. They must have been paid before you turned 75 while you were an active member of a '
    'registered pension scheme. You must qualify as a relevant UK individual. UK residence during the '
    'tax year normally meets this condition. If you also received relief through workplace net pay, '
    'the combined earnings limit needs a separate calculation. Exclude salary sacrifice and employer payments.'
)
ANNUAL_ALLOWANCE_NOTE = (
    'Annual allowance is a separate check across all pension inputs, including employer contributions '
    'and defined benefit growth. SonicTax does not calculate annual allowance charges, taper, the money '
    'purchase annual allowance or carry-forward.'
)


class PensionReliefError(RunnerError):
    """A saved pension contribution needs a separate answer or review."""


def gross_contribution(amount, basis, policy):
    if basis not in BASES:
        raise PensionReliefError('Identify the payment basis for relief-at-source pension contributions')
    with localcontext(Context(prec=200)):
        return amount * policy.gross_up if basis == BASES[0] else amount


def _exact_amount(amount):
    integral, _, fraction = format(amount, ',f').partition('.')
    return integral + '.' + fraction.rstrip('0').ljust(2, '0')


def usable_employment_earnings(earnings, other_income, gross):
    """A legacy employment figure can suffice even if other earnings are unclassified."""
    if earnings is not None and (not other_income or earnings >= gross):
        return earnings
    return None


def assess_pension(personal, policy):
    """Return the full eligible gross contribution, or explain why liability cannot proceed."""
    amount = personal[PENSION_AMOUNT]
    if not amount:
        return amount, None
    basis = personal.get(BASIS)
    gross = gross_contribution(amount, basis, policy)
    if personal.get(PENSION_CONFIRMED) is not True:
        raise PensionReliefError('Confirm pension eligibility for the saved relief-at-source contributions. '
                                 'If the conditions do not apply, pension relief needs a separate calculation.')
    earnings = personal.get(RELEVANT_EARNINGS)
    source = 'entered relevant UK earnings'
    if earnings is None:
        # Direct callers may have independent employment data. The UI adapter always supplies
        # this key, even when superseded or absent, so an unsplit total can never be substituted.
        earnings = usable_employment_earnings(
            personal.get(LEGACY_EARNINGS, personal.get('employment_income_gbp')),
            personal.get('other_taxable_income_gbp'), gross)
        source = 'saved employment income'
    if earnings is not None and (not isinstance(earnings, Decimal) or not earnings.is_finite() or earnings < 0):
        raise PensionReliefError('Enter a finite nonnegative amount for relevant UK earnings for pension relief')
    minimum = policy.pension_minimum_earnings_limit
    if gross > minimum and earnings is None:
        raise PensionReliefError(f'Enter relevant UK earnings for pension relief. Gross relief-at-source '
                                 f'contributions of £{_exact_amount(gross)} exceed the £{_exact_amount(minimum)} basic amount.')
    limit = max(minimum, earnings or Decimal(0))
    if gross > limit:
        raise PensionReliefError(f'Gross relief-at-source pension contributions of £{_exact_amount(gross)} exceed the '
                                 f'earnings-based relief limit of £{_exact_amount(limit)}. Review the amount and eligibility '
                                 'before calculating liability.')
    if gross > policy.pension_standard_annual_limit:
        raise PensionReliefError(f'Gross pension contributions exceed the standard annual allowance of '
                          f'£{policy.pension_standard_annual_limit:,.2f}. Review any annual allowance '
                          'charge or carry-forward separately before calculating liability.')
    with localcontext(Context(prec=200)):
        actual = amount if basis == BASES[0] else gross / policy.gross_up
        return gross, dict(actual_paid_gbp=actual, gross_gbp=gross, provider_relief_gbp=gross - actual,
                           relevant_earnings_gbp=earnings, earnings_source=source if earnings is not None else None,
                           earnings_limit_gbp=limit if earnings is not None else None,
                           basic_amount_gbp=minimum)
