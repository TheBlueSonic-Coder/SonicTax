# Copyright (C) 2026 TheBlueSonic-Coder
# SPDX-License-Identifier: GPL-3.0-only

"""Link existing disposal amounts to their recorded matching and cost evidence."""
from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal
import re

from cgt_matching.annual_runner import _refs
from cgt_matching.models import SourceRef
from cgt_matching.option_year_end import purchased_option_movements
from cgt_matching.reporting_precision import REPORTING_TOLERANCE
from cgt_matching.sa108_reporting import OFFSHORE_INCOME_GAIN
from cgt_matching.share_reporting import share_instrument_id
from share_export import ShareCsvUnavailable


RULES = {
    'same_day': 'Same-day',
    'thirty_day': '30-day',
    'section104': 'Section 104',
    'section_104': 'Section 104',
    'subsequent_acquisition': 'Later acquisition',
}
ZERO = Decimal(0)


def share_label(symbol, description):
    symbol, description = symbol.strip(), description.strip()
    if symbol and description and description.casefold() != symbol.casefold():
        return f'{description} ({symbol})'
    return description or symbol or 'Shares'


def _option_label(attrs, fallback):
    underlying = attrs.get('underlyingSymbol', '').strip()
    expiry = attrs.get('expiry') or ''
    side = {'C': 'call', 'P': 'put'}.get(attrs.get('putCall'))
    strike = attrs.get('strike', '')
    if underlying and side and strike:
        for fmt in ('%Y%m%d', '%Y-%m-%d', '%d-%b-%y'):
            try:
                day = datetime.strptime(expiry, fmt).date()
            except ValueError:
                continue
            premium_currency = attrs.get('currency', '')
            return ' '.join(filter(None, (underlying, f'{day:%d/%m/%y}', side, premium_currency, strike)))
    symbol = fallback or attrs.get('symbol') or ''
    occ = re.fullmatch(r'([A-Z0-9.]+)\s+(\d{6})([CP])(\d{8})', symbol.strip())
    if occ:
        root, expiry, side, strike = occ.groups()
        option_type = 'call' if side == 'C' else 'put'
        price = format((Decimal(strike) / 1000).normalize(), 'f')
        return ' '.join(filter(None, (root, f'{expiry[4:]}/{expiry[2:4]}/{expiry[:2]}', option_type,
                                      attrs.get('currency'), price)))
    return (symbol if not symbol.isdecimal() else '') or attrs.get('description') or 'Option'


def _broker_trade(attrs):
    trade = attrs.get('tradeID', '').strip()
    transaction = attrs.get('transactionID', '').strip()
    if trade:
        return f'IBKR trade {trade}'
    return f'IBKR transaction {transaction}' if transaction else ''


def _check(actual, expected, reference, label, tolerance=ZERO):
    if abs(Decimal(actual) - Decimal(expected)) > tolerance:
        raise ShareCsvUnavailable(f'The {label} for disposal {reference} does not reconcile to the calculation evidence.')


def _sum_costs(row, costs, tolerance=ZERO):
    _check(sum(costs, ZERO) + Decimal(row['disposal_fees_gbp']),
           row['total_cost_gbp'], row['reference'], 'allowable cost', tolerance)


def _allocation(row, rule, days, quantity, cost, pool_quantity=None, pool_cost=None, specific_cost=ZERO, *, refs=()):
    return dict(reference=row['reference'], rule=RULES[rule], days=days, quantity=quantity,
                cost=cost, pool_quantity=pool_quantity, pool_cost=pool_cost,
                specific_cost=specific_cost, record_refs=refs)


def _pool_line(day, kind, quantity_change, cost_change, quantity, cost, evidence, *, refs=()):
    return dict(day=day, kind=kind, quantity_change=quantity_change, cost_change=cost_change,
                quantity=quantity, cost=cost, evidence=evidence, record_refs=refs)


def _note_targets(rows, matches, pools):
    """Give each execution one display location, preferring its acquisition history."""
    lines = [line for pool in pools for line in pool['lines']]
    purchases = [line for line in lines if line['kind'] in ('Purchase', 'Option purchase')]
    targets = {}
    for entry in purchases + matches + rows + lines:
        for ref in entry.get('record_refs', ()):
            targets.setdefault(ref, entry)
    return targets


def _add_note(entry, label, amount, *details):
    entry.setdefault('cost_notes', []).append((label, amount, ' · '.join(filter(None, details))))


def _attach_rebates(rebates, targets, attrs):
    for rebate in rebates:
        if rebate.source in targets:
            _add_note(targets[rebate.source], 'Commission rebate', rebate.allocated_gbp,
                      _broker_trade(attrs.get(rebate.source, {})))


def _share_exclusions(share, attrs):
    if share is None:
        return ()
    rows = []
    for disposal in share.reporting.exclusions:
        trade = next((attrs[ref] for ref in disposal.source_refs if ref in attrs), {})
        investment = share_label(trade.get('symbol', ''), trade.get('description', ''))
        if disposal.tax_treatment == OFFSHORE_INCOME_GAIN:
            reason = 'Gain on a non-reporting offshore fund, reported as an offshore income gain.'
        else:
            reason = disposal.classification_provenance or 'No reason was recorded for the reviewed exclusion.'
        rows.append((disposal.tax_date, investment, disposal.quantity, reason))
    return tuple(rows)


def _with_carry_forward(lines, start):
    prior = next((line for line in reversed(lines) if line['day'] < start), None)
    if prior and (prior['quantity'] or prior['cost']):
        last_day = date(start.year, 4, 5)
        prior_year = f'{start.year - 1}/{start.year % 100:02d}'
        first_current = next((i for i, line in enumerate(lines) if line['day'] >= start), len(lines))
        lines.insert(first_current, _pool_line(last_day, f'Balance carried from {prior_year}', None, None,
            prior['quantity'], prior['cost'], ''))
    return lines


def _share_pools(audit, pools, links, start, attrs):
    names = dict(pools)
    for transaction in sorted(audit.source_transactions, key=lambda t: t.trade_date, reverse=True):
        record = attrs.get(transaction.source, {})
        if record.get('symbol') or record.get('description'):
            names.setdefault(transaction.key, share_label(record.get('symbol', ''), record.get('description', '')))
    movements = defaultdict(list)
    for index, movement in enumerate(audit.calculation.pool_movements):
        if movement.key in pools:
            movements[movement.key].append((index, movement))
    disposal_sources = {match.pool_movement_index: disposal.source_refs
        for disposal in audit.calculation.disposals for match in disposal.matches
        if match.pool_movement_index is not None}
    split_notes = defaultdict(list)
    for split in audit.quantity_basis_splits:
        split_notes[split.key].append((split.effective_date, split.new_shares, split.old_shares))
    staged = {(event.key, event.effective_date): (f'Share split {event.new_shares} for {event.old_shares}', '')
              for event in audit.delivered_share_splits}
    staged.update({(event.key, event.effective_date): ('Capital distribution', '')
                   for event in audit.pool_cost_reductions})
    transfers, corporate_actions = {}, []
    for event in audit.historical_cost_transfers:
        if ((event.parent_key not in pools and event.child_key not in pools)
                or event.effective_date > audit.calculation.disposals_through):
            continue
        for ref in event.source_refs:
            record = attrs.get(ref, {})
            for key in (event.parent_key, event.child_key):
                if (key.company_id.removeprefix('IBKR:conid:') == record.get('conid')
                        and (record.get('symbol') or record.get('description'))):
                    names.setdefault(key, share_label(record.get('symbol', ''), record.get('description', '')))
        action_types = {attrs.get(ref, {}).get('type') for ref in event.source_refs}
        kind = 'Merger' if 'TC' in action_types else 'Spin-off' if 'SO' in action_types else 'Share reorganisation'
        reference = f'CA{len(corporate_actions) + 1}'
        corporate_actions.append((reference, event.effective_date, kind,
            names.get(event.parent_key, 'Original holding'), names.get(event.child_key, 'Replacement holding')))
        for key, role in ((event.parent_key, 'Cost allocated to the new holding'),
                          (event.child_key, 'Shares received with transferred cost')):
            staged[key, event.effective_date] = transfers[key, event.effective_date] = (role, reference)
    distributions = {item.source for item in audit.share_distributions}
    result = []
    for key, name in pools.items():
        group = movements[key]
        # Omit older, fully closed cycles before the reporting year.
        closed = [i for i, (_, m) in enumerate(group)
                  if m.trade_date < start and not m.quantity_after and not m.cost_after
                  and m.kind == 'disposal']
        lines = []
        displayed = iter(group[closed[-1]+1 if closed else 0:])
        next_entry = next(displayed, None)
        while next_entry is not None:
            index, m = next_entry
            next_entry = next(displayed, None)
            refs = disposal_sources.get(index, m.source_refs)
            action = staged.get((key, m.trade_date))
            if action and m.kind == 'reviewed_adjustment_out' and next_entry is not None:
                _, opening = next_entry
                if (opening.kind == 'opening_balance' and opening.trade_date == m.trade_date
                        and opening.opening_provenance == m.opening_provenance):
                    kind, reference = action
                    lines.append(_pool_line(m.trade_date, kind, opening.quantity_after - m.quantity_before,
                        opening.cost_after - m.cost_before, opening.quantity_after, opening.cost_after, reference,
                        refs=(*refs, *opening.source_refs)))
                    next_entry = next(displayed, None)
                    continue
            reference = links.get(index, '')
            if m.kind == 'opening_balance':
                kind, action_ref = transfers.get((key, m.trade_date), ('Opening balance', ''))
                reference = reference or action_ref
            elif distributions.intersection(refs) and m.kind == 'acquisition':
                kind = 'Shares received as a distribution'
            else:
                kind = {'acquisition': 'Purchase', 'disposal': 'Sale',
                        'reviewed_adjustment_out': 'Corporate action – shares removed',
                        'rights_reorganisation': 'Rights issue',
                        'rights_small_distribution': 'Small capital distribution',
                        'excess_reportable_income': 'Excess reportable income'}.get(m.kind, 'Pool adjustment')
            lines.append(_pool_line(m.trade_date, kind, m.quantity_change, m.cost_change,
                                   m.quantity_after, m.cost_after, reference, refs=refs))
        label = name if key.share_class == 'ordinary' else f'{name} · {key.share_class} shares'
        result.append(dict(label=label, lines=_with_carry_forward(lines, start), splits=split_notes[key]))
    return result, corporate_actions


def _share_workings(rows, result, start, attrs):
    if not rows:
        return [], [], set(), []
    share = result.share_calculation
    audit = share.calculation.database_result
    facts = {(item.instrument_id, item.tax_date.isoformat(), _refs(item.source_refs)): item
             for item in result.shares.result.rows}
    movements = audit.calculation.pool_movements
    workings, pools, links = [], {}, {}
    for row in rows:
        fact = facts[row['instrument_id'], row['disposal_date'], row['sources']]
        row['display_name'] = share_label(row.get('ticker') or '', row.get('investment_name') or '')
        row['record_refs'] = fact.source_refs
        _sum_costs(row, (item.cost for item in fact.matches))
        _check(sum((match.quantity for match in fact.matches), ZERO), row['quantity'],
               row['reference'], 'matched quantity')
        for match in fact.matches:
            if match.pool_movement_index is None:
                workings.append(_allocation(row, match.rule, (match.acquisition_date,), match.quantity,
                                            match.cost, refs=match.source_refs))
                continue
            movement = movements[match.pool_movement_index]
            if (movement.kind != 'disposal' or movement.trade_date != fact.tax_date
                    or share_instrument_id(movement.key) != fact.instrument_id):
                raise ShareCsvUnavailable(f'The pool movement does not identify disposal {row["reference"]}.')
            _check(movement.cost_change.copy_negate(), match.cost, row['reference'], 'pool cost allocation')
            _check(movement.quantity_change.copy_negate(), match.quantity, row['reference'], 'pool quantity allocation')
            pools.setdefault(movement.key, row['display_name'])
            links[match.pool_movement_index] = row['reference']
            workings.append(_allocation(row, match.rule, (), match.quantity, match.cost,
                                        movement.quantity_before,
                                        movement.cost_before - movement.disposal_specific_cost,
                                        movement.disposal_specific_cost))
        later = [match for match in fact.matches if match.rule == 'subsequent_acquisition']
        row['subsequent_acquisition_quantity'] = sum((m.quantity for m in later), ZERO)
        row['subsequent_acquisition_cost_gbp'] = sum((m.cost for m in later), ZERO)
    pool_tables, corporate_actions = _share_pools(audit, pools, links, start, attrs)
    targets = _note_targets(rows, workings, pool_tables)
    shown_bridges = set()
    for bridge in audit.option_share_bridge_adjustments:
        if bridge.share_source in targets:
            option_names = {_option_label(attrs.get(p.source, {}), '') for p in bridge.premium_allocations}
            target = 'acquisition cost' if bridge.adjustment_target == 'acquisition_cost' else 'disposal proceeds'
            _add_note(targets[bridge.share_source], f'Option premium adjustment to {target}',
                      bridge.gbp_adjustment, ', '.join(sorted(option_names)),
                      _broker_trade(attrs.get(bridge.share_source, {})))
            shown_bridges.add(bridge.bridge_id)
    _attach_rebates(audit.commission_rebate_allocations, targets, attrs)
    return workings, pool_tables, shown_bridges, corporate_actions


def _option_workings(rows, replay, start, end, attrs, shown_bridges):
    if not rows:
        return [], []
    holder = replay.holder_lifecycle
    realisations = {_refs((r.event_source,)): r for r in holder.realisations}
    pool_contracts = dict(holder.pool_contracts)
    openings = {lot.opening_source: lot.opening_date for lot in holder.opening_balances}
    pools, references, workings = {}, {}, []
    for row in rows:
        representative = row['sources'].split(';')[-1]
        fact = realisations[representative]
        executions = tuple(realisations[ref] for ref in
                           (row.get('disposal_executions') or representative).split(';'))
        contract = pool_contracts.get(fact.contract, fact.contract)
        row['display_name'] = _option_label(attrs.get(fact.event_source, {}), row['option_series'])
        row['record_refs'] = tuple(execution.event_source for execution in executions)
        for ref in row['record_refs']:
            references[ref] = row['reference']
        matches = tuple(match for execution in executions for match in execution.matches)
        _sum_costs(row, (match.cost_gbp for match in matches), REPORTING_TOLERANCE)
        _check(sum((match.quantity for match in matches), ZERO), row['contracts'],
               row['reference'], 'matched quantity', REPORTING_TOLERANCE)
        by_rule_and_day = defaultdict(list)
        for match in matches:
            days = (() if match.rule == 'section_104' else
                    tuple(sorted({openings[ref] for ref in match.opening_sources})))
            by_rule_and_day[match.rule, days].append(match)
        for (rule, days), allocations in by_rule_and_day.items():
            quantity = sum((match.quantity for match in allocations), ZERO)
            cost = sum((match.cost_gbp for match in allocations), ZERO)
            if rule == 'section_104':
                pools.setdefault(contract, row['display_name'])
                workings.append(_allocation(row, rule, (), quantity, cost,
                                            fact.pool_quantity_before, fact.pool_cost_before_gbp))
            else:
                refs = tuple(dict.fromkeys(ref for match in allocations for ref in match.opening_sources))
                workings.append(_allocation(row, rule, days, quantity, cost, refs=refs))
    changes = defaultdict(list)
    for contract, day, dq, dc, kind, source in purchased_option_movements(holder, end):
        if contract in pools:
            changes[contract].append((day, dq, dc, kind, source))
    tables = []
    for contract, label in pools.items():
        quantity = cost = ZERO
        lines = []
        for day, dq, dc, kind, source in sorted(changes[contract], key=lambda row: row[0]):
            if dc is None:
                raise ShareCsvUnavailable('A purchased-option exercise is missing its recorded pool cost.')
            quantity += dq
            cost += dc
            event = {'Acquisition': 'Option purchase', 'Pool disposal': 'Option disposal',
                     'Direct match': 'Cost matched directly', 'Exercise transfer': 'Option exercise'}[kind]
            lines.append(_pool_line(day, event, dq, dc, quantity, cost, references.get(source, ''), refs=(source,)))
        tables.append(dict(label=label, lines=_with_carry_forward(lines, start), splits=()))
    targets = _note_targets(rows, workings, tables)
    for transfer in holder.exercise_transfers:
        if transfer.event_source in targets and not set(transfer.approved_bridge_ids) <= shown_bridges:
            _add_note(targets[transfer.event_source], 'Option cost included in the shares acquired',
                      transfer.transferred_cost_gbp)
    return workings, tables


def disposal_workings(model, result, sources):
    """Validate the component costs while keeping category and tax totals intact."""
    year = model['year']
    start, end = date(year, 4, 6), date(year + 1, 4, 5)
    attrs = {SourceRef(str(tid), str(vid)): record.get('attrs', {})
             for (tid, vid), record in sources.items()}
    records = {_refs((ref,)): record for ref, record in attrs.items()}
    rows = defaultdict(list)
    for category in model['categories']:
        prefix = 'AU' if category['label'] == 'Unlisted shares' else category['letter']
        for index, row in enumerate(category['rows'], 1):
            row['reference'] = f'{prefix}{index}'
            rows[category['key']].append(row)
    share_matches, share_pools, shown_bridges, corporate_actions = _share_workings(rows['shares'], result, start, attrs)
    option_matches, option_pools = _option_workings(
        rows['purchased'], result.option_calculation.replay if rows['purchased'] else None,
        start, end, attrs, shown_bridges)
    for row in rows['written']:
        row['display_name'] = _option_label(records.get(row['grant_source'], {}), row['option_series'])
    if rows['written'] and result.option_calculation.reporting is not None:
        report = result.option_calculation.reporting
        traces = {t.disposal_id: t for t in report.traces}
        facts = {_refs(f.source_refs[:1]): f for f in report.disposals if f.asset_kind == 'written_option'}
        for row in rows['written']:
            _sum_costs(row, (Decimal(row['closing_costs_excluding_fees_gbp']),), REPORTING_TOLERANCE)
            fact = facts[row['grant_source']]
            row['record_refs'] = fact.source_refs
            trace = traces[fact.disposal_id]
            trace_bridges = {bridge_id for adjustment in trace.rows for bridge_id in adjustment.bridge_ids}
            if trace.bridge_quantity and not trace_bridges <= shown_bridges:
                _add_note(row, 'Premium included in the linked share transaction', trace.bridge_net_premium_gbp)
    if result.option_calculation is not None:
        targets = _note_targets(rows['purchased'] + rows['written'], option_matches, option_pools)
        _attach_rebates(result.option_calculation.replay.commission_rebate_allocations, targets, attrs)
    cash_costs = []
    if rows['futures']:
        events = defaultdict(list)
        for event in result.futures.result.events:
            if event.disposal_key and not event.exempt:
                events[event.disposal_key].append(event)
        for row in rows['futures']:
            costs = [item for event in events[row['disposal_id']] for item in event.cash if item.gbp < 0]
            fees = sum((-item.gbp for item in costs if item.is_commission), ZERO)
            other = sum((-item.gbp for item in costs if not item.is_commission), ZERO)
            row['disposal_fees_gbp'], row['acquisition_cost_gbp'] = fees, other
            _sum_costs(row, (other,), REPORTING_TOLERANCE)
            cash_costs.extend((row['reference'], item.day, 'Commission' if item.is_commission else 'Other cash cost',
                               -item.gbp) for item in costs)
    allocations = share_matches + option_matches
    for entry in (allocations + [line for pool in share_pools + option_pools for line in pool['lines']]
                  + [row for category_rows in rows.values() for row in category_rows]):
        entry.pop('record_refs', None)
    offshore = result.offshore_income_gains
    offshore_rows = []
    for disposal in getattr(offshore.result, 'rows', ()):
        trade = next((attrs[ref] for ref in disposal.source_refs if ref in attrs), {})
        offshore_rows.append(dict(day=disposal.tax_date, quantity=disposal.quantity,
            investment=share_label(trade.get('symbol', ''), trade.get('description', '')),
            proceeds=disposal.proceeds_gbp, cost=disposal.allowable_costs_gbp, gain=disposal.gain_gbp))
    model.update(allocations=allocations, share_pools=share_pools,
                 option_pools=option_pools, cash_costs=cash_costs, corporate_actions=corporate_actions,
                 share_exclusions=_share_exclusions(result.share_calculation, attrs),
                 offshore_gain_rows=offshore_rows, offshore_available=offshore.result is not None)
