"""Project the existing purchased-option allocations to a tax-year cutoff."""
from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from decimal import Context, Decimal, localcontext

from .option_events import OptionContractIdentity


@dataclass(frozen=True)
class PurchasedOptionPool:
    contract: OptionContractIdentity
    last_change: date
    quantity: Decimal
    cost_gbp: Decimal


def purchased_option_movements(holder, cutoff):
    """Present existing option allocations as dated quantity and cost changes."""
    pool_contracts = dict(holder.pool_contracts)
    openings = {lot.opening_source: lot for lot in holder.opening_balances}
    for lot in openings.values():
        if lot.opening_date <= cutoff:
            yield (pool_contracts.get(lot.contract, lot.contract), lot.opening_date, lot.original_quantity,
                   lot.original_cost_gbp, 'Acquisition', lot.opening_source)
    for realisation in holder.realisations:
        if realisation.event_date > cutoff:
            continue
        for match in realisation.matches:
            latest_opening = max((openings[ref].opening_date for ref in match.opening_sources),
                                 default=realisation.event_date)
            day = max(realisation.event_date, latest_opening)
            if day <= cutoff:
                # Offset a directly matched acquisition no earlier than its acquisition date.
                label = 'Pool disposal' if match.rule == 'section_104' else 'Direct match'
                yield (pool_contracts.get(realisation.contract, realisation.contract),
                       day, match.quantity.copy_negate(),
                       match.cost_gbp.copy_negate(), label, realisation.event_source)
    for transfer in holder.exercise_transfers:
        if transfer.event_date <= cutoff:
            # The removed pool cost can differ from the approved transferred amount.
            cost = transfer.removed_pool_cost_gbp
            yield (pool_contracts.get(transfer.contract, transfer.contract),
                   transfer.event_date, transfer.quantity.copy_negate(),
                   cost.copy_negate() if cost is not None else None, 'Exercise transfer',
                   transfer.event_source)


def purchased_option_pools(holder, reconciliation, cutoff):
    """Return calculated pools and reasons why other option balances are unavailable."""
    events = {event.source: event for event in reconciliation.events}
    pool_contracts = dict(holder.pool_contracts)
    historical = defaultdict(set)
    for event in events.values():
        if event.position_kind == 'purchased' and event.event_date <= cutoff:
            contract = event.reconciliation_contract or event.contract
            pool = pool_contracts.get(contract, contract)
            for broker_contract in (event.contract, contract):
                historical[broker_contract.account_id, broker_contract.conid].add(pool)
    blocked, notes = set(), []
    for issue in holder.exceptions:
        if not issue.blocks_holder_inventory:
            continue
        contracts = {events[ref].contract for ref in issue.source_refs if ref in events}
        if issue.contract is not None:
            contracts.add(issue.contract)
        if not contracts:
            # The holder replay blocks all purchased inventory if an issue
            # cannot be assigned to any broker contract.
            return (), (issue.reason,)
        affected = {pool for contract in contracts
                    for pool in historical.get((contract.account_id, contract.conid), ())}
        if affected:
            blocked.update(affected)
            conids = ', '.join(sorted({pool.conid for pool in affected}))
            notes.append(f'Contract {conids}: {issue.reason}')

    movements = defaultdict(list)
    for contract, day, quantity, cost, _, _ in purchased_option_movements(holder, cutoff):
        if cost is None:
            blocked.add(contract)
            notes.append(f'Contract {contract.conid}: exercise pool cost is unavailable.')
            continue
        movements[contract].append((day, quantity, cost))

    pools = []
    with localcontext(Context(prec=200)):
        for contract, changes in sorted(movements.items()):
            if contract in blocked:
                continue
            daily = defaultdict(lambda: (Decimal(0), Decimal(0)))
            for day, quantity_change, cost_change in changes:
                daily_quantity, daily_cost = daily[day]
                daily[day] = daily_quantity + quantity_change, daily_cost + cost_change
            quantity = sum((q for q, _ in daily.values()), Decimal(0))
            cost = sum((c for _, c in daily.values()), Decimal(0))
            if not quantity:
                continue
            if quantity < 0 or cost < 0:
                notes.append(f'Contract {contract.conid}: the closing quantity and cost could not be reconciled.')
            elif contract.expiry <= cutoff:
                notes.append(f'Contract {contract.conid}: broker resolution evidence is needed for the remaining '
                             f'balance on the contract expiring {contract.expiry:%d/%m/%Y}.')
            else:
                last_change = max(day for day, (q, c) in daily.items() if q or c)
                pools.append(PurchasedOptionPool(contract, last_change, quantity, cost))
    return tuple(pools), tuple(dict.fromkeys(notes))
