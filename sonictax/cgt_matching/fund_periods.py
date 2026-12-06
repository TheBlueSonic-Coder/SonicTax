"""Apply reported fund income to verified UK share pools and retain the per-period arithmetic."""
import calendar
import json
from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import date, timedelta
from decimal import Decimal, localcontext, Context

from cgt_db.application import classification_at, investments
from cgt_db.eri import period_input, period_rows
from .application_income_policy import FUND_PAYMENT_EVIDENCE
from .models import FxRate, PoolKey, PoolMovement
from .preparation import reference_rates

ZERO = Decimal(0)


def distribution_date(end):
    month = end.month + 6
    year, month = end.year + (month - 1) // 12, (month - 1) % 12 + 1
    last = calendar.monthrange(year, month)[1]
    day = last if end.day == calendar.monthrange(end.year, end.month)[1] else min(end.day, last)
    return date(year, month, day)


@dataclass(frozen=True)
class FundPeriod:
    id: int
    isin: str
    end: date
    received: date
    key: PoolKey | None
    currency: str
    per_unit: Decimal | None
    income_type: str
    country: str
    state: str
    units: Decimal | None = None
    rate: FxRate | None = None
    gbp: Decimal | None = None
    issue: str = ''
    status_sources: tuple = ()


def pending_fund_payment_evidence(income):
    """Separate undecided payments from the existing saved ERI reviews."""
    return tuple(q for q in getattr(income, 'requirements', ()) if q.code == FUND_PAYMENT_EVIDENCE)


def pending_income_components(income):
    """Return the income totals that cannot yet include every fund source."""
    unresolved = [f for f in getattr(income, 'eri_periods', ()) if f.issue]
    blocked = set()
    for f in unresolved:
        if f.income_type != 'interest':
            blocked.add(('dividends', f.country))
        if f.income_type != 'dividend':
            blocked.add(('interest', ''))
    if pending_fund_payment_evidence(income):
        # A payment could be savings income in addition to the known
        # interest sources. Its income type and source country need evidence.
        blocked.add(('interest', ''))
    return blocked


def _period_fact(rec, key):
    end = date.fromisoformat(rec['period_end'])
    per_unit = Decimal(rec['per_unit']) if rec['per_unit'] is not None else None
    return FundPeriod(rec['id'], rec['isin'], end, distribution_date(end), key, rec['currency'],
                      per_unit, rec['income_type'], rec['country'], rec['state'])


def value_periods(db, request, calc, parsed, hashes, complex_keys, records=None):
    """Only value a holding represented by the verified matching request."""
    rows = period_rows(db) if records is None else records
    if not rows:
        return ()
    catalogue = investments(db)
    by_isin = defaultdict(list)
    pool_identifiers = defaultdict(set)
    for item in catalogue:
        if item['asset_category'] != 'STK' or not item['security_key']:
            continue
        _, category, kind, value = json.loads(item['security_key'])
        assignment = request.security_assignments.get((category, value)) if kind == 'conid' else None
        if assignment and assignment.company_id and assignment.share_class:
            pool_identifiers[assignment.company_id, assignment.share_class].update(item['isins'] or ('',))
        if len(item['isins']) == 1:
            by_isin[item['isins'][0]].append(item)
    owners = {(a.owner_id, a.capacity) for a in request.account_assignments.values()}
    out = []
    for rec in rows:
        end = date.fromisoformat(rec['period_end'])
        if end > request.disposals_through:
            continue
        items = by_isin[rec['isin']]
        keys, conids = set(), set()
        for item in items:
            broker, category, kind, value = json.loads(item['security_key'])
            assignment = request.security_assignments.get((category, value)) if kind == 'conid' else None
            if assignment and assignment.company_id and assignment.share_class:
                keys.update(PoolKey(owner, cap, assignment.company_id, assignment.share_class) for owner, cap in owners)
                conids.add(value)
        key = next(iter(keys)) if len(keys) == 1 else None
        f = _period_fact(rec, key)
        statuses = [classification_at(db, item['security_key'], end, catalogue) or {} for item in items]
        f = replace(f, status_sources=tuple((item['security_key'], status.get('id'), status.get('provenance'),
                    item.get('hmrc_edition'), item.get('hmrc_digest')) for item, status in zip(items, statuses)))
        issue = ''
        if f.state == 'open':
            issue = 'Awaiting report.'
        elif (not key or not items or len(conids) != len(items) or
              pool_identifiers[key.company_id, key.share_class] != {f.isin}):
            issue = 'The verified calculation does not identify one complete share-class pool.'
        elif any(status.get('offshore_fund_status') != 'reporting_fund' for status in statuses):
            issue = 'Check reporting status for this period end.'
        elif f.state == 'zero':
            f = replace(f, gbp=ZERO)
        elif end < calc.coverage.history_start or end + timedelta(days=30) > calc.coverage.complete_through:
            issue = 'Complete holding history and 30-day matching coverage are needed.'
        elif key in complex_keys:
            issue = 'Review the split, transfer or corporate action affecting this pool.'
        elif not rec['standard_terms'] or not f.income_type or not f.country or f.country == 'GB':
            issue = 'Confirm the fund income type, offshore source country and any equalisation or special terms.'
        else:
            movements = [m for m in calc.pool_movements if m.key == key and m.trade_date <= end]
            units = movements[-1].quantity_after if movements else ZERO
            crossing = [(disposal, match) for disposal in calc.disposals if disposal.key == key and disposal.trade_date <= end
                        for match in disposal.matches if match.acquisition_date and match.acquisition_date > end]
            # Regulation 94(3A) can deem repurchased units held. Do not guess the associated disposal allocation.
            if crossing:
                issue = 'A disposal matches units bought after the reporting period. Review the ERI allocation.'
            rate = FxRate('GBP', f.received, Decimal(1), 'GBP identity', True) if f.currency == 'GBP' else None
            if not rate and units and not issue:
                try:
                    rates = reference_rates(parsed, hashes, request.fx_method, request.monthly_fx_rates,
                        ({'currency':f.currency,'tradeDate':f.received.strftime('%d-%b-%y')},))
                except ValueError as exc:
                    rates = {}
                    issue = f'Check the {f.currency} exchange rate on {f.received}: {exc}'
                rate = rates.get((f.currency,f.received))
                if rate is None and not issue:
                    issue = f'An exchange rate for {f.currency} on {f.received} is needed.'
            f = replace(f, units=units, rate=rate,
                        gbp=None if issue else (units * f.per_unit * rate.gbp_per_unit if units else ZERO))
        out.append(replace(f, issue=issue))
    return tuple(out)


def assess(directory, profile, records, method):
    """Reuse normal share preparation for a period-end quantity, even in years without sales."""
    from application_store import application_connection
    from .application_request import prepare_share_request
    from .application_confirmations import verified_statement_frontier
    from .database import calculate_from_database, _verify_files
    from pathlib import Path
    if not records:
        return ()
    cutoff = max(date.fromisoformat(p['period_end']) for p in records)
    year = cutoff.year - (cutoff < date(cutoff.year,4,6))
    if profile is None:
        raise ValueError('Confirm the investor’s taxable accounts and opening holdings.')
    with application_connection(directory) as db:
        frontier = verified_statement_frontier(db, profile)
    if frontier < cutoff + timedelta(days=30):
        raise ValueError('The statement history does not yet cover the reporting date and matching window.')
    prepared = prepare_share_request(directory, replace(profile, complete_through=frontier), year, method,
                                     combined=True, provisional_cutoff=None if year in profile.reviewed_requests else cutoff,
                                     allow_partial_pools=True)
    request = replace(getattr(prepared,'request',prepared), apply_fund_periods=False, limit_to_coverage=True,
                      include_opening_only_pools=True)
    matched = calculate_from_database(Path(directory)/'application.sqlite', request)
    complex_keys = {s.key for s in (*request.share_splits,*request.pool_cost_reductions,*request.rights_movements)}
    complex_keys.update(k for t in request.historical_cost_transfers for k in (t.parent_key,t.child_key))
    with application_connection(directory) as db:
        _, parsed, hashes = _verify_files(db, set(request.account_assignments))
        with localcontext(Context(prec=200)):
            return value_periods(db, request, matched.calculation, parsed, hashes, complex_keys, records)


def income_projection(directory, db, profile, year, start, end, method):
    from cgt_db.cash_ledger import FundIncomeEvent
    from cgt_db.income_reporting import IncomeReportingDecision
    from cgt_db.interest import InterestDecision, ORDINARY_INTEREST, TAXABLE
    from .application_confirmations import ShareReviewRequirement
    from .models import SourceRef
    selected = [p for p in period_rows(db) if start <= distribution_date(date.fromisoformat(p['period_end'])) <= end]
    events, distributions, interests, issues, facts = [], [], [], [], []
    # Periods can belong to different holding years or have different evidence gaps.
    by_end = defaultdict(list)
    for p in selected:
        by_end[p['period_end']].append(p)
    for period, records in by_end.items():
        try:
            facts.extend(assess(directory, profile, records, method))
        except ValueError as exc:
            facts.extend(replace(_period_fact(p, None), issue=str(exc)) for p in records)
    for f in facts:
        if f.issue:
            issues.append(ShareReviewRequirement('fund_eri_period', f'{f.isin} · {f.end}: {f.issue}'))
            continue
        if not f.gbp:
            continue
        # These negative IDs occupy a separate namespace from positive broker row IDs.
        source = SourceRef(str(-f.id), str(-f.id))
        reference = f'Investor ERI entry {f.id} · {f.isin} · {f.end}'
        description = f'Excess reportable income for {f.isin}'
        attrs = dict(issuerCountryCode=f.country, payerCountryCode=f.country, isin=f.isin,
                     description=description, derivedIncomeKind='fund_eri')
        broker_type = 'Dividends' if f.income_type == 'dividend' else 'Broker Interest Received'
        events.append(FundIncomeEvent(source, f.key.owner_id, reference, broker_type, 'GBP', f.gbp,
            f.received,None,None, f'ERI-{f.id}',f.isin,f.isin,tuple(sorted(attrs.items())), f.id))
        if f.income_type == 'dividend':
            distributions.append(IncomeReportingDecision(source,f'{year}/{str(year+1)[-2:]}','taxable_dividend',
                                                         description,reference,True))
        else:
            interests.append(InterestDecision(source,year,ORDINARY_INTEREST,TAXABLE,description,reference,True))
    return tuple(events),tuple(distributions),tuple(interests),tuple(issues),tuple(facts)


def preview_period(directory, method, *values):
    from application_store import application_connection
    from .application_confirmations import load_share_confirmations
    record = period_input(*values)
    with application_connection(directory) as db:
        profile = load_share_confirmations(db)
    fact, = assess(directory, profile, [dict(record, id=0)], method)
    return fact


def accept_period_cost(directory, revision, ref, sale_date, ids):
    from pathlib import Path
    from application_store import application_connection
    from .application_confirmations import load_share_confirmations, save_share_confirmations
    if revision.store != str(Path(directory).resolve()):
        raise ValueError('Reopen the sale in the current investor store.')
    key = ref, sale_date
    with application_connection(directory, writable=True) as db:
        profile = load_share_confirmations(db)
        if not profile or key not in profile.reporting_fund_nil_adjustments:
            raise ValueError('Reopen the original zero confirmation for this sale.')
        catalogue = investments(db)
        isins = {i for item in catalogue if (int(ref.canonical_id), int(ref.version_id)) in item['sources']
                 for i in item['isins']}
        applicable = {p['id'] for p in period_rows(db) if p['isin'] in isins
                      and p['period_end'] < sale_date.isoformat() and p['state'] == 'amount'}
        if not ids or not set(ids) <= applicable:
            raise ValueError('The period entries have changed. Reopen the sale.')
        answers = dict(profile.eri_sale_periods)
        answers[key] = tuple(sorted(ids))
        save_share_confirmations(db, replace(profile, eri_sale_periods=answers), expected_revision=revision.digest)


def apply_basis(calc, facts):
    """Propagate cost-only credits through subsequent Section 104 disposals and closing balances."""
    credits = defaultdict(list)
    for f in facts:
        if f.gbp and not f.issue:
            credits[f.key].append(f)
    if not credits:
        return calc
    events = defaultdict(list)
    for idx, movement in enumerate(calc.pool_movements):
        events[movement.key].append((movement.trade_date, 0, idx, movement))
    for key, periods in credits.items():
        if key in events:
            for f in periods:
                if f.end <= calc.disposals_through:
                    events[key].append((f.end, 1, f.id, f))
                if f.received <= calc.disposals_through:
                    events[key].append((f.received, -1, f.id, f))
    movements, indices, removed, balances = [], {}, {}, {}
    with localcontext(Context(prec=200)):
        for key, group in events.items():
            extra = ZERO
            qty = cost = ZERO
            pending = {}

            def credit_cost(value, period):
                nonlocal extra
                if value:
                    movements.append(PoolMovement(key, day, 'excess_reportable_income', (), qty, cost+extra,
                        ZERO, value, qty, cost+extra+value, (f'ERI entry {period.id}: {period.isin}, {period.end}',)))
                    extra += value

            for day, step, idx, row in sorted(group, key=lambda event:event[:3]):
                if step == 1:
                    if qty != row.units:
                        raise ValueError('The ERI holding differs from the matched pool quantity.')
                    pending[idx] = (row, row.gbp)
                    continue
                if step == -1:
                    credit_cost(pending.pop(idx)[1], row)
                    continue
                # Regulation 99: an intervening disposal brings its own share of
                # the pending expenditure forward to immediately before that sale.
                early = ZERO
                if row.quantity_change < 0:
                    for period_id, (period, balance) in pending.items():
                        allocation = balance if not row.quantity_after else (
                            balance * -row.quantity_change / row.quantity_before).quantize(Decimal('1e-40'))
                        pending[period_id] = (period, balance-allocation)
                        credit_cost(allocation, period)
                        early += allocation
                indices[idx] = len(movements)
                before = extra
                if row.quantity_change < 0 and extra:
                    allocated = extra if row.quantity_after == 0 else early + (
                        (extra-early) * -row.quantity_change / row.quantity_before).quantize(Decimal('1e-40'))
                    removed[idx] = allocated
                    extra -= allocated
                movements.append(replace(row, cost_before=row.cost_before+before,
                    cost_after=row.cost_after+extra, cost_change=row.cost_change+extra-before,
                    disposal_specific_cost=early))
                qty, cost = row.quantity_after, row.cost_after
            balances[key] = extra
        disposals = []
        for row in calc.disposals:
            matches = tuple(replace(m, cost=m.cost+removed.get(m.pool_movement_index,ZERO),
                opening_provenance=m.opening_provenance + (('Fund period cost allocated',)
                    if removed.get(m.pool_movement_index) else ()),
                pool_movement_index=indices[m.pool_movement_index]) if m.pool_movement_index is not None
                else m for m in row.matches)
            delta = sum((m.cost-n.cost for m,n in zip(matches,row.matches)),ZERO)
            disposals.append(replace(row,matches=matches,allowable_cost=row.allowable_cost+delta,gain=row.gain-delta))
        closing = tuple(replace(p,cost=p.cost+balances.get(p.key,ZERO)) for p in calc.closing_pools)
    return replace(calc,pool_movements=tuple(movements),closing_pools=closing,disposals=tuple(disposals))
