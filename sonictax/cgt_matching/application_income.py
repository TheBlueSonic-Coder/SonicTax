"""Application cash income preparation; existing engines and immutable sources."""
import json
from dataclasses import dataclass, fields, replace
from datetime import date
from decimal import Context, Decimal, localcontext
from pathlib import Path
from typing import Optional, Tuple

from .preparation import decode_source_attributes
from cgt_db.application import classification_at, investments
from cgt_db.investor_policies import load_policy_settings, require_fund_income_reference
from .application_income_policy import (event_policy, in_year_withholding_groups, market_data_service,
                                        mechanical_corrections, paxos_account_maintenance_fee, policy_reference, exceptional_fund_payment_label,
                                        FUND_PAYMENT_EVIDENCE, fund_payment, fund_dividend_default_reason)
from .application_income_policy import structured_reit_dividend, BROKER_GROSS_PID, gross_pid_tax_adjustment
from cgt_db.repository import StaleRevision, database_revision, transaction
from cgt_db.cash_ledger import read_cash_ledger, link_withholding, INCOME_SOURCE_TYPES
from cgt_db.cash_completeness import CashCoverageDecision, build_cash_completeness_manifest
from cgt_db.income_fx import CashFxDateReview, convert_income_events, read_ibkr_cash_rates
from cgt_db.income_reporting import (IncomeReportingDecision, IncomeReportingError,
    TAXABLE_FUND_INTEREST, calculate_income_reporting_totals)
from cgt_db.income_reconciliation import (IssuerClassificationEvidence, UkIncomeDecision,
    WithholdingAdjustmentDecision, IncomeReconciliationError, reconcile_distribution_withholding)
from cgt_db.interest import (InterestDecision, InterestCalculationError, calculate_interest, add_fund_payment_interest,
    ORDINARY_INTEREST, SECURITIES_LENDING_INTEREST, DEBIT_INTEREST)
from cgt_db.ftcr_review import FtcrEligibilityDecision, TreatyLimit
from cgt_db.annual_income import InterestReportingDecision
from .annual_inputs import pack, unpack
from .application_confirmations import (load_share_confirmations, reviewed_history_request,
    ShareConfirmationRequired, ShareReviewRequirement as ReviewRequirement)
from .database import AccountAssignment, DatabaseAdapterError, _readonly_connection, _verify_period_coverage, _reviewed_period_coverage
from .models import Coverage, SourceRef
from .runner import RunnerError, _hash, _object, _no_number
from .sa108_reporting import validate_calculation_year
from .treasury_bills import (TreasuryBillCandidate, TreasuryBillRedemption, TreasuryBillReview,
                             prepare_treasury_bills, validate_review)


@dataclass(frozen=True)
class IncomeReviews:
    reporting: Tuple[IncomeReportingDecision, ...] = ()
    interest: Tuple[InterestDecision, ...] = ()
    cash: Tuple[CashCoverageDecision, ...] = ()
    adjustments: Tuple[WithholdingAdjustmentDecision, ...] = ()
    fx_dates: Tuple[CashFxDateReview, ...] = ()
    uk: Tuple[UkIncomeDecision, ...] = ()
    issuer: Tuple[IssuerClassificationEvidence, ...] = ()
    ftcr: Tuple[FtcrEligibilityDecision, ...] = ()
    treaties: Tuple[TreatyLimit, ...] = ()
    interest_reporting: Tuple[InterestReportingDecision, ...] = ()
    treasury_bills: Tuple[TreasuryBillReview, ...] = ()


class IncomeReviewRequired(ShareConfirmationRequired):
    pass


@dataclass(frozen=True)
class ApplicationIncomeResult:
    tax_year_start: int
    evidence_cutoff: date
    fx_method: str
    database_sha256: str
    ledger: object
    conversions: tuple
    reporting_decisions: tuple
    reporting_totals: Optional[object]
    interest: Optional[object]
    reconciliations: tuple
    cash_manifest: object
    ftcr_items: tuple
    annual_income: Optional[object]
    requirements: tuple
    provisional_reporting_totals: Optional[object] = None
    reporting_exclusions: tuple = ()
    provisional_interest: Optional[object] = None
    interest_exclusions: tuple = ()
    prior_period_attributions: tuple = ()
    source_facts: tuple = ()
    interest_reporting_decisions: tuple = ()
    reporting_requirements: tuple = ()
    treaty_policy_uses: tuple = ()
    reporting_components: Optional[dict] = None
    reporting_input_hashes: tuple = ()
    noncash_distributions: tuple = ()
    prior_period_input_hashes: tuple = ()
    treasury_bill_redemptions: Tuple[TreasuryBillRedemption, ...] = ()
    treasury_bill_candidates: Tuple[TreasuryBillCandidate, ...] = ()
    eri_periods: tuple = ()
    treasury_auction_input_hashes: tuple = ()
    fund_income_assumptions: tuple = ()
    fund_income_classifications: tuple = ()

    @property
    def dds_profit_gbp(self):
        with localcontext(Context(prec=200)):
            return sum((bill.taxable_profit_gbp for bill in self.treasury_bill_redemptions), Decimal(0))


def _group(event):
    return event.account_id, event.action_id, event.conid, event.currency


def _excluded_cash_sources(reviews):
    # A reviewed non-deducted debit remains an informational interest fact.
    # Historical cash-coverage exclusion is not deletion of its engine audit.
    audited_debits = {d.source for d in reviews.interest
        if d.category == DEBIT_INTEREST and d.treatment == 'excluded_non_deducted'}
    return {d.source for d in reviews.cash if d.status == 'excluded'} - audited_debits


def _group_sources(ledger, key):
    return tuple(sorted(e.source for e in ledger.events if _group(e) == key
                        and e.broker_type in INCOME_SOURCE_TYPES))


def _ledger(database, profile):
    from .application_request import effective_share_confirmations
    db = _readonly_connection(database)
    try:
        profile = effective_share_confirmations(db, profile)
    finally:
        db.close()
    mappings = {account: AccountAssignment(profile.owner_id, profile.capacity, True)
                for account in profile.taxable_accounts}
    return read_cash_ledger(database, mappings, profile.version_selections)


def save_income_reviews(db, tax_year, reviews, *, reconfirm_groups=(), expected_revision=None):
    """Save existing exception inputs, not outputs or automatic ordinary defaults.

    Group reviews bind to ALL currently selected source legs, so later corrections
    cannot inherit an earlier decision silently. Documents are not required.
    """
    _check_reviews(reviews, tax_year)
    profile = load_share_confirmations(db)
    if profile is None:
        raise ValueError('Save investor account scope before income reviews')
    database = next(row[2] for row in db.execute('PRAGMA database_list') if row[1] == 'main')
    ledger = _ledger(database, profile)
    start, end = date(tax_year, 4, 6), date(tax_year + 1, 4, 5)
    income_groups = {_group(e) for e in ledger.events if start <= e.event_date <= end
                     and e.broker_type in ('Dividends', 'Payment In Lieu Of Dividends')}
    for decision in reviews.cash:
        event = next((e for e in ledger.events if e.source == decision.source), None)
        if decision.status == 'excluded' and event is not None and event.broker_type == 'Withholding Tax' and _group(event) in income_groups:
            raise ValueError('Retain every withholding/correction leg for an in-year distribution; use reporting or FTCR treatment, not cash-leg removal')
    previous, previous_bindings = load_income_reviews(db, tax_year)
    bindings = {}
    for name in ('adjustments', 'ftcr'):
        old = {_group_key(item): item for item in getattr(previous, name)}
        for item in getattr(reviews, name):
            key = (name, _group_key(item))
            bindings[key] = (previous_bindings[key] if key not in reconfirm_groups and old.get(key[1]) == item and key in previous_bindings
                             else _group_sources(ledger, key[1]))
    payload = json.dumps({'format_version': 1,
        'fields': {f.name: pack(getattr(reviews, f.name)) for f in fields(IncomeReviews)},
        'group_sources': pack(bindings)}, sort_keys=True)
    with transaction(db):
        if expected_revision is not None and database_revision(db) != expected_revision:
            raise StaleRevision('Saved inputs changed. Reopen the payment before saving again.')
        updated = db.execute('UPDATE income_reviews SET payload=? WHERE tax_year_start=?', (payload, tax_year))
        if not updated.rowcount:
            db.execute('INSERT INTO income_reviews VALUES(?,?)', (tax_year, payload))


def _check_reviews(reviews, tax_year):
    validate_calculation_year(tax_year)
    types = (IncomeReportingDecision, InterestDecision, CashCoverageDecision,
        WithholdingAdjustmentDecision, CashFxDateReview, UkIncomeDecision,
        IssuerClassificationEvidence, FtcrEligibilityDecision, TreatyLimit, InterestReportingDecision, TreasuryBillReview)
    if not isinstance(reviews, IncomeReviews):
        raise TypeError('Supply IncomeReviews')
    for field, cls in zip(fields(IncomeReviews), types):
        value = getattr(reviews, field.name)
        if not isinstance(value, tuple) or any(not isinstance(item, cls) for item in value):
            raise ValueError('Invalid income review inputs: ' + field.name)
        if cls != IssuerClassificationEvidence and any(item.reviewed is not True for item in value):
            raise ValueError('Exceptional income inputs must be explicitly confirmed')
    pairs = {(r.purchase, r.redemption) for r in reviews.treasury_bills}
    if len(pairs) != len(reviews.treasury_bills):
        raise ValueError('Duplicate Treasury bill review')
    for review in reviews.treasury_bills:
        validate_review(review, tax_year)
    period = '{}/{}'.format(tax_year, str(tax_year + 1)[-2:])
    if any(d.uk_period != period for d in reviews.reporting + reviews.uk + reviews.adjustments) or any(
            d.tax_year_start != tax_year for d in reviews.interest + reviews.cash + reviews.interest_reporting):
        raise ValueError('Income review tax period differs from the saved year')
    if any(d.status not in ('excluded', 'unresolved') for d in reviews.cash):
        raise ValueError('Cash review may exclude or leave unresolved; calculated status is generated by engines')
    for decision in reviews.reporting:
        if decision.category == TAXABLE_FUND_INTEREST:
            require_fund_income_reference(decision.decision_reference)


def _group_key(item):
    return item.account_id, item.action_id, item.conid, item.currency


def load_income_reviews(db, tax_year):
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='income_reviews' AND type='table'").fetchone() is None:
        return IncomeReviews(), {}
    row = db.execute('SELECT payload FROM income_reviews WHERE tax_year_start=?', (tax_year,)).fetchone()
    if row is None:
        return IncomeReviews(), {}
    raw = json.loads(row[0], object_pairs_hook=_object, parse_float=_no_number, parse_constant=_no_number)
    if (not isinstance(raw, dict) or set(raw) != {'format_version', 'fields', 'group_sources'} or
            type(raw['format_version']) is not int or raw['format_version'] != 1 or
            not isinstance(raw['fields'], dict) or set(raw['fields']) not in
            ({f.name for f in fields(IncomeReviews)},
             {f.name for f in fields(IncomeReviews)} - {'treasury_bills'},
             {f.name for f in fields(IncomeReviews)} - {'interest_reporting', 'treasury_bills'})):
        raise RunnerError('Unsupported saved income reviews')
    reviews = IncomeReviews(**{k: unpack(v) for k, v in raw['fields'].items()})
    _check_reviews(reviews, tax_year)
    return reviews, unpack(raw['group_sources'])


def _unique(items, key):
    result = {}
    for item in items:
        identity = key(item)
        if identity in result:
            raise RunnerError('Duplicate saved income decision')
        result[identity] = item
    return result


def _tax_country(event):
    from .application_income_reporting import withholding_country
    return withholding_country(event)


def _reviewed_prior_period_corrections(db, ledger, year, reviews):
    """Reuse explicit, still-source-bound group periods, never cached totals."""
    start, end = date(year, 4, 6), date(year + 1, 4, 5)
    groups = {}
    for event in ledger.events:
        if event.broker_type in INCOME_SOURCE_TYPES:
            groups.setdefault(_group(event), []).append(event)
    current_sources = {d.source for d in reviews.reporting + reviews.cash + reviews.fx_dates}
    current_groups = {_group_key(d) for d in reviews.adjustments}
    coverage, audit, needs = [], [], []
    for (old_year,) in db.execute('SELECT tax_year_start FROM income_reviews WHERE tax_year_start < ? ORDER BY tax_year_start', (year,)):
        old, bindings = load_income_reviews(db, old_year)
        old_reporting = {d.source: d for d in old.reporting}
        for decision in old.adjustments:
            key = _group_key(decision)
            members = groups.get(key, ())
            tax = tuple(e for e in members if e.broker_type == 'Withholding Tax' and start <= e.event_date <= end)
            distributions = tuple(e for e in members if e.broker_type != 'Withholding Tax')
            if (not tax or not distributions or key in current_groups or
                    any(e.source in current_sources for e in members) or
                    bindings.get(('adjustments', key)) != _group_sources(ledger, key) or
                    any(not date(old_year, 4, 6) <= e.event_date <= date(old_year + 1, 4, 5) for e in distributions) or
                    any(e.source not in old_reporting or old_reporting[e.source].category != 'foreign_withholding' for e in tax)):
                continue
            reference = 'Existing source-bound {} attribution: {}'.format(decision.uk_period, decision.decision_reference)
            for event in tax:
                coverage.append(CashCoverageDecision(event.source, year, 'excluded',
                    'Withholding correction belongs to reviewed ' + decision.uk_period,
                    reference, 'All broker action source versions unchanged', reference, True))
            refs = {e.source for e in tax}
            audit.append(dict(group=key, uk_period=decision.uk_period, sources=tuple(sorted(refs)),
                decision_reference=decision.decision_reference, fx_treatment=decision.fx_treatment,
                retained_fx_reviews=tuple(d for d in old.fx_dates if d.source in refs)))
            needs.append(ReviewRequirement('income_prior_period', reference + '; excluded from this year to avoid double-counting', source_refs=tuple(sorted(refs))))
    return replace(reviews, cash=reviews.cash + tuple(coverage)), tuple(audit), needs


def _prepare(ledger, reviews, bindings, year, cutoff, db, *, fund_states=None):
    start, end = date(year, 4, 6), date(year + 1, 4, 5)
    period = '{}/{}'.format(year, str(year + 1)[-2:])
    requirements = []
    settings = load_policy_settings(db)
    from cgt_db.cash_broker_evidence import read_cash_broker_evidence, funding_movement
    database = next(row[2] for row in db.execute('PRAGMA database_list') if row[1] == 'main')
    unused_parsed, unused_hashes, broker_evidence = read_cash_broker_evidence(database)
    from .database import _select_versions
    from .application_confirmations import load_share_confirmations
    from .application_request import effective_share_confirmations
    from .preparation import commission_rebates, has_commission_rebate, REBATE_CONVENTION
    rebate_sources, rebate_problems = set(), ()
    if has_commission_rebate(db, unused_parsed):
        profile = load_share_confirmations(db)
        selections = effective_share_confirmations(db, profile).version_selections if profile else {}
        try:
            selected, unused = _select_versions(db, selections)
            unused_allocations, rebate_problems, rebate_resolved = commission_rebates(db, selected, unused_parsed,
                start=start, end=end)
            for tid, row in selected.items():
                attrs = decode_source_attributes(row[1])
                if (attrs.get('accountId'), attrs.get('transactionID')) in rebate_resolved:
                    rebate_sources.add(SourceRef(str(tid), str(row[0])))
        except DatabaseAdapterError as error:
            rebate_problems = ('Commission rebate source conflict; no allocation: ' + str(error),)
    requirements.extend(ReviewRequirement('commission_rebate', reason) for reason in rebate_problems)
    def need(code, message, *events):
        requirements.append(ReviewRequirement(code, message, source_refs=tuple(e.source for e in events)))
    by_source = {e.source: e for e in ledger.events}
    overrides = _unique(reviews.reporting, lambda d: d.source)
    interest_overrides = _unique(reviews.interest, lambda d: d.source)
    coverage = _unique(reviews.cash, lambda d: d.source)
    # An exceptional decision never falls back to a default after a version changes.
    stale_ids = set()
    for item in reviews.reporting + reviews.interest + reviews.cash + reviews.fx_dates + reviews.uk + reviews.issuer:
        source = getattr(item, 'source', None) or item.distribution_source
        if source not in by_source:
            stale_ids.add(source.canonical_id)
            requirements.append(ReviewRequirement('income_source_review',
                'Saved income decision source is missing or changed', source_refs=(source,)))
    excluded = _excluded_cash_sources(reviews)
    active = tuple(e for e in ledger.events if e.source not in excluded)
    in_year = tuple(e for e in active if start <= e.event_date <= end)
    distributions = tuple(e for e in in_year if e.broker_type in ('Dividends', 'Payment In Lieu Of Dividends'))
    keys = {_group(e) for e in distributions}
    income_events = tuple(e for e in active if e in distributions or e.broker_type == 'Withholding Tax'
        and (start <= e.event_date <= end or _group(e) in keys))
    links = {item.withholding_source: item for item in link_withholding(replace(ledger, events=active))}
    reporting, interests, uk = {}, {}, []
    catalogue = {item['security_key']: item for item in investments(db)}
    for event in distributions:
        automatic_basis = None
        automatic_pil = False
        pil_reason = ''
        fund_reason = ''
        policy, blocked = None, False
        if not event.action_id or not event.conid:
            need('income_action_identity', 'Distribution requires the original actionID and conid for attribution', event)
        decision = overrides.get(event.source)
        key = json.dumps(['IBKR', 'STK', 'conid', event.conid], separators=(',', ':'))
        investment = catalogue.get(key, {})
        treatment = classification_at(db, key, event.event_date, catalogue.values()) if investment and decision is None else None
        is_fund_payment = fund_payment(event, investment, treatment) or (decision is not None and decision.category == TAXABLE_FUND_INTEREST)
        fund_state = 'assumed' if decision is not None else 'unresolved'
        if is_fund_payment and decision is not None and decision.category == TAXABLE_FUND_INTEREST:
            try:
                require_fund_income_reference(decision.decision_reference)
            except ValueError:
                pass
            else:
                fund_state = 'verified'
        supplied = next((d for d in reviews.uk if d.distribution_source == event.source), None)
        issuer_supplied = any(d.distribution_source == event.source for d in reviews.issuer)
        if event.source.canonical_id in stale_ids:
            decision = None
            fund_reason = 'The saved payment decision no longer matches the imported source version.'
        elif decision is None:
            policy = event_policy(settings, event)
            blocked = supplied is not None or issuer_supplied or (event.source in coverage and coverage[event.source].status == 'unresolved')
            if blocked:
                fund_reason = 'Source-specific income or issuer evidence needs the applicable UK treatment confirmed.'
            structured, structured_applicable = (None, False) if is_fund_payment else structured_reit_dividend(
                event, catalogue, broker_evidence)
            if structured_applicable:
                policy_category = ('taxable_dividend' if policy and policy['treatment'] == 'full_gross_foreign_dividend'
                                   else 'uk_reit_pid' if policy and policy['treatment'] == 'uk_reit_pid' else None)
                blocked = blocked or structured is None or (policy is not None and policy_category != structured)
                if structured == 'uk_reit_pid':
                    members = [e for e in active if _group(e) == _group(event)]
                    distributions_in_group=[e for e in members if e.broker_type in ('Dividends','Payment In Lieu Of Dividends')]
                    supported_group=(len(distributions_in_group)==1 or
                        len(distributions_in_group)==2 and {e.broker_type for e in distributions_in_group}=={'Dividends','Payment In Lieu Of Dividends'} and
                        all(structured_reit_dividend(e,catalogue,broker_evidence)[0]=='uk_reit_pid' for e in distributions_in_group))
                    blocked = blocked or not supported_group or any(e.source.canonical_id in stale_ids or
                        (e.source in overrides and overrides[e.source].category!='uk_reit_pid') or
                        (e.source in coverage and coverage[e.source].status=='unresolved') for e in distributions_in_group)
                    blocked = blocked or any(e.broker_type == 'Withholding Tax' and
                        (e.amount > 0 or _tax_country(e) != 'GB' or e.source.canonical_id in stale_ids
                         or (e.source in overrides and overrides[e.source].category != 'uk_pid_tax')
                         or (e.source in coverage and coverage[e.source].status == 'unresolved')) for e in members)
                    blocked = blocked or -sum(e.amount for e in members if e.broker_type == 'Withholding Tax') > sum(e.amount for e in distributions_in_group)
                if not blocked and policy is None:
                    decision = IncomeReportingDecision(event.source, period, structured,
                        'Explicit IBKR UK REIT dividendType: ' + dict(event.attributes)['dividendType'],
                        'Application structured UK REIT source fallback; original source retained', True)
                    if structured == 'uk_reit_pid':
                        automatic_basis = BROKER_GROSS_PID
            if policy and not blocked and event.amount >= 0 and policy['treatment'] != 'source_review':
                category = {'full_gross_foreign_dividend': 'taxable_dividend', 'uk_reit_pid': 'uk_reit_pid',
                            'fund_interest': TAXABLE_FUND_INTEREST}.get(policy['treatment'])
                if category == TAXABLE_FUND_INTEREST and (not is_fund_payment or not event.conid or not event.action_id
                        or investment.get('identity_conflict', True) or len(investment.get('issuer_countries', ())) > 1
                        or not policy['effective_to']):
                    fund_reason = 'The reusable savings decision requires an exact fund identity and applicable dated fund evidence.'
                elif category == TAXABLE_FUND_INTEREST and exceptional_fund_payment_label(' '.join(
                        dict(event.attributes).get(key, '') for key in ('dividendType', 'description')).upper()):
                    fund_reason = 'This payment’s capital, property or exceptional label conflicts with the reusable savings decision.'
                elif category:
                    classification = ('Full gross fund distribution treated as savings income' if category == TAXABLE_FUND_INTEREST
                                      else 'Investor-selected full-source distribution treatment')
                    decision = IncomeReportingDecision(event.source, period, category, classification, policy_reference(policy), True)
                    fund_state = 'verified' if category == TAXABLE_FUND_INTEREST else 'assumed'
            if decision is None and policy is None and not blocked and is_fund_payment:
                fund_reason = fund_dividend_default_reason(event, investment, treatment, settings)
                if not fund_reason:
                    decision = IncomeReportingDecision(event.source, period, 'taxable_dividend',
                        'Full gross ETF dividend assumed under the established payment policy',
                        'Application ETF dividend policy; qualifying investments unverified; original broker source retained', True)
                    fund_state = 'assumed'
            if decision is None and policy is None and not blocked and not is_fund_payment and event.broker_type == 'Payment In Lieu Of Dividends':
                from .application_income_policy import ordinary_share_pil_default
                pil_reason = ordinary_share_pil_default(event, catalogue, treatment)
                if not pil_reason:
                    automatic_pil = True
                    decision = IncomeReportingDecision(event.source, period, 'taxable_dividend',
                        'Full gross ordinary-share payment in lieu; original broker PIL retained',
                        'Application ordinary-share PIL default; no country or FTCR approval inferred', True)
            if (decision is None and policy is None and not blocked and not is_fund_payment
                    and event.broker_type == 'Dividends' and event.amount >= 0 and treatment is not None and
                    treatment['tax_treatment'] == 'capital' and treatment['offshore_fund_status'] == 'not_offshore_fund' and
                    not any(cue in dict(event.attributes).get('description', '').upper()
                            for cue in ('YIELDMAX', 'PROPERTY INCOME DISTRIBUTION', 'PROPERTYINCOMEDIVIDEND', ' PID'))):
                decision = IncomeReportingDecision(event.source, period, 'taxable_dividend',
                    'Ordinary share cash dividend', 'Application ordinary-share dividend default', True)
        if is_fund_payment and fund_states is not None:
            fund_states[event.source] = fund_state if decision is not None else 'unresolved'
        if decision is None:
            if is_fund_payment:
                need(FUND_PAYMENT_EVIDENCE, fund_reason or 'The applicable fund payment policy requires review of this receipt.', event)
            elif event.broker_type == 'Payment In Lieu Of Dividends':
                reason = ('the saved source review no longer matches this source version' if event.source.canonical_id in stale_ids else
                          'the applicable saved policy requires individual source review' if policy is not None and policy['treatment']=='source_review' else
                          'an explicit UK/issuer or unresolved cash review blocks automatic treatment' if blocked else
                          pil_reason or 'the negative PIL correction needs its original payment and reviewed adjustment treatment')
                need('income_classification', 'PIL requires review: '+reason, event)
            else:
                need('income_classification', 'Confirm full-source UK treatment for distribution; PIL/fund/special income is not inferred', event)
            continue
        reporting[event.source] = decision
        supported_basis = {'Full gross cash distribution'}
        if decision.category == 'taxable_dividend':
            supported_basis.add('Historical workbook taxable dividend: full converted source cash')
        if decision.category == 'uk_reit_pid':
            supported_basis.add('Historical workbook PID: exact net cash plus linked UK PID tax')
        if supplied is not None and supplied.amount_basis not in supported_basis:
            need('income_amount_basis', 'Supply supported full-gross treatment or the necessary numerical adjustment through a separately supported calculation; no split is inferred from text', event)
        uk.append(supplied or UkIncomeDecision(event.source, decision.classification, period,
            automatic_basis or 'Full gross cash distribution',
            'Automatic ordinary-share PIL treatment; original broker type retained' if automatic_pil else
            'Explicit investor PIL treatment' if event.broker_type != 'Dividends' else 'Not a payment in lieu',
            decision.decision_reference, True))
    automatic_adjustments = mechanical_corrections(replace(ledger, events=active), start, end,
        reporting, reviews, stale_ids, _tax_country)
    in_year_groups = in_year_withholding_groups(replace(ledger,events=active), start, end,
        reporting, reviews, stale_ids, _tax_country)
    for event in income_events:
        if event.event_date > cutoff:
            need('income_evidence_cutoff', 'Known withholding correction exceeds confirmed history; extend coverage before calculation', event)
        if event.broker_type != 'Withholding Tax':
            continue
        link = links[event.source]
        if not link.distribution_sources or not all(ref in {e.source for e in distributions} for ref in link.distribution_sources):
            linked_events = [by_source[ref] for ref in link.distribution_sources]
            if linked_events and all(e.event_date < start for e in linked_events):
                need('income_prior_period_review', 'Review prior-year withholding correction attribution; original distribution dates: ' +
                     ', '.join(sorted({str(e.event_date) for e in linked_events})), event)
                continue
            linked_dates = sorted({by_source[ref].event_date.isoformat() for ref in link.distribution_sources})
            need('withholding_attribution', 'Withholding on {}: action {} links to {}. Import the missing distribution or review its UK period/exclusion; changing ETF treatment will not resolve this.'.format(event.event_date, event.action_id or '(missing)', ', '.join(linked_dates) if linked_dates else 'no imported distribution'), event)
        decision = overrides.get(event.source)
        if event.source.canonical_id in stale_ids:
            decision = None
        elif decision is None and not (event.source in coverage and coverage[event.source].status == 'unresolved'):
            linked = [reporting.get(ref) for ref in link.distribution_sources]
            country = _tax_country(event)
            if _group(event) in automatic_adjustments and linked and all(d is not None and d.category == 'taxable_dividend' for d in linked):
                decision = IncomeReportingDecision(event.source, period, 'foreign_withholding',
                    'Exact broker-action correction group', automatic_adjustments[_group(event)].decision_reference, True)
            elif _group(event) in in_year_groups:
                decision = IncomeReportingDecision(event.source, period, 'foreign_withholding',
                    'Exact broker-action withholding group', in_year_groups[_group(event)], True)
            elif (country=='GB' and event.amount<=0 and linked and all(d is not None and d.category=='uk_reit_pid' for d in linked)
                    and all(any(u.distribution_source==ref and u.amount_basis==BROKER_GROSS_PID for u in uk) for ref in link.distribution_sources)):
                decision = IncomeReportingDecision(event.source,period,'uk_pid_tax',
                    'Corroborated homogeneous gross PID/PIL action group; tax retained once without component allocation',
                    'Application structured UK REIT withholding default',True)
            elif link.status == 'single_distribution' and linked[0] is not None and (event.amount <= 0 or _group(event) in automatic_adjustments):
                category = ('uk_pid_tax' if country == 'GB' and linked[0].category == 'uk_reit_pid' else
                            'foreign_withholding' if country and country != 'GB' and linked[0].category in ('taxable_dividend', TAXABLE_FUND_INTEREST) else None)
                if category:
                    decision = IncomeReportingDecision(event.source, period, category,
                        'Exact broker action and explicit tax-country label', 'Application withholding default; not FTCR approval', True)
        if decision is None:
            reason = ('a positive reversal lacks an accepted unique exact original charge' if event.amount > 0 else
                'the linked distribution treatment is unresolved or mixed' if any(d is None or d.category != 'taxable_dividend' for d in [reporting.get(ref) for ref in link.distribution_sources]) else
                'the tax country, source exception or correction group is unresolved')
            need('withholding_attribution', 'Withholding {} {} on {}, action {}: {}. Inspect the affected tax legs; retain original dates and amounts.'.format(event.amount,event.currency,event.event_date,event.action_id or '(missing)',reason), event)
        else:
            reporting[event.source] = decision
    for event in in_year:
        if event.broker_type not in ('Broker Interest Received', 'Broker Interest Paid'):
            continue
        policy, blocked = None, False
        decision = interest_overrides.get(event.source)
        description = dict(event.attributes).get('description', '').upper()
        if event.source.canonical_id in stale_ids:
            decision = None
        elif decision is None:
            policy = event_policy(settings, event)
            blocked = event.source in coverage and coverage[event.source].status == 'unresolved'
            if policy and not blocked and policy['treatment'] == 'securities_lending_interest':
                decision = InterestDecision(event.source, year, SECURITIES_LENDING_INTEREST, 'taxable',
                    'Investor-selected identified securities-lending income', policy_reference(policy), True)
            if (decision is None and policy is None and not blocked and
                    event.broker_type == 'Broker Interest Received' and event.amount >= 0 and
                    'MANAGED SECURITIES (SYEP) INTEREST' in description):
                decision = InterestDecision(event.source, year, SECURITIES_LENDING_INTEREST, 'taxable',
                    'Explicit IBKR managed-securities lending interest',
                    'Application identified SYEP source default; country and reporting mapping remain separate', True)
            if decision is None and policy is None and not blocked and event.broker_type == 'Broker Interest Received' and event.amount >= 0 and 'CREDIT INT' in description and not any(
                    cue in description for cue in ('SYEP', 'SECURITIES LENDING', 'MANAGED SECURITIES')):
                decision = InterestDecision(event.source, year, ORDINARY_INTEREST, 'taxable',
                    'Ordinary broker credit interest', 'Application standard credit-interest default', True)
            elif decision is None and policy is None and not blocked and event.broker_type == 'Broker Interest Paid' and event.amount <= 0 and 'DEBIT INT' in description:
                decision = InterestDecision(event.source, year, DEBIT_INTEREST, 'excluded_non_deducted',
                    'Broker debit interest; no deduction claimed', 'Application standard debit-interest exclusion', True)
        if decision is None:
            reason = ('the saved review no longer matches this source version' if event.source.canonical_id in stale_ids else
                      'the applicable saved policy requires individual source review' if policy is not None and policy['treatment']=='source_review' else
                      'an explicit unresolved cash review requires resolution' if blocked else
                      'the source type, sign or description does not establish supported credit, debit or managed-securities (SYEP) interest: '+description)
            need('interest_classification', 'Interest requires review: '+reason, event)
        else:
            interests[event.source] = decision
    adjustments = list(automatic_adjustments.values())
    for decision in reviews.adjustments:
        key = _group_key(decision)
        if key not in keys:
            continue
        if bindings.get(('adjustments', key)) != _group_sources(ledger, key):
            need('income_correction_review', 'Correction group has new/changed source legs; review period and FX decision',
                 *(e for e in ledger.events if _group(e) == key))
        else:
            adjustments.append(decision)
    for key in keys:
        later = tuple(e for e in income_events if _group(e) == key and e.event_date > end)
        if later and not any(_group_key(d) == key for d in adjustments):
            need('income_correction_review', 'Confirm correction group UK period and event-date FX treatment', *later)
    for event in in_year:
        if event.source in rebate_sources:
            coverage[event.source] = CashCoverageDecision(event.source, year, 'excluded',
                'Commission rebate applied to execution costs; excluded from separate income',
                REBATE_CONVENTION, 'Matched immutable broker rebate evidence',
                'Application equal-allocation commission rebate convention', True)
            continue
        if event.source in coverage:
            if coverage[event.source].status == 'unresolved':
                need('cash_treatment', coverage[event.source].reason, event)
            continue
        funding = funding_movement(event, broker_evidence) if event.source.canonical_id not in stale_ids else None
        if funding:
            coverage[event.source] = CashCoverageDecision(event.source, year, 'excluded',
                'Ordinary account funding; neither taxable income nor deductible trading expense',
                funding, 'Matched immutable Cash Transactions and Statement of Funds',
                'Application corroborated funding rule', True)
            continue
        if event.source.canonical_id not in stale_ids and market_data_service(event):
            coverage[event.source] = CashCoverageDecision(event.source, year, 'excluded',
                'Brokerage market-data service movement; no tax deduction', 'Recognised broker subscription label',
                'Original broker cash source', 'Application service-cash rule', True)
            continue
        if event.source.canonical_id not in stale_ids and paxos_account_maintenance_fee(event):
            coverage[event.source] = CashCoverageDecision(event.source, year, 'excluded',
                'Paxos account maintenance fee; no tax deduction', 'Recognised IBKR account maintenance fee label',
                'Original broker cash source', 'Application service-cash rule', True)
            continue
        calculated = event.source in reporting or event.source in interests and interests[event.source].treatment == 'taxable'
        debit = event.source in interests and interests[event.source].treatment == 'excluded_non_deducted'
        state = 'calculated' if calculated else 'excluded' if debit else 'unresolved'
        if state == 'unresolved' and event.broker_type not in INCOME_SOURCE_TYPES + ('Broker Interest Received', 'Broker Interest Paid'):
            need('cash_treatment', 'Confirm treatment or exclusion of unsupported cash type ' + event.broker_type, event)
        coverage[event.source] = CashCoverageDecision(event.source, year, state,
            'Prepared income input' if calculated else 'Non-deducted debit interest' if debit else 'Needs investor decision',
            'Application source coverage', 'Imported canonical cash source', 'Application default/coverage state', True)
    year_refs = {e.source for e in ledger.events if start <= e.event_date <= end}
    return income_events, tuple(reporting.values()), tuple(interests.values()), tuple(uk), tuple(adjustments), tuple(d for ref, d in coverage.items() if ref in year_refs), requirements


def calculate_application_income(data_directory, tax_year, fx_method='ibkr_trade_date', *, period_end=None):
    """Calculate cash-income components; no liability, claim or permanent output."""
    with localcontext(Context(prec=200)):
        return _calculate_income(data_directory, tax_year, fx_method, period_end)


def _calculate_income(data_directory, tax_year, fx_method, period_end=None):
    validate_calculation_year(tax_year)
    if fx_method not in ('ibkr_trade_date', 'hmrc_monthly'):
        raise ValueError('Select an implemented income FX method')
    database = Path(data_directory) / 'application.sqlite'
    before = _hash(database)
    db = _readonly_connection(database)
    try:
        profile = load_share_confirmations(db)
        if profile is None:
            raise IncomeReviewRequired((ReviewRequirement('investor_confirmations', 'Save investor account scope and income-history coverage'),))
        start, end = date(tax_year, 4, 6), date(tax_year + 1, 4, 5)
        from .application_confirmations import statement_coverage_profile
        profile = statement_coverage_profile(db, profile, tax_year, coverage_start=max(start, profile.history_start))
        from .application_request import effective_share_confirmations
        profile = effective_share_confirmations(db, profile)
        needs = []
        accounts = {r[0] for r in db.execute('SELECT broker_account_id FROM accounts')}
        if not accounts:
            needs.append(ReviewRequirement('import_history', 'Import the investor cash history'))
        for account in sorted(accounts - set(profile.taxable_accounts)):
            needs.append(ReviewRequirement('account_taxability', 'Confirm taxable investor scope for new account ' + account, account))
        for account in sorted(set(profile.taxable_accounts) - accounts):
            needs.append(ReviewRequirement('income_history', 'Import cash history for confirmed account ' + account, account))
        if not profile.all_accounts_included or not profile.uk_resident_confirmed:
            needs.append(ReviewRequirement('investor_scope', 'Confirm all relevant investor accounts and UK residence'))
        if period_end is not None:
            if type(period_end) is not date or not start <= period_end <= end:
                raise ValueError("Observed income end must lie within the tax year")
            if period_end > profile.complete_through or tax_year in profile.reviewed_requests:
                raise ValueError('Observed income window cannot extend coverage or replace a closed reviewed year')
            profile = replace(profile, complete_through=period_end)
            end = period_end
        from .application_request import history_start_covers
        if not history_start_covers(db, profile, start) or profile.complete_through < end:
            needs.append(ReviewRequirement('income_history', 'Confirm complete income coverage from {} through at least {}'.format(start, end)))
        if needs:
            raise IncomeReviewRequired(needs)
        reviews, bindings = load_income_reviews(db, tax_year)
    finally:
        db.close()
    try:
        ledger = _ledger(database, profile)
        if period_end is not None:
            ledger = replace(ledger, events=tuple(e for e in ledger.events if e.event_date <= profile.complete_through))
    except DatabaseAdapterError as error:
        if 'version' not in str(error).lower() and 'mappings for every' not in str(error):
            raise
        raise IncomeReviewRequired((ReviewRequirement('income_source_selection', str(error)),)) from error
    db = _readonly_connection(database)
    try:
        # Cash income needs coverage through year end, not the share/option
        # look-ahead interval. Later correction records remain in the ledger.
        history_request = reviewed_history_request(profile, tax_year, start, end, db, allow_inactive=True)
    except DatabaseAdapterError as error:
        raise IncomeReviewRequired((ReviewRequirement('income_history', str(error)),)) from error
    finally:
        db.close()
    cash_ledger = ledger
    db = _readonly_connection(database)
    try:
        from .application_income_policy import noncash_share_income
        try:
            noncash_events, noncash_decisions, noncash_values = noncash_share_income(db,profile,tax_year,fx_method,reviews)
        except ValueError as error:
            raise IncomeReviewRequired((ReviewRequirement('capital_event_review',str(error),source_refs=getattr(error,'source_refs',())),)) from error
        from .fund_periods import income_projection
        eri_events, eri_distributions, eri_interest, eri_needs, eri_periods = income_projection(
            data_directory,db,profile,tax_year,start,end,fx_method)
        ledger = replace(ledger,events=ledger.events+noncash_events+eri_events,
            source_occurrences=ledger.source_occurrences+tuple(o for fact,value in noncash_values for o in value['source_occurrences']))
        reviews = replace(reviews, reporting=reviews.reporting+noncash_decisions+eri_distributions,
                          interest=reviews.interest+eri_interest)
    finally:
        db.close()
    for account, periods in ledger.statement_periods:
        if history_request is not None and account not in history_request.account_assignments:
            continue  # Broker-proven inactive throughout this category window.
        try:
            if history_request is None:
                _verify_period_coverage({account: periods}, (account,), Coverage(start, profile.complete_through, True, True))
            else:
                _reviewed_period_coverage({account: periods}, {account}, replace(history_request,
                    account_history_periods={account: history_request.account_history_periods[account]} if account in history_request.account_history_periods else {},
                    coverage_gap_reviews={account: history_request.coverage_gap_reviews[account]} if account in history_request.coverage_gap_reviews else {}))
        except DatabaseAdapterError as error:
            needs.append(ReviewRequirement('income_history', str(error), account))
    if needs:
        raise IncomeReviewRequired(needs)
    db = _readonly_connection(database)
    try:
        reviews, prior_period_attributions, prior_period_needs = _reviewed_prior_period_corrections(db, ledger, tax_year, reviews)
        from .application_income_prior_period import automatic_prior_period_corrections
        reviews, automatic_attributions, automatic_needs, prior_period_inputs = automatic_prior_period_corrections(
            db, ledger, tax_year, reviews, profile, fx_method)
        prior_period_attributions += automatic_attributions
        prior_period_needs.extend(automatic_needs)
        fund_states = {}
        events, decisions, interests, uk, adjustments, coverage, needs = _prepare(
            ledger, reviews, bindings, tax_year, profile.complete_through, db, fund_states=fund_states)
        needs.extend(prior_period_needs)
        needs.extend(eri_needs)
    finally:
        db.close()
    # Debit interest remains in its own engine so its non-deducted exclusion is audited.
    explicit_excluded = _excluded_cash_sources(reviews)
    active_ledger = replace(ledger, events=tuple(e for e in ledger.events if e.source not in explicit_excluded))
    interest_events = tuple(e for e in active_ledger.events if start <= e.event_date <= end
        and e.broker_type in ('Broker Interest Received', 'Broker Interest Paid'))
    for review in reviews.fx_dates:
        if review.source in {e.source for e in interest_events}:
            needs.append(ReviewRequirement('interest_fx_date_review', 'Interest retains its original event-date FX; alternate dates are unsupported', source_refs=(review.source,)))
    in_scope = tuple(e for e in events if e.event_date <= profile.complete_through)
    relevant_refs = {e.source for e in in_scope}
    date_reviews = tuple(d for d in reviews.fx_dates if d.source in relevant_refs) if fx_method == 'ibkr_trade_date' else ()
    daily = {}
    if fx_method == 'ibkr_trade_date':
        try:
            daily = read_ibkr_cash_rates(database, in_scope + interest_events, date_reviews)
        except ValueError as error:
            needs.append(ReviewRequirement('income_fx_evidence', str(error)))
    conversions = []
    for event in in_scope:
        try:
            conversions.extend(convert_income_events((event,), profile.monthly_fx_rates,
                'Original cash event date/month; no implicit fallback', fx_method, daily,
                tuple(d for d in date_reviews if d.source == event.source)))
        except ValueError as error:
            if not str(error).startswith(('Missing or invalid', 'Cash FX date review')):
                raise
            needs.append(ReviewRequirement('income_fx_value', str(error), event.account_id, (event.source,)))
    conversions = tuple(conversions)
    interest = None
    if {d.source for d in interests} == {e.source for e in interest_events}:
        try:
            interest = calculate_interest(active_ledger, tax_year, profile.complete_through,
                dict(profile.monthly_fx_rates), interests, fx_method, daily, period_end=period_end,
                monthly_representation='stored_representation')
        except InterestCalculationError as error:
            if not any(text in str(error) for text in ('rate', 'FX', 'classification', 'category', 'Debit interest')):
                raise
            # The per-source pass below identifies the exact failing input.
            # Do not turn every valid interest record into a review question.
            pass
    cash_sources = {event.source for event in cash_ledger.events}
    manifest = build_cash_completeness_manifest(cash_ledger, tax_year, profile.complete_through,
        tuple(decision for decision in coverage if decision.source in cash_sources), period_end=period_end)
    totals = None
    if {d.source for d in decisions} == {e.source for e in events} == {c.source for c in conversions} and not any(
            r.code in ('withholding_attribution', 'income_evidence_cutoff', 'income_correction_review', 'income_action_identity', 'income_source_review', 'income_amount_basis') for r in needs):
        try:
            totals = calculate_income_reporting_totals(events, conversions, decisions)
            adjustments_by_period = gross_pid_tax_adjustment(events, conversions, decisions, uk)
            totals = tuple(replace(t, pid_net_cash_gbp=t.pid_net_cash_gbp - adjustments_by_period.get(t.uk_period, 0),
                pid_gross_gbp=t.pid_gross_gbp - adjustments_by_period.get(t.uk_period, 0)) for t in totals)
        except IncomeReportingError as error:
            needs.append(ReviewRequirement('income_reporting_input', str(error), source_refs=tuple(e.source for e in events)))
    # Reconcile independent action groups separately: one bad group must not
    # suppress unrelated dividends or withholding facts.
    reconciliations = []
    group_events = {}
    for event in active_ledger.events:
        if event.broker_type in ('Dividends', 'Payment In Lieu Of Dividends') and start <= event.event_date <= end:
            group_events.setdefault(_group(event), []).append(event)
    for event in active_ledger.events:
        if event.broker_type == 'Withholding Tax' and _group(event) in group_events:
            group_events[_group(event)].append(event)
    for key, members in group_events.items():
        refs = {e.source for e in members}
        dist_refs = {e.source for e in members if e.broker_type != 'Withholding Tax'}
        try:
            reconciliations.extend(reconcile_distribution_withholding(replace(active_ledger, events=tuple(members)),
                tuple(c for c in conversions if c.source in refs), start, end,
                tuple(d for d in reviews.issuer if d.distribution_source in dist_refs),
                tuple(d for d in uk if d.distribution_source in dist_refs),
                tuple(d for d in adjustments if _group_key(d) == key)))
        except IncomeReconciliationError as error:
            tax_refs = tuple(e.source for e in members if e.broker_type == 'Withholding Tax')
            needs.append(ReviewRequirement('income_correction_or_attribution',
                'Action {} / {}: {}'.format(key[1], key[3], error), key[0], tax_refs or tuple(dist_refs)))
            totals = None
    reconciliations = tuple(reconciliations)
    # Feed only complete, independent sources to the unchanged arithmetic engine.
    # Tax sources with unresolved attribution/corrections are excluded together.
    blocked_refs = {ref for q in needs if q.code in ('withholding_attribution', 'income_correction_or_attribution',
        'income_correction_review', 'income_action_identity', 'income_source_review', 'income_amount_basis', 'income_evidence_cutoff') for ref in q.source_refs}
    blocked_tax_groups = {_group(e) for e in events if e.broker_type == 'Withholding Tax' and e.source in blocked_refs}
    blocked_refs.update(e.source for e in events if e.broker_type == 'Withholding Tax' and _group(e) in blocked_tax_groups)
    decision_refs = {d.source for d in decisions}
    converted_refs = {c.source for c in conversions}
    safe_events = tuple(e for e in events if e.source in decision_refs & converted_refs and e.source not in blocked_refs)
    safe_refs = {e.source for e in safe_events}
    reporting_exclusions = tuple(e.source for e in events if e.source not in safe_refs)
    provisional_totals = None
    if reporting_exclusions and safe_events:
        try:
            provisional_totals = calculate_income_reporting_totals(safe_events,
                tuple(c for c in conversions if c.source in safe_refs), tuple(d for d in decisions if d.source in safe_refs))
            adjustments_by_period = gross_pid_tax_adjustment(safe_events, conversions, decisions, uk)
            provisional_totals = tuple(replace(t, pid_net_cash_gbp=t.pid_net_cash_gbp - adjustments_by_period.get(t.uk_period, 0),
                pid_gross_gbp=t.pid_gross_gbp - adjustments_by_period.get(t.uk_period, 0)) for t in provisional_totals)
        except IncomeReportingError as error:
            needs.append(ReviewRequirement('income_reporting_input', str(error), source_refs=tuple(safe_refs)))
    provisional_interest = None
    interest_exclusions = []
    if interest is None:
        valid_interest = []
        for event in interest_events:
            selected = tuple(d for d in interests if d.source == event.source)
            if not selected:
                interest_exclusions.append(event.source)
                continue
            try:
                calculate_interest(replace(active_ledger, events=(event,)), tax_year, profile.complete_through,
                    dict(profile.monthly_fx_rates), selected, fx_method, daily, period_end=period_end,
                    monthly_representation='stored_representation')
                valid_interest.append(event)
            except InterestCalculationError as error:
                interest_exclusions.append(event.source)
                needs.append(ReviewRequirement('interest_input', str(error), event.account_id, (event.source,)))
        if valid_interest:
            valid_refs = {e.source for e in valid_interest}
            provisional_interest = calculate_interest(replace(active_ledger, events=tuple(valid_interest)), tax_year,
                profile.complete_through, dict(profile.monthly_fx_rates), tuple(d for d in interests if d.source in valid_refs), fx_method, daily, period_end=period_end,
                monthly_representation='stored_representation')
    conversion_by_source = {c.source: c for c in conversions}
    decision_by_source = {d.source: d for d in decisions}
    savings = tuple(e for e in events if e.source in decision_by_source and
                    decision_by_source[e.source].category == TAXABLE_FUND_INTEREST)
    interest_exclusions.extend(e.source for e in savings if e.source not in safe_refs)
    savings_payments = tuple((e, conversion_by_source[e.source], decision_by_source[e.source])
                             for e in savings if e.source in safe_refs)
    if interest_exclusions:
        provisional_interest = add_fund_payment_interest(interest or provisional_interest, active_ledger,
            savings_payments, tax_year, profile.complete_through)
        interest = None
    elif interest is not None:
        interest = add_fund_payment_interest(interest, active_ledger, savings_payments, tax_year, profile.complete_through)
    else:
        provisional_interest = add_fund_payment_interest(provisional_interest, active_ledger,
            savings_payments, tax_year, profile.complete_through)
    assumed_sources = tuple(sorted(source for source, state in fund_states.items() if state == 'assumed'))
    fund_assumptions = (ReviewRequirement('fund_payment_assumption',
        'The applicable payment policy supplies a calculable full-gross income treatment. For offshore funds, '
        'whether qualifying investments exceeded 60% during the statutory period has not been independently verified.',
        source_refs=assumed_sources),) if assumed_sources else ()
    ftcr_items, annual = (), None
    if before != _hash(database):
        raise RunnerError('Application database changed during income calculation')
    result = ApplicationIncomeResult(tax_year, profile.complete_through, fx_method, before,
        ledger, conversions, decisions, totals, interest, reconciliations, manifest, ftcr_items, annual, tuple(needs),
        provisional_totals, reporting_exclusions, provisional_interest, tuple(interest_exclusions), prior_period_attributions)
    result = replace(result,noncash_distributions=noncash_values, prior_period_input_hashes=prior_period_inputs,
                     eri_periods=eri_periods, fund_income_assumptions=fund_assumptions,
                     fund_income_classifications=tuple(sorted(fund_states.items())))
    from .application_income_reporting import prepare_income_reporting, income_input_files_current
    db = _readonly_connection(database)
    try:
        from .application_request import effective_share_confirmations
        auction_inputs = {}
        dds, candidates, dds_issues = prepare_treasury_bills(
            db, effective_share_confirmations(db, profile), tax_year, end, reviews.treasury_bills,
            auction_inputs=auction_inputs)
        result = replace(result, treasury_bill_redemptions=dds, treasury_bill_candidates=candidates,
                         treasury_auction_input_hashes=tuple(sorted(auction_inputs.items())),
                         requirements=result.requirements + dds_issues)
        result = prepare_income_reporting(db, result, profile, reviews, bindings, data_directory)
    finally:
        db.close()
    if before != _hash(database):
        raise RunnerError('Application database changed during income reporting preparation')
    if not income_input_files_current(result.treasury_auction_input_hashes):
        raise RunnerError('Treasury auction evidence changed during income calculation')
    return result
