"""Security-independent, read-only preparation of supported option/share links."""
from collections import Counter
from dataclasses import replace
from decimal import Context, Decimal, localcontext

from .database import (OptionPremiumAllocationAudit, OptionShareBridgeAdjustment,
                       _option_share_bridges, _verify_files)
from .option_events import (OptionReconciliation, OptionReconciliationException,
                            reconcile_option_events)
from .option_replay import _option_sources, _cash_inputs, _day
from .option_writer import WriterEventValue, WriterAssignmentAllocation, WriterAssignmentConsumption, calculate_writer_lifecycle
from .preparation import reference_rates, decode_source_attributes
from .models import SourceRef


PROVENANCE = 'Automatic IBKR source-linked bridge; existing pro-rata premium inventory engine'


def reconstruct_option_bridges(db, selected, cutoff, monthly, fx_method,
                               identity_reviews=()):
    with localcontext(Context(prec=200)):
        return _reconstruct_option_bridges(db, selected, cutoff, monthly, fx_method, identity_reviews)


def _reconstruct_option_bridges(db, selected, cutoff, monthly, fx_method, identity_reviews):
    """Return derived facts and existing exception objects; never write records.

    A zero-cash closure is an allocation-only probe of the existing pro-rata
    inventory engine, not an actual disposal. Only its per-opening quantities
    are used. Final assignment/exercise recognition uses unchanged real events.
    Mixed purchased exercises/disposals are not inferred: their distinct holder
    matching needs explicit allocations. Saved pending/exception decisions win.
    """
    records, attrs = _option_sources(db, selected, cutoff)
    from .application_identities import source_option_identities
    identity_reviews, unused_keys = source_option_identities(db, selected, cutoff, identity_reviews)
    stored = _option_share_bridges(db, selected)[2]
    existing = {str(t) for t, in db.execute('SELECT assignment_transaction_id FROM option_share_bridges')}
    preliminary = reconcile_option_events(records, {}, identity_reviews)
    pending = [e for e in preliminary.events if e.event_kind in ('assignment', 'exercise')
               and e.source.canonical_id not in existing]
    if not pending:
        return (), ()
    source_attrs = {SourceRef(str(t), str(v)): decode_source_attributes(a) for t, (v, a, _) in selected.items()}
    kinds = dict(db.execute('SELECT id,kind FROM broker_transactions'))
    shares = {r: a for r, a in source_attrs.items()
              if kinds[int(r.canonical_id)] == 'trade' and a.get('assetCategory') == 'STK'}
    candidates, issues = {}, []
    def issue(e, text):
        issues.append(OptionReconciliationException((e.source,), e.contract, text))
    for e in pending:
        a = attrs[e.source]
        if (not a.get('positionActionID') or a.get('transactionType') != 'BookTrade' or
                a.get('openCloseIndicator') != 'C' or
                e.contract.multiplier != 100 or
                (e.event_kind == 'exercise' and (e.position_kind != 'purchased' or e.contract.put_call != 'C'))):
            issue(e, 'Automatic bridge needs an exact positionActionID and a supported written assignment or purchased-call exercise')
            continue
        if (not a.get('netCash') or not a.get('ibCommission') or
                Decimal(a['netCash']) != 0 or Decimal(a['ibCommission']) != 0):
            issue(e, 'Assignment/exercise has missing or nonzero cash/fees requiring explicit allocation')
            continue
        buy = ((e.event_kind == 'assignment' and e.contract.put_call == 'P') or e.event_kind == 'exercise')
        code = 'A' if e.event_kind == 'assignment' else 'Ex'
        matches = []
        for ref, b in shares.items():
            if (b.get('accountId') != a.get('accountId') or b.get('conid') != a.get('underlyingConid') or
                    b.get('positionActionID') != a['positionActionID'] or b.get('currency') != a.get('currency') or
                    b.get('levelOfDetail') != 'EXECUTION' or not b.get('tradeDate') or
                    _day(b['tradeDate']) != e.event_date or b.get('buySell') != ('BUY' if buy else 'SELL') or
                    b.get('transactionType') not in ('ExchTrade', 'BookTrade')):
                continue
            if b.get('transactionType') == 'BookTrade' and code not in b.get('notes', '').split(';'):
                continue
            if (not b.get('quantity') or not b.get('tradePrice') or
                    Decimal(b['quantity']) != (1 if buy else -1) * e.quantity * e.contract.multiplier or
                    Decimal(b['tradePrice']) != e.contract.strike):
                continue
            matches.append(ref)
        if len(matches) != 1:
            issue(e, 'Automatic bridge needs exactly one share execution with matching action, account, date, currency, strike and full delivered quantity; found {}'.format(len(matches)))
        else:
            candidates[e.source] = (e, matches[0])
    used = Counter(ref for _, ref in candidates.values())
    reserved = {SourceRef(str(t), str(v)) for t, v in db.execute(
        'SELECT share_transaction_id,share_version_id FROM option_share_bridges')}
    for source, (e, ref) in tuple(candidates.items()):
        if used[ref] > 1 or ref in reserved:
            issue(e, 'Share execution is ambiguous or already reserved by an explicit bridge')
            del candidates[source]
    if not candidates:
        return (), tuple(issues)
    accounts = {a for a, in db.execute('SELECT broker_account_id FROM accounts')}
    _, parsed, hashes = _verify_files(db, accounts)
    rates = reference_rates(parsed, hashes, fx_method, monthly, attrs.values(), include_trade_fx=True)
    ids = {b.assignment_source: (b.bridge_id,) for b in stored}
    ids.update({r: (-int(r.canonical_id),) for r in candidates})
    normal = reconcile_option_events(records, ids, identity_reviews)
    grouped = {}
    for e in normal.events:
        grouped.setdefault((e.contract.account_id, e.contract.conid), []).append(e)
    derived = []
    for events in grouped.values():
        targets = [e for e in events if e.source in candidates]
        if not targets:
            continue
        refs = {e.source for e in events}
        errors = [q for q in normal.exceptions if refs.intersection(q.source_refs)]
        if errors:
            for e in targets: issue(e, 'Cannot reconstruct premium inventory: ' + '; '.join(sorted({q.reason for q in errors})))
            continue
        purchased = targets[0].position_kind == 'purchased'
        if any(e.position_kind != targets[0].position_kind for e in events):
            for e in targets: issue(e, 'Mixed written/purchased position requires explicit premium allocation')
            continue
        if purchased and any(e.event_kind in ('closure', 'expiry') for e in events):
            for e in targets: issue(e, 'Purchased exercise mixed with standalone disposals requires explicit allocation under the existing holder matching rules')
            continue
        if any(not attrs[e.source].get(k) for e in events for k in ('netCash', 'ibCommission', 'currency')):
            for e in targets: issue(e, 'Opening/closing premium cash, fee or currency is missing')
            continue
        try:
            rec = OptionReconciliation(tuple(events), (), ())
            writer_values, holder_values, audits = _cash_inputs(rec, attrs, monthly, fx_method, rates,
                monthly_representation='stored_representation')
        except ValueError as error:
            for e in targets: issue(e, 'Premium conversion unavailable: ' + str(error))
            continue
        values = {v.source: v.net_cash_gbp for v in (holder_values if purchased else writer_values)}
        audit_by_ref = {a.source: a for a in audits}
        probe_events, probe_values, consumptions = [], [], []
        stored_by_ref = {b.assignment_source: b for b in stored}
        for e in events:
            kind = e.event_kind
            if kind in ('assignment', 'exercise'):
                kind = 'closure' if e.source in candidates else 'assignment'
            probe_events.append(replace(e, position_kind='written', event_kind=kind))
            if kind in ('opening', 'closure'):
                amount = Decimal(0) if e.source in candidates else (-values[e.source] if purchased else values[e.source])
                probe_values.append(WriterEventValue(e.source, amount, PROVENANCE, True))
            elif kind == 'assignment':
                b = stored_by_ref[e.source]
                # Existing explicit allocation is authoritative, revalued to
                # the selected methodology before applying to probe inventory.
                from .database import _revalue_option_share_bridges
                b = _revalue_option_share_bridges((b,), rates)[0]
                consumptions.append(WriterAssignmentConsumption(e.source,
                    tuple(WriterAssignmentAllocation(a.source, abs(a.gbp_adjustment)) for a in b.premium_allocations), b.review_reason, True))
        try:
            plan = calculate_writer_lifecycle(OptionReconciliation(tuple(probe_events), (), ()), tuple(probe_values), tuple(consumptions))
        except ValueError as error:
            for e in targets: issue(e, 'Premium inventory input requires review: ' + str(error))
            continue
        if plan.exceptions:
            for e in targets: issue(e, 'Premium inventory unresolved: ' + '; '.join(sorted({q.reason for q in plan.exceptions})))
            continue
        openings = {e.source: e for e in events if e.event_kind == 'opening'}
        for row in plan.realisations:
            if row.event_source not in candidates:
                continue
            e, share_ref = candidates[row.event_source]
            target = 'acquisition_cost' if shares[share_ref]['buySell'] == 'BUY' else 'disposal_proceeds'
            allocations = []
            with localcontext(Context(prec=200)):
                for part in row.grant_adjustments:
                    opening = openings[part.opening_source]
                    audit = audit_by_ref[part.opening_source]
                    source = Decimal(attrs[part.opening_source]['netCash'])
                    allocated = source * part.quantity / opening.quantity
                    gbp = allocated * audit.gbp_per_unit * (-1 if target == 'acquisition_cost' else 1)
                    allocations.append(OptionPremiumAllocationAudit(part.opening_source, audit.currency,
                        source, allocated, audit.gbp_per_unit, audit.fx_rate_date, audit.fx_source, gbp, PROVENANCE))
                derived.append(OptionShareBridgeAdjustment(0, e.source, share_ref,
                    e.quantity * e.contract.multiplier, target,
                    sum((a.gbp_adjustment for a in allocations), Decimal(0)), PROVENANCE, tuple(allocations)))
    return tuple(derived), tuple(issues)
