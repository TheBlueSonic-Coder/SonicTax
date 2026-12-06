"""Recognise settled prior-period attribution without approving a tax credit."""
from dataclasses import replace
from datetime import date
from pathlib import Path

from cgt_db.cash_completeness import CashCoverageDecision
from cgt_db.income_fx import read_ibkr_cash_rates, convert_income_events
from cgt_db.income_reconciliation import reconcile_distribution_withholding, IncomeReconciliationError


def automatic_prior_period_corrections(db, ledger, year, reviews, profile, fx_method):
    # Local import: reuse preparation, never recursively calculate another year.
    from .application_income import _group, _group_key, _prepare, load_income_reviews, _tax_country
    from .application_income_reporting import resolve_source_country, instrument_country_evidence
    from .application_confirmations import ShareReviewRequirement
    from .runner import _hash
    from .preparation import database_path
    database = Path(database_path(db))
    start, end = date(year, 4, 6), date(year + 1, 4, 5)
    groups = {}
    for event in ledger.events:
        if event.broker_type in ('Dividends', 'Payment In Lieu Of Dividends', 'Withholding Tax'):
            groups.setdefault(_group(event), []).append(event)
    explicit_sources = {d.source for d in reviews.reporting + reviews.cash + reviews.fx_dates}
    explicit_groups = {_group_key(d) for d in reviews.adjustments + reviews.ftcr}
    prepared, coverage, audit, needs, inputs = {}, [], [], [], {}
    evidence = None
    for key, members in groups.items():
        distributions = [e for e in members if e.broker_type != 'Withholding Tax']
        posted = [e for e in members if e.broker_type == 'Withholding Tax' and start <= e.event_date <= end]
        refs = {e.source for e in members}
        if (not posted or not distributions or not key[1] or not key[2] or
                key in explicit_groups or refs & explicit_sources or
                any(e.event_date >= start or e.event_date < profile.history_start for e in distributions)):
            continue
        years = {e.event_date.year - (e.event_date < date(e.event_date.year, 4, 6)) for e in distributions}
        if len(years) != 1:
            continue
        old_year = years.pop()
        old, bindings = load_income_reviews(db, old_year)
        # Historical credit approval is independent of mechanical attribution.
        # Keep the read-only claim fingerprint for cache invalidation; Export
        # validates the original year's claim against its corrected snapshot.
        claim = database.parent / 'personal-inputs' / '{}-{}-ftcr.json'.format(old_year, old_year + 1)
        inputs[str(claim)] = _hash(claim) if claim.exists() else None
        if old_year not in prepared:
            prepared[old_year] = _prepare(ledger, old, bindings, old_year, profile.complete_through, db)
        unused_events, decisions, unused_interest, uk, adjustments, unused_coverage, questions = prepared[old_year]
        decision_map = {d.source: d for d in decisions}
        period = '{}/{}'.format(old_year, str(old_year + 1)[-2:])
        if (any(e.event_date > profile.complete_through for e in members) or
                any(d.distribution_source in refs and not d.resolved for d in old.issuer) or
                any(q.source_refs and refs.intersection(q.source_refs) for q in questions) or
                any(e.source not in decision_map or decision_map[e.source].uk_period != period or
                    decision_map[e.source].category != ('foreign_withholding' if e.broker_type == 'Withholding Tax'
                                                       else 'taxable_dividend') for e in members) or
                not any(_group_key(d) == key for d in adjustments)):
            continue
        if evidence is None:
            evidence = instrument_country_evidence(db, profile)
        country = resolve_source_country(members, _tax_country, evidence)
        if not country.country_code or country.country_code == 'GB':
            continue
        date_reviews = tuple(d for d in old.fx_dates if d.source in refs) if fx_method == 'ibkr_trade_date' else ()
        try:
            daily = read_ibkr_cash_rates(database, tuple(members), date_reviews) if fx_method == 'ibkr_trade_date' else {}
            conversions = convert_income_events(tuple(members), profile.monthly_fx_rates,
                'Original cash event date/month; no implicit fallback', fx_method, daily, date_reviews)
            group, = reconcile_distribution_withholding(replace(ledger, events=tuple(members)), conversions,
                date(old_year, 4, 6), date(old_year + 1, 4, 5),
                tuple(d for d in old.issuer if d.distribution_source in refs),
                tuple(d for d in uk if d.distribution_source in refs),
                tuple(d for d in adjustments if _group_key(d) == key))
        except (ValueError, IncomeReconciliationError):
            continue  # Existing posting-year question remains; never invent FX or pairing.
        if (group.source_net_withholding > 0 or group.adjustment_decision is None or
                group.adjustment_decision.uk_period != period or
                any(l.exact_gbp is None for l in group.distributions + group.withholding) or
                any(l.uk_decision is None for l in group.distributions)):
            continue
        reference = 'Automatically reconciled {} withholding; review any previously claimed FTCR separately'.format(period)
        for event in posted:
            coverage.append(CashCoverageDecision(event.source, year, 'excluded',
                'Withholding correction belongs to ' + period, reference,
                'Exact broker group, established UK treatment and event-date FX', reference, True))
        audit.append(dict(group=key, uk_period=period, sources=tuple(e.source for e in posted),
            decision_reference=reference, fx_treatment=group.adjustment_decision.fx_treatment,
            retained_fx_reviews=date_reviews, reconciliation=group, conversions=tuple(conversions)))
        needs.append(ShareReviewRequirement('income_prior_period', reference + '; excluded from this year to avoid double-counting',
            source_refs=tuple(e.source for e in posted)))
    return replace(reviews, cash=reviews.cash + tuple(coverage)), tuple(audit), needs, tuple(sorted(inputs.items()))
