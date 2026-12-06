"""Source-traceable tax-year audit schedule for standalone options."""
from dataclasses import dataclass
from datetime import date
from decimal import Context, Decimal, localcontext
from typing import Optional, Tuple

from .models import SourceRef
from .option_events import OptionReconciliation, _day
from .option_holder import (HolderEventValue, HolderLifecycle)
from .option_writer import (WriterEventValue, WriterLifecycle)


class OptionAuditError(ValueError):
    """Lifecycle results and audit evidence cannot be consolidated safely."""


@dataclass(frozen=True)
class OptionSourceAudit:
    source: SourceRef
    event_date: date
    currency: str
    gross_cash: Decimal
    fee: Decimal
    net_cash: Decimal
    fx_rate_date: date
    gbp_per_unit: Decimal
    fx_source: str
    reviewed: bool
    commission_rebate_gbp: Decimal = Decimal(0)
    commission_rebate_convention: str = ""


@dataclass(frozen=True)
class OptionTaxYearRow:
    category: str
    treatment: str
    tax_date: date
    grant_date: Optional[date]
    resolution_date: Optional[date]
    quantity: Decimal
    proceeds_gbp: Decimal
    allowable_cost_gbp: Decimal
    gain_gbp: Decimal
    source_refs: Tuple[SourceRef, ...]
    fx_audits: Tuple[OptionSourceAudit, ...]
    matching_rules: Tuple[str, ...] = ()
    bridge_ids: Tuple[int, ...] = ()
    purchased_disposal_source: Optional[SourceRef] = None


@dataclass(frozen=True)
class OptionAuditException:
    scope: str
    source_refs: Tuple[SourceRef, ...]
    reason: str
    blocks_selected_year_completeness: bool


@dataclass(frozen=True)
class OptionTaxYearSchedule:
    tax_year_start: int
    period_start: date
    period_end: date
    rows: Tuple[OptionTaxYearRow, ...]
    writer_gain_gbp: Decimal
    holder_gain_gbp: Decimal
    combined_gain_gbp: Decimal
    exceptions: Tuple[OptionAuditException, ...]
    reconciled: bool
    complete_and_reportable: bool
    status: str


def _sum(values):
    with localcontext(Context(prec=200)):
        return sum(values, Decimal(0))


def _period(tax_year_start):
    if not isinstance(tax_year_start, int) or tax_year_start < 1900:
        raise OptionAuditError('Invalid UK tax-year start')
    return date(tax_year_start, 4, 6), date(tax_year_start + 1, 4, 5)


def _validate_audits(audits, events_by_source):
    result = {}
    for audit in audits:
        if (not isinstance(audit, OptionSourceAudit) or
                not isinstance(audit.source, SourceRef) or
                audit.source in result or audit.source not in events_by_source or
                type(audit.event_date) is not date or
                audit.event_date != events_by_source[audit.source].event_date or
                not isinstance(audit.currency, str) or not audit.currency or
                any(not isinstance(value, Decimal) or not value.is_finite()
                    for value in (audit.gross_cash, audit.fee, audit.net_cash,
                                  audit.gbp_per_unit, audit.commission_rebate_gbp)) or
                audit.commission_rebate_gbp < 0 or
                bool(audit.commission_rebate_gbp) != bool(audit.commission_rebate_convention) or
                audit.gross_cash + audit.fee != audit.net_cash or
                type(audit.fx_rate_date) is not date or
                audit.fx_rate_date != audit.event_date or
                audit.gbp_per_unit <= 0 or
                not isinstance(audit.fx_source, str) or
                not audit.fx_source.strip() or audit.reviewed is not True):
            raise OptionAuditError('Invalid source cash/fee/FX audit')
        result[audit.source] = audit
    return result


def _validate_values(values, expected_type, position_kind, audits,
                     events_by_source):
    result = {}
    for value in values:
        if (not isinstance(value, expected_type) or value.source in result):
            raise OptionAuditError('Invalid or duplicate lifecycle value')
        event = events_by_source.get(value.source)
        audit = audits.get(value.source)
        if event is None or event.position_kind != position_kind or audit is None:
            raise OptionAuditError('Lifecycle value lacks matching source audit')
        with localcontext(Context(prec=200)):
            converted = audit.net_cash * audit.gbp_per_unit + audit.commission_rebate_gbp
        if converted != value.net_cash_gbp:
            raise OptionAuditError('Lifecycle value disagrees with source FX audit')
        result[value.source] = value
    return result


def _row_audits(source_refs, audits):
    result = []
    for source in source_refs:
        audit = audits.get(source)
        if audit is None:
            raise OptionAuditError('Schedule row lacks source cash/fee/FX audit')
        result.append(audit)
    return tuple(result)


def exception_affects_option_year(issue, events, period_end, source_records=()):
    """Retain later resolutions of earlier contracts, isolate wholly later ones.

    Missing source dates/keys remain blocking. This tests dependencies, not the
    date of the exception alone: a later writer closure can amend a grant year.
    """
    history = {e.source: ((e.contract.account_id, e.contract.conid), e.event_date)
               for e in events}
    for record in source_records:
        a = record.attributes
        if a.get('accountId') and a.get('conid'):
            try:
                history[record.source] = ((a['accountId'], a['conid']), _day(a.get('tradeDate'), 'tradeDate'))
            except ValueError:
                pass
    if not issue.source_refs or any(r not in history for r in issue.source_refs):
        return True
    keys = {history[r][0] for r in issue.source_refs}
    return any(key in keys and day <= period_end for key, day in history.values())


def build_option_tax_year_schedule(tax_year_start, reconciliation,
                                   writer_lifecycle, writer_values,
                                   holder_lifecycle, holder_values,
                                   source_audits, source_records=()):
    """Consolidate completed writer/holder lifecycles without double counting."""
    if (not isinstance(reconciliation, OptionReconciliation) or
            not isinstance(writer_lifecycle, WriterLifecycle) or
            not isinstance(holder_lifecycle, HolderLifecycle)):
        raise OptionAuditError('Stage 4 requires completed option lifecycles')
    period_start, period_end = _period(tax_year_start)
    events_by_source = {event.source: event for event in reconciliation.events}
    if len(events_by_source) != len(reconciliation.events):
        raise OptionAuditError('Stage 1 events contain duplicate sources')
    audits = _validate_audits(source_audits, events_by_source)
    writer_by_source = _validate_values(
        writer_values, WriterEventValue, 'written', audits, events_by_source)
    holder_by_source = _validate_values(
        holder_values, HolderEventValue, 'purchased', audits, events_by_source)

    rows = []
    supported_writer_openings = {
        balance.source for balance in writer_lifecycle.opening_balances}
    writer_openings = [event for event in reconciliation.events
                       if event.position_kind == 'written' and
                       event.event_kind == 'opening' and
                       event.source in supported_writer_openings and
                       period_start <= event.event_date <= period_end]
    for event in writer_openings:
        value = writer_by_source.get(event.source)
        if value is None:
            raise OptionAuditError('Writer grant lacks lifecycle value')
        refs = (event.source,)
        rows.append(OptionTaxYearRow(
            'written', 'grant', event.event_date, event.event_date, None,
            event.quantity, value.net_cash_gbp, Decimal(0), value.net_cash_gbp,
            refs, _row_audits(refs, audits)))

    seen_adjustments = set()
    for realisation in writer_lifecycle.realisations:
        for adjustment in realisation.grant_adjustments:
            if not period_start <= adjustment.grant_date <= period_end:
                continue
            key = (adjustment.opening_source, adjustment.resolution_source)
            if key in seen_adjustments:
                raise OptionAuditError('Duplicate writer grant adjustment')
            seen_adjustments.add(key)
            refs = (adjustment.opening_source, adjustment.resolution_source)
            if adjustment.event_kind == 'closure':
                treatment = 'close_adjustment'
                proceeds = adjustment.closing_net_cash_gbp
                gain = adjustment.closing_net_cash_gbp
            elif adjustment.event_kind == 'expiry':
                treatment = 'expiry_adjustment'
                proceeds = gain = Decimal(0)
            elif adjustment.event_kind == 'assignment':
                treatment = 'assignment_bridge_transfer'
                proceeds = Decimal(0)
                gain = -adjustment.opening_premium_gbp
            else:
                raise OptionAuditError('Unsupported writer audit adjustment')
            rows.append(OptionTaxYearRow(
                'written', treatment, adjustment.grant_date,
                adjustment.grant_date, adjustment.resolution_date,
                adjustment.quantity, proceeds, Decimal(0), gain, refs,
                _row_audits(refs, audits), (), realisation.approved_bridge_ids))

    holder_sources = set()
    pool_contracts = dict(holder_lifecycle.pool_contracts)
    daily_sources = {}
    for realisation in holder_lifecycle.realisations:
        if period_start <= realisation.event_date <= period_end:
            pool = pool_contracts.get(realisation.contract, realisation.contract)
            daily_sources.setdefault((pool, realisation.event_date), []).append(realisation.event_source)
    for realisation in holder_lifecycle.realisations:
        if not period_start <= realisation.event_date <= period_end:
            continue
        if realisation.event_source in holder_sources:
            raise OptionAuditError('Duplicate purchased-option realisation')
        holder_sources.add(realisation.event_source)
        opening_sources = tuple(source for match in realisation.matches
                                for source in match.opening_sources)
        refs = tuple(dict.fromkeys(opening_sources)) + (realisation.event_source,)
        pool = pool_contracts.get(realisation.contract, realisation.contract)
        day_sources = daily_sources[pool, realisation.event_date]
        rows.append(OptionTaxYearRow(
            'purchased', realisation.event_kind, realisation.event_date,
            None, realisation.event_date, realisation.quantity,
            realisation.proceeds_gbp, realisation.allowable_cost_gbp,
            realisation.gain_gbp, refs, _row_audits(refs, audits),
            tuple(match.rule for match in realisation.matches),
            purchased_disposal_source=min(day_sources) if len(day_sources) > 1 else None))
    for transfer in holder_lifecycle.exercise_transfers:
        if not period_start <= transfer.event_date <= period_end:
            continue
        if transfer.event_source in holder_sources:
            raise OptionAuditError('Exercise was also recognised as an option disposal')
        holder_sources.add(transfer.event_source)
        refs = tuple(item.opening_source for item in transfer.allocations) + (
            transfer.event_source,)
        rows.append(OptionTaxYearRow(
            'purchased', 'exercise_bridge_transfer', transfer.event_date,
            None, transfer.event_date, transfer.quantity, Decimal(0),
            Decimal(0), Decimal(0), refs, _row_audits(refs, audits), (),
            transfer.approved_bridge_ids))

    exceptions = []
    for scope, lifecycle_exceptions in (
            ('written', writer_lifecycle.exceptions),
            ('purchased', holder_lifecycle.exceptions)):
        for item in lifecycle_exceptions:
            exceptions.append(OptionAuditException(
                scope, item.source_refs, item.reason,
                bool((getattr(item, 'blocks_writer_inventory', False) or
                      getattr(item, 'blocks_holder_inventory', False)) and
                     exception_affects_option_year(item, reconciliation.events,
                                                   period_end, source_records))))
    writer_gain = _sum(row.gain_gbp for row in rows if row.category == 'written')
    holder_gain = _sum(row.gain_gbp for row in rows if row.category == 'purchased')
    combined = _sum((writer_gain, holder_gain))
    complete = not any(item.blocks_selected_year_completeness
                       for item in exceptions)
    status = ('reconciled_complete' if complete else
              'reconciled_with_blocking_history_exceptions')
    rows.sort(key=lambda row: (row.tax_date, row.category, row.treatment,
                               tuple((s.canonical_id, s.version_id)
                                     for s in row.source_refs)))
    return OptionTaxYearSchedule(
        tax_year_start, period_start, period_end, tuple(rows), writer_gain,
        holder_gain, combined, tuple(exceptions), True, complete, status)
