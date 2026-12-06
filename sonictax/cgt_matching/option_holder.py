"""Purchased-option lifecycle and UK matching over Stage 1 events.

The module is in-memory only.  It matches standalone purchased-option disposals
and consumes approved exercise premium transfers without changing source data,
bridges, or share calculations.
"""
from bisect import bisect_left, bisect_right
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Context, Decimal, localcontext
from typing import Optional, Tuple

from .database import AccountAssignment
from .models import SourceRef
from .option_events import (OptionContractIdentity, OptionReconciliation)


class HolderLifecycleError(ValueError):
    """Purchased-option inputs cannot be consumed safely."""


EXERCISE_PRECISION_TOLERANCE = Decimal('1e-60')
MATCH_QUANTITY_TOLERANCE = Decimal('1e-150')


@dataclass(frozen=True)
class HolderEventValue:
    source: SourceRef
    net_cash_gbp: Decimal
    provenance: str
    reviewed: bool


@dataclass(frozen=True)
class HolderExerciseAllocation:
    opening_source: SourceRef
    transferred_cost_gbp: Decimal


@dataclass(frozen=True)
class HolderExerciseConsumption:
    event_source: SourceRef
    allocations: Tuple[HolderExerciseAllocation, ...]
    provenance: str
    reviewed: bool


@dataclass(frozen=True)
class HolderMatch:
    rule: str
    quantity: Decimal
    cost_gbp: Decimal
    opening_sources: Tuple[SourceRef, ...]


@dataclass(frozen=True)
class HolderRealisation:
    contract: OptionContractIdentity
    event_source: SourceRef
    event_date: date
    event_kind: str
    quantity: Decimal
    proceeds_gbp: Decimal
    allowable_cost_gbp: Decimal
    gain_gbp: Decimal
    matches: Tuple[HolderMatch, ...]
    pool_quantity_before: Optional[Decimal] = None
    pool_cost_before_gbp: Optional[Decimal] = None


@dataclass(frozen=True)
class HolderExerciseTransfer:
    contract: OptionContractIdentity
    event_source: SourceRef
    event_date: date
    quantity: Decimal
    transferred_cost_gbp: Decimal
    allocations: Tuple[HolderExerciseAllocation, ...]
    approved_bridge_ids: Tuple[int, ...]
    removed_pool_cost_gbp: Optional[Decimal] = None


@dataclass(frozen=True)
class HolderOpeningBalance:
    contract: OptionContractIdentity
    opening_source: SourceRef
    opening_date: date
    original_quantity: Decimal
    remaining_quantity: Decimal
    original_cost_gbp: Decimal
    remaining_cost_gbp: Decimal
    provenance: str


@dataclass(frozen=True)
class HolderLifecycleException:
    source_refs: Tuple[SourceRef, ...]
    contract: Optional[OptionContractIdentity]
    reason: str
    blocks_holder_inventory: bool


@dataclass(frozen=True)
class HolderLifecycle:
    realisations: Tuple[HolderRealisation, ...]
    exercise_transfers: Tuple[HolderExerciseTransfer, ...]
    opening_balances: Tuple[HolderOpeningBalance, ...]
    exceptions: Tuple[HolderLifecycleException, ...]
    pool_contracts: Tuple[Tuple[OptionContractIdentity, OptionContractIdentity], ...] = ()


def _sum(values):
    with localcontext(Context(prec=200)):
        return sum(values, Decimal(0))


def _validate_values(values, events):
    eligible = {event.source: event for event in events
                if event.position_kind == 'purchased' and
                event.event_kind in ('opening', 'closure')}
    result = {}
    for value in values:
        if (not isinstance(value, HolderEventValue) or
                not isinstance(value.source, SourceRef) or
                not isinstance(value.net_cash_gbp, Decimal) or
                not value.net_cash_gbp.is_finite() or
                not isinstance(value.provenance, str) or
                not value.provenance.strip() or value.reviewed is not True or
                value.source in result or value.source not in eligible):
            raise HolderLifecycleError('Invalid or duplicate reviewed holder value')
        event = eligible[value.source]
        if ((event.event_kind == 'opening' and value.net_cash_gbp >= 0) or
                (event.event_kind == 'closure' and value.net_cash_gbp < 0)):
            raise HolderLifecycleError('Holder net cash has an incompatible sign')
        result[value.source] = value
    return result


def _validate_exercises(consumptions, events_by_source):
    result = {}
    for consumption in consumptions:
        if (not isinstance(consumption, HolderExerciseConsumption) or
                not isinstance(consumption.event_source, SourceRef) or
                not isinstance(consumption.allocations, tuple) or
                not consumption.allocations or
                not isinstance(consumption.provenance, str) or
                not consumption.provenance.strip() or
                consumption.reviewed is not True or
                consumption.event_source in result):
            raise HolderLifecycleError('Invalid exercise consumption evidence')
        event = events_by_source.get(consumption.event_source)
        if (event is None or event.position_kind != 'purchased' or
                event.event_kind != 'exercise' or not event.approved_bridge_ids):
            raise HolderLifecycleError(
                'Exercise consumption does not identify a bridged exercise')
        sources = set()
        for allocation in consumption.allocations:
            if (not isinstance(allocation, HolderExerciseAllocation) or
                    not isinstance(allocation.opening_source, SourceRef) or
                    not isinstance(allocation.transferred_cost_gbp, Decimal) or
                    not allocation.transferred_cost_gbp.is_finite() or
                    allocation.transferred_cost_gbp <= 0 or
                    allocation.opening_source in sources):
                raise HolderLifecycleError('Invalid exercise cost allocation')
            sources.add(allocation.opening_source)
        result[consumption.event_source] = consumption
    return result


def _blocked_keys(reconciliation, events_by_source):
    keys, exceptions, unknown = set(), [], False
    for item in reconciliation.exceptions:
        affected = set()
        if item.contract is not None:
            affected.add((item.contract.account_id, item.contract.conid))
        for source in item.source_refs:
            event = events_by_source.get(source)
            if event is not None:
                affected.add((event.contract.account_id, event.contract.conid))
        if not affected:
            unknown = True
        keys.update(affected)
        exceptions.append(HolderLifecycleException(
            item.source_refs, item.contract, 'Stage 1 limitation: ' + item.reason,
            True))
    return keys, exceptions, unknown


def _broker_key(event):
    return event.contract.account_id, event.contract.conid


def _series_terms(contract):
    return (contract.underlying_conid, contract.put_call, contract.strike,
            contract.expiry, contract.multiplier, contract.currency)


def _tax_contract_pools(events, account_assignments, excluded_broker_keys,
                        blocked_keys, exceptions):
    """Group only verified taxpayer scopes and fully identical broker series."""
    if account_assignments is None:
        account_assignments = {}
    elif not isinstance(account_assignments, Mapping):
        raise HolderLifecycleError('Holder account assignments must be a mapping')

    scopes = {}
    for account, assignment in account_assignments.items():
        if not isinstance(assignment, AccountAssignment):
            raise HolderLifecycleError('Invalid holder account assignment')
        if assignment.taxable_account_confirmed is not True:
            continue
        if not all(isinstance(value, str) and value.strip()
                   for value in (assignment.owner_id, assignment.capacity)):
            raise HolderLifecycleError('Holder account assignment needs an owner and capacity')
        scopes[account] = assignment.owner_id, assignment.capacity

    scoped_exclusions = {(scopes[account], conid) for account, conid in excluded_broker_keys
                         if account in scopes}
    scoped_failures = {(scopes[account], conid) for account, conid in blocked_keys
                       if account in scopes}
    by_contract = defaultdict(list)
    by_conid, by_terms, broker_series = defaultdict(set), defaultdict(set), defaultdict(set)
    for event in events:
        if event.position_kind != 'purchased':
            continue
        contract = event.reconciliation_contract or event.contract
        by_contract[contract].append(event)
        broker_series[contract.conid].add(contract)
        if contract.account_id not in scopes:
            continue
        scope = scopes[contract.account_id]
        by_conid[scope, contract.conid].add(contract)
        by_terms[scope, _series_terms(contract)].add(contract)

    def block(members, reason):
        affected = [event for contract in sorted(members) for event in by_contract[contract]]
        blocked_keys.update(_broker_key(event) for event in affected)
        exceptions.append(HolderLifecycleException(
            tuple(sorted({event.source for event in affected})), min(members), reason, True))

    for members in broker_series.values():
        accounts = {contract.account_id for contract in members}
        if len(accounts) > 1 and accounts - scopes.keys():
            block(members, 'Confirm the owner and capacity of all accounts holding this option series')

    # Equal headline terms under different broker IDs do not prove equivalent
    # deliverables. A return using either isolated pool could miss a match.
    for members in by_terms.values():
        if (len({contract.account_id for contract in members}) > 1
                and len({contract.conid for contract in members}) > 1):
            block(members, 'Confirm cross-account option series equivalence for different broker contract IDs')

    pools = {}
    for scoped_conid, members in by_conid.items():
        if scoped_conid in scoped_exclusions:
            block(members, 'Cross-account option pool has an excluded broker contract')
        if scoped_conid in scoped_failures and any(
                _broker_key(event) not in blocked_keys
                for contract in members for event in by_contract[contract]):
            block(members, 'Cross-account option pool has an unresolved broker contract')
        if len(members) < 2:
            continue
        if len({_series_terms(contract) for contract in members}) != 1:
            block(members, 'Cross-account option series has conflicting contract terms')
            continue
        group_events = tuple(event for contract in members for event in by_contract[contract])
        if any((event.reconciliation_contract is not None
                and event.reconciliation_contract != event.contract)
               or event.quantity != event.source_quantity.copy_abs() for event in group_events):
            block(members, 'Confirm cross-account deliverable and quantity equivalence for the adjusted option series')
            continue
        rep = min(members)
        pools.update((contract, rep) for contract in members if contract != rep)
        if any(other.contract.account_id != exercise.contract.account_id
               and other.event_kind == 'opening' and other.event_date <= exercise.event_date
               for exercise in group_events if exercise.event_kind == 'exercise'
               for other in group_events):
            # Preserve the reviewed broker-account bridge. Its cost evidence
            # cannot attest to an exercise from an intermixed taxpayer pool.
            block(members, 'Cross-account purchased exercise requires source-bound pooled cost evidence')
    return pools


def _expand_pool_blocks(events, pools, blocked_keys, exceptions):
    """Withhold an entire matching pool when a member lacks reconciliation."""
    if not pools or not blocked_keys:
        return
    groups = defaultdict(list)
    for event in events:
        if event.position_kind == 'purchased':
            contract = event.reconciliation_contract or event.contract
            groups[pools.get(contract, contract)].append(event)
    for contract, members in groups.items():
        keys = {_broker_key(event) for event in members}
        if keys & blocked_keys and keys - blocked_keys:
            blocked_keys.update(keys)
            exceptions.append(HolderLifecycleException(
                tuple(sorted({event.source for event in members})), contract,
                'Cross-account option pool has an unresolved broker contract', True))


def _consume_exercises(events, lots, consumptions, exceptions, blocked_keys):
    transfers, processed = [], set()
    exact_opened, exact_resolved = {}, {}
    for sequence, event in enumerate(events):
        if event.position_kind != 'purchased':
            continue
        broker_key = event.contract.account_id, event.contract.conid
        if broker_key in blocked_keys:
            continue
        contract = event.reconciliation_contract or event.contract
        if event.event_kind == 'opening':
            exact_opened[contract] = (exact_opened.get(contract, Decimal(0)) +
                                      event.quantity)
            continue
        if event.event_kind not in ('closure', 'expiry', 'exercise'):
            continue
        candidates = [lot for lot in lots.get(contract, ())
                      if lot['sequence'] < sequence and
                      lot['exercise_quantity'] > 0]
        available = _sum(lot['exercise_quantity'] for lot in candidates)
        exact_available = (exact_opened.get(contract, Decimal(0)) -
                           exact_resolved.get(contract, Decimal(0)))
        if event.quantity > exact_available or (exact_available and not candidates):
            exceptions.append(HolderLifecycleException(
                tuple(lot['source'] for lot in candidates) + (event.source,),
                contract, 'Purchased event exceeds supported opening inventory',
                True))
            blocked_keys.add(broker_key)
            continue
        if event.event_kind in ('closure', 'expiry'):
            with localcontext(Context(prec=200)):
                if event.quantity == exact_available:
                    for lot in candidates:
                        lot['exercise_quantity'] = Decimal(0)
                else:
                    ratio = event.quantity / exact_available
                    for lot in candidates:
                        lot['exercise_quantity'] -= lot['exercise_quantity'] * ratio
            exact_resolved[contract] = (exact_resolved.get(contract, Decimal(0)) +
                                        event.quantity)
            continue
        if not event.approved_bridge_ids:
            exceptions.append(HolderLifecycleException(
                (event.source,), event.contract,
                'Purchased exercise lacks an approved bridge', True))
            blocked_keys.add(broker_key)
            continue
        consumption = consumptions.get(event.source)
        if consumption is None:
            raise HolderLifecycleError(
                'Every exercise needs approved cost-transfer evidence')
        approved = {item.opening_source: item.transferred_cost_gbp
                    for item in consumption.allocations}
        with localcontext(Context(prec=200)):
            exhausts_position = event.quantity == exact_available
            ratio = (Decimal(1) if exhausts_position else
                     event.quantity / exact_available)
            actual_sources = set()
            removed_cost = Decimal(0)
            for lot in candidates:
                quantity = (lot['exercise_quantity'] if exhausts_position else
                            lot['exercise_quantity'] * ratio)
                if not quantity:
                    continue
                actual_sources.add(lot['source'])
                if lot['source'] not in approved:
                    raise HolderLifecycleError(
                        'Exercise opening sources differ from approved allocations')
                cost = approved[lot['source']]
                before_cost = lot['remaining_cost']
                if quantity == lot['remaining_quantity']:
                    lot['remaining_cost'] = Decimal(0)
                elif cost > lot['remaining_cost']:
                    excess = cost - lot['remaining_cost']
                    if excess > EXERCISE_PRECISION_TOLERANCE:
                        raise HolderLifecycleError(
                            'Exercise cost exceeds remaining purchased-option cost')
                    lot['remaining_cost'] = Decimal(0)
                else:
                    lot['remaining_cost'] -= cost
                removed_cost += before_cost - lot['remaining_cost']
                if exhausts_position:
                    lot['exercise_quantity'] = Decimal(0)
                else:
                    lot['exercise_quantity'] -= quantity
                lot['remaining_quantity'] -= quantity
            if actual_sources != set(approved):
                raise HolderLifecycleError(
                    'Exercise opening sources differ from approved allocations')
        transferred = _sum(approved.values())
        transfers.append(HolderExerciseTransfer(
            contract, event.source, event.event_date, event.quantity, transferred,
            consumption.allocations, event.approved_bridge_ids, removed_cost))
        processed.add(event.source)
        exact_resolved[contract] = (exact_resolved.get(contract, Decimal(0)) +
                                    event.quantity)
    return transfers, processed


def _take(lots, quantity, rule):
    available = _sum(lot['remaining_quantity'] for lot in lots)
    if not available or not quantity:
        return None, quantity
    sources = []
    with localcontext(Context(prec=200)):
        # Exhaust a nonempty pool when its remaining arithmetic residue is
        # below matching precision. The requested quantity is source-exact.
        within_residue = abs(quantity - available) <= MATCH_QUANTITY_TOLERANCE
        take = quantity if within_residue else min(quantity, available)
        exhausts_lots = within_residue or take == available
        starting_cost = _sum(lot['remaining_cost'] for lot in lots)
        target_cost = (starting_cost if exhausts_lots else
                       starting_cost * take / available)
        allocated_quantity = Decimal(0)
        allocated_cost = Decimal(0)
        for index, lot in enumerate(lots):
            final_lot = index == len(lots) - 1
            matched = (lot['remaining_quantity'] if exhausts_lots else
                       take - allocated_quantity if final_lot else
                       lot['remaining_quantity'] * take / available)
            cost = (lot['remaining_cost'] if exhausts_lots else
                    target_cost - allocated_cost if final_lot else
                    lot['remaining_cost'] * take / available)
            if exhausts_lots:
                lot['remaining_quantity'] = Decimal(0)
                lot['remaining_cost'] = Decimal(0)
            else:
                lot['remaining_quantity'] -= matched
                lot['remaining_cost'] -= cost
            allocated_quantity += matched
            allocated_cost += cost
            if matched:
                sources.append(lot['source'])
        if not exhausts_lots:
            final = lots[-1]
            final['remaining_quantity'] = ((available - take) -
                _sum(lot['remaining_quantity'] for lot in lots[:-1]))
            final['remaining_cost'] = ((starting_cost - target_cost) -
                _sum(lot['remaining_cost'] for lot in lots[:-1]))
        remaining = quantity - take
    return HolderMatch(rule, take, target_cost, tuple(sources)), remaining


@dataclass
class _DisposalDay:
    events: tuple
    remaining: Decimal
    matches: list
    pool_quantity: Optional[Decimal] = None
    pool_cost: Optional[Decimal] = None

    def match(self, lots, rule):
        if not self.remaining:
            return
        available = [lot for lot in lots if lot['remaining_quantity'] > 0]
        match, self.remaining = _take(available, self.remaining, rule)
        if match:
            self.matches.append(match)


def _match_disposal_days(disposals, acquisitions):
    days = sorted(disposals.items())
    acquisition_days = sorted(acquisitions)
    for day, disposal in days:
        disposal.match(acquisitions.get(day, ()), 'same_day')
    for day, disposal in days:
        first = bisect_right(acquisition_days, day)
        past_last = bisect_right(acquisition_days, day + timedelta(days=30))
        for acquisition_day in acquisition_days[first:past_last]:
            if not disposal.remaining:
                break
            disposal.match(acquisitions[acquisition_day], 'thirty_day')
    for day, disposal in days:
        if not disposal.remaining:
            continue
        pool = [lot for acquisition_day in acquisition_days[:bisect_left(acquisition_days, day)]
                for lot in acquisitions[acquisition_day] if lot['remaining_quantity'] > 0]
        if pool:
            disposal.pool_quantity = _sum(lot['remaining_quantity'] for lot in pool)
            disposal.pool_cost = _sum(lot['remaining_cost'] for lot in pool)
            disposal.match(pool, 'section_104')
        if disposal.remaining:
            break
    return days


def _apportion_matches(disposal):
    """Retain the source fills while allocating a single statutory disposal."""
    if len(disposal.events) == 1:
        return (tuple(disposal.matches),)
    quantity = _sum(event.quantity for event in disposal.events)
    allocated = [[] for event in disposal.events]
    remaining_quantities = [event.quantity for event in disposal.events]
    with localcontext(Context(prec=200)):
        total_cost = _sum(match.cost_gbp for match in disposal.matches)
        remaining_costs = [total_cost * event.quantity / quantity
                           for event in disposal.events[:-1]]
        remaining_costs.append(total_cost - _sum(remaining_costs))
        for match_index, match in enumerate(disposal.matches):
            unmatched_quantity, unallocated_cost = match.quantity, match.cost_gbp
            for index, event in enumerate(disposal.events):
                if match_index == len(disposal.matches) - 1:
                    event_quantity = remaining_quantities[index]
                    event_cost = remaining_costs[index]
                elif index == len(disposal.events) - 1:
                    event_quantity, event_cost = unmatched_quantity, unallocated_cost
                else:
                    event_quantity = match.quantity * event.quantity / quantity
                    event_cost = match.cost_gbp * event.quantity / quantity
                remaining_quantities[index] -= event_quantity
                remaining_costs[index] -= event_cost
                unmatched_quantity -= event_quantity
                unallocated_cost -= event_cost
                allocated[index].append(HolderMatch(
                    match.rule, event_quantity, event_cost, match.opening_sources))
    return tuple(tuple(matches) for matches in allocated)


def calculate_holder_lifecycle(reconciliation, values,
                               exercise_consumptions=(), *, account_assignments=None,
                               excluded_broker_keys=()):
    """Match standalone purchased disposals and consume approved exercises."""
    if not isinstance(reconciliation, OptionReconciliation):
        raise HolderLifecycleError('Holder lifecycle requires Stage 1 reconciliation')
    events_by_source = {event.source: event for event in reconciliation.events}
    if len(events_by_source) != len(reconciliation.events):
        raise HolderLifecycleError('Stage 1 events contain duplicate sources')
    value_by_source = _validate_values(values, reconciliation.events)
    consumption_by_source = _validate_exercises(
        exercise_consumptions, events_by_source)
    blocked_keys, exceptions, unknown = _blocked_keys(
        reconciliation, events_by_source)
    if unknown:
        blocked_keys.update(_broker_key(event) for event in reconciliation.events
                            if event.position_kind == 'purchased')
    pools = _tax_contract_pools(reconciliation.events, account_assignments,
                                excluded_broker_keys, blocked_keys, exceptions)
    _expand_pool_blocks(reconciliation.events, pools, blocked_keys, exceptions)

    lots = {}
    for sequence, event in enumerate(reconciliation.events):
        if event.position_kind != 'purchased' or event.event_kind != 'opening':
            continue
        if _broker_key(event) in blocked_keys:
            continue
        value = value_by_source.get(event.source)
        if value is None:
            raise HolderLifecycleError(
                'Every supported holder opening needs reviewed GBP net cash')
        contract = event.reconciliation_contract or event.contract
        cost = -value.net_cash_gbp
        lots.setdefault(contract, []).append({
            'source': event.source, 'date': event.event_date,
            'sequence': sequence,
            'original_quantity': event.quantity,
            'remaining_quantity': event.quantity,
            'exercise_quantity': event.quantity,
            'original_cost': cost, 'remaining_cost': cost,
            'provenance': value.provenance})

    transfers, processed_consumptions = _consume_exercises(
        reconciliation.events, lots, consumption_by_source, exceptions,
        blocked_keys)
    _expand_pool_blocks(reconciliation.events, pools, blocked_keys, exceptions)
    transfers = [transfer for transfer in transfers
                 if _broker_key(events_by_source[transfer.event_source]) not in blocked_keys]
    realisations, processed_values = [], {
        lot['source'] for contract_lots in lots.values() for lot in contract_lots}

    acquisition_days = defaultdict(lambda: defaultdict(list))
    for contract, contract_lots in lots.items():
        for lot in contract_lots:
            if _broker_key(events_by_source[lot['source']]) not in blocked_keys:
                acquisition_days[pools.get(contract, contract)][lot['date']].append(lot)
    disposal_events = defaultdict(lambda: defaultdict(list))
    for event in reconciliation.events:
        if (event.position_kind != 'purchased' or
                event.event_kind not in ('closure', 'expiry') or
                _broker_key(event) in blocked_keys):
            continue
        contract = event.reconciliation_contract or event.contract
        disposal_events[pools.get(contract, contract)][event.event_date].append(event)
    for contract, trade_days in disposal_events.items():
        disposals = {day: _DisposalDay(tuple(events), _sum(e.quantity for e in events), [])
                     for day, events in trade_days.items()}
        days = _match_disposal_days(disposals, acquisition_days[contract])
        for day, disposal in days:
            if disposal.remaining:
                refs = tuple(lot['source'] for day_lots in acquisition_days[contract].values()
                             for lot in day_lots) + tuple(e.source for e in disposal.events)
                exceptions.append(HolderLifecycleException(
                    refs, contract, 'Purchased-option disposal exceeds matchable history', True))
                blocked_keys.update(_broker_key(event) for event in disposal.events)
                break
            for event, matches in zip(disposal.events, _apportion_matches(disposal)):
                proceeds = Decimal(0)
                if event.event_kind == 'closure':
                    value = value_by_source.get(event.source)
                    if value is None:
                        raise HolderLifecycleError(
                            'Every supported holder closure needs reviewed GBP net cash')
                    proceeds = value.net_cash_gbp
                    processed_values.add(event.source)
                cost = _sum(item.cost_gbp for item in matches)
                with localcontext(Context(prec=200)):
                    gain = proceeds - cost
                realisations.append(HolderRealisation(
                    event.reconciliation_contract or event.contract, event.source, day,
                    event.event_kind, event.quantity, proceeds, cost, gain,
                    matches, disposal.pool_quantity, disposal.pool_cost))

    _expand_pool_blocks(reconciliation.events, pools, blocked_keys, exceptions)
    event_order = {event.source: index for index, event in enumerate(reconciliation.events)}
    realisations.sort(key=lambda row: event_order[row.event_source])

    unconsumed_values = set(value_by_source) - processed_values
    allowed_values = {source for source in unconsumed_values
                      if ((events_by_source[source].contract.account_id,
                           events_by_source[source].contract.conid) in blocked_keys)}
    if unconsumed_values != allowed_values:
        raise HolderLifecycleError('Reviewed holder value was not consumed')
    unconsumed_exercises = set(consumption_by_source) - processed_consumptions
    allowed_exercises = {source for source in unconsumed_exercises
                         if ((events_by_source[source].contract.account_id,
                              events_by_source[source].contract.conid) in blocked_keys)}
    if unconsumed_exercises != allowed_exercises:
        raise HolderLifecycleError('Exercise consumption evidence was not consumed')

    balances = []
    for contract in sorted(lots):
        for lot in lots[contract]:
            balances.append(HolderOpeningBalance(
                contract, lot['source'], lot['date'], lot['original_quantity'],
                lot['remaining_quantity'], lot['original_cost'],
                lot['remaining_cost'], lot['provenance']))
    return HolderLifecycle(tuple(realisations), tuple(transfers), tuple(balances),
                           tuple(exceptions), tuple(sorted(pools.items())))
