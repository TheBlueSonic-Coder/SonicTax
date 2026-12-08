# Copyright (C) 2026 TheBlueSonic-Coder
# SPDX-License-Identifier: GPL-3.0-only

"""Reconcile dated ordinary gains and compare the 2024/25 CGT rate calculations."""
from datetime import date
from decimal import Context, Decimal, localcontext

from cgt_db.annual_liability import _capital, _penny
from cgt_db.income_tax_baseline import calculate_personal_income
from cgt_db.tax_policy import historical_liability_policy
from cgt_matching.reporting_precision import REPORTING_TOLERANCE
from cgt_matching.sa108_reporting import LISTED_SHARES, OTHER_ASSETS, UNLISTED_SHARES


ZERO = Decimal(0)
PENNY = Decimal('0.01')
TAXABLE_INCOME_FIELDS = ('taxable_non_savings', 'taxable_savings', 'taxable_dividends', 'dividend_allowance_used')
GUIDANCE = 'https://www.gov.uk/guidance/work-out-your-capital-gains-tax-adjustment-for-the-2024-to-2025-tax-year'
RECONCILED_FIELDS = (
    'gross_gains_gbp', 'gross_losses_gbp',
    'losses_used_pre_30_october_gbp', 'losses_used_post_30_october_gbp',
    'brought_forward_losses_used_gbp', 'brought_forward_losses_remaining_gbp',
    'exemption_used_pre_30_october_gbp', 'exemption_used_post_30_october_gbp',
    'taxable_pre_30_october_gbp', 'taxable_post_30_october_gbp',
    'lower_rate_pre_30_october_gbp', 'lower_rate_post_30_october_gbp',
    'tax_pre_30_october_gbp', 'tax_post_30_october_gbp', 'cgt_gbp',
)


def _nonnegative_amount(value):
    return isinstance(value, Decimal) and value.is_finite() and value >= ZERO


def _compare(capital, available_basic_band, policy):
    # SA110 TCSN 44–45 G46–G50 taxes all ordinary gains at the earlier
    # rates. Compare the same population after allowable losses and the AEA.
    taxable = capital['taxable_pre_30_october_gbp'] + capital['taxable_post_30_october_gbp']
    lower = min(taxable, available_basic_band)
    higher = taxable - lower
    automatic = _penny(lower * policy.cgt_before[0]) + _penny(higher * policy.cgt_before[1])
    adjusted = capital['cgt_gbp']
    difference = adjusted - automatic
    # Separate rate-period tax buckets can drop one more penny than HMRC's
    # combined old-rate buckets. The rate increase itself cannot be negative.
    rounding_variance = difference if -PENNY <= difference < ZERO else ZERO
    adjustment = None if difference < -PENNY else max(ZERO, difference)
    return dict(automatic_lower_rate_gains=lower, automatic_higher_rate_gains=higher,
                automatic_cgt=automatic, dated_cgt=adjusted, rate_adjustment=adjustment,
                penny_rounding_variance=rounding_variance)


def _paper_capital(groups, paper_amounts, brought_used, band_limit, taxable_income, policy):
    """Use the same rounded capital boxes as the paper return on both sides."""
    if not _nonnegative_amount(brought_used) or set(groups) - set(paper_amounts):
        return None
    period_totals = [ZERO, ZERO]
    paper_losses = ZERO
    for category, (gains, losses) in paper_amounts.items():
        if not _nonnegative_amount(gains) or not _nonnegative_amount(losses):
            return None
        pre, post, exact_losses = groups.get(category, (ZERO, ZERO, ZERO))
        # A paper rounding reduction belongs to the category that generated it.
        # Within that category preserve the existing later-period-first policy.
        reduction = pre + post - gains
        if not -REPORTING_TOLERANCE <= reduction < 1 + REPORTING_TOLERANCE:
            return None
        if not -REPORTING_TOLERANCE <= losses - exact_losses < 1 + REPORTING_TOLERANCE:
            return None
        paper_post = min(gains, max(ZERO, post - max(ZERO, reduction)))
        period_totals[0] += gains - paper_post
        period_totals[1] += paper_post
        paper_losses += losses
    year_start = date(policy.year, 4, 6)
    period_rows = (dict(disposal_date=year_start, gain_loss_gbp=period_totals[0]),
                   dict(disposal_date=policy.cgt_change, gain_loss_gbp=period_totals[1]),
                   dict(disposal_date=year_start, gain_loss_gbp=-paper_losses))
    return _capital(period_rows, False, taxable_income, brought_used, band_limit, True, policy=policy)


def box51_evidence(result, liability, *, policy=None, paper_amounts=None, paper_brought_used=None,
                   paper_income=None):
    unavailable = ('Box 51 is unavailable: complete dated capital facts and their existing '
                   'loss, exemption and rate allocations are needed.')
    evidence = dict(amount=None, paper_amount=None, reason=unavailable, details={})
    if result is None or result.tax_year_start != 2024 or liability is None or liability.get('tax_year_start') != 2024:
        return evidence
    if (getattr(result, 'partial_share_pools', False) or getattr(result, 'provisional_share_window', None) is not None
            or getattr(result, 'observed_through', None) is not None):
        return evidence
    cap = liability.get('capital_gains_tax')
    if (cap is None or result.share_calculation is None or result.share_calculation.reporting is None or
            result.option_calculation is None or result.option_calculation.reporting is None or
            getattr(result.option_calculation, 'provisional', None) is not None):
        return evidence
    if any(not _nonnegative_amount(cap.get(field)) for field in RECONCILED_FIELDS):
        return evidence
    if any(getattr(result, key).requirements or getattr(result, key).technical_error or
           getattr(result, key).result is None for key in ('shares', 'purchased_options', 'written_options')):
        return evidence
    facts = result.share_calculation.reporting.disposals + result.option_calculation.reporting.disposals
    futures = getattr(result, 'futures', None)
    if futures is not None:
        if futures.result is None or futures.requirements or futures.technical_error or futures.qualifications:
            return evidence
        facts += futures.result.rows
    try:
        historical = historical_liability_policy(2024, 1)
    except (OSError, ValueError):
        return evidence
    policy = historical if policy is None else policy
    if any(getattr(policy, field) != getattr(historical, field) for field in
           ('year', 'cgt_change', 'cgt_before', 'cgt_after', 'basic_limit', 'annual_exemption')):
        return evidence
    income = liability.get('income_tax', {})
    extension = liability.get('gross_band_extension_gbp')
    if not _nonnegative_amount(extension) or any(not _nonnegative_amount(income.get(key)) for key in TAXABLE_INCOME_FIELDS):
        return evidence

    with localcontext(Context(prec=200)):
        groups = {}
        rows = []
        for fact in facts:
            day, gain, category = fact.tax_date, fact.gain_gbp, fact.category
            if (fact.tax_year_start != 2024 or type(day) is not date or not date(2024, 4, 6) <= day <= date(2025, 4, 5)
                    or not isinstance(gain, Decimal) or not gain.is_finite()):
                return evidence
            row = dict(disposal_date=day, gain_loss_gbp=gain)
            if category == UNLISTED_SHARES:
                if getattr(fact, 'treatment', None) != 'dissolution' or gain > ZERO:
                    return evidence
                row['unlisted_dissolution'] = True
            elif category == LISTED_SHARES:
                row['asset'] = True
            elif category != OTHER_ASSETS:
                return evidence
            rows.append(row)
            pre, post, losses = groups.get(category, (ZERO, ZERO, ZERO))
            groups[category] = (pre + max(ZERO, gain) if day < policy.cgt_change else pre,
                                post + max(ZERO, gain) if day >= policy.cgt_change else post,
                                losses + max(ZERO, -gain))

        band_limit = policy.basic_limit + extension
        taxable_income = sum((income[field] for field in TAXABLE_INCOME_FIELDS), ZERO)
        basic = max(ZERO, band_limit - taxable_income)
        brought_forward = cap['brought_forward_losses_used_gbp'] + cap['brought_forward_losses_remaining_gbp']
        dated = _capital(rows, False, taxable_income, brought_forward, band_limit, True, policy=policy)
        if any(abs(cap[field] - dated[field]) > REPORTING_TOLERANCE for field in RECONCILED_FIELDS):
            evidence['reason'] = 'Box 51 is unavailable: the retained dated facts do not reconcile to the existing deductions and taxable gains.'
            return evidence

        comparison = _compare(dated, basic, policy)
        if comparison['rate_adjustment'] is None:
            evidence['reason'] = 'Box 51 is unavailable: the CGT comparison has an unexplained negative difference.'
            return evidence
        evidence['details'] = dict(
            gross_gains_before_change=sum((group[0] for group in groups.values()), ZERO),
            gross_gains_from_change=sum((group[1] for group in groups.values()), ZERO),
            current_losses=dated['gross_losses_gbp'], losses_before_change=dated['losses_used_pre_30_october_gbp'],
            losses_from_change=dated['losses_used_post_30_october_gbp'],
            brought_forward_losses_used=dated['brought_forward_losses_used_gbp'],
            exemption_before_change=dated['exemption_used_pre_30_october_gbp'],
            exemption_from_change=dated['exemption_used_post_30_october_gbp'],
            taxable_before_change=dated['taxable_pre_30_october_gbp'], taxable_from_change=dated['taxable_post_30_october_gbp'],
            available_basic_band=basic, existing_lower_rate_gains_before_change=dated['lower_rate_pre_30_october_gbp'],
            existing_lower_rate_gains_from_change=dated['lower_rate_post_30_october_gbp'],
            old_rates=policy.cgt_before, new_rates=policy.cgt_after, existing_cgt=dated['cgt_gbp'], **comparison)
        evidence['amount'] = comparison['rate_adjustment']
        evidence['reason'] = f"Box 51 October rate adjustment from exact gains: {_comparison_text(comparison)}"
        if paper_amounts is not None:
            paper_limit = policy.basic_limit
            if paper_income is not None:
                baseline = calculate_personal_income(*paper_income, policy=policy)['baseline']
                paper_taxable_income = sum((getattr(baseline, field) for field in TAXABLE_INCOME_FIELDS), ZERO)
                paper_limit += paper_income[3]
            else:
                # The band is irrelevant when paper deductions leave no later
                # taxable gains. An exhausted placeholder band gives that split.
                paper_taxable_income = policy.basic_limit
            paper = _paper_capital(groups, paper_amounts, paper_brought_used,
                                   paper_limit, paper_taxable_income, policy)
            if paper is None:
                evidence['reason'] += ' The paper entry awaits reconciled whole-pound capital boxes.'
            elif paper_income is None:
                if paper['taxable_post_30_october_gbp'] == ZERO:
                    evidence['paper_amount'] = ZERO
                    evidence['reason'] += ' No later-period gains remain taxable on the whole-pound SA108 capital inputs, so the paper rate adjustment is nil.'
                else:
                    evidence['reason'] += ' The paper entry requires the available basic-rate band from the final whole-pound income and relief entries.'
            else:
                paper_basic = max(ZERO, paper_limit - paper_taxable_income)
                comparison = _compare(paper, paper_basic, policy)
                evidence['paper_amount'] = comparison['rate_adjustment']
                evidence['details']['paper'] = dict(**comparison, gross_gains=paper['gross_gains_gbp'],
                    current_losses=paper['gross_losses_gbp'], brought_forward_losses_used=paper_brought_used,
                    available_basic_band=paper_basic,
                    taxable_before_change=paper['taxable_pre_30_october_gbp'],
                    taxable_from_change=paper['taxable_post_30_october_gbp'])
                evidence['reason'] += f' On the whole-pound return inputs, {_comparison_text(comparison)}'
    return evidence


def _comparison_text(comparison):
    amounts = f"£{comparison['dated_cgt']:,.2f} CGT at the dated rates compared with £{comparison['automatic_cgt']:,.2f} at the earlier rates"
    variance = comparison['penny_rounding_variance']
    if variance:
        return amounts + ' differs by a penny due to rate-bucket rounding. The rate increase contributes £0.00.'
    if comparison['rate_adjustment'] is None:
        return amounts + ' has an unexplained negative difference. The paper adjustment remains pending.'
    return amounts + f" gives a rate adjustment of £{comparison['rate_adjustment']:,.2f}."
