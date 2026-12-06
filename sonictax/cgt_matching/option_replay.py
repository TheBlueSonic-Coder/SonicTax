"""Read-only assembly of the existing option tax-year schedule."""
import sqlite3
from dataclasses import dataclass, replace
from datetime import date
from decimal import Context, Decimal, InvalidOperation, getcontext, localcontext
from pathlib import Path
from typing import Mapping, Tuple

from .database import (_option_share_bridges, _revalue_option_share_bridges,
                       _select_versions, _verify_files)
from .models import FxRate, SourceRef
from .option_audit import OptionSourceAudit, OptionTaxYearSchedule, build_option_tax_year_schedule
from .option_events import OptionReconciliation, OptionSourceRecord, reconcile_option_events
from .option_holder import (HolderEventValue, HolderExerciseAllocation,
                            HolderExerciseConsumption, HolderLifecycle,
                            calculate_holder_lifecycle)
from .option_writer import (WriterAssignmentAllocation,
                            WriterAssignmentConsumption, WriterLifecycle,
                            WriterSourceCash, build_writer_event_values,
                            calculate_writer_lifecycle)
from .preparation import (decode_source_attributes, snapshot_path, MonthlyFxRate, reference_rates, _source_date,
                          reviewed_monthly_fx_rate, _source_snapshot_for)


class OptionReplayError(ValueError):
    """Replay inputs cannot be assembled without inference."""


@dataclass(frozen=True)
class OptionReplayResult:
    selected_sources: Tuple[SourceRef, ...]
    reconciliation: OptionReconciliation
    writer_lifecycle: WriterLifecycle
    holder_lifecycle: HolderLifecycle
    source_audits: Tuple[OptionSourceAudit, ...]
    schedule: OptionTaxYearSchedule
    commission_rebate_allocations: tuple = ()
    commission_rebate_exceptions: tuple = ()


def _day(value):
    if not isinstance(value, str) or not value:
        raise OptionReplayError('Option source date is missing')
    try:
        return _source_date(value, '%d-%b-%y', '%Y%m%d')
    except ValueError:
        pass
    raise OptionReplayError('Option source date is invalid')


def _decimal(value, name):
    if not isinstance(value, str) or not value or value != value.strip():
        raise OptionReplayError(name + ' is missing')
    try:
        result = Decimal(value)
    except InvalidOperation:
        raise OptionReplayError(name + ' is invalid')
    if not result.is_finite():
        raise OptionReplayError(name + ' is invalid')
    return result


def _option_sources(connection, selected, cutoff, *, excluded_keys=()):
    records, attributes = [], {}
    kinds = dict(connection.execute('SELECT id,kind FROM broker_transactions'))
    for transaction_id in sorted(selected):
        version_id, payload, unused_action_id = selected[transaction_id]
        try:
            item = decode_source_attributes(payload)
        except (TypeError, ValueError):
            raise OptionReplayError('Selected option source is invalid JSON')
        if kinds.get(transaction_id) != 'trade' or item.get('assetCategory') != 'OPT':
            continue
        if (item.get('accountId'), item.get('conid')) in excluded_keys:
            continue
        event_date = _day(item.get('tradeDate'))
        if event_date > cutoff:
            continue
        source = SourceRef(str(transaction_id), str(version_id))
        records.append(OptionSourceRecord(source, item))
        attributes[source] = item
    return tuple(records), attributes


def _bridge_inputs(bridge_audits, included_sources, events):
    bridge_ids, allocations = {}, {}
    for bridge in bridge_audits:
        if bridge.assignment_source not in included_sources:
            continue
        if bridge.bridge_id in {value for values in bridge_ids.values()
                                for value in values}:
            raise OptionReplayError('Approved bridge is duplicated')
        bridge_ids.setdefault(bridge.assignment_source, []).append(bridge.bridge_id)
        target = allocations.setdefault(bridge.assignment_source, {})
        for item in bridge.premium_allocations:
            if item.source not in included_sources or item.source in target:
                raise OptionReplayError(
                    'Approved bridge allocation is missing or duplicated')
            amount = item.gbp_adjustment.copy_abs()
            if amount <= 0:
                raise OptionReplayError('Approved bridge allocation must be positive')
            target[item.source] = amount
    events_by_source = {item.source: item for item in events}
    writer, holder = [], []
    for event_source in sorted(allocations):
        event = events_by_source.get(event_source)
        if event is None:
            raise OptionReplayError('Approved bridge event is outside replay events')
        provenance = 'Approved database bridge IDs ' + ','.join(
            str(item) for item in bridge_ids[event_source])
        items = tuple(sorted(allocations[event_source].items()))
        if event.event_kind == 'assignment' and event.position_kind == 'written':
            writer.append(WriterAssignmentConsumption(
                event_source, tuple(WriterAssignmentAllocation(*item)
                                    for item in items), provenance, True))
        elif event.event_kind == 'exercise' and event.position_kind == 'purchased':
            holder.append(HolderExerciseConsumption(
                event_source, tuple(HolderExerciseAllocation(*item)
                                    for item in items), provenance, True))
        else:
            raise OptionReplayError('Approved bridge has unsupported option event')
    return ({source: tuple(values) for source, values in bridge_ids.items()},
            tuple(writer), tuple(holder))


def _cash_inputs(reconciliation, attributes, monthly, fx_method, daily_rates,
                 monthly_representation='reviewed_gbp_per_unit', rebate_allocations=()):
    from .preparation import rebate_totals, REBATE_CONVENTION
    credits = rebate_totals(rebate_allocations)
    writer_cash, holder_values, audits, rates = [], [], [], {}
    for event in reconciliation.events:
        item = attributes[event.source]
        currency = item.get('currency')
        if not isinstance(currency, str) or not currency:
            raise OptionReplayError('Option source currency is missing')
        fee_currency = item.get('ibCommissionCurrency') or currency
        if fee_currency != currency:
            raise OptionReplayError('Option cash and commission currencies differ')
        net = _decimal(item.get('netCash', '0'), 'Option net cash')
        fee = _decimal(item.get('ibCommission', '0'), 'Option commission')
        if currency == 'GBP':
            rate = FxRate('GBP', event.event_date, Decimal(1),
                          'GBP immutable source cash', True)
        elif fx_method == 'hmrc_monthly':
            supplied = monthly.get((currency, event.event_date.strftime('%Y-%m')))
            if not isinstance(supplied, MonthlyFxRate) or supplied.currency != currency:
                raise OptionReplayError('Option source lacks reviewed monthly FX for {} {}'.format(
                    currency, event.event_date.strftime('%Y-%m')))
            try:
                rate = reviewed_monthly_fx_rate(supplied, event.event_date, monthly_representation)
            except ValueError as exc:
                raise OptionReplayError(str(exc))
        else:
            rate = daily_rates.get((currency, event.event_date))
            if not isinstance(rate, FxRate):
                raise OptionReplayError(
                    'Option source lacks IBKR transaction-date FX')
        key = currency, event.event_date
        old = rates.get(key)
        if old is not None and old != rate:
            raise OptionReplayError('Conflicting monthly FX rates for one date')
        rates[key] = rate
        audits.append(OptionSourceAudit(
            event.source, event.event_date, currency, net - fee, fee, net,
            rate.rate_date, rate.gbp_per_unit, rate.source, True,
            credits.get(event.source, Decimal(0)),
            REBATE_CONVENTION if event.source in credits else ""))
        if event.event_kind not in ('opening', 'closure'):
            continue
        if event.position_kind == 'written':
            writer_cash.append(WriterSourceCash(
                event.source, event.event_date, currency, net))
        else:
            with localcontext(Context(prec=200)):
                gbp = net * rate.gbp_per_unit + credits.get(event.source, Decimal(0))
            holder_values.append(HolderEventValue(
                event.source, gbp, rate.source, True))
    writer_values = build_writer_event_values(
        reconciliation, tuple(writer_cash), rates, fx_method)
    with localcontext(Context(prec=200)):
        writer_values = tuple(replace(v, net_cash_gbp=v.net_cash_gbp + credits.get(v.source, Decimal(0)),
            commission_rebate_gbp=credits.get(v.source, Decimal(0)),
            provenance=v.provenance + ('; ' + REBATE_CONVENTION if v.source in credits else '')) for v in writer_values)
    return writer_values, tuple(holder_values), tuple(audits)


def _build_option_lifecycles(records, attributes, reviews, bridges, monthly, fx_method,
                             daily_rates, monthly_representation, rebate_allocations,
                             account_assignments=None, excluded_keys=()):
    preliminary = reconcile_option_events(records, {}, reviews)
    bridge_ids, writer_consumptions, holder_consumptions = _bridge_inputs(
        bridges, set(attributes), preliminary.events)
    reconciliation = reconcile_option_events(records, bridge_ids, reviews)
    writer_values, holder_values, audits = _cash_inputs(
        reconciliation, attributes, monthly, fx_method, daily_rates,
        monthly_representation, rebate_allocations)
    writer = calculate_writer_lifecycle(reconciliation, writer_values, writer_consumptions)
    holder = calculate_holder_lifecycle(reconciliation, holder_values, holder_consumptions,
        account_assignments=account_assignments, excluded_broker_keys=excluded_keys)
    return reconciliation, writer, holder, writer_values, holder_values, audits


def _lifecycle_key(sources, attributes, reviews, bridges, monthly, fx_method,
                   daily_rates, monthly_representation, rebate_allocations,
                   account_assignments=None, excluded_keys=()):
    # The pinned database binds source references to exact attributes. Two
    # cutoffs may cover the same events and yield the same valued bridges and
    # rebates. Include exact Decimal representations, including trailing zeros.
    rates = tuple(sorted(daily_rates.items()))
    if fx_method == 'hmrc_monthly':
        months = {(a['currency'], _day(a['tradeDate']).strftime('%Y-%m'))
                  for a in attributes.values() if a.get('currency') not in (None, '', 'GBP')}
        rates = tuple((key, monthly.get(key)) for key in sorted(months))
    context = getcontext()
    arithmetic = (context.prec, context.rounding, context.Emin, context.Emax,
                  context.capitals, context.clamp, tuple(context.traps.items()))
    tax_scope = None if account_assignments is None else tuple(sorted(account_assignments.items()))
    return (sources, fx_method, monthly_representation, arithmetic, tax_scope,
            tuple(sorted(excluded_keys)),
            repr((reviews, bridges, rates, rebate_allocations)))


def replay_option_tax_year(database_path, tax_year_start, evidence_cutoff,
                           version_selections, reviewed_monthly_rates,
                           identity_reviews=None, fx_method='hmrc_monthly',
                           bridge_audits=None, *, monthly_representation='reviewed_gbp_per_unit',
                           apply_commission_rebates=False, excluded_keys=(),
                           account_assignments=None):
    """Rebuild one in-memory schedule from immutable data and reviewed inputs."""
    if type(apply_commission_rebates) is not bool:
        raise OptionReplayError('Commission rebate convention flag must be boolean')
    if not isinstance(tax_year_start, int) or tax_year_start < 1900:
        raise OptionReplayError('Tax-year start is invalid')
    if type(evidence_cutoff) is not date:
        raise OptionReplayError('Evidence cutoff must be an explicit date')
    if not isinstance(version_selections, Mapping):
        raise OptionReplayError('Version selections must be a mapping')
    if not isinstance(reviewed_monthly_rates, Mapping):
        raise OptionReplayError('Reviewed monthly rates must be a mapping')
    if account_assignments is not None and not isinstance(account_assignments, Mapping):
        raise OptionReplayError('Reviewed option account assignments must be a mapping')
    if fx_method not in ('hmrc_monthly', 'ibkr_trade_date'):
        raise OptionReplayError('Option FX method is unsupported')
    reviews = () if identity_reviews is None else tuple(identity_reviews)
    uri = snapshot_path(Path(database_path).resolve()).as_uri() + '?mode=ro'
    connection = sqlite3.connect(uri, uri=True)
    try:
        connection.execute('PRAGMA query_only=ON')
        selected, unused_decisions = _select_versions(
            connection, version_selections)
        records, attributes = _option_sources(
            connection, selected, evidence_cutoff, excluded_keys=excluded_keys)
        stored_bridges = _option_share_bridges(connection, selected)[2]
        if fx_method == 'ibkr_trade_date' or apply_commission_rebates:
            accounts = {row[0] for row in connection.execute(
                'SELECT broker_account_id FROM accounts')}
            unused_periods, parsed_files, statement_hashes = _verify_files(
                connection, accounts)
        rebate_allocations, rebate_exceptions = (), ()
        if apply_commission_rebates:
            from .preparation import commission_rebates
            rebate_allocations, rebate_exceptions, unused = commission_rebates(
                connection, selected, parsed_files, end=evidence_cutoff)
            all_attributes = {tid: decode_source_attributes(row[1]) for tid,row in selected.items()}
        snapshot = _source_snapshot_for(connection, pinned_only=True)
    finally:
        connection.close()
    if excluded_keys:
        # Keep the full rebate allocation population, while valuing only
        # bridges whose option events participate in this replay.
        stored_bridges = tuple(bridge for bridge in stored_bridges if bridge.assignment_source in attributes)
        if bridge_audits is not None:
            bridge_audits = tuple(bridge for bridge in bridge_audits if bridge.assignment_source in attributes)
    daily_rates = {}
    if fx_method == 'ibkr_trade_date':
        try:
            daily_rates = reference_rates(
                parsed_files, statement_hashes, fx_method,
                reviewed_monthly_rates, attributes.values(), include_trade_fx=True)
        except (ValueError, KeyError, TypeError, InvalidOperation) as exc:
            raise OptionReplayError(
                'Invalid option FX reference data: ' + str(exc))
        if bridge_audits is None:
            bridge_audits = _revalue_option_share_bridges(
                stored_bridges, daily_rates)
    elif bridge_audits is None:
        bridge_audits = stored_bridges
    else:
        bridge_audits = tuple(bridge_audits)
    if apply_commission_rebates:
        from .preparation import rebate_bridges
        bridge_audits = rebate_bridges(bridge_audits, rebate_allocations, all_attributes)
    sources = tuple(item.source for item in records)
    inputs = (records, attributes, reviews, bridge_audits, reviewed_monthly_rates,
              fx_method, daily_rates, monthly_representation, rebate_allocations,
              account_assignments, excluded_keys)
    if snapshot is None:
        lifecycle = _build_option_lifecycles(*inputs)
    else:
        key = _lifecycle_key(sources, *inputs[1:])
        cache = snapshot['option_lifecycles']
        if key not in cache:
            lifecycle = _build_option_lifecycles(*inputs)
            # Keep a small number of complete histories even for long imports.
            if len(cache) >= 4:
                del cache[next(iter(cache))]
            cache[key] = lifecycle
        else:
            lifecycle = cache[key]
    reconciliation, writer, holder, writer_values, holder_values, audits = lifecycle
    schedule = build_option_tax_year_schedule(
        tax_year_start, reconciliation, writer, writer_values, holder,
        holder_values, audits, records)
    return OptionReplayResult(
        sources, reconciliation, writer, holder,
        audits, schedule, rebate_allocations, rebate_exceptions)
