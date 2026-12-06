"""Join existing income facts, reviewed reporting inputs and FTCR adapters.

No matching, FX conversion, liability or HS263 arithmetic is performed here.
Missing reporting/credit inputs never erase independently calculated facts.
"""
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal
import hashlib
import re
from pathlib import Path

from .preparation import decode_source_attributes
from cgt_db.annual_income import (AnnualIncomeSourceFact, InterestReportingDecision,
    aggregate_annual_investment_income)
from cgt_db.ftcr_review import FtcrEligibilityDecision, build_ftcr_review_schedule
from cgt_db.income_reporting import TAXABLE_FUND_INTEREST
from cgt_db.investor_policies import load_policy_settings
from cgt_db.treaty_defaults import COUNTRIES, entitlement_at, resolve_treaty, _period
from cgt_db.cash_ledger import FundIncomeEvent
from .application_confirmations import ShareReviewRequirement as Requirement

ZERO = Decimal(0)


def group_key(item):
    return item.account_id, item.action_id, item.conid, item.currency


def established_investor_accounts(db, profile, result, settings):
    """Reuse an accepted investor context, not a payment's tax amount/approval.

    A deliberately dated common answer takes precedence. Otherwise require the
    same reviewed owner/capacity/account and still-bound earlier FTCR evidence;
    never infer individual ownership from the spelling of a capacity label.
    """
    if settings.get('treaty_context') or not profile.uk_resident_confirmed:
        return set()
    from .application_income import load_income_reviews, _group_sources
    accounts = set()
    for year, request in profile.reviewed_requests.items():
        if year >= result.tax_year_start:
            continue
        old, bindings = load_income_reviews(db, year)
        for decision in old.ftcr:
            assignment = request.account_assignments.get(decision.account_id)
            if (decision.status == 'qualifying_candidate' and decision.country_code != 'GB' and decision.reviewed and assignment is not None
                    and assignment.taxable_account_confirmed and assignment.owner_id == profile.owner_id
                    and assignment.capacity == profile.capacity and decision.account_id in profile.taxable_accounts
                    and bindings.get(('ftcr', group_key(decision))) == _group_sources(result.ledger, group_key(decision))):
                accounts.add(decision.account_id)
    return accounts


def supported_us_pil(group, events, country):
    """Established IBKR US lending-PIL basis, checked against this actual group.

    Stage 3 accepted linked Payment In Lieu Of Dividend - US Tax evidence and
    code-34 substitute-payment treatment. This prepares a limited candidate,
    never a claim. Unknown labels/countries or exceptional distributions stay out.
    Mixed ordinary/PIL legs share the same country and treatment, with no new
    per-leg tax allocation.
    """
    from .application_income import _tax_country
    tax = [events[leg.source] for leg in group.withholding]
    return (country == 'US' and group.source_net_withholding < 0 and bool(tax)
        and all(leg.event_date >= date(2014, 1, 1) for leg in group.distributions)
        and all(dict(events[leg.source].attributes).get('assetCategory') == 'STK' for leg in group.distributions)
        and all(_tax_country(e) == 'US' for e in tax)
        and any(e.amount < 0 and 'PAYMENT IN LIEU OF DIVIDEND' in
            dict(e.attributes).get('description', '').upper() for e in tax))


def payment_type(members):
    distributions = [e for e in members if e.broker_type in ('Dividends','Payment In Lieu Of Dividends')]
    if any(e.broker_type=='Payment In Lieu Of Dividends' for e in distributions):
        return 'pil'
    if any(dict(e.attributes).get('subCategory')=='REIT' for e in distributions):
        return 'property_dividend'
    if any(any(cue in dict(e.attributes).get('description','').upper() for cue in
            ('CAPITAL GAIN','RETURN OF CAPITAL','INTEREST DISTRIBUTION','PROPERTY INCOME')) for e in distributions):
        return 'other_distribution'
    return 'portfolio_dividend'


def withholding_country_labels(event):
    """Tax jurisdiction evidence; deliberately not an issuer/payer default."""
    a = dict(event.attributes)
    labels = set(re.findall(r'(?:\(| - )([A-Z]{2}) TAX(?:\)|$)', a.get('description', '').upper()))
    if a.get('taxCountryCode'):
        labels.add(a['taxCountryCode'])
    return labels


def withholding_country(event):
    labels = withholding_country_labels(event)
    return next(iter(labels)) if len(labels) == 1 else ''


@dataclass(frozen=True)
class IncomeCountryResolution:
    country_code: str
    reason: str
    evidence_sources: tuple = ()


def instrument_country_evidence(db, profile):
    """Selected, immutable IBKR instrument metadata, never a ticker registry.

    Reuse explicit issuer metadata across cash/execution/action records only
    within one conid and a consistent ISIN identity. No source is rewritten.
    """
    from .database import _select_versions, _day, _timestamp_day, DatabaseAdapterError
    from .models import SourceRef
    from .application_request import effective_share_confirmations
    profile = effective_share_confirmations(db, profile)
    selected, unused = _select_versions(db, profile.version_selections)
    evidence = {}
    for tid, (vid, raw, unused_action) in selected.items():
        a = decode_source_attributes(raw)
        if a.get('assetCategory') != 'STK' or not a.get('conid'):
            continue
        raw_day = a.get('tradeDate') or a.get('dateTime')
        try:
            day = _day(raw_day, 'instrument country') if len(raw_day or '') == 9 else _timestamp_day(raw_day, 'instrument country')
        except DatabaseAdapterError:
            continue  # Undated metadata cannot establish the evidence interval.
        if day <= profile.complete_through:
            evidence.setdefault(a['conid'], []).append((SourceRef(str(tid), str(vid)), a))
    return evidence


def resolve_source_country(members, tax_country=None, instrument_evidence=None):
    """Authoritative automatic income-country evidence, separate from eligibility.

    Explicit transaction issuer/payer facts come first. Missing dividend issuer
    metadata can borrow a consistent explicit country on the same broker conid
    and ISIN, including later corroborating instrument metadata. Any contradictory
    borrowed identity/country remains a question. ISIN prefix, exchange, currency,
    tax jurisdiction alone and the broker's location never supply an answer.
    Saved decisions and their source bindings are applied by the caller first.
    """
    members = tuple(members)
    distributions = [e for e in members if e.broker_type in ('Dividends', 'Payment In Lieu Of Dividends')]
    interest = [e for e in members if e.broker_type == 'Broker Interest Received']
    targets = distributions or interest
    def valid(code):
        return len(code) == 2 and code.isalpha() and code.isupper()
    taxes = [e for e in members if e.broker_type == 'Withholding Tax']
    labels = set().union(*(withholding_country_labels(e) for e in taxes))
    if tax_country is not None:
        labels.update(c for e in taxes if (c := tax_country(e)))
    if len(labels) > 1 or any(not valid(c) for c in labels):
        return IncomeCountryResolution('', 'Linked withholding has conflicting or invalid explicit tax-country labels: '+', '.join(sorted(labels)))
    if not targets:
        return IncomeCountryResolution('', 'No supported distribution or received-interest source is linked')
    if distributions:
        countries = {dict(e.attributes).get('issuerCountryCode', '') for e in targets} - {''}
    else:
        countries = {dict(e.attributes).get(field, '') for e in targets
                     for field in ('payerCountryCode', 'sourceCountryCode')} - {''}
    if len(countries) > 1 or any(not valid(c) for c in countries):
        return IncomeCountryResolution('', 'Conflicting or invalid explicit issuer/payer source countries: '+', '.join(sorted(countries)))
    refs = tuple(e.source for e in targets)
    if countries and distributions:
        # Another explicit fact on the identical instrument can contradict a
        # transaction field; a ticker, changed ISIN or different conid cannot.
        for e in targets:
            a = dict(e.attributes)
            isin = a.get('isin') or (a.get('securityID') if a.get('securityIDType') == 'ISIN' else '')
            if not isin:
                continue
            corroborating = {r.get('issuerCountryCode') for unused, r in (instrument_evidence or {}).get(e.conid, ())
                if (r.get('isin') or (r.get('securityID') if r.get('securityIDType') == 'ISIN' else '')) == isin
                and r.get('issuerCountryCode')}
            if corroborating - countries:
                return IncomeCountryResolution('', 'Transaction issuer country conflicts with explicit same-instrument country evidence: '+
                    ', '.join(sorted(countries | corroborating)))
    if not countries and distributions:
        conids = {e.conid for e in targets}
        if len(conids) == 1 and '' not in conids:
            records = (instrument_evidence or {}).get(next(iter(conids)), ())
            attrs = [dict(e.attributes) for e in targets] + [a for unused, a in records]
            isins = {a.get('isin') or (a.get('securityID') if a.get('securityIDType') == 'ISIN' else '') for a in attrs} - {''}
            if len(isins) > 1 or any(a.get('securityIDType') == 'ISIN' and a.get('securityID') and a.get('isin')
                                    and a['securityID'] != a['isin'] for a in attrs):
                return IncomeCountryResolution('', 'Broker conid has contradictory ISIN instrument evidence; review the original identities before assigning a country')
            borrowed = {a.get('issuerCountryCode', '') for unused, a in records} - {''}
            if len(borrowed) > 1 or any(not valid(c) for c in borrowed):
                return IncomeCountryResolution('', 'Same-instrument issuer-country evidence is contradictory: '+', '.join(sorted(borrowed)))
            if len(isins) == 1 and borrowed:
                countries = borrowed
                refs = tuple(r for r, a in records if a.get('issuerCountryCode'))
    if countries:
        country = next(iter(countries))
        if labels and labels != countries:
            return IncomeCountryResolution('', 'Explicit issuer source '+country+' conflicts with linked withholding jurisdiction '+', '.join(sorted(labels)))
        return IncomeCountryResolution(country, 'Explicit broker issuer/payer country with consistent linked instrument/tax evidence', refs)
    reason = ('Contractual payer/source-country evidence is missing; the income label, currency and broker location do not establish the payer country'
              if interest else 'Explicit issuer-country evidence is missing for this broker instrument; ISIN prefix, listing and currency are candidates only, not proof')
    return IncomeCountryResolution('', reason)


def source_country(members, tax_country=None, instrument_evidence=None):
    """Compatibility entry point; all automatic callers use the same resolver."""
    return resolve_source_country(members, tax_country, instrument_evidence).country_code


def historical_interest_path(directory, year):
    return Path(directory) / f'{year}-{str(year + 1)[-2:]}-interest-fee-treatment.json'


def legacy_interest_mappings(result, profile, path):
    """Read an existing historical review only for an explicitly saved runner year.

    Fresh stores do not discover private files. The existing loader verifies the
    complete source/version, account/date/description and calculated category.
    Historical evidence is read-only and never migrated into a new approval.
    """
    interest = result.interest or result.provisional_interest
    if result.tax_year_start not in profile.reviewed_requests or interest is None or not interest.taxable_facts:
        return (), (), ''
    path=Path(path)
    if not path.is_file():
        return (), (), ''
    from cgt_db.interest_classification import load_reviewed_interest_classifications
    from .runner import RunnerError
    digest=hashlib.sha256(path.read_bytes()).hexdigest()
    hashes=((str(path.resolve()),digest),)
    try:
        records=load_reviewed_interest_classifications(path,interest,result.ledger)
    except ValueError as error:
        return (), hashes, 'Existing historical reporting evidence needs review: '+str(error)
    if hashlib.sha256(path.read_bytes()).hexdigest()!=digest:
        raise RunnerError('Historical interest reporting evidence changed during preparation')
    return records, hashes, ''


def income_inputs_current(result):
    income=getattr(getattr(result,'investment_income',None),'result',None)
    return income_input_files_current(getattr(income, 'reporting_input_hashes', ())
                                     + getattr(income, 'treasury_auction_input_hashes', ()))


def income_input_files_current(inputs):
    try:
        return all((hashlib.sha256(Path(path).read_bytes()).hexdigest() if Path(path).exists() else None)==digest
            for path, digest in inputs)
    except OSError:
        return False


def interest_mappings(result, reviews, settings, legacy=(), legacy_note='', uk_resident=False, *, fund_countries=None):
    """Source answers first, then explicit recurring reporting scope."""
    interest = result.interest or result.provisional_interest
    if interest is None:
        return (), ()
    events = {e.source:e for e in result.ledger.events}
    supplied = {d.source:d for d in reviews.interest_reporting}
    historical = {d.source:d for d in legacy}
    stale = {d.source.canonical_id for d in reviews.interest_reporting if d.source not in events}
    fund_countries = fund_countries or {}
    decisions, needs = [], []
    for fact in interest.taxable_facts:
        event = events[fact.source]
        decision = supplied.get(fact.source) or historical.get(fact.source)
        if isinstance(event, FundIncomeEvent):
            attrs = dict(event.attributes)
            country = attrs['payerCountryCode']
            decision = InterestReportingDecision(fact.source, result.tax_year_start, country,
                COUNTRIES.get(country, country), 'foreign_interest', event.broker_transaction_id, True,
                fact.account_id, fact.event_date, attrs['description'], fact.category, event.broker_transaction_id,
                'Investor supplied the fund income type and source country', event.broker_transaction_id, True)
        if fact.source.canonical_id in stale:
            needs.append(Requirement('interest_reporting', 'Saved interest reporting source changed; review the affected mapping', source_refs=(fact.source,)))
            continue
        rule = next((r for r in settings.get('interest_reporting_rules', ()) if r['account'] == fact.account_id and
            r['calculated_category'] == fact.category and _period(r, fact.event_date)), None)
        fund_payment = fact.source in fund_countries
        if decision is None and rule and not legacy_note and not fund_payment:
            decision = InterestReportingDecision(fact.source, result.tax_year_start,
                rule['country'], rule['country_name'], rule['reporting_category'],
                'Recurring investor reporting rule: '+rule['evidence'], True,
                fact.account_id, fact.event_date, dict(event.attributes).get('description', ''),
                fact.category, rule['evidence'], 'Explicit effective-dated investor reporting scope',
                rule['evidence'], True)
        resolution = fund_countries[fact.source] if fund_payment else resolve_source_country((event,))
        if decision is None and (fund_payment or not legacy_note) and resolution.country_code:
            country = resolution.country_code
            category = ('uk_interest' if country == 'GB' else 'foreign_interest') if fact.category == 'ordinary_credit_interest' else (
                'foreign_miscellaneous_income' if fact.category == 'securities_lending_interest' and country != 'GB' else None)
            if category:
                decision = InterestReportingDecision(fact.source, result.tax_year_start,
                    country, COUNTRIES.get(country, country), category,
                    'Automatic explicit payer/source-country evidence', True,
                    fact.account_id, fact.event_date, dict(event.attributes).get('description', ''),
                    fact.category, resolution.reason, 'Income category and source country resolved separately',
                    'Application evidence default; no investor approval or FTCR claim inferred', True)
        # Apply only to recognised I5/I6 sources; explicit conflicts stay visible.
        attrs = dict(event.attributes)
        description = attrs.get('description', '').upper()
        no_payer_metadata = not any(attrs.get(k) for k in ('payerCountryCode', 'sourceCountryCode'))
        ordinary = (fact.category == 'ordinary_credit_interest' and 'CREDIT INT' in description and
                    not any(c in description for c in ('SYEP', 'SECURITIES LENDING', 'MANAGED SECURITIES')))
        lending = fact.category == 'securities_lending_interest' and 'MANAGED SECURITIES (SYEP) INTEREST' in description
        if (decision is None and not legacy_note and uk_resident and no_payer_metadata and
                event.broker_type == 'Broker Interest Received' and event.amount >= 0 and (ordinary or lending)):
            country, category = ('GB', 'uk_interest') if ordinary else ('US', 'foreign_miscellaneous_income')
            decision = InterestReportingDecision(fact.source, result.tax_year_start,
                country, COUNTRIES[country], category,
                'Investor-adjustable IBKR application assumption', True,
                fact.account_id, fact.event_date, attrs.get('description', ''), fact.category,
                'Application assumption; contractual payer country is not independently verified',
                'Currency does not determine source country; investor may override by account and date',
                'Application assumption, not investor approval; no FTCR eligibility inferred', True)
        if decision is not None:
            # Same invariants as the existing reviewed-interest loader.
            if (decision.reviewed and decision.tax_year_start == result.tax_year_start and
                    len(decision.country_code)==2 and decision.country_code.isalpha() and decision.country_code.isupper() and decision.country_name.strip() and
                    decision.account_id == fact.account_id and decision.event_date == fact.event_date and
                    decision.original_description == dict(event.attributes).get('description', '') and
                    decision.calculated_category == fact.category and decision.reporting_mapping_complete and
                    decision.evidence.strip() and decision.approval_provenance.strip() and
                    ((fact.category == 'ordinary_credit_interest' and (decision.reporting_category, decision.country_code == 'GB') in
                        (('uk_interest', True), ('foreign_interest', False))) or
                     (fact.category == 'securities_lending_interest' and decision.reporting_category == 'foreign_miscellaneous_income' and decision.country_code != 'GB'))):
                decisions.append(decision)
                continue
        detail = (legacy_note if not fund_payment else '') or ('Saved source/reporting mapping is invalid; review its bound facts' if decision is not None else
            'source country '+resolution.country_code+' is established, but its return mapping needs a supported decision' if resolution.country_code else resolution.reason)
        prompt = 'Supply a supported return mapping for ' if resolution.country_code and decision is None else 'Confirm source country and return mapping for '
        needs.append(Requirement('interest_reporting', prompt+fact.category+
            '; its calculated income treatment is already established; '+detail, fact.account_id, (fact.source,)))
    return tuple(decisions), tuple(needs)


def prepare_income_reporting(db, result, profile, reviews, bindings, directory):
    from .application_income import _tax_country, _group_sources
    settings = load_policy_settings(db)
    established_accounts = established_investor_accounts(db, profile, result, settings)
    names = dict(COUNTRIES)
    names.update({r['country']:r['country_name'] for r in settings.get('treaty_overrides',())})
    names.update({t.country_code:t.country_name for t in reviews.treaties})
    year = result.tax_year_start
    start, end = date(year, 4, 6), date(year+1, 4, 5)
    events = {e.source:e for e in result.ledger.events}
    decisions = {d.source:d for d in result.reporting_decisions}
    conversions = {c.source:c for c in result.conversions}
    safe = set(decisions) & set(conversions) - set(result.reporting_exclusions)
    groups = {}
    for event in result.ledger.events:
        if event.broker_type in ('Dividends', 'Payment In Lieu Of Dividends', 'Withholding Tax'):
            groups.setdefault(group_key(event), []).append(event)
    overrides = {group_key(d):d for d in reviews.ftcr}
    instrument_evidence = instrument_country_evidence(db, profile)
    treaty_overrides = {t.country_code:t for t in reviews.treaties}
    countries, needs, facts = {}, [], []
    fund_countries = {}
    savings_groups = {}
    savings_sources = {source for source, decision in decisions.items() if decision.category == TAXABLE_FUND_INTEREST}
    for key, members in groups.items():
        inyear = [e for e in members if e.broker_type in ('Dividends', 'Payment In Lieu Of Dividends') and start <= e.event_date <= end]
        if not inyear:
            continue
        savings = tuple(e for e in inyear if e.source in savings_sources)
        if savings:
            savings_groups[key] = members
            resolution = resolve_source_country(members, _tax_country, instrument_evidence)
            fund_countries.update((e.source, resolution) for e in savings)
        # A dividend FTCR decision does not establish the source country of savings.
        explicit = None if savings else overrides.get(key)
        fresh = not explicit or bindings.get(('ftcr', key)) == _group_sources(result.ledger, key)
        resolution = resolve_source_country(members, _tax_country, instrument_evidence) if not explicit else None
        country = explicit.country_code if explicit and fresh else resolution.country_code if resolution else ''
        countries[key] = country
        for event in inyear:
            if event.source not in safe:
                continue
            decision, conversion = decisions[event.source], conversions[event.source]
            if decision.category not in ('taxable_dividend', 'uk_reit_pid'):
                continue
            facts.append(AnnualIncomeSourceFact(event.source, event.account_id, '|'.join(key), event.broker_type,
                decision.category, country, names.get(country, country), event.currency, event.amount,
                conversion.exact_gbp, conversion.rate_provenance, decision.decision_reference,
                event.broker_type == 'Payment In Lieu Of Dividends'))
        unresolved_dividends = tuple(e.source for e in inyear if e.source not in savings_sources)
        if not country and unresolved_dividends:
            reason = resolution.reason if resolution else 'Saved country decision source legs changed; review this exact group again'
            needs.append(Requirement('income_country', 'Income source country unresolved: '+reason+
                '. Supply explicit issuer/payer evidence or a source-bound country review', source_refs=unresolved_dividends))
    items, policy_uses = [], []
    for group in result.reconciliations:
        key = group_key(group)
        if key in savings_groups:
            if group.source_net_withholding != ZERO:
                needs.append(Requirement('fund_savings_foreign_tax',
                    'Fund savings withholding is retained as source evidence. Any credit on this savings income needs a separate review.',
                    source_refs=tuple(leg.source for leg in group.distributions + group.withholding)))
            continue
        refs = {leg.source for leg in group.distributions + group.withholding}
        distribution_refs = {leg.source for leg in group.distributions}
        # A provisional or unclassified distribution cannot become a candidate.
        if not refs <= safe:
            continue
        country = countries.get(key, '')
        explicit = overrides.get(key)
        if explicit and bindings.get(('ftcr', key)) != _group_sources(result.ledger, key):
            needs.append(Requirement('ftcr_eligibility', 'FTCR source legs changed; review this exact group again', source_refs=tuple(sorted(refs))))
            continue
        if not country:
            continue
        types = {leg.broker_type for leg in group.distributions}
        pil = 'Payment In Lieu Of Dividends' in types
        day = min(leg.event_date for leg in group.distributions)
        payment = payment_type([events[s] for s in distribution_refs])
        limit_kind = payment
        limit, policy = resolve_treaty(settings, country, payment, day)
        # Existing PIL methodology uses the dividend limit only after a separate
        # group-level eligibility decision. Its presence never qualifies a PIL.
        if pil and limit is None:
            limit, policy = resolve_treaty(settings, country, 'portfolio_dividend', day)
            limit_kind = 'portfolio_dividend'
            if policy and policy['origin'] == 'verified-built-in' and day < date(2014, 1, 1):
                limit, policy = None, None
        if explicit and country in treaty_overrides:
            limit = treaty_overrides[country]
            policy = dict(origin='source-bound-reviewed', country=country, rate=str(limit.dividend_rate), evidence=limit.reference)
        if policy:
            policy_uses.append(dict(group=key, policy=policy))
        categories = {decisions[s].category for s in distribution_refs}
        net = -sum((conversions[leg.source].exact_gbp for leg in group.withholding), ZERO)
        zero = group.source_net_withholding == 0
        if explicit:
            eligibility = explicit
            if explicit.status == 'pending_review' and not zero:
                needs.append(Requirement('ftcr_pil' if pil else 'ftcr_eligibility',
                    'The saved group eligibility remains pending: '+explicit.reason, source_refs=tuple(sorted(refs))))
        elif country == 'GB' or zero:
            eligibility = FtcrEligibilityDecision(*key, country, 'excluded',
                'UK-source income or exact zero net foreign tax; no credit exposure',
                'Application exact source-group facts; no claim approval', False, True)
        else:
            # Capacity is a free-text pool/account identifier, not a legal-type
            # enum. The dated common answer explicitly confirms individual
            # beneficial ownership; never infer it from that identifier.
            conditions = profile.uk_resident_confirmed and (key[0] in established_accounts or all(
                entitlement_at(settings, leg.event_date) is not None for leg in group.distributions))
            ordinary = (categories == {'taxable_dividend'} and all(
                dict(events[s].attributes).get('subCategory') in ('COMMON', 'ETF', 'ADR') and
                not any(cue in dict(events[s].attributes).get('description', '').upper() for cue in
                    ('CAPITAL GAIN', 'RETURN OF CAPITAL', 'INTEREST DISTRIBUTION', ' PID', 'PROPERTY INCOME')) for s in distribution_refs))
            pil_default = pil and ordinary and supported_us_pil(group, events, country)
            automatic = conditions and ordinary and (not pil or pil_default)
            eligibility = FtcrEligibilityDecision(*key, country,
                'qualifying_candidate' if automatic else 'pending_review',
                ('Established US lending-PIL source-evidence default' if pil_default else
                 'Supported ordinary dividend and established investor context') if automatic else 'Specific eligibility evidence remains required',
                'Application source-bound preparation; ' + ('same reviewed owner/account context reused; ' if key[0] in established_accounts else '') +
                ('accepted US manufactured-dividend methodology, linked US tax; ' if pil_default else '') +
                'final UK cap and claim remain separate', bool(automatic and pil_default), True)
            if not conditions:
                needs.append(Requirement('ftcr_conditions',
                    'Confirm treaty residence and beneficial ownership for these payments',
                    source_refs=tuple(sorted(refs))))
            if pil and not pil_default:
                needs.append(Requirement('ftcr_pil', 'Review '+country+' securities-lending payments in lieu; shared evidence may cover the selected groups', source_refs=tuple(sorted(refs))))
            elif not ordinary:
                needs.append(Requirement('ftcr_eligibility', 'Review eligibility for this exceptional distribution; dividend classification is unchanged', source_refs=tuple(sorted(refs))))
        if net < 0 and not zero:
            needs.append(Requirement('ftcr_eligibility', 'Net foreign tax refund needs a source-specific review', source_refs=tuple(sorted(refs))))
            continue
        if eligibility.status != 'excluded' and limit is None:
            needs.append(Requirement('ftcr_treaty', 'No applicable treaty withholding limit is available for these payment dates.',
                                     source_refs=tuple(sorted(refs))))
            continue
        if len({leg.event_date for leg in group.distributions}) > 1 and policy and policy.get('origin') != 'source-bound-reviewed':
            resolved = [resolve_treaty(settings, country, limit_kind, leg.event_date)[0] for leg in group.distributions]
            if any(r != limit for r in resolved):
                needs.append(Requirement('ftcr_treaty', 'Treaty scope changes within this action group; review without allocating tax between legs', source_refs=tuple(sorted(refs))))
                continue
        item = build_ftcr_review_schedule((group,), (eligibility,), (limit,) if limit else (),
            {s:conversions[s].rate_provenance for s in refs})[0]
        if not explicit and limit is not None:
            item = replace(item, decision_reference=item.decision_reference+'; '+limit.reference)
        items.append(replace(item, country_name=COUNTRIES.get(country, limit.country_name if limit else country)))
    legacy, input_hashes, legacy_note = legacy_interest_mappings(
        result, profile, historical_interest_path(directory, year))
    input_hashes += getattr(result, 'prior_period_input_hashes', ())
    mapping, interest_needs = interest_mappings(result, reviews, settings, legacy, legacy_note,
        profile.uk_resident_confirmed, fund_countries=fund_countries)
    needs.extend(interest_needs)
    interest = result.interest or result.provisional_interest
    components = dict(ordinary_interest=interest.ordinary_interest_gbp if interest else None,
        treasury_bill_dds=getattr(result, 'dds_profit_gbp', ZERO),
        syep=interest.securities_lending_interest_gbp if interest else None,
        uk_company_dividends=sum((f.exact_gbp for f in facts if f.country_code == 'GB' and f.uk_category == 'taxable_dividend' and
            dict(events[f.source].attributes).get('subCategory') in ('COMMON','REIT')), ZERO),
        actual_foreign_tax=sum((conversions[s].exact_gbp * -1 for s in safe if decisions[s].category == 'foreign_withholding'), ZERO))
    for source in result.interest_exclusions:
        description = dict(events[source].attributes).get('description','').upper()
        if source in savings_sources:
            components['ordinary_interest'] = None
        elif 'MANAGED SECURITIES (SYEP) INTEREST' in description:
            components['syep'] = None
        elif 'CREDIT INT' in description and not any(c in description for c in ('SYEP','SECURITIES LENDING','MANAGED SECURITIES')):
            components['ordinary_interest'] = None
        else:
            components['ordinary_interest'] = components['syep'] = None
    excluded = {d.source for d in reviews.cash if d.status=='excluded'}
    unknown_country = any(not countries.get(group_key(e)) for e in events.values() if e.source not in excluded and
        e.source not in savings_sources and
        e.broker_type in ('Dividends','Payment In Lieu Of Dividends') and start<=e.event_date<=end)
    components['uk_company_dividends_complete'] = not unknown_country and all(countries.get(group_key(e))=='GB' and e.source in safe and decisions[e.source].category in ('taxable_dividend','uk_reit_pid') and
        dict(e.attributes).get('subCategory') in ('COMMON','REIT') for e in events.values()
        if e.source not in savings_sources and e.broker_type in ('Dividends','Payment In Lieu Of Dividends') and start<=e.event_date<=end and
        countries.get(group_key(e)) == 'GB')
    components['foreign_tax_by_country'] = {c:sum((-conversions[s].exact_gbp for s in safe
        if decisions[s].category == 'foreign_withholding' and group_key(events[s]) not in savings_groups
        and countries.get(group_key(events[s])) == c), ZERO)
        for c in set(countries.values()) if c and c!='GB'}
    components['country_dividends_complete'] = {c:not unknown_country and all(e.source in excluded or e.source in safe for e in events.values()
        if e.source not in savings_sources and e.broker_type in ('Dividends','Payment In Lieu Of Dividends') and start<=e.event_date<=end and
        countries.get(group_key(e))==c) for c in set(countries.values()) if c}
    from .fund_periods import pending_fund_payment_evidence, pending_income_components
    pending_groups = {group_key(events[ref]) for issue in pending_fund_payment_evidence(result)
                      for ref in issue.source_refs if ref in events}
    if any(event.broker_type == 'Withholding Tax' and event.source not in safe
           for key in pending_groups for event in groups[key]):
        # Existing verified tax legs remain available in their own groups.
        # An unresolved linked leg leaves the annual withholding total pending.
        components['actual_foreign_tax'] = None
    pending_fund_income = pending_income_components(result)
    if ('interest', '') in pending_fund_income:
        components['ordinary_interest'] = None
    for kind, country in pending_fund_income:
        if kind == 'dividends':
            components['country_dividends_complete'][country] = False
    annual = None if pending_fund_income else result.annual_income
    # Keep the existing aggregate and its strict population checks. Partial
    # reporting uses the independently retained source facts above.
    dividend_groups = tuple(g for g in result.reconciliations if group_key(g) not in savings_groups)
    savings_group_members = tuple(e for members in savings_groups.values() for e in members)
    # The dividend/FTCR aggregate cannot consume a mixed fund action or tax on
    # savings. For pure savings with no foreign tax, the interest side accounts
    # for the original paid cash source and retains its amount and provenance.
    savings_aggregate_supported = all(e.source in savings_sources for e in savings_group_members)
    if (not pending_fund_income and savings_aggregate_supported and result.evidence_cutoff >= end
            and result.reporting_totals is not None and result.interest is not None and len(items) == len(dividend_groups)):
        annual = aggregate_annual_investment_income(year, result.evidence_cutoff,
            tuple(c for c in result.conversions if c.source not in savings_sources),
            tuple(d for d in result.reporting_decisions if d.source not in savings_sources),
            dividend_groups, tuple(items), result.interest, result.cash_manifest, mapping,
            noncash_distributions=tuple(f for f in facts if dict(events[f.source].attributes).get('derivedIncomeKind') in ('taxable_share_distribution', 'fund_eri')),
            noncash_interest=tuple(events[f.source] for f in result.interest.taxable_facts
                if dict(events[f.source].attributes).get('derivedIncomeKind') == 'fund_eri'),
            treasury_bill_redemptions=result.treasury_bill_redemptions,
            treasury_bill_issues=tuple(q for q in result.requirements if q.code == 'treasury_bill_dds'))
        # Existing automatic gross-PID amount handling was already applied to
        # reporting totals; retain that amount in the aggregate as well.
        expected_pid = sum((r.pid_gross_gbp for r in result.reporting_totals), ZERO)
        annual = replace(annual, pid_gross_gbp=expected_pid,
            pid_net_cash_gbp=expected_pid-annual.pid_tax_gbp)
    return replace(result, source_facts=tuple(facts), interest_reporting_decisions=mapping,
        reporting_requirements=tuple(needs), treaty_policy_uses=tuple(policy_uses),
        reporting_components=components, ftcr_items=tuple(items), annual_income=annual,
        reporting_input_hashes=input_hashes)
