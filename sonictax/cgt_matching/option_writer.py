"""In-memory written-option lifecycle calculations.

The caller supplies exact, reviewed GBP net cash for exchange openings and
closures.  This module does not perform FX conversion, decide fee eligibility,
match purchased options, or produce annual reports.
"""
from dataclasses import dataclass
from datetime import date
from decimal import Context, Decimal, localcontext
from typing import Mapping, Optional, Tuple

from .models import FxRate, SourceRef
from .option_events import (OptionContractIdentity, OptionEvent,
                            OptionReconciliation)


class WriterLifecycleError(ValueError):
    """Writer inputs are incomplete, inconsistent or unsupported."""


@dataclass(frozen=True)
class WriterEventValue:
    """Caller-reviewed GBP net cash, after its separately reviewed fee policy."""
    source: SourceRef
    net_cash_gbp: Decimal
    provenance: str
    reviewed: bool
    source_currency: str = 'GBP'
    source_net_cash: Decimal = Decimal(0)
    fx_rate_date: Optional[date] = None
    gbp_per_unit: Decimal = Decimal(1)
    fx_method: str = 'reviewed_gbp'
    commission_rebate_gbp: Decimal = Decimal(0)


@dataclass(frozen=True)
class WriterSourceCash:
    source: SourceRef
    event_date: date
    currency: str
    net_cash: Decimal


@dataclass(frozen=True)
class WriterAssignmentAllocation:
    opening_source: SourceRef
    allocated_premium_gbp: Decimal


@dataclass(frozen=True)
class WriterAssignmentConsumption:
    event_source: SourceRef
    allocations: Tuple[WriterAssignmentAllocation, ...]
    provenance: str
    reviewed: bool


@dataclass(frozen=True)
class WriterRealisation:
    contract: OptionContractIdentity
    event_source: SourceRef
    opening_sources: Tuple[SourceRef, ...]
    event_date: date
    event_kind: str
    quantity: Decimal
    opening_premium_gbp: Decimal
    closing_net_cash_gbp: Decimal
    gain_gbp: Optional[Decimal]
    approved_bridge_ids: Tuple[int, ...] = ()
    grant_adjustments: Tuple['WriterGrantAdjustment', ...] = ()


@dataclass(frozen=True)
class WriterGrantAdjustment:
    opening_source: SourceRef
    grant_date: date
    resolution_source: SourceRef
    resolution_date: date
    event_kind: str
    quantity: Decimal
    opening_premium_gbp: Decimal
    closing_net_cash_gbp: Decimal
    gain_gbp: Optional[Decimal]


@dataclass(frozen=True)
class WriterOpeningBalance:
    contract: OptionContractIdentity
    source: SourceRef
    event_date: date
    original_quantity: Decimal
    remaining_quantity: Decimal
    original_premium_gbp: Decimal
    remaining_premium_gbp: Decimal
    value_provenance: str


@dataclass(frozen=True)
class WriterLifecycleException:
    source_refs: Tuple[SourceRef, ...]
    contract: Optional[OptionContractIdentity]
    reason: str
    blocks_writer_inventory: bool


@dataclass(frozen=True)
class WriterLifecycle:
    realisations: Tuple[WriterRealisation, ...]
    opening_balances: Tuple[WriterOpeningBalance, ...]
    exceptions: Tuple[WriterLifecycleException, ...]
    fx_method: str = 'reviewed_gbp'


ASSIGNMENT_PRECISION_TOLERANCE = Decimal('1e-60')


def _sum(values):
    with localcontext(Context(prec=200)):
        return sum(values, Decimal(0))


def build_writer_event_values(reconciliation, source_cash, fx_rates,
                              fx_method):
    """Convert exact source cash with one explicitly selected FX methodology."""
    if fx_method not in ('reviewed_trade_date', 'ibkr_trade_date',
                         'hmrc_monthly'):
        raise WriterLifecycleError('Unsupported writer FX methodology')
    if not isinstance(fx_rates, Mapping):
        raise WriterLifecycleError('Writer FX rates must be an explicit mapping')
    eligible = {event.source: event for event in reconciliation.events
                if event.position_kind == 'written' and
                event.event_kind in ('opening', 'closure')}
    values, seen = [], set()
    for item in source_cash:
        if (not isinstance(item, WriterSourceCash) or
                not isinstance(item.source, SourceRef) or item.source in seen or
                type(item.event_date) is not date or
                not isinstance(item.currency, str) or not item.currency or
                not isinstance(item.net_cash, Decimal) or
                not item.net_cash.is_finite()):
            raise WriterLifecycleError('Invalid or duplicate writer source cash')
        event = eligible.get(item.source)
        if event is None or event.event_date != item.event_date:
            raise WriterLifecycleError('Writer source cash is missing or stale')
        if item.currency == 'GBP':
            rate = FxRate('GBP', item.event_date, Decimal(1),
                          'GBP source amount', True)
        else:
            rate = fx_rates.get((item.currency, item.event_date))
            if (not isinstance(rate, FxRate) or rate.currency != item.currency or
                    rate.rate_date != item.event_date or rate.reviewed is not True or
                    not isinstance(rate.gbp_per_unit, Decimal) or
                    not rate.gbp_per_unit.is_finite() or rate.gbp_per_unit <= 0 or
                    not isinstance(rate.source, str) or not rate.source.strip()):
                raise WriterLifecycleError(
                    'Writer event needs an exact reviewed trade-date FX rate')
        with localcontext(Context(prec=200)):
            amount = item.net_cash * rate.gbp_per_unit
        values.append(WriterEventValue(
            item.source, amount, rate.source, True, item.currency,
            item.net_cash, rate.rate_date, rate.gbp_per_unit, fx_method))
        seen.add(item.source)
    if seen != set(eligible):
        raise WriterLifecycleError(
            'Writer source cash must cover every supported opening and closure')
    return tuple(values)


def _validate_values(values, events):
    by_source = {}
    methods = set()
    eligible = {event.source: event for event in events
                if event.position_kind == 'written' and
                event.event_kind in ('opening', 'closure')}
    for value in values:
        if (not isinstance(value, WriterEventValue) or
                not isinstance(value.source, SourceRef) or
                not isinstance(value.net_cash_gbp, Decimal) or
                not value.net_cash_gbp.is_finite() or
                not isinstance(value.commission_rebate_gbp, Decimal) or
                not value.commission_rebate_gbp.is_finite() or value.commission_rebate_gbp < 0 or
                not isinstance(value.provenance, str) or not value.provenance.strip() or
                value.reviewed is not True or value.source in by_source or
                value.fx_method not in ('reviewed_gbp', 'reviewed_trade_date',
                                        'ibkr_trade_date', 'hmrc_monthly')):
            raise WriterLifecycleError('Invalid or duplicate reviewed writer value')
        event = eligible.get(value.source)
        if event is None:
            raise WriterLifecycleError('Writer value refers to an unsupported event')
        if ((event.event_kind == 'opening' and value.net_cash_gbp <= 0) or
                (event.event_kind == 'closure' and value.net_cash_gbp > 0)):
            raise WriterLifecycleError('Writer net cash has an incompatible sign')
        if value.fx_method != 'reviewed_gbp':
            if (not isinstance(value.source_currency, str) or
                    not isinstance(value.source_net_cash, Decimal) or
                    not value.source_net_cash.is_finite() or
                    type(value.fx_rate_date) is not date or
                    value.fx_rate_date != event.event_date or
                    not isinstance(value.gbp_per_unit, Decimal) or
                    not value.gbp_per_unit.is_finite() or
                    value.gbp_per_unit <= 0):
                raise WriterLifecycleError('Writer FX audit is incomplete')
            with localcontext(Context(prec=200)):
                expected = value.source_net_cash * value.gbp_per_unit + value.commission_rebate_gbp
            if expected != value.net_cash_gbp:
                raise WriterLifecycleError('Writer GBP value disagrees with its FX audit')
        by_source[value.source] = value
        methods.add(value.fx_method)
    if len(methods) > 1:
        raise WriterLifecycleError('Writer values mix FX methodologies')
    return by_source, eligible, next(iter(methods), 'reviewed_gbp')


def _blocked_writer_keys(reconciliation, events_by_source):
    blocked, inherited, unknown = set(), [], False
    for exception in reconciliation.exceptions:
        keys = set()
        written = False
        for source in exception.source_refs:
            event = events_by_source.get(source)
            if event is not None:
                keys.add((event.contract.account_id, event.contract.conid))
                written = written or event.position_kind == 'written'
        if exception.contract is not None:
            keys.add((exception.contract.account_id, exception.contract.conid))
        if not keys:
            unknown = True
        blocks = written or exception.contract is not None or not keys
        if blocks:
            blocked.update(keys)
        inherited.append(WriterLifecycleException(
            exception.source_refs, exception.contract,
            'Stage 1 limitation: ' + exception.reason, blocks))
    return blocked, inherited, unknown


def _validate_assignment_consumptions(consumptions, events_by_source):
    by_source = {}
    for consumption in consumptions:
        if (not isinstance(consumption, WriterAssignmentConsumption) or
                not isinstance(consumption.event_source, SourceRef) or
                not isinstance(consumption.allocations, tuple) or
                not consumption.allocations or
                not isinstance(consumption.provenance, str) or
                not consumption.provenance.strip() or
                consumption.reviewed is not True or
                consumption.event_source in by_source):
            raise WriterLifecycleError('Invalid assignment consumption evidence')
        event = events_by_source.get(consumption.event_source)
        if (event is None or event.position_kind != 'written' or
                event.event_kind != 'assignment' or not event.approved_bridge_ids):
            raise WriterLifecycleError(
                'Assignment consumption does not identify a bridged written assignment')
        sources = set()
        for allocation in consumption.allocations:
            if (not isinstance(allocation, WriterAssignmentAllocation) or
                    not isinstance(allocation.opening_source, SourceRef) or
                    not isinstance(allocation.allocated_premium_gbp, Decimal) or
                    not allocation.allocated_premium_gbp.is_finite() or
                    allocation.allocated_premium_gbp <= 0 or
                    allocation.opening_source in sources):
                raise WriterLifecycleError('Invalid assignment premium allocation')
            sources.add(allocation.opening_source)
        by_source[consumption.event_source] = consumption
    return by_source


def calculate_writer_lifecycle(reconciliation, values,
                               assignment_consumptions=()):
    """Calculate written-option closures while retaining unresolved limitations.

    Opening premium is released pro rata across every remaining opening source
    for the exact reconciled contract. Assignment consumes inventory but has no
    standalone gain because its approved bridge already transfers the premium.
    """
    if not isinstance(reconciliation, OptionReconciliation):
        raise WriterLifecycleError('Writer lifecycle requires Stage 1 reconciliation')
    events_by_source = {event.source: event for event in reconciliation.events}
    if len(events_by_source) != len(reconciliation.events):
        raise WriterLifecycleError('Stage 1 events contain duplicate sources')
    value_by_source, eligible_values, fx_method = _validate_values(
        values, reconciliation.events)
    consumption_by_source = _validate_assignment_consumptions(
        assignment_consumptions, events_by_source)
    blocked_keys, exceptions, unknown_exception = _blocked_writer_keys(
        reconciliation, events_by_source)
    if unknown_exception:
        blocked_keys.update((event.contract.account_id, event.contract.conid)
                            for event in reconciliation.events
                            if event.position_kind == 'written')

    lots = {}
    exact_opened = {}
    exact_resolved = {}
    realisations = []
    processed_value_sources = set()
    processed_consumption_sources = set()
    for event in reconciliation.events:
        if event.position_kind != 'written':
            continue
        broker_key = event.contract.account_id, event.contract.conid
        if broker_key in blocked_keys:
            continue
        contract = event.reconciliation_contract or event.contract
        contract_lots = lots.setdefault(contract, [])
        if event.event_kind == 'opening':
            value = value_by_source.get(event.source)
            if value is None:
                raise WriterLifecycleError(
                    'Every supported writer opening needs reviewed GBP net cash')
            processed_value_sources.add(event.source)
            contract_lots.append({
                'event': event, 'value': value,
                'original_quantity': event.quantity,
                'remaining_quantity': event.quantity,
                'original_premium': value.net_cash_gbp,
                'remaining_premium': value.net_cash_gbp})
            exact_opened[contract] = exact_opened.get(contract, Decimal(0)) + event.quantity
            continue
        if event.event_kind not in ('closure', 'expiry', 'assignment'):
            raise WriterLifecycleError('Unsupported written-option lifecycle event')
        if event.event_kind == 'assignment' and not event.approved_bridge_ids:
            exceptions.append(WriterLifecycleException(
                (event.source,), event.contract,
                'Written assignment lacks an approved bridge', True))
            blocked_keys.add(broker_key)
            continue
        remaining = _sum(lot['remaining_quantity'] for lot in contract_lots)
        exact_remaining = (exact_opened.get(contract, Decimal(0)) -
                           exact_resolved.get(contract, Decimal(0)))
        if exact_remaining < event.quantity:
            exceptions.append(WriterLifecycleException(
                tuple(lot['event'].source for lot in contract_lots) + (event.source,),
                contract, 'Writer close exceeds supported opening inventory', True))
            blocked_keys.add(broker_key)
            continue
        consumption = None
        approved_allocations = None
        if event.event_kind == 'assignment':
            consumption = consumption_by_source.get(event.source)
            if consumption is None:
                raise WriterLifecycleError(
                    'Every assignment needs approved premium consumption evidence')
            approved_allocations = {
                item.opening_source: item.allocated_premium_gbp
                for item in consumption.allocations}
        with localcontext(Context(prec=200)):
            exhausts_position = event.quantity == exact_remaining
            ratio = (Decimal(1) if exhausts_position else
                     event.quantity / exact_remaining)
            allocations = []
            for lot in contract_lots:
                quantity = (lot['remaining_quantity'] if exhausts_position else
                            lot['remaining_quantity'] * ratio)
                if not quantity:
                    continue
                opening_source = lot['event'].source
                if approved_allocations is None:
                    premium = (lot['remaining_premium'] if exhausts_position else
                               lot['remaining_premium'] * ratio)
                    if exhausts_position:
                        lot['remaining_premium'] = Decimal(0)
                    else:
                        lot['remaining_premium'] -= premium
                else:
                    if opening_source not in approved_allocations:
                        raise WriterLifecycleError(
                            'Assignment opening sources differ from approved allocations')
                    premium = approved_allocations[opening_source]
                    if quantity == lot['remaining_quantity']:
                        lot['remaining_premium'] = Decimal(0)
                    elif premium > lot['remaining_premium']:
                        excess = premium - lot['remaining_premium']
                        if excess > ASSIGNMENT_PRECISION_TOLERANCE:
                            raise WriterLifecycleError(
                                'Partial assignment premium exceeds remaining opening premium')
                        lot['remaining_premium'] = Decimal(0)
                    else:
                        lot['remaining_premium'] -= premium
                if exhausts_position:
                    lot['remaining_quantity'] = Decimal(0)
                else:
                    lot['remaining_quantity'] -= quantity
                allocations.append((opening_source, quantity, premium))
            if (approved_allocations is not None and
                    set(approved_allocations) != {item[0] for item in allocations}):
                raise WriterLifecycleError(
                    'Assignment opening sources differ from approved allocations')
            released = _sum(item[2] for item in allocations)
        exact_resolved[contract] = (exact_resolved.get(contract, Decimal(0)) +
                                    event.quantity)
        closing_cash = Decimal(0)
        gain = None
        if event.event_kind == 'closure':
            value = value_by_source.get(event.source)
            if value is None:
                raise WriterLifecycleError(
                    'Every supported writer closure needs reviewed GBP net cash')
            processed_value_sources.add(event.source)
            closing_cash = value.net_cash_gbp
            gain = released + closing_cash
        elif event.event_kind == 'expiry':
            gain = released
        else:
            processed_consumption_sources.add(event.source)
        adjustments = []
        allocated_closing_cash = Decimal(0)
        for index, (opening_source, quantity, premium) in enumerate(allocations):
            if event.event_kind == 'closure':
                if index == len(allocations) - 1:
                    adjustment_cash = closing_cash - allocated_closing_cash
                else:
                    with localcontext(Context(prec=200)):
                        adjustment_cash = closing_cash * quantity / event.quantity
                    allocated_closing_cash += adjustment_cash
                adjustment_gain = premium + adjustment_cash
            elif event.event_kind == 'expiry':
                adjustment_cash = Decimal(0)
                adjustment_gain = premium
            else:
                adjustment_cash = Decimal(0)
                adjustment_gain = None
            opening_event = events_by_source[opening_source]
            adjustments.append(WriterGrantAdjustment(
                opening_source, opening_event.event_date, event.source,
                event.event_date, event.event_kind, quantity, premium,
                adjustment_cash, adjustment_gain))
        realisations.append(WriterRealisation(
            contract, event.source, tuple(item[0] for item in allocations),
            event.event_date, event.event_kind, event.quantity, released,
            closing_cash, gain, event.approved_bridge_ids, tuple(adjustments)))

    unconsumed = set(value_by_source) - processed_value_sources
    if unconsumed:
        # Values for Stage 1-blocked contracts are allowed so limitations remain
        # replayable. Any other unused value indicates inconsistent lifecycle input.
        allowed = {source for source in unconsumed
                   if ((events_by_source[source].contract.account_id,
                        events_by_source[source].contract.conid) in blocked_keys)}
        if unconsumed != allowed:
            raise WriterLifecycleError('Reviewed writer value was not consumed')
    if set(consumption_by_source) != processed_consumption_sources:
        allowed = {source for source in set(consumption_by_source) -
                   processed_consumption_sources
                   if ((events_by_source[source].contract.account_id,
                        events_by_source[source].contract.conid) in blocked_keys)}
        if set(consumption_by_source) - processed_consumption_sources != allowed:
            raise WriterLifecycleError('Assignment consumption evidence was not consumed')

    balances = []
    for contract in sorted(lots):
        for lot in lots[contract]:
            balances.append(WriterOpeningBalance(
                contract, lot['event'].source, lot['event'].event_date,
                lot['original_quantity'], lot['remaining_quantity'],
                lot['original_premium'], lot['remaining_premium'],
                lot['value'].provenance))
    return WriterLifecycle(tuple(realisations), tuple(balances), tuple(exceptions),
                           fx_method)
