"""2024/25 liability using existing income, capital and sequential FTCR helpers.

Engine gains and FX remain unchanged. Exact-ledger and whole-pound return-box
views are separate for the historical runner, whose bounded scope is retained.
The saved-input UI uses the extended exact-ledger personal-liability pathway.
"""
import json
from dataclasses import asdict
from datetime import date
from decimal import Context, Decimal, ROUND_DOWN, ROUND_UP, localcontext
from pathlib import Path

from cgt_matching.runner import RunnerError, _object, _no_number
from .annual_income import FOREIGN_MISCELLANEOUS, FtcrClaimDecision, FTCR_APPROVED
from .interest import ORDINARY_INTEREST, SECURITIES_LENDING_INTEREST
from .hs263 import Hs263Item, calculate_sequential_hs263, optimise_hs263
from .income_tax_baseline import (IncomeTaxInputs, ReturnBoxInputs,
    calculate_baseline, calculate_return_presentation, calculate_personal_income)
from .pension_relief import assess_pension
from .tax_policy import LiabilityPolicy, liability_policy, parse_liability_values, uk_interest_withholding_rate

ZERO = Decimal(0)
ONE = Decimal(1)


def _selected_policy(year, policy):
    if policy is None:
        return liability_policy(year)
    if not isinstance(policy, LiabilityPolicy) or policy.year != year:
        raise ValueError('Liability policy must match the selected tax year')
    from .tax_policy import require_supported_liability_year
    from .tax_policy_store import policy_values
    require_supported_liability_year(year)
    parse_liability_values(policy_values(policy))
    return policy


def load_liability_inputs(path, year):
    raw = json.loads(Path(path).read_text(encoding='utf8'),
        object_pairs_hook=_object, parse_float=_no_number, parse_constant=_no_number)
    required = {'format_version', 'tax_year_start', 'reviewed', 'approval_provenance',
        'syep_terms_applied_in_2024_25', 'no_subsequent_foreign_tax_changes',
        'miscellaneous_allowance_election', 'syep_reporting_reference', 'policy_references'}
    if (not isinstance(raw, dict) or set(raw) != required or year != 2024 or
            type(raw['format_version']) is not int or raw['format_version'] != 1 or
            type(raw['tax_year_start']) is not int or raw['tax_year_start'] != year or
            any(raw[k] is not True for k in ('reviewed','syep_terms_applied_in_2024_25',
                                            'no_subsequent_foreign_tax_changes')) or
            raw['miscellaneous_allowance_election'] != 'no_optional_allowance' or
            any(not isinstance(raw[k],str) or not raw[k].strip() for k in
                ('approval_provenance','syep_reporting_reference','policy_references'))):
        raise RunnerError('Unsupported or incomplete reviewed 2024/25 liability inputs')
    return raw


def _sum(values):
    return sum(values, ZERO)


def load_claim_approval(path, year, input_hashes, decisions_hash, liability, hs263):
    """Bind explicit approval to unchanged reviewed inputs and the recomputed cap."""
    raw = json.loads(Path(path).read_text(encoding='utf8'),
        object_pairs_hook=_object, parse_float=_no_number, parse_constant=_no_number)
    required = {'format_version','tax_year_start','fx_method','calculation_view',
        'claimed_amount_gbp','reviewed','decision_reference','input_sha256',
        'decisions_sha256','approved_total_liability_gbp'}
    if (not isinstance(raw,dict) or set(raw) != required or
            type(raw['format_version']) is not int or raw['format_version'] != 1 or
            type(raw['tax_year_start']) is not int or raw['tax_year_start'] != year or
            year != 2024 or raw['fx_method'] != 'ibkr_trade_date' or
            raw['calculation_view'] != 'whole_pound_return' or raw['reviewed'] is not True or
            not isinstance(raw['decision_reference'],str) or not raw['decision_reference'].strip() or
            raw['input_sha256'] != input_hashes or raw['decisions_sha256'] != decisions_hash):
        raise RunnerError('FTCR approval does not match reviewed year, view or inputs')
    view=liability['views']['whole_pound_return']
    if (raw['claimed_amount_gbp'] != str(view['proposed_ftcr_claim_gbp']) or
            raw['approved_total_liability_gbp'] != str(view['total_tax_liability_after_proposed_ftcr_gbp']) or
            hs263.calculation_view != raw['calculation_view'] or
            view['proposed_ftcr_claim_gbp'] > hs263.permitted_credit_gbp):
        raise RunnerError('Approved FTCR amount or liability differs from recomputed result')
    return FtcrClaimDecision(year,FTCR_APPROVED,view['proposed_ftcr_claim_gbp'],
        raw['calculation_view'],raw['decision_reference'],True)


def _whole(value, expense=False):
    return value.quantize(ONE, rounding=ROUND_UP if expense else ROUND_DOWN)


def _penny(value):
    return value.quantize(Decimal('.01'), rounding=ROUND_DOWN)


def _validate_personal(personal):
    if (personal is None or personal['tax_year_start'] != 2024 or
            personal['taxpayer_region'] != 'England' or not personal['uk_tax_resident'] or
            personal['additional_reliefs_declared'] != 'nil' or
            personal['relevant_tax_charges_declared'] != 'nil' or
            personal['other_capital_disposals_declared'] != 'none' or
            any(personal[k] != ZERO for k in ('gift_aid_donations_gbp',
                'personal_pension_contributions_gbp', 'other_taxable_income_gbp',
                'other_current_year_capital_losses_outside_existing_calculations_gbp',
                'available_brought_forward_capital_losses_gbp'))):
        raise RunnerError('Liability scope requires confirmed England inputs without additional reliefs/disposals/losses')


def _capital_totals(rows, rounded, policy):
    groups = {}
    for row in rows:
        day = row['disposal_date']
        gain = row['gain_loss_gbp']
        if (type(day) is not date or not date(policy.year,4,6) <= day <= date(policy.year+1,4,5) or
                not isinstance(gain,Decimal) or not gain.is_finite()):
            raise RunnerError('Invalid capital liability source row')
        group = ('unlisted_shares' if row.get('unlisted_dissolution') is True else
                 'listed_shares' if 'asset' in row else 'other_assets')
        groups.setdefault(group, []).append(row)
    boxes = []
    gross = losses = ZERO
    before = after = ZERO
    for group, items in sorted(groups.items()):
        gains = _sum(max(ZERO,x['gain_loss_gbp']) for x in items)
        loss = _sum(max(ZERO,-x['gain_loss_gbp']) for x in items)
        declared_gains = _whole(gains) if rounded else gains
        declared_losses = _whole(loss,True) if rounded else loss
        gross += declared_gains
        losses += declared_losses
        boxes.append(dict(category=group, exact_gains_gbp=gains, exact_losses_gbp=loss,
            gains_gbp=declared_gains, losses_gbp=declared_losses))
        before += _sum(max(ZERO,x['gain_loss_gbp']) for x in items
                       if policy.cgt_change is None or x['disposal_date'] < policy.cgt_change)
        after += _sum(max(ZERO,x['gain_loss_gbp']) for x in items
                      if policy.cgt_change is not None and x['disposal_date'] >= policy.cgt_change)
    return boxes, gross, losses, before, after


def _loss_balances(gross, losses, brought_forward_losses, policy):
    used = min(brought_forward_losses, max(ZERO, gross-losses-policy.annual_exemption))
    unused = max(ZERO, losses-gross)
    return used, brought_forward_losses-used, unused


def capital_loss_balances(year, personal, rows, *, policy):
    """Exact loss balances for the supported capital scope, independent of income."""
    policy = _selected_policy(year, policy)
    brought = personal.get('available_brought_forward_capital_losses_gbp')
    if not isinstance(brought, Decimal) or not brought.is_finite() or brought < ZERO:
        raise RunnerError('Confirm capital losses brought forward')
    legacy = personal.get('legacy_personal_inputs', {})
    if legacy and (legacy['other_capital_disposals_declared'] != 'none' or
            Decimal(legacy['other_current_year_capital_losses_outside_existing_calculations_gbp']) != ZERO):
        raise RunnerError('Retained personal inputs declare other capital disposals or losses')
    with localcontext(Context(prec=200)):
        _, gross, losses, _, _ = _capital_totals(rows, False, policy)
        used, remaining, unused = _loss_balances(gross, losses, brought, policy)
        return used, remaining + unused


def _capital(rows, rounded, taxable_income, brought_forward_losses=ZERO,
             basic_rate_band=None, allow_basic_rate=False, *, policy=None):
    # Omitted policy is retained only for compatibility with historical callers.
    policy = liability_policy(2024) if policy is None else policy
    if basic_rate_band is None:
        basic_rate_band = policy.basic_limit
    if policy.cgt_change is None and policy.cgt_before != policy.cgt_after:
        raise RunnerError('A single-period CGT policy requires one identical rate pair')
    # The bounded caller has only ordinary listed shares and capital options.
    # No basic-rate allocation is inferred for other taxpayer circumstances.
    if not allow_basic_rate and taxable_income < policy.basic_limit:
        raise RunnerError('Liability CGT currently requires fully used basic-rate band')
    boxes, gross, losses, before, after = _capital_totals(rows, rounded, policy)
    # Apply box rounding reductions, losses and AEA first to the higher-rate
    # period. Exact source amounts remain separately audited above.
    rounding_reduction = before + after - gross
    reduce_after = min(after,rounding_reduction)
    after -= reduce_after
    before -= rounding_reduction - reduce_after
    loss_after = min(after,losses)
    after -= loss_after
    loss_before = min(before,losses-loss_after)
    before -= loss_before
    brought_used, brought_remaining, unused_losses = _loss_balances(
        gross, losses, brought_forward_losses, policy)
    brought_after = min(after,brought_used)
    after -= brought_after
    brought_before = min(before,brought_used-brought_after)
    before -= brought_before
    aea_after = min(after,policy.annual_exemption)
    after -= aea_after
    aea_before = min(before,policy.annual_exemption-aea_after)
    before -= aea_before
    # Reconcile to authoritative rounded box totals before penny truncation.
    # Cancelling recurring engine allocations must not lose a penny of tax.
    before = max(ZERO,gross-losses-brought_used-policy.annual_exemption)-after
    # The old lower-rate discount is 10 points, the new discount 6 points.
    # Assign unused basic band to old-period gains first; deductions to new first.
    basic_available = max(ZERO,basic_rate_band-taxable_income)
    old_lower = min(before,basic_available)
    new_lower = min(after,max(ZERO,basic_available-old_lower))
    old_tax = _penny(old_lower*policy.cgt_before[0]) + _penny((before-old_lower)*policy.cgt_before[1])
    new_tax = _penny(new_lower*policy.cgt_after[0]) + _penny((after-new_lower)*policy.cgt_after[1])
    return dict(return_categories=boxes, gross_gains_gbp=gross, gross_losses_gbp=losses,
        net_gains_gbp=gross-losses, annual_exempt_amount_gbp=policy.annual_exemption,
        brought_forward_losses_used_gbp=brought_used,
        brought_forward_losses_remaining_gbp=brought_remaining,
        current_year_losses_used_gbp=loss_before+loss_after,
        annual_exemption_used_gbp=aea_before+aea_after,
        unused_losses_gbp=unused_losses,
        losses_used_pre_30_october_gbp=loss_before, losses_used_post_30_october_gbp=loss_after,
        exemption_used_pre_30_october_gbp=aea_before, exemption_used_post_30_october_gbp=aea_after,
        taxable_pre_30_october_gbp=before, taxable_post_30_october_gbp=after,
        lower_rate_pre_30_october_gbp=old_lower, lower_rate_post_30_october_gbp=new_lower,
        tax_at_20_percent_gbp=old_tax, tax_at_24_percent_gbp=new_tax,
        tax_pre_30_october_gbp=old_tax, tax_post_30_october_gbp=new_tax,
        cgt_gbp=old_tax+new_tax,
        rounding='Whole-pound category gains down/losses up' if rounded else 'Exact engine gains/losses')


def calculate_liability(personal, income, capital_rows, oig_rows, settings, *, policy=None):
    _validate_personal(personal)
    policy = _selected_policy(personal['tax_year_start'], policy)
    if (income is None or income.tax_year_start != 2024 or
            not income.calculation_complete or not income.classification_complete or
            not income.cash_coverage_complete):
        raise RunnerError('Complete income calculations and classifications required for liability')
    if any(not x.reporting_mapping_complete for x in income.interest_facts):
        raise RunnerError('Unresolved interest reporting mapping prevents liability')
    if any(x.calculated_category == SECURITIES_LENDING_INTEREST and
           x.reporting_category != FOREIGN_MISCELLANEOUS for x in income.interest_facts):
        raise RunnerError('SYEP requires evidenced foreign miscellaneous fee treatment')
    with localcontext(Context(prec=200)):
        oig = _sum(x['gain_loss_gbp'] for x in oig_rows)
        if oig < ZERO:
            raise RunnerError('Negative OIG needs separate reviewed treatment')
        exact_boxes = dict(pensions=personal['pensions_and_state_benefits_gbp'],
            pid=income.pid_gross_gbp, syep=income.securities_lending_interest_gbp,
            oig=oig, uk_dividends=personal['other_uk_company_dividends_gbp']+income.uk_taxable_dividends_gbp,
            foreign_dividends=income.foreign_taxable_dividends_gbp)
        # Ordinary interest is rounded separately by reviewed reporting category.
        interest_groups = {}
        for fact in income.interest_facts:
            if fact.calculated_category == ORDINARY_INTEREST:
                interest_groups[fact.reporting_category] = interest_groups.get(fact.reporting_category,ZERO)+fact.exact_gbp
        if (abs(_sum(interest_groups.values())-income.ordinary_interest_gbp) > Decimal('1e-150') or
                abs(_sum(x.exact_gbp for x in income.interest_facts
                    if x.calculated_category == SECURITIES_LENDING_INTEREST)-income.securities_lending_interest_gbp) > Decimal('1e-150')):
            raise RunnerError('Liability interest source population does not reconcile')
        exact_boxes['treasury_bill_dds'] = getattr(income, 'dds_profit_gbp', ZERO)
        exact_boxes.update(('ordinary_'+k,v) for k,v in interest_groups.items())
        items = tuple(Hs263Item(x.item_id,x.gross_income_gbp,x.treaty_limited_tax_gbp)
                      for x in income.ftcr_items if x.status == 'qualifying_candidate')
        if any(x.review_amount_gbp != ZERO for x in income.ftcr_items):
            raise RunnerError('Unresolved nonzero foreign-tax eligibility prevents a maximum claim')
        result = {}
        for rounded, name in ((False,'exact_ledger'),(True,'whole_pound_return')):
            boxes = {k:(_whole(v) if rounded else v) for k,v in exact_boxes.items()}
            def liability(remaining_foreign):
                # Re-round remaining foreign dividends after each sequential
                # removal, as in the existing reviewed HS263 return-box view.
                foreign = _whole(remaining_foreign) if rounded else remaining_foreign
                ns = boxes['pensions']+boxes['pid']+boxes['syep']+boxes['oig']
                savings = _sum(v for k,v in boxes.items() if k.startswith('ordinary_')) + boxes['treasury_bill_dds']
                inputs = IncomeTaxInputs(ns,savings,boxes['uk_dividends'],foreign)
                if inputs.non_savings_income+savings+inputs.uk_dividends+foreign > policy.taper_start:
                    raise RunnerError('Personal allowance taper is outside this bounded liability scope')
                baseline = calculate_baseline(inputs, policy)
                if not rounded:
                    return baseline
                presentation = calculate_return_presentation(ReturnBoxInputs(
                    boxes['pensions'],ns-boxes['pensions'],savings,boxes['uk_dividends'],foreign), policy)
                return presentation
            def tax(remaining):
                return liability(remaining).income_tax_before_reliefs
            foreign_opening = exact_boxes['foreign_dividends']
            hs = calculate_sequential_hs263(items,foreign_opening,tax,
                '{}/{}'.format(policy.year,str(policy.year+1)[-2:]),name)
            baseline = liability(foreign_opening)
            taxable = baseline.baseline if rounded else baseline
            capital = _capital(capital_rows,rounded,
                taxable.taxable_non_savings+taxable.taxable_savings+taxable.taxable_dividends+taxable.dividend_allowance_used,
                policy=policy)
            credit = _penny(hs.permitted_credit_gbp)
            pre = _penny(baseline.income_tax_before_reliefs)
            result[name] = dict(income_boxes_gbp=boxes,income_tax=asdict(baseline),
                income_tax_before_ftcr_gbp=pre, hs263=asdict(hs),
                proposed_ftcr_exact_gbp=hs.permitted_credit_gbp,
                proposed_ftcr_claim_gbp=credit, claim_status='awaiting_user_approval',
                income_tax_after_proposed_ftcr_gbp=pre-credit, capital_gains_tax=capital,
                total_tax_liability_after_proposed_ftcr_gbp=pre-credit+capital['cgt_gbp'])
        return dict(tax_year_start=2024,fx_method='ibkr_trade_date',views=result,
            syep_treatment='US-source lending fee; non-savings miscellaneous income; SA100 TR3 box 17, description box 21; no PSA',
            oig_treatment='Non-savings miscellaneous income; SA106 box 41; excluded from CGT',
            optional_miscellaneous_allowance_gbp=ZERO,
            approval_provenance=settings['approval_provenance'],
            balance_payable_calculated=False,
            scope='Liability before domestic tax deducted/payments; proposed FTCR is not an approved claim'), hs


PERSONAL_AMOUNTS = (
    'employment_income_gbp', 'other_taxable_income_gbp', 'paye_tax_deducted_gbp',
    'other_uk_company_dividends_gbp', 'other_uk_interest_gbp',
    'pensions_and_state_benefits_gbp', 'personal_pension_contributions_gbp',
    'gift_aid_donations_gbp', 'available_brought_forward_capital_losses_gbp')

LEGACY_UK_INTEREST = 'other_uk_interest_gbp'
UNTAXED_UK_INTEREST = 'untaxed_uk_interest_gbp'
TAXED_UK_INTEREST = 'taxed_uk_interest_net_gbp'


def outside_uk_interest(personal):
    """Retain the legacy amount until the investor replaces it with both answers."""
    previous = personal.get(LEGACY_UK_INTEREST)
    if previous is not None and (not isinstance(previous, Decimal) or not previous.is_finite() or previous != ZERO):
        return previous, None, None
    return None, personal.get(UNTAXED_UK_INTEREST, previous), personal.get(TAXED_UK_INTEREST, previous)


def missing_personal_amounts(personal):
    names = [name for name in PERSONAL_AMOUNTS if name != LEGACY_UK_INTEREST and personal.get(name) is None]
    previous, untaxed, taxed_net = outside_uk_interest(personal)
    if previous is None:
        names.extend(name for name, value in ((UNTAXED_UK_INTEREST, untaxed),
                     (TAXED_UK_INTEREST, taxed_net)) if value is None)
    return names


def gross_taxed_uk_interest(net, rate):
    with localcontext(Context(prec=200)):
        return net / (ONE - rate)


def _gift_aid_donor_tax(actual, gross, gross_up, income_tax, cgt, source_credit):
    # SA110 A269 and A270 each discard pence. The full gross amount is
    # still used for adjusted net income and the band extensions. Compute
    # the whole-pound tax directly from the annual gross-up factor so a
    # recurring implied rate cannot round across a boundary.
    required = (_whole(gross) * (gross_up - ONE)) // gross_up
    cover = income_tax + cgt
    charge = max(ZERO, required - cover)
    # TIOPA 2010 s41. Only existing source-eligible credit can use the
    # excess cover. Neither the charge nor ordinary CGT is a credit.
    credit = min(source_credit, max(ZERO, cover - required)) if source_credit is not None else None
    return credit, dict(actual_donations_gbp=actual, gross_donations_gbp=gross,
        tax_treated_as_deducted_gbp=required,
        qualifying_income_tax_gbp=income_tax, qualifying_cgt_gbp=cgt,
        additional_charge_gbp=charge,
        ftcr_restriction_gbp=source_credit-credit if credit is not None else None)


def calculate_personal_liability(year, personal, income, capital_rows, oig_rows,
                                 ftcr_items=None, *, policy=None):
    """Current saved UI inputs plus existing investment facts, not an old claim.

    Exact-ledger estimate, with tax components truncated to pennies. Does not
    implement return-box mappings, NI or loan repayments. Gift Aid cover uses
    the SA110 whole-pound convention within this exact-ledger calculation.
    FTCR items are existing source-bound dividend candidates; None means unknown.
    """
    policy = _selected_policy(year, policy)
    if personal is None:
        raise RunnerError('Save personal information for this tax year first')
    unanswered = missing_personal_amounts(personal)
    if unanswered:
        raise RunnerError('Complete each personal amount, using 0 only for a confirmed nil amount')
    if personal.get('taxpayer_region') not in ('England', 'Wales', 'Northern Ireland'):
        raise RunnerError('Choose a supported tax region; Scottish Income Tax is not implemented')
    if personal.get('residence_basis') != 'UK resident — arising basis':
        raise RunnerError('Only UK residents taxed on the arising basis are currently supported')
    legacy = personal.get('legacy_personal_inputs', {})
    if legacy and (Decimal(legacy['other_current_year_capital_losses_outside_existing_calculations_gbp']) != ZERO or
            legacy['additional_reliefs_declared'] != 'nil' or legacy['relevant_tax_charges_declared'] != 'nil' or
            legacy['other_capital_disposals_declared'] != 'none'):
        raise RunnerError('Retained personal inputs declare additional losses, disposals, reliefs or charges outside the supported calculation')
    previous_interest, untaxed_interest, taxed_interest_net = outside_uk_interest(personal)
    amounts = [personal[k] for k in PERSONAL_AMOUNTS if k != LEGACY_UK_INTEREST]
    amounts.extend((untaxed_interest, taxed_interest_net) if previous_interest is None else (previous_interest,))
    if any(not isinstance(value, Decimal) or not value.is_finite() or value < ZERO for value in amounts):
        raise RunnerError('Personal amounts must be finite nonnegative Decimals')
    with localcontext(Context(prec=200)):
        pension, pension_assessment = assess_pension(personal, policy)
        actual_gift = personal['gift_aid_donations_gbp']
        gift = actual_gift * policy.gross_up
        reliefs = pension + gift
        for name in ('pid_gross', 'pid_tax', 'ordinary_interest', 'syep', 'dividends'):
            if not isinstance(income.get(name), Decimal) or not income[name].is_finite() or income[name] < ZERO:
                raise RunnerError('Complete nonnegative investment-income amounts are required')
        oig = _sum(row['gain_loss_gbp'] for row in oig_rows)
        if any(row['gain_loss_gbp'] < ZERO for row in oig_rows):
            raise RunnerError('Negative offshore income gains require separate treatment')
        non_savings = (personal['employment_income_gbp'] + personal['other_taxable_income_gbp'] +
            personal['pensions_and_state_benefits_gbp'] + income['pid_gross'] + income['syep'] + oig)
        dds = income.get('treasury_bill_dds', ZERO)
        if not isinstance(dds, Decimal) or not dds.is_finite() or dds < ZERO:
            raise ValueError('Treasury bill DDS profit must be a non-negative sterling amount')
        interest_rate, taxed_interest_gross, interest_tax = None, ZERO, ZERO
        if taxed_interest_net:
            interest_rate = uk_interest_withholding_rate(policy)
            taxed_interest_gross = gross_taxed_uk_interest(taxed_interest_net, interest_rate)
            interest_tax = taxed_interest_gross - taxed_interest_net
        external_interest = previous_interest if previous_interest is not None else untaxed_interest + taxed_interest_gross
        savings = external_interest + income['ordinary_interest'] + dds
        dividends = personal['other_uk_company_dividends_gbp'] + income['dividends']

        def liability(dividend_pool):
            return calculate_personal_income(non_savings, savings, dividend_pool, reliefs, policy=policy)

        computed = liability(dividends)
        baseline = computed['baseline']
        unrelieved = calculate_personal_income(non_savings,savings,dividends,policy=policy)['baseline']
        hs, ordering = None, None
        if ftcr_items is not None:
            items = tuple(ftcr_items)
            eligible_income = _sum(item.foreign_income_gbp for item in items
                                   if item.treaty_limited_tax_gbp != ZERO)
            remaining_investment_dividends = income['dividends'] - eligible_income
            # Group and annual ledgers can sum recurring FX amounts in different
            # orders. Use the source reconciliation tolerance for that residue.
            if remaining_investment_dividends < -Decimal('1e-150'):
                raise RunnerError('Credit-eligible foreign income exceeds the investment dividend base')
            fixed_dividends = (personal['other_uk_company_dividends_gbp'] +
                               max(ZERO, remaining_investment_dividends))
            # UK dividends and foreign sources with no credit remain taxable
            # in every liability comparison.
            optimised = optimise_hs263(items, eligible_income,
                lambda remaining: liability(fixed_dividends + remaining)['baseline'].income_tax_before_reliefs,
                '{}/{}'.format(policy.year,str(policy.year+1)[-2:]), 'exact_ledger')
            hs = optimised.schedule
            ordering = dict(status=optimised.status, baseline_credit_gbp=optimised.baseline_credit_gbp,
                upper_bound_gbp=optimised.upper_bound_gbp, eligible_source_income_gbp=eligible_income,
                total_dividend_income_gbp=dividends, dividends_not_removed_gbp=fixed_dividends)
        credit = _penny(hs.permitted_credit_gbp) if hs is not None else None
        pre = _penny(baseline.income_tax_before_reliefs)
        taxable_income = (baseline.taxable_non_savings + baseline.taxable_savings +
            baseline.taxable_dividends + baseline.dividend_allowance_used)
        capital = _capital(capital_rows,False,taxable_income,
            personal['available_brought_forward_capital_losses_gbp'],
            policy.basic_limit+reliefs,True,policy=policy)
        cgt = capital['cgt_gbp']
        total_before_credit = pre+cgt
        gift_aid = {}
        if actual_gift:
            credit, assessment = _gift_aid_donor_tax(actual_gift, gift, policy.gross_up, pre, cgt, credit)
            total_before_credit += assessment['additional_charge_gbp']
            gift_aid = {'gift_aid': assessment}
        total = total_before_credit-credit if credit is not None else None
        deductions = personal['paye_tax_deducted_gbp'] + income['pid_tax'] + interest_tax
        interest_evidence = (dict(taxed_uk_interest_gross_gbp=taxed_interest_gross,
            taxed_uk_interest_rate=interest_rate, uk_interest_tax_deducted_gbp=interest_tax)
            if taxed_interest_net else {})
        return dict(tax_year_start=year, income_tax=asdict(baseline),
            adjusted_net_income_gbp=computed['adjusted_net_income_gbp'],
            personal_allowance_gbp=computed['personal_allowance_gbp'],
            gross_pension_gbp=pension,gross_gift_aid_gbp=gift,
            **({'pension_relief': pension_assessment} if pension_assessment is not None else {}),
            gross_band_extension_gbp=reliefs,
            income_tax_before_reliefs_gbp=_penny(unrelieved.income_tax_before_reliefs),
            income_tax_relief_gbp=_penny(unrelieved.income_tax_before_reliefs)-pre,
            income_tax_before_ftcr_gbp=pre,
            income_tax_after_ftcr_gbp=pre-credit if credit is not None else None,
            ftcr_gbp=credit, hs263=asdict(hs) if hs is not None else None, ftcr_ordering=ordering,
            capital_gains_tax=capital, total_before_ftcr_gbp=total_before_credit,
            total_liability_gbp=total, paye_gbp=personal['paye_tax_deducted_gbp'],
            uk_pid_tax_deducted_gbp=income['pid_tax'], tax_deducted_gbp=deductions,
            balance_after_supported_deductions_gbp=total-deductions if total is not None else None,
            scope='Calculated estimate for supplied income and investment gains; FTCR is a calculated limit, not approval of a final claim',
            **interest_evidence, **gift_aid)
