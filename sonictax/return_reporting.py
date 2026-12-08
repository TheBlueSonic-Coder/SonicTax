# Copyright (C) 2026 TheBlueSonic-Coder
# SPDX-License-Identifier: GPL-3.0-only

"""Annual return presentation over existing exact calculation facts."""
from decimal import Context, Decimal, ROUND_DOWN, ROUND_UP, localcontext
from dataclasses import asdict, replace
from datetime import date, timedelta

from cgt_db.annual_liability import gross_taxed_uk_interest, outside_uk_interest
from cgt_db.pension_relief import PENSION_AMOUNT, RELEVANT_EARNINGS
from cgt_db.interest import ORDINARY_INTEREST, SECURITIES_LENDING_INTEREST
from cgt_db.income_reporting import TAXABLE_FUND_INTEREST
from cgt_db.interest_classification import load_reviewed_interest_classifications
from cgt_db.tax_policy import liability_policy, parse_liability_values
from cgt_db.tax_policy_store import policy_snapshot
from cgt_matching.share_aggregation import aggregate_listed_shares, aggregate_unlisted_shares
from cgt_matching.option_aggregation import aggregate_standalone_options
from cgt_matching.sa108_reporting import LISTED_SHARES, UNLISTED_SHARES, ReportingCompleteness
from cgt_matching.share_reporting import ShareReportingResult
from annual_reporting_scope import CAPITAL_CATEGORIES, income_dependencies, independent_capital
from cgt_adjustment import box51_evidence
from application_presenter import exact_sum, money
from cgt_matching.reporting_precision import REPORTING_TOLERANCE
from cgt_matching.annual_return_policy import validate_sa108_references
from cgt_matching.annual_return_policy import CAPITAL_FIELDS, filing_definition, resolve_return_policy

GIFT_AID_NOTE = ('Your Gift Aid donations require sufficient qualifying UK Income Tax or Capital Gains Tax '
                 'to cover the tax reclaimed by charities. An additional tax charge applies where this '
                 'requirement is not met.')


def gift_aid_rows(liability):
    """The same Gift Aid figures for Export and its reports."""
    gift = liability.get('gift_aid')
    if gift is None:
        return ()
    rows = (
        ('Actual Gift Aid donations', gift['actual_donations_gbp']),
        ('Grossed-up Gift Aid donations', gift['gross_donations_gbp']),
        ('Tax treated as deducted (SA110 whole pounds)', gift['tax_treated_as_deducted_gbp']),
        ('Qualifying Income Tax cover', gift['qualifying_income_tax_gbp']),
        ('Qualifying CGT cover', gift['qualifying_cgt_gbp']),
        ('Additional Gift Aid tax charge', gift['additional_charge_gbp']),
    )
    if gift['ftcr_restriction_gbp']:
        rows += (('Foreign Tax Credit Relief restricted by Gift Aid', gift['ftcr_restriction_gbp']),)
    return rows


def pension_relief_rows(liability):
    """Use the accepted liability assessment in Export and its PDF."""
    pension = liability.get('pension_relief')
    if pension is None:
        return ()
    rows = (('Actual member payments', pension['actual_paid_gbp']),
            ('Basic-rate relief from the provider', pension['provider_relief_gbp']),
            ('Gross relief-at-source contribution', pension['gross_gbp']))
    if pension['relevant_earnings_gbp'] is not None:
        rows += ((f"Pension eligibility using {pension['earnings_source']}", pension['relevant_earnings_gbp']),)
    return rows

ZERO = Decimal(0)
ONE = Decimal(1)
YEAR = 2024
_RESOLVE_REPORTING = object()


def reporting_metadata(year, *, policy=None):
    mapping = resolve_return_policy(year) if policy is None else policy
    validate_sa108_references(mapping)
    if mapping.identity.tax_year_start != year:
        raise ValueError('The annual reporting policy belongs to a different tax year.')
    return dict(year_label='{}/{}'.format(year, str(year+1)[-2:]), form_year=year+1,
        period_start=mapping.capital.period_start, period_end=mapping.capital.period_end,
        oig_box=mapping.entries['offshore_income_gain'][0], references=mapping.references)


def paper_box(box):
    return box.replace(' ', ' box ', 1)


def ftcr_box_label(box):
    return 'box 2' if box == 'F1 2' else paper_box(box)


def filing_column(reference):
    return reference.split()[1] if reference in ('F2 B', 'F3 E', 'F3 F') else reference


def claim_columns(report):
    layout = report.get('filing_layout', {}).get('foreign_dividends')
    if layout is None:
        return 'the corresponding foreign-income claim columns'
    claim, taxable = layout['claim'], layout['taxable']
    if (claim, taxable) == ('F3 E', 'F3 F'):
        return 'F3 claim/taxable columns E/F'
    return f'claim column {claim} and taxable column {taxable}'


def entry(box, description, exact=None, rounding='down'):
    amount = (exact.quantize(ONE, rounding=ROUND_UP if rounding == 'up' else ROUND_DOWN)
              if exact is not None else None)
    return dict(box=box, description=description, exact=exact, amount=amount, rounding=rounding)


def _mapped_entry(policy, fact, exact=None, *, suffix='', box=None):
    mapped_box, label, rounding = policy.entries[fact]
    return entry(mapped_box if box is None else box, label + suffix, exact, rounding)


def _sum(values):
    return sum(values, ZERO)


def _combined(left, right):
    return left + right if left is not None and right is not None else None


def reviewed_interest(income, path=None, year=YEAR):
    """Reuse the existing source-bound loader; never infer country from currency."""
    interest = (income.interest or getattr(income,'provisional_interest',None)) if income is not None else None
    if interest is None:
        return (), 'Imported interest calculation is unavailable.'
    if not interest.taxable_facts:
        return (), ''
    current = getattr(income,'interest_reporting_decisions',())
    if path is None and getattr(income,'reporting_components',None) is not None:
        return current, ('' if len(current)==len(interest.taxable_facts) else
            'Missing source-country reporting facts can be supplied in Results & Review; no annual classification file is required.')
    if path is None:
        return (), 'Imported interest return mapping requires an explicit source-bound review.'
    try:
        decisions = load_reviewed_interest_classifications(path, interest, income.ledger)
    except ValueError as error:
        return (), 'Imported interest return mapping is unavailable: {}'.format(error)
    return decisions, ''


def _interest_amounts(income, decisions, notes, year, mapping):
    interest = (income.interest or getattr(income,'provisional_interest',None)) if income is not None else None
    if interest is None:
        return None, None, [], []
    facts = interest.taxable_facts
    if not facts:
        return ZERO, ZERO, [], []
    decisions_by_source = {d.source: d for d in decisions if d.reviewed and d.tax_year_start == year}
    if len(decisions_by_source) != len(decisions) or not set(decisions_by_source) <= {f.source for f in facts}:
        notes.append('Imported interest needs its existing source-bound return mapping; no country or savings treatment is inferred.')
        return None, None, [], []
    uk = misc = ZERO
    foreign = {}
    foreign_misc = {}
    missing_ordinary = missing_lending = False
    events = {e.source:e for e in income.ledger.events} if getattr(income,'interest_exclusions',()) else {}
    for source in getattr(income,'interest_exclusions',()):
        description = dict(events[source].attributes).get('description','').upper()
        if 'MANAGED SECURITIES (SYEP) INTEREST' in description:
            missing_lending = True
        elif 'CREDIT INT' in description:
            missing_ordinary = True
        else:
            missing_ordinary = missing_lending = True
    for fact in facts:
        d = decisions_by_source.get(fact.source)
        if d is None or d.calculated_category != fact.category or not d.reporting_mapping_complete:
            missing_ordinary |= fact.category == ORDINARY_INTEREST
            missing_lending |= fact.category == SECURITIES_LENDING_INTEREST
            continue
        if fact.category == ORDINARY_INTEREST and d.reporting_category == 'uk_interest' and d.country_code == 'GB':
            uk += fact.exact_gbp
        elif fact.category == ORDINARY_INTEREST and d.reporting_category == 'foreign_interest' and d.country_code != 'GB':
            key = (d.country_code, d.country_name)
            foreign[key] = foreign.get(key, ZERO) + fact.exact_gbp
        elif (fact.category == SECURITIES_LENDING_INTEREST and d.reporting_category == 'foreign_miscellaneous_income'
                and d.country_code != 'GB' and len(d.country_code)==2 and d.country_code.isupper()):
            misc += fact.exact_gbp
            key = (d.country_code,d.country_name)
            row = foreign_misc.setdefault(key,dict(country=d.country_code,name=d.country_name,
                exact=ZERO,sources=[],decision_references=[]))
            row['exact'] += fact.exact_gbp
            row['sources'].append(fact.source)
            row['decision_references'].append(d.decision_reference)
        else:
            notes.append('An imported interest category has no supported return mapping.')
            missing_ordinary |= fact.category == ORDINARY_INTEREST
            missing_lending |= fact.category == SECURITIES_LENDING_INTEREST
    if missing_ordinary or missing_lending:
        notes.append('Imported interest needs its existing source-bound return mapping; no country or savings treatment is inferred. Independently mapped components remain available.')
    return ((None if missing_ordinary else uk), (None if missing_lending else misc), ([] if missing_ordinary else
        [dict(country=country, name=name, exact=gross) for (country,name), gross in sorted(foreign.items())]),
        [dict(row,hmrc_code=mapping.country_codes.get(row['country']),sources=tuple(row['sources']),
            decision_references=tuple(row['decision_references'])) for key,row in sorted(foreign_misc.items())])


def _capital_section(result, name, notes, year, mapping, *, independent_shares=False):
    policy = mapping.capital
    shares = name != 'options'
    unlisted = name == 'unlisted shares'
    category = UNLISTED_SHARES if unlisted else LISTED_SHARES if shares else 'other_property_assets_and_gains'
    section = policy.section(category)
    aggregate_shares = aggregate_unlisted_shares if unlisted else aggregate_listed_shares
    values = None
    categories = ('shares',) if shares else ('purchased_options', 'written_options')
    futures = getattr(result, 'futures', None) if not shares else None
    futures_ready = futures is None or (futures.result is not None and not futures.requirements and
                                        not futures.technical_error and not futures.qualifications)
    if not futures_ready:
        notes.extend(issue.message for issue in futures.requirements + futures.qualifications)
        if futures.technical_error:
            notes.append(futures.technical_error)
    if result is not None and futures_ready and all(getattr(result,k).result is not None and
            not getattr(result,k).requirements and not getattr(result,k).technical_error for k in categories):
        try:
            if shares and result.share_calculation is not None:
                if result.share_calculation.reporting.tax_year_start != year:
                    raise ValueError('Share reporting facts belong to a different tax year')
                values = aggregate_shares(result.share_calculation.reporting, policy=policy)
            elif shares and independent_shares:
                values = aggregate_shares(ShareReportingResult(
                    year, result.shares.result.rows, ReportingCompleteness(True, True, True, ())), policy=policy)
            elif name == 'options' and result.option_calculation is not None and result.option_calculation.reporting is not None:
                if result.option_calculation.reporting.tax_year_start != year:
                    raise ValueError('Option reporting facts belong to a different tax year')
                values = aggregate_standalone_options(result.option_calculation.reporting, policy=policy)
                if futures is not None and futures.result.rows:
                    facts = futures.result.rows
                    if any(f.tax_year_start != year for f in facts):
                        raise ValueError('Futures reporting facts belong to a different tax year')
                    extras = (Decimal(len(facts)), exact_sum(f.proceeds_gbp for f in facts),
                              exact_sum(f.allowable_costs_gbp for f in facts),
                              exact_sum(max(f.gain_gbp, ZERO) for f in facts),
                              exact_sum(max(-f.gain_gbp, ZERO) for f in facts))
                    with localcontext(Context(prec=200)):
                        values = replace(values, **{field: getattr(values, field) + extra
                            for field, extra in zip(CAPITAL_FIELDS, extras)})
            if values is not None and values.tax_year_start != year:
                raise ValueError('Capital reporting subtotal belongs to a different tax year')
        except ValueError as error:
            values = None
            notes.append('Capital reporting subtotal unavailable: {}'.format(error))
    if values is None:
        label = name if shares else 'options and futures'
        notes.append(f'The {label} return boxes need complete canonical disposal facts.')
    boxes = (section.count_box, section.proceeds_box, section.allowable_costs_box,
             section.gains_box, section.losses_box)
    rows = []
    for box, field in zip(boxes, CAPITAL_FIELDS):
        label, rounding = mapping.capital_fields[field]
        exact = Decimal(getattr(values, field)) if values is not None else None
        rows.append(entry(f'{mapping.page_for(category)} {box}', label, exact, rounding))
        if unlisted:
            rows[-1]['sa108_category'] = UNLISTED_SHARES
    return rows


def capital_return_sections(report):
    """Split the existing return rows for the annual and qualified summaries."""
    rows = report['sa108']
    unlisted = [row for row in rows[10:] if row.get('sa108_category') == UNLISTED_SHARES]
    other = [row for row in rows[10:] if row.get('sa108_category') != UNLISTED_SHARES]
    return rows[:5], rows[5:10], unlisted, other


def dividend_entries(income, country, liability, *, policy):
    """Keep each reviewed rate's withholding history separate from dividends paid without withholding."""
    groups=[g for g in income.ftcr_items if g.country_code==country['country']]
    prepared=getattr(income,'reporting_components',None) is not None
    def fallback():
        rate=None
        if prepared and groups:
            exposed=[g for g in groups if g.net_foreign_tax_gbp!=ZERO]
            rates={getattr(g,'treaty_rate',None) for g in exposed}
            if (len(rates)==1 and None not in rates and
                    abs(_sum(g.net_foreign_tax_gbp for g in groups)-country['actual_tax'])<=REPORTING_TOLERANCE):
                rate=next(iter(rates))
        return [dict(country=country['country'],name=country['name'],hmrc_code=country['hmrc_code'],
            reference=country['name']+' dividends',gross=country['gross'],
            actual_tax=_mapped_entry(policy, 'actual_foreign_tax', country['actual_tax']),
            treaty_tax=country['tax'],credit=country['calculated_credit'],rate=rate,filing_unverified=True,
            rate_note=('Resolved limit only; income completeness, eligibility and the final UK credit remain separate.' if rate is not None else
                'Rate unavailable or dependent on dividend type; no country-wide rate is assumed.'))]
    if country['gross']['exact'] is None or not groups or any(not hasattr(g,'gross_income_gbp') or not hasattr(g,'distribution_sources') for g in groups):
        return fallback()
    seen=set()
    for group in groups:
        if seen.intersection(group.distribution_sources):
            return fallback()
        seen.update(group.distribution_sources)
    if (abs(_sum(g.gross_income_gbp for g in groups)-country['gross']['exact'])>REPORTING_TOLERANCE or
            abs(_sum(g.net_foreign_tax_gbp for g in groups)-country['actual_tax'])>REPORTING_TOLERANCE):
        return fallback()
    grouped={}
    for group in groups:
        rate=(getattr(group,'treaty_rate',None) if prepared or
              (group.status=='qualifying_candidate' and group.review_amount_gbp==ZERO) else None)
        # A charge followed by a full reversal still has withholding history.
        # Its existing net tax and permitted credit remain zero.
        paid_without_withholding = group.net_foreign_tax_gbp == ZERO and not getattr(group, 'withholding_sources', ())
        grouped.setdefault((paid_without_withholding, rate),[]).append(group)
    rows=[]
    hs=liability.get('hs263') if liability is not None else None
    for (paid_without_withholding,rate),items in sorted(grouped.items(), key=lambda item: (item[0][0], item[0][1] is None, item[0][1] or ZERO)):
        actual=_sum(g.net_foreign_tax_gbp for g in items)
        supported=all(g.status=='qualifying_candidate' or (g.review_amount_gbp==ZERO and
            g.qualifying_candidate_gbp==ZERO and g.net_foreign_tax_gbp==ZERO) for g in items)
        ids={g.item_id for g in items}
        credit=_sum(r['permitted_credit_gbp'] for r in hs['rows'] if r['item_id'] in ids) if hs is not None else None
        label=country['name']+' dividends'
        if len(grouped)>1:
            label+=' - '+('{:g}% reviewed rate'.format(rate*100) if rate is not None else 'rate not established')
        rows.append(dict(country=country['country'],name=country['name'],hmrc_code=country['hmrc_code'],
            reference=label,gross=_mapped_entry(policy, 'foreign_dividends', _sum(g.gross_income_gbp for g in items)),
            actual_tax=_mapped_entry(policy, 'actual_foreign_tax', actual),
            treaty_tax=_mapped_entry(policy, 'group_treaty_tax', _sum(g.treaty_limited_tax_gbp for g in items) if supported else None),
            paid_without_withholding=paid_without_withholding,
            credit=credit,rate=rate,rate_note=('Resolved limit only; eligibility remains under review and no final UK credit is established.' if rate is not None and not supported else
                'Existing reviewed limit; selecting it does not establish the final UK credit.' if rate is not None else
                'No foreign tax withheld; rate not established and pending decisions are unchanged.' if actual==ZERO else
                'Rate unavailable or dependent on dividend type; do not guess.')))
    return rows


def personal_calculation_inputs(personal):
    p=personal or {}
    with localcontext(Context(prec=200)):
        gross=p.get('gross_taxable_income_gbp')
        parts=[p.get(k) for k in ('employment_income_gbp','other_taxable_income_gbp','pensions_and_state_benefits_gbp')]
        if gross is None and all(v is not None for v in parts):gross=_sum(parts)
    previous, untaxed, taxed = outside_uk_interest(p)
    interest = (('Previously saved UK interest (unclassified)', previous),) if previous is not None else (
        ('Untaxed UK interest outside imported records', untaxed), ('Taxed UK interest received after tax', taxed))
    rows=(('Gross taxable income (employment, pensions and other ordinary income)',gross),
        ('Tax deducted outside imported records',p.get('paye_tax_deducted_gbp')),
        ('UK dividends outside imported records',p.get('other_uk_company_dividends_gbp')),
        *interest)
    gift = p.get('gift_aid_donations_gbp')
    if gift != ZERO:
        rows += (('Gift Aid - actual amount paid', gift),)
    rows += (('Personal pension payments',p.get(PENSION_AMOUNT)),
        ('Capital losses brought forward',p.get('available_brought_forward_capital_losses_gbp')))
    if p.get(RELEVANT_EARNINGS) is not None:
        rows += (('Relevant UK earnings for pension eligibility', p[RELEVANT_EARNINGS]),)
    return [dict(description=label,exact=value) for label,value in rows]


def _paper_cgt_income(report, personal, liability, mapping, capital_policy):
    """Supply a paper-band comparison only when the rounded income entries are known."""
    if liability is None:
        return None
    employment = personal.get('employment_income_gbp')
    pensions = personal.get('pensions_and_state_benefits_gbp')
    state = personal.get('state_pension_in_combined_total_gbp')
    reliefs = liability.get('gross_band_extension_gbp')
    exact_income = liability.get('income_tax', {}).get('total_income')
    if not all(isinstance(value, Decimal) and value.is_finite() and value >= ZERO
               for value in (employment, pensions, reliefs, exact_income)):
        return None
    if reliefs:
        gift, pension = personal.get('gift_aid_donations_gbp'), liability.get('gross_pension_gbp')
        if any(value is None or value != value.to_integral_value() for value in (gift, pension)):
            return None
    policy = capital_policy
    rounded_employment = employment.to_integral_value(rounding=ROUND_DOWN)
    if rounded_employment <= exact_income and rounded_employment - policy.personal_allowance >= policy.basic_limit + reliefs:
        # Verified employment alone exhausts the band even with full PA. Other
        # income cannot produce a band on which to charge the capital gains.
        return rounded_employment, ZERO, ZERO, reliefs
    if personal.get('other_taxable_income_gbp') != ZERO:
        # An unsplit ordinary income amount cannot establish whole-pound inputs.
        return None
    if pensions and (not isinstance(state, Decimal) or not state.is_finite() or not ZERO <= state <= pensions):
        return None
    state = state if pensions else ZERO
    boxes = {row['box']: row for row in report['sa100'] + report['sa106']}
    present = (boxes.get(mapping.entries[key][0]) for key in ('pid', 'offshore_income_gain', 'uk_interest', 'uk_dividends'))
    pid, oig, interest, dividends = tuple((row['exact'], row['amount']) if row and row['exact'] is not None else (ZERO, ZERO)
                                          for row in present)
    taxed_gross, paper_taxed_gross = ZERO, ZERO
    if liability.get('taxed_uk_interest_gross_gbp'):
        destination = mapping.entries.get('taxed_uk_interest')
        taxed_row = boxes.get(destination[0]) if destination else None
        rate = liability.get('taxed_uk_interest_rate')
        if not taxed_row or taxed_row['amount'] is None or rate is None:
            return None
        taxed_gross = liability['taxed_uk_interest_gross_gbp']
        paper_taxed_gross = gross_taxed_uk_interest(taxed_row['amount'], rate)
    # Separate paper entries can change the band. Use the mapped figures only
    # where the foreign tax treatment cannot change the overseas gross inputs.
    foreign_dividends, foreign_savings = (), ()
    if report.get('actual_foreign_tax') == ZERO:
        foreign_dividends = tuple(row['gross'] for row in report['countries'] if row['gross']['exact'] is not None)
        foreign_savings = tuple(row['gross'] for row in report['foreign_interest'] if row['gross']['exact'] is not None)
    total = _sum((employment, pensions, pid[0], oig[0], interest[0], taxed_gross, dividends[0],
                 _sum(row['exact'] for row in (*foreign_dividends, *foreign_savings))))
    if abs(total - exact_income) > REPORTING_TOLERANCE:
        return None
    ordinary = rounded_employment + state.to_integral_value(rounding=ROUND_DOWN) + (pensions - state).to_integral_value(rounding=ROUND_DOWN)
    return (ordinary + pid[1] + oig[1], interest[1] + paper_taxed_gross + _sum(row['amount'] for row in foreign_savings),
            dividends[1] + _sum(row['amount'] for row in foreign_dividends), reliefs)


def fund_classification_notes(result, *, include_income=True):
    """Describe the evidence used for fund classifications in this calculation."""
    share = getattr(result, 'share_calculation', None) or getattr(result, 'independent_share_calculation', None)
    uses = getattr(share, 'decision_uses', ())
    disposal_states = {use.get('classification_state') for use in uses if use.get('fund_candidate')}
    capital = (getattr(result, 'shares', None), getattr(result, 'offshore_income_gains', None))
    if any(issue.code == 'etf_assumption' for category in capital for issue in getattr(category, 'qualifications', ())):
        disposal_states.add('assumed')
    disposal_requirements = {issue.code for category in capital for issue in getattr(category, 'requirements', ())}
    lines = []
    if 'verified' in disposal_states:
        lines.append('Fund disposals · Verified fund status. An HMRC entry matches the exact share class on the disposal date.')
    if 'assumed' in disposal_states:
        lines.append('Fund disposals · Assumed under an established policy. The calculation includes the enabled policy or saved investor decision.')
        if any(use.get('application_assumption') == 'etf_non_reporting' for use in uses):
            lines.append('The offshore ETF policy assumes non-reporting status where broker evidence identifies the offshore instrument and no applicable reporting status was established. Incomplete or unavailable HMRC list evidence limits this assumption.')
    if 'unresolved' in disposal_states:
        lines.append('Fund disposals · Unresolved — requires review. Affected return entries remain pending.')
    if 'fund_status_history' in disposal_requirements:
        lines.append('Fund holding history · Unresolved — requires review. Check the reporting status throughout the holding period before using the affected disposal figures.')
    if disposal_requirements & {'share_eri_basis', 'fund_eri_period', 'fund_eri_conflict'}:
        lines.append('Excess reportable income (ERI) · Unresolved — requires review. Check the effect on allowable cost before using the affected disposal figures.')
    if include_income:
        income = getattr(getattr(result, 'investment_income', None), 'result', None)
        payment_states = {state for _, state in getattr(income, 'fund_income_classifications', ())}
        if getattr(income, 'fund_income_assumptions', ()):
            payment_states.add('assumed')
        if 'verified' in payment_states:
            lines.append('Fund payments · Verified treatment. The savings classification uses evidence recorded by the investor for the receipt or an applicable dated fund decision. Independent validation of that evidence requires a separate check.')
        if 'assumed' in payment_states:
            lines.append('Fund payments · Assumed under an established policy. The calculation includes the configured default dividend treatment or a reusable full-gross income policy. The qualifying-investments test can affect whether offshore fund payments are savings income.')
        if 'unresolved' in payment_states:
            lines.append('Fund payments · Unresolved — requires review. Affected return entries remain pending.')
        if any(period.issue for period in getattr(income, 'eri_periods', ())):
            lines.append('Fund income periods · Unresolved — requires review. Check the affected ERI periods before using the corresponding income figures.')
    if lines:
        lines.append('These labels describe the evidence used in the calculation. Filing assurance requires a separate review.')
    return tuple(lines)


def build_return_report(year, personal, result, liability=None, interest_decisions=(), *,
                        scoped_partials=False, affected_capital=CAPITAL_CATEGORIES, capital_policy=None,
                        reporting_policy=_RESOLVE_REPORTING, reporting_error=''):
    """Reporting sums/rounding only. Never run matching or recompute liability."""
    report = dict(year=year,sa100=[], sa106=[], countries=[], foreign_interest=[], foreign_miscellaneous=[], sa108=[], notes=[],
                  descriptions=[], calculated_credit=None, approved_claim=None,components={},
                  dividend_entries=[],liability=liability,ftcr_choice=None,actual_foreign_tax=None,
                  personal_inputs=personal_calculation_inputs(personal),
                  taxpayer_region=(personal or {}).get('taxpayer_region',''),
                  pension_payment_basis=(personal or {}).get('personal_pension_payment_basis',''))
    notes = report['notes']
    if result is not None and result.tax_year_start == year:
        fund_notes = fund_classification_notes(result)
        if fund_notes:
            report['fund_classification_notes'] = fund_notes
            notes.extend(fund_notes)
    independent_shares = False
    affected_income = set()
    if getattr(result, 'partial_share_pools', False) and result.tax_year_start == year:
        liability = report['liability'] = None
        if not scoped_partials or not result.partial_exclusions:
            notes.append('Annual return boxes require resolution of the excluded holdings.')
            return report
        report['scoped_partial'] = True
        end = date(year + 1, 4, 5)
        coverage = result.partial_coverage
        if coverage is None or coverage[0] < end or coverage[1] < end + timedelta(days=30):
            notes.append('Annual return boxes await complete year-end statements and matching coverage.')
            return report
        # Carry the retained calculation into this reporting-only projection.
        # The full-report and liability paths keep the original partial snapshot.
        result = replace(result, share_calculation=result.independent_share_calculation)
        independent_shares = 'shares' not in affected_capital
        result = replace(result, **{name: independent_capital(result, getattr(result, name))
                                   for name in CAPITAL_CATEGORIES - affected_capital})
        affected_income = income_dependencies(result)
        if ('all', '') in affected_income:
            result = replace(result, investment_income=replace(result.investment_income, result=None))
        if affected_income:
            notes.append('The annual investment income boxes need resolution of the affected cash records.')
    fund_payments_pending = False
    if result is not None and result.tax_year_start == year and result.investment_income.result is not None:
        from cgt_matching.fund_periods import pending_fund_payment_evidence, pending_income_components
        fund_income = result.investment_income.result
        fund_payments_pending = bool(pending_fund_payment_evidence(fund_income))
        affected_income.update(pending_income_components(fund_income))
        if any(period.issue for period in getattr(fund_income, 'eri_periods', ())):
            notes.append('Check the open fund reporting periods before using the affected income boxes.')
        if fund_payments_pending:
            liability = report['liability'] = None
            report['fund_payment_limitation'] = (
                'UK and overseas savings entries are pending because the treatment of some fund payments is unresolved. '
                'Previously classified receipts are still available in Results & Review.')
            notes.append(report['fund_payment_limitation'])
    if liability is not None and liability.get('tax_year_start', year) != year:
        liability = report['liability'] = None
    try:
        mapping = resolve_return_policy(year) if reporting_policy is _RESOLVE_REPORTING else reporting_policy
        if mapping is None:
            raise ValueError(reporting_error or 'No annual reporting policy is available for this tax year.')
        report['metadata'] = reporting_metadata(year, policy=mapping)
        report['reporting_identity'] = asdict(mapping.identity)
        report['reporting_entries'] = dict(mapping.entries)
        report['filing_layout'] = filing_definition(mapping)
        report['reporting_capital'] = dict(
            section_labels={section.category: section.label for section in mapping.capital.sections},
            full_page_references=mapping.explicit_filing,
            adjustment_box=mapping.capital.rate_change_adjustment_box,
            disposal_value_filing_threshold=mapping.capital.disposal_value_filing_threshold,
            annual_exempt_amount_individual=mapping.capital.annual_exempt_amount_individual)
        report['pid_includes_reviewed_lending'] = mapping.pid_includes_reviewed_lending
    except (ValueError, OSError) as error:
        notes.append(str(error))
        return report
    report['policy_snapshot'] = liability.get('policy_snapshot') if liability else None
    if result is not None and result.tax_year_start != year:
        result = None
    if getattr(result, 'provisional_share_window', None) is not None:
        report['liability'] = None
        notes.append('Provisional figures are available in Results & Review. Annual return boxes await complete matching coverage.')
        return report
    if getattr(result, 'observed_through', None) is not None:
        report['liability'] = None
        notes.append('In-progress figures are available in Results & Review. Annual return boxes await complete year-end statements and matching coverage.')
        return report
    if report.get('scoped_partial'):
        notes.append('Annual boxes are shown where the excluded holdings cannot affect them. Other boxes remain pending.')
    p = personal or {}
    if relief_boxes := mapping.filing['personal_reliefs']:
        personal_reliefs = []
        if liability is not None and liability.get('pension_relief'):
            personal_reliefs.append((f"SA100 {paper_box(relief_boxes['pension'])}",
                                     'Gross eligible relief-at-source pension contribution',
                                     liability['pension_relief']['gross_gbp']))
        if p.get('gift_aid_donations_gbp'):
            personal_reliefs.append((f"SA100 {paper_box(relief_boxes['gift_aid'])}",
                                     'Gift Aid payments made in the year',
                                     p['gift_aid_donations_gbp']))
        if personal_reliefs:
            report['personal_reliefs'] = tuple(personal_reliefs)
    def blocked_income(kind, country=''):
        return (kind, country) in affected_income or (kind, '') in affected_income

    income_category = result.investment_income if result is not None else None
    income = income_category.result if income_category is not None and not income_category.technical_error else None
    annual = income.annual_income if income is not None else None
    prepared = getattr(income,'reporting_components',None)
    fund_savings_tax_review = any(issue.code == 'fund_savings_foreign_tax'
                                  for issue in getattr(income, 'reporting_requirements', ()))
    if fund_savings_tax_review:
        savings_box = paper_box(mapping.entries['overseas_savings_total'][0])
        columns = mapping.filing['fund_savings']
        guidance = (f"Report the gross figures in column {filing_column(columns['gross'])}. "
                    f"Column {filing_column(columns['taxable'])} uses gross income if you claim credit, "
                    'or income after any allowable deduction if you do not. '
                    if columns else 'Check the gross and taxable columns in the applicable SA106 notes. ')
        report['fund_savings_tax_review'] = (
            'Foreign tax on fund savings needs a separate review. ' + guidance +
            f'Complete SA106 {savings_box} once that treatment is established.')
        notes.append(report['fund_savings_tax_review'])
    source_facts = (getattr(income,'source_facts',()) if prepared is not None else annual.source_facts if annual is not None else ())
    bills = getattr(income, 'treasury_bill_redemptions', ())
    dds = getattr(income, 'dds_profit_gbp', ZERO)
    dds_issues = tuple(q for q in getattr(income_category, 'requirements', ())
                       if q.code == 'treasury_bill_dds')
    dds_unresolved = bool(dds_issues)
    if bills or dds_unresolved:
        report['treasury_bill_dds'] = bills
        report['treasury_bill_dds_incomplete'] = dds_unresolved
        notes.extend(bill.qualification for bill in bills if bill.qualification)
    if dds_issues:
        report['treasury_bill_dds_issues'] = dds_issues
    report['calculated_income_components'] = prepared
    report['treaty_policy_uses'] = getattr(income,'treaty_policy_uses',())
    if prepared is not None:
        notes.append('Imported interest needs no repeated taxability classification. '
                     f"Calculated ordinary interest: {money(prepared['ordinary_interest'])}. "
                     f"Calculated securities-lending income: {money(prepared['syep'])}. "
                     'The return entries use the amounts with confirmed reporting treatment.')
        notes.extend(q.message for q in income.reporting_requirements)
        if any(q.code.startswith('ftcr_') for q in income.reporting_requirements):
            notes.append('Dividend country attribution does not establish credit eligibility. Resolved treaty limits are shown separately; outstanding eligibility or rule questions remain in Results & Review. No final claim is approved.')
        if any(use['policy']['origin']=='user-supplied' for use in report['treaty_policy_uses']):
            notes.append('Dividend country attribution and credit limits include user-supplied treaty overrides. A local rate is not independent verification of eligibility or an approved claim.')
    with localcontext(Context(prec=200)):
        uk_interest, lending, foreign_interest, foreign_misc = _interest_amounts(income, interest_decisions, notes, year, mapping)
        if blocked_income('interest'):
            uk_interest, foreign_interest = None, []
        if blocked_income('lending'):
            lending, foreign_misc = None, []
        previous_interest, untaxed_interest, taxed_interest = outside_uk_interest(p)
        interest = _combined(uk_interest, untaxed_interest)
        if previous_interest is not None:
            report['outside_uk_interest_note'] = (
                f'Previously saved UK interest of {money(previous_interest)} still needs to be split '
                'between taxed and untaxed amounts. The estimate still uses the previously saved amount. '
                f'The confirmed imported untaxed portion is {money(uk_interest)}.')
        elif taxed_interest and 'taxed_uk_interest' not in mapping.entries:
            report['unmapped_taxed_uk_interest'] = True
            report['outside_uk_interest_note'] = (f'The selected return policy has no verified box for the '
                                                f'{money(taxed_interest)} of taxed UK interest received after tax.')
        if 'outside_uk_interest_note' in report:
            notes.append(report['outside_uk_interest_note'])
        uk_dividends = None
        if prepared is not None:
            uk_dividends = prepared['uk_company_dividends'] if prepared.get('uk_company_dividends_complete') else None
        elif annual is not None:
            gb = [f for f in annual.source_facts if f.country_code == 'GB' and f.uk_category == 'taxable_dividend']
            events = {e.source: dict(e.attributes) for e in income.ledger.events}
            if all(events.get(f.source,{}).get('subCategory') in ('COMMON','REIT') for f in gb):
                uk_dividends = _sum(f.exact_gbp for f in gb)
            else:
                if mapping.explicit_filing:
                    box = paper_box(mapping.entries['uk_dividends'][0])
                    notes.append(f'Some UK dividends lack company-versus-fund reporting evidence; SA100 {box} is pending.')
                else:
                    notes.append('Some UK dividends lack company-versus-fund reporting evidence; boxes 4/5 are not guessed.')
        elif income is not None and income.reporting_totals is not None and all(r.taxable_dividends_gbp == ZERO for r in income.reporting_totals):
            uk_dividends = ZERO
        if blocked_income('dividends', 'GB'):
            uk_dividends = None
        dividends = _combined(uk_dividends, p.get('other_uk_company_dividends_gbp'))
        pid = pid_tax = None
        if income is not None:
            totals = income.reporting_totals
            if totals is None and prepared is not None:
                totals = income.provisional_reporting_totals
                by_source = {e.source:e for e in income.ledger.events}
                if any(dict(by_source[s].attributes).get('subCategory')=='REIT' and
                        dict(by_source[s].attributes).get('issuerCountryCode') in ('','GB') for s in income.reporting_exclusions):
                    totals = None
            if totals is not None:
                pid = _sum(r.pid_gross_gbp for r in totals)
                pid_tax = _sum(r.pid_tax_gbp for r in totals)
        if blocked_income('pid'):
            pid = None
        if blocked_income('pid_tax'):
            pid_tax = None
        other = _combined(pid,lending)
        # The selected form policy owns the destination for reviewed fees.
        sa100_other = other if mapping.pid_includes_reviewed_lending else pid
        report['components']=dict(imported_uk_interest=uk_interest, external_uk_interest=previous_interest,
            external_untaxed_uk_interest=untaxed_interest, external_taxed_uk_interest=taxed_interest,
            imported_uk_dividends=uk_dividends,external_uk_dividends=p.get('other_uk_company_dividends_gbp'),
            pid=pid,syep=lending,combined_other=other,pid_tax=pid_tax)
        report['sa100'] = [_mapped_entry(mapping, fact, exact) for fact, exact in (
            ('taxed_uk_interest', taxed_interest), ('uk_interest', interest), ('uk_dividends', dividends),
            ('pid', sa100_other), ('pid_tax', pid_tax)) if fact in mapping.entries]
        if sa100_other is not None and sa100_other != ZERO:
            report['descriptions'].append(mapping.pid_description)
        if annual is not None or prepared is not None:
            if prepared is not None:
                from types import SimpleNamespace
                country_subtotals = tuple(SimpleNamespace(country_code=code,country_name=next(f.country_name for f in source_facts if f.country_code==code),
                    taxable_dividends_gbp=_sum(f.exact_gbp for f in source_facts if f.country_code==code and f.uk_category=='taxable_dividend'),
                    net_foreign_withholding_gbp=prepared['foreign_tax_by_country'].get(code,ZERO))
                    for code in sorted({f.country_code for f in source_facts if f.country_code}))
                if any(not f.country_code for f in source_facts):
                    notes.append('Some calculated dividends lack source-country attribution; those amounts are not assigned to HMRC country rows.')
            else:
                country_subtotals = annual.country_subtotals
            for country in country_subtotals:
                code = country.country_code
                sources = [f for f in source_facts if f.country_code == code and f.uk_category == 'taxable_dividend']
                if code == 'GB' or not sources:
                    continue
                groups = [g for g in income.ftcr_items if g.country_code == code]
                c = (_sum(g.treaty_limited_tax_gbp for g in groups) if groups and all(
                    g.status == 'qualifying_candidate' or (g.net_foreign_tax_gbp == ZERO and
                    g.review_amount_gbp == ZERO and g.qualifying_candidate_gbp == ZERO) for g in groups) else None)
                if prepared is not None and not {f.source for f in sources} <= {s for g in groups for s in g.distribution_sources}:
                    c = None
                credit = None
                if liability is not None and liability.get('hs263') is not None:
                    ids = {g.item_id for g in groups}
                    credit = _sum(r['permitted_credit_gbp'] for r in liability['hs263']['rows'] if r['item_id'] in ids)
                complete = (not blocked_income('dividends', code)
                            and (prepared is None or prepared['country_dividends_complete'].get(code,False)))
                withholding_blocked = blocked_income('withholding', code)
                if blocked_income('dividends', code) or withholding_blocked:
                    c = None
                if not complete:
                    notes.append(f'Dividend country attribution/treatment remains incomplete for {code}. '
                                 f'Confirmed classified income is {money(country.taxable_dividends_gbp)}. '
                                 'The country return entry is pending.')
                report['countries'].append(dict(country=code, name=country.country_name,
                    hmrc_code=mapping.country_codes.get(code), gross=_mapped_entry(
                        mapping, 'foreign_dividends', country.taxable_dividends_gbp if complete else None),
                    confirmed_gross_gbp=country.taxable_dividends_gbp,
                    tax=_mapped_entry(mapping, 'treaty_tax', c),
                    actual_tax=None if withholding_blocked else country.net_foreign_withholding_gbp,
                    calculated_credit=credit))
                if not (blocked_income('dividends', code) or withholding_blocked):
                    report['dividend_entries'].extend(dividend_entries(income, report['countries'][-1], liability, policy=mapping))
        elif income is not None and any(r.taxable_dividends_gbp for r in income.reporting_totals or ()):
            notes.append('Dividend country attribution is unavailable; no UK/foreign split is inferred.')
        report['foreign_dividend_population_complete'] = (
            (annual is not None or prepared is not None)
            and not fund_payments_pending
            and not any(kind == 'dividends' for kind, _ in affected_income)
            and all(f.country_code for f in source_facts if f.uk_category == 'taxable_dividend')
            and (prepared is None or all(complete for code, complete
                                        in prepared['country_dividends_complete'].items() if code != 'GB')))
        report['actual_foreign_tax']=(getattr(annual,'net_foreign_withholding_gbp',None) if annual is not None else None)
        if prepared is not None:
            report['actual_foreign_tax'] = prepared['actual_foreign_tax']
        if report['actual_foreign_tax'] is None and report['countries'] and not fund_payments_pending:
            if all(r['actual_tax'] is not None for r in report['countries']):
                report['actual_foreign_tax']=_sum(r['actual_tax'] for r in report['countries'])
        if any(kind == 'withholding' for kind, _ in affected_income):
            report['actual_foreign_tax'] = None
        if dds > ZERO and mapping.dds_overseas_savings:
            us_rows = [row for row in foreign_interest if row['country'] == 'US']
            foreign_interest = [row for row in foreign_interest if row['country'] != 'US']
            ordinary = _sum(row['exact'] for row in us_rows)
            foreign_interest.append(dict(country='US', name='United States', exact=ordinary + dds,
                                         ordinary_interest_gbp=ordinary, treasury_bill_dds_gbp=dds))
            foreign_interest.sort(key=lambda row: row['country'])
        incomplete_savings = dds_unresolved or uk_interest is None
        for row in foreign_interest:
            exact = row['exact']
            if (fund_payments_pending or dds_unresolved and row['country'] == 'US'
                    or dds > ZERO and uk_interest is None and row['country'] == 'US'):
                exact = None
            row.update(hmrc_code=mapping.country_codes.get(row['country']),
                       gross=_mapped_entry(mapping, 'foreign_savings', exact))
        report['foreign_interest'] = foreign_interest
        oig_category = result.offshore_income_gains if result is not None else None
        oig = (oig_category.result.net_gain_gbp if oig_category is not None and oig_category.result is not None
               and not oig_category.requirements and not oig_category.technical_error else None)
        report['sa106'] = [_mapped_entry(mapping, 'ftcr'), _mapped_entry(
            mapping, 'offshore_income_gain', oig, box=report['metadata']['oig_box'])]
        fund_savings = {decision.source for decision in getattr(income, 'reporting_decisions', ())
                        if decision.category == TAXABLE_FUND_INTEREST}
        overseas_fund_savings = set()
        fund_savings_unmapped = False
        if fund_savings:
            interest_result = income.interest or getattr(income, 'provisional_interest', None)
            ordinary_sources = {fact.source for fact in getattr(interest_result, 'taxable_facts', ())
                                if fact.category == ORDINARY_INTEREST}
            uk_savings_sources = {decision.source for decision in interest_decisions
                                  if decision.reviewed and decision.tax_year_start == year
                                  and decision.reporting_mapping_complete and decision.calculated_category == ORDINARY_INTEREST
                                  and decision.reporting_category == 'uk_interest' and decision.country_code == 'GB'}
            overseas_fund_savings = fund_savings - (uk_savings_sources & ordinary_sources)
            fund_savings_unmapped = bool(fund_savings - ordinary_sources)
        if dds > ZERO or dds_unresolved or fund_payments_pending or overseas_fund_savings or fund_savings_tax_review:
            savings_box = _mapped_entry(mapping, 'overseas_savings_total')
            if not (incomplete_savings or fund_savings_unmapped or fund_savings_tax_review) and (
                    mapping.dds_overseas_savings or overseas_fund_savings):
                savings_box['exact'] = _sum(row['gross']['exact'] for row in foreign_interest)
                savings_box['amount'] = _sum(row['gross']['amount'] for row in foreign_interest)
            report['sa106'].append(savings_box)
            if dds_unresolved:
                notes.append('Treasury bill review is outstanding. The overseas savings total is unavailable.')
            elif dds > ZERO:
                notes.append('Report Treasury bill DDS profit in SA106 overseas savings. The SA100 shortcut is for untaxed foreign interest.')
        if overseas_fund_savings:
            missing_codes = sorted({row['name'] for row in foreign_interest if row['hmrc_code'] is None})
            if missing_codes:
                report['foreign_savings_code_note'] = (
                    'The reporting policy has no HMRC country code for ' + ', '.join(missing_codes) +
                    '. The savings figures are shown. Confirm the country selection when filing.')
                notes.append(report['foreign_savings_code_note'])
        if 'foreign_lending' in mapping.entries:
            report['foreign_miscellaneous'] = foreign_misc
            names = ', '.join(r['name']+' ('+(r['hmrc_code'] or r['country'])+')' for r in foreign_misc)
            report['sa106'].append(_mapped_entry(mapping, 'foreign_lending', lending, suffix=' - '+names if names else ''))
            if foreign_misc:
                foreign_box = paper_box(mapping.entries['foreign_lending'][0])
                pid_box = paper_box(mapping.entries['pid'][0])
                report['descriptions'].append(f'SA106 {foreign_box}: overseas non-trade securities-lending fees, {names}'
                    f'. Included once here; excluded from SA100 {pid_box} and foreign savings income.')
        elif not mapping.pid_includes_reviewed_lending and (
                foreign_misc or (lending is not None and lending != ZERO)
                or (prepared and prepared.get('syep', ZERO) != ZERO)):
            report['unmapped_foreign_lending'] = (
                'The annual policy provides no verified return box for foreign securities-lending fees. '
                'These fees need separate reporting review. Other verified return entries are shown.'
            )
            report['foreign_miscellaneous'] = foreign_misc
            notes.append(report['unmapped_foreign_lending'])
        report['calculated_credit'] = liability.get('ftcr_gbp') if liability is not None and not fund_savings_tax_review else None
        claim_box = mapping.entries['ftcr'][0]
        related = claim_columns(report)
        notes.append(f'No input-bound approved FTCR claim is present: {paper_box(claim_box)} and {related} are not finalised. Calculated credit is not an approved claim; no historical approval is reused.')
        report['sa108'] = (_capital_section(result, 'options', notes, year, mapping) +
                           _capital_section(result, 'shares', notes, year, mapping, independent_shares=independent_shares))
        if result is not None and any(fact.category == UNLISTED_SHARES
                                      for fact in getattr(result.shares.result, 'rows', ())):
            report['sa108'].extend(_capital_section(result, 'unlisted shares', notes, year, mapping,
                                                     independent_shares=independent_shares))
        cap = liability['capital_gains_tax'] if liability is not None else None
        used = cap['brought_forward_losses_used_gbp'] if cap is not None else None
        remaining = (cap['brought_forward_losses_remaining_gbp']+cap['unused_losses_gbp'] if cap is not None else None)
        if (cap is None and capital_policy is not None and p.get('residence_basis') == 'UK resident — arising basis'
                and not report.get('scoped_partial') and all(row['exact'] is not None for row in report['sa108'])):
            from cgt_db.annual_liability import capital_loss_balances
            from application_liability import capital_rows
            try:
                used, remaining = capital_loss_balances(year, p, capital_rows(result), policy=capital_policy)
            except (ValueError, KeyError) as error:
                notes.append('Capital-loss reporting unavailable: {}'.format(error))
        policy = mapping.capital
        adjustment_box = policy.rate_change_adjustment_box
        report['sa108'].extend(entry(box, label, amount, rounding) for box, (label, rounding), amount in zip(
            policy.brought_forward_loss_boxes, mapping.capital_loss_rows, (used, remaining)))
        if year == 2024 and adjustment_box:
            paper = {row['box']: row['amount'] for row in report['sa108']}
            paper_sections = {}
            for section in policy.sections:
                page = mapping.page_for(section.category)
                gains_box = f'{page} {section.gains_box}'
                losses_box = f'{page} {section.losses_box}'
                if gains_box in paper or losses_box in paper:
                    paper_sections[section.category] = (paper.get(gains_box), paper.get(losses_box))
            adjustment_liability, adjustment_policy = liability, capital_policy
            if (record := report['policy_snapshot']) is not None:
                try:
                    bound = parse_liability_values(record['values'])
                    if (bound.year != year or policy_snapshot(bound, record['origin'], record['provenance']) != record
                            or (capital_policy is not None and capital_policy != bound)):
                        raise ValueError('Box 51 liability policy does not match its calculation.')
                    adjustment_policy = bound
                except (KeyError, TypeError, ValueError):
                    adjustment_liability = None
            elif adjustment_policy is None:
                try:
                    adjustment_policy = liability_policy(2024)
                except (OSError, ValueError):
                    adjustment_liability = None
            report['box51'] = box51_evidence(result, adjustment_liability, policy=adjustment_policy,
                paper_amounts=paper_sections, paper_brought_used=paper[policy.brought_forward_loss_boxes[0]],
                paper_income=_paper_cgt_income(report, p, adjustment_liability, mapping, adjustment_policy)
                if adjustment_liability is not None else None)
        else:
            report['box51'] = dict(amount=None, paper_amount=None, reason=(
                f"One main CGT rate period applies for {report['metadata']['year_label']}."
                if adjustment_box is None else 'No rate-change adjustment is calculated for the selected mapping.'),
                applicable=adjustment_box is not None)
        if adjustment_box:
            page, label, rounding = mapping.capital_adjustment
            report['sa108'].append(entry(f'{page} {adjustment_box}', label, report['box51']['paper_amount'], rounding))
        notes.append(report['box51']['reason'])
    report['notes'] = list(dict.fromkeys(notes))
    return report


def treasury_bill_limitations(report):
    """Render the same source-bound DDS questions in either annual PDF."""
    issues = report.get('treasury_bill_dds_issues', ())
    if not issues:
        return ()
    lines = [issue.message for issue in issues]
    bills = report.get('treasury_bill_dds', ())
    if bills:
        with localcontext(Context(prec=200)):
            subtotal = _sum(bill.taxable_profit_gbp for bill in bills)
        lines.append(f'Confirmed Treasury bill profit subtotal: £{subtotal:,.2f}. The annual overseas savings total remains pending.')
    mapping_entries = report.get('reporting_entries', {})
    box = mapping_entries.get('overseas_savings_total', ('F3 4',))[0]
    lines.append(f'SA106 {paper_box(box)} overseas savings, calculated FTCR and personal tax liability remain unavailable pending review.')
    return tuple(lines)


def use_calculated_ftcr(report, unavailable_reason):
    """Project the current liability credit into the annual Self Assessment entry."""
    liability = report['liability']
    savings_tax_review = report.get('fund_savings_tax_review')
    credit = liability['ftcr_gbp'] if liability is not None and not savings_tax_review else None
    report['calculated_credit'] = credit
    report['automatic_ftcr'] = True
    report['ftcr_unavailable_reason'] = '' if credit is not None else (
        savings_tax_review or unavailable_reason or (liability or {}).get('credit_limitation')
        or 'Complete the annual investment calculation and personal tax inputs.')
    report['notes'] = [note for note in report['notes'] if not note.startswith('No input-bound approved FTCR')]
    if report['sa106']:
        box, _, rounding = report['reporting_entries']['confirmed_ftcr']
        report['sa106'][0] = entry(box, 'Calculated Foreign Tax Credit Relief claim', credit, rounding)


def ftcr_filing_instruction(report):
    entries = report.get('sa106')
    if not report.get('automatic_ftcr') or not entries or entries[0]['amount'] is None:
        return ''
    box = paper_box(entries[0]['box'])
    gift = (report.get('liability') or {}).get('gift_aid', {})
    if gift.get('ftcr_restriction_gbp') and report['calculated_credit'] == ZERO:
        layout = report.get('filing_layout', {}).get('foreign_dividends')
        columns = (f"Columns {filing_column(layout['claim'])} and {filing_column(layout['taxable'])}"
                   if layout else 'The relevant claim and taxable columns')
        return (f'Gift Aid limits the allowable credit for SA106 {box} to £0. {columns} show '
                'the Foreign Tax Credit Relief method. If you choose deduction relief, follow the SA106 notes. '
                f'If you ask HMRC to calculate FTCR online, leave {box} blank.')
    return (f'Enter the SA106 {box} amount only for self-calculated FTCR. '
            'If you ask HMRC to calculate FTCR online, leave that box blank '
            'and complete the relevant foreign income and tax entries.')


def ftcr_ordering_notes(report):
    if not report.get('automatic_ftcr') or report.get('calculated_credit') is None:
        return ()
    liability = report.get('liability') or {}
    ordering = liability.get('ftcr_ordering') or {}
    restricted = liability.get('gift_aid', {}).get('ftcr_restriction_gbp')
    status = {
        'proven_maximum': ('Proven maximum source-specific FTCR before the Gift Aid restriction.' if restricted
                           else 'Proven maximum FTCR for these inputs.'),
        'best_order_found': ('Best permitted ordering found before the Gift Aid restriction. The calculated FTCR is an estimate.'
                             if restricted else 'Best permitted ordering found. The calculated FTCR is an estimate.'),
    }.get(ordering.get('status'))
    if status is None:
        return ()
    penny = Decimal('.01')
    baseline = ordering['baseline_credit_gbp'].quantize(penny, rounding=ROUND_DOWN)
    upper_bound = ordering['upper_bound_gbp'].quantize(penny, rounding=ROUND_DOWN)
    comparison = (f'The original ordering gives {money(baseline)} on these inputs. '
                  f'The credit upper bound in whole pennies is {money(upper_bound)}.')
    if restricted:
        comparison = (f'Before the Gift Aid restriction, the original ordering gives {money(baseline)}. '
                      f'The credit upper bound in whole pennies is {money(upper_bound)}.')
    income_base = (
        f"Eligible foreign income in the ordering was {money(ordering['eligible_source_income_gbp'])}. "
        f"Total UK and foreign dividend income in the tax calculation before allowances was {money(ordering['total_dividend_income_gbp'])}. "
        f"Dividends kept in every liability comparison were {money(ordering['dividends_not_removed_gbp'])}."
    )
    return status, comparison, income_base


def apply_ftcr_choice(report, state):
    from ftcr_choice import APPLICATION, ONLINE
    report['notes']=[n for n in report['notes'] if not n.startswith('No input-bound approved FTCR')]
    if report.get('fund_savings_tax_review'):
        return
    report['approved_claim']=state['claim']
    report['ftcr_choice']=state['choice']
    if not report['sa106']:
        return
    reference = report['sa106'][0]['box']
    claim_box = ftcr_box_label(reference)
    if state['choice']==APPLICATION and state['claim'] is not None:
        box, label, rounding = report['reporting_entries']['confirmed_ftcr']
        report['sa106'][0] = entry(box, label, state['claim'], rounding)
        report['notes'].append(f'The confirmed application claim is bound to these inputs. Paper {claim_box} is rounded down so it cannot exceed the supported credit. Complete the corresponding foreign-income claim columns when filing.')
    elif state['choice']==ONLINE:
        report['sa106'][0]['not_required']=True
        report['notes'].append(f'HMRC online will calculate relief from the relevant income and tax entries. Leave SA106 {claim_box} blank; this choice does not confirm an application-calculated claim.')
    else:
        report['notes'].append(f'No current application claim is confirmed. Save a reporting choice and explicitly confirm any application claim before entering SA106 {claim_box}.')
