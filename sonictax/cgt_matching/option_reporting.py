"""Read-only adaptation of completed option audit schedules for SA108."""
from dataclasses import dataclass
from datetime import date
from decimal import Context, Decimal, localcontext
from typing import Tuple, Optional
from .reporting_precision import reconcile, REPORTING_TOLERANCE

from .models import SourceRef
from .option_audit import (OptionAuditException, OptionSourceAudit,
                           OptionTaxYearRow, OptionTaxYearSchedule)
from .sa108_reporting import (
    CAPITAL, NOT_OFFSHORE_FUND, OTHER_ASSETS, ReportingClassification,
    ReportingCompleteness, ReportingCompletenessIssue, ReportingDisposal,
    Sa108ReportingError, validate_calculation_year)


@dataclass(frozen=True)
class OptionReportingTrace:
    disposal_id: str
    rows: Tuple[OptionTaxYearRow, ...]
    bridge_quantity: Decimal = Decimal(0)
    bridge_gross_premium_gbp: Decimal = Decimal(0)
    bridge_grant_fee_gbp: Decimal = Decimal(0)
    bridge_net_premium_gbp: Decimal = Decimal(0)


@dataclass(frozen=True)
class OptionBridgeExclusion:
    category: str
    treatment: str
    tax_date: date
    quantity: Decimal
    source_refs: Tuple[SourceRef, ...]
    fx_audits: Tuple[OptionSourceAudit, ...]
    bridge_ids: Tuple[int, ...]
    evidence: str
    allocated_net_premium_gbp: Optional[Decimal] = None
    allocated_gross_premium_gbp: Optional[Decimal] = None
    allocated_grant_fee_gbp: Optional[Decimal] = None


@dataclass(frozen=True)
class OptionReportingResult:
    tax_year_start: int
    disposals: Tuple[ReportingDisposal, ...]
    bridge_exclusions: Tuple[OptionBridgeExclusion, ...]
    traces: Tuple[OptionReportingTrace, ...]
    completeness: ReportingCompleteness
    reconciliation_residuals: Tuple[Tuple[str, Decimal], ...] = ()


def _sum(values):
    with localcontext(Context(prec=200)):
        return sum(values, Decimal(0))


def _source_component(source):
    if not isinstance(source, SourceRef):
        raise Sa108ReportingError('Option identity requires a source reference')
    values = (source.canonical_id, source.version_id)
    if any(not isinstance(value, str) or not value for value in values):
        raise Sa108ReportingError('Option source identity is incomplete')
    return '|'.join(str(len(value)) + ':' + value for value in values)


def writer_option_instrument_id(opening_source):
    return 'option|written|' + _source_component(opening_source)


def purchased_option_instrument_id(event_source):
    return 'option|purchased|' + _source_component(event_source)


def _identity(instrument_id, tax_date):
    return instrument_id + '|day:' + tax_date.isoformat()


def _classification(instrument_id, tax_date, classifications):
    matches = [item for item in classifications
               if item.instrument_id == instrument_id and
               item.effective_from <= tax_date and
               (item.effective_to is None or tax_date <= item.effective_to)]
    if len(matches) != 1:
        raise Sa108ReportingError(
            'Option disposal requires exactly one effective reviewed classification')
    decision = matches[0]
    if (decision.tax_treatment != CAPITAL or
            decision.sa108_category != OTHER_ASSETS or
            decision.offshore_fund_status != NOT_OFFSHORE_FUND):
        raise Sa108ReportingError('Unsupported option reporting classification')
    return decision


def _amount(value, name, nonnegative=False, positive=False):
    if not isinstance(value, Decimal) or not value.is_finite():
        raise Sa108ReportingError(name + ' must be a finite Decimal')
    if (nonnegative and value < 0) or (positive and value <= 0):
        raise Sa108ReportingError(name + ' has an invalid sign')


def validate_option_source_audit(audit, expected_source):
    if (not isinstance(audit, OptionSourceAudit) or
            audit.source != expected_source or
            type(audit.event_date) is not date or
            not isinstance(audit.currency, str) or not audit.currency or
            any(not isinstance(value, Decimal) or not value.is_finite()
                for value in (audit.gross_cash, audit.fee, audit.net_cash,
                              audit.gbp_per_unit, audit.commission_rebate_gbp)) or
            audit.commission_rebate_gbp < 0 or
            bool(audit.commission_rebate_gbp) != bool(audit.commission_rebate_convention) or
            audit.gross_cash + audit.fee != audit.net_cash or
            type(audit.fx_rate_date) is not date or audit.gbp_per_unit <= 0 or
            not isinstance(audit.fx_source, str) or not audit.fx_source.strip() or
            audit.reviewed is not True):
        raise Sa108ReportingError('Invalid option source/fee/FX audit')


def _validate_row(row, schedule):
    if not isinstance(row, OptionTaxYearRow):
        raise Sa108ReportingError('Option schedule contains an invalid row')
    if row.category not in ('written', 'purchased'):
        raise Sa108ReportingError('Unsupported option row category')
    if not schedule.period_start <= row.tax_date <= schedule.period_end:
        raise Sa108ReportingError('Option row is outside its attributed tax year')
    _amount(row.quantity, 'Option quantity', positive=True)
    for value, name in ((row.proceeds_gbp, 'Option proceeds'),
                        (row.allowable_cost_gbp, 'Option allowable cost'),
                        (row.gain_gbp, 'Option gain')):
        _amount(value, name)
    if (not isinstance(row.source_refs, tuple) or not row.source_refs or
            len(set(row.source_refs)) != len(row.source_refs) or
            any(not isinstance(item, SourceRef) for item in row.source_refs) or
            not isinstance(row.fx_audits, tuple) or
            len(row.fx_audits) != len(row.source_refs)):
        raise Sa108ReportingError('Option row source provenance is incomplete')
    for source, audit in zip(row.source_refs, row.fx_audits):
        validate_option_source_audit(audit, source)
    if (not isinstance(row.matching_rules, tuple) or
            any(item not in ('same_day', 'thirty_day', 'section_104')
                for item in row.matching_rules)):
        raise Sa108ReportingError('Unsupported option matching rule')
    if (not isinstance(row.bridge_ids, tuple) or
            any(type(item) is not int or item <= 0 for item in row.bridge_ids) or
            len(set(row.bridge_ids)) != len(row.bridge_ids)):
        raise Sa108ReportingError('Invalid option bridge references')
    if row.purchased_disposal_source is not None and (
            not isinstance(row.purchased_disposal_source, SourceRef)
            or row.category != 'purchased' or row.bridge_ids
            or row.treatment not in ('closure', 'sale', 'expiry')):
        raise Sa108ReportingError('Invalid purchased-option daily disposal reference')


def option_audit_gbp(audit, component):
    source_amount = getattr(audit, component)
    with localcontext(Context(prec=200)):
        result = source_amount * audit.gbp_per_unit
        return result + (audit.commission_rebate_gbp if component in ("fee", "net_cash") else Decimal(0))


def writer_close_quantities(rows):
    parts = {}
    for row in rows:
        if row.category == 'written' and row.treatment == 'close_adjustment':
            parts.setdefault(row.source_refs[-1], []).append(row.quantity)
    return {source: _sum(quantities) for source, quantities in parts.items()}


def writer_close_fee_cost(row, resolution_quantities):
    audit = row.fx_audits[-1]
    with localcontext(Context(prec=200)):
        share = row.quantity / resolution_quantities[row.source_refs[-1]]
        fee = option_audit_gbp(audit, 'fee') * share
        # A legacy embedded credit is included in net close consideration.
        if audit.commission_rebate_gbp:
            return -fee
        return max(Decimal(0), -fee)


def _writer(schedule, classifications, residuals):
    grants, adjustments = {}, {}
    for row in schedule.rows:
        if row.category != 'written':
            continue
        if row.treatment == 'grant':
            if len(row.source_refs) != 1 or row.source_refs[0] in grants:
                raise Sa108ReportingError('Duplicate or malformed writer grant')
            grants[row.source_refs[0]] = row
        elif row.treatment in ('close_adjustment', 'expiry_adjustment',
                               'assignment_bridge_transfer'):
            if len(row.source_refs) != 2:
                raise Sa108ReportingError('Writer adjustment lacks opening/resolution sources')
            adjustments.setdefault(row.source_refs[0], []).append(row)
        else:
            raise Sa108ReportingError('Unsupported writer schedule treatment')
    if set(adjustments) - set(grants):
        raise Sa108ReportingError('Writer adjustment lacks its attributed grant')

    resolution_quantities = writer_close_quantities(
        row for rows in adjustments.values() for row in rows)

    facts, exclusions, traces = [], [], []
    for opening_source in sorted(grants):
        grant = grants[opening_source]
        rows = tuple(sorted(adjustments.get(opening_source, ()),
                            key=lambda item: (item.resolution_date,
                                              item.treatment, item.source_refs)))
        instrument_id = writer_option_instrument_id(opening_source)
        decision = _classification(instrument_id, grant.tax_date, classifications)
        grant_audit = grant.fx_audits[0]
        grant_gross = option_audit_gbp(grant_audit, 'gross_cash')
        grant_fee = -option_audit_gbp(grant_audit, 'fee')
        if (grant_gross < 0 or
                grant.allowable_cost_gbp != 0 or
                grant.proceeds_gbp != grant_gross - grant_fee):
            raise Sa108ReportingError('Writer grant audit does not reconcile')

        if any(row.fx_audits[0] != grant_audit for row in rows):
            raise Sa108ReportingError('Writer adjustment opening audit is inconsistent')
        resolved_quantity = _sum(row.quantity for row in rows)
        if resolved_quantity - grant.quantity > REPORTING_TOLERANCE:
            raise Sa108ReportingError('Writer adjustments exceed granted quantity')

        assignments = tuple(row for row in rows
                            if row.treatment == 'assignment_bridge_transfer')
        ordinary = tuple(row for row in rows
                         if row.treatment != 'assignment_bridge_transfer')
        bridge_quantity = _sum(row.quantity for row in assignments)
        if bridge_quantity - grant.quantity > REPORTING_TOLERANCE:
            raise Sa108ReportingError('Writer bridge quantities exceed granted quantity')
        gross_parts, fee_parts, transferred_parts = [], [], []
        for transfer in assignments:
            if (not transfer.bridge_ids or
                    transfer.proceeds_gbp != 0 or transfer.allowable_cost_gbp != 0 or
                    transfer.gain_gbp >= 0):
                raise Sa108ReportingError('Incomplete writer assignment bridge coverage')
            with localcontext(Context(prec=200)):
                fraction = transfer.quantity / grant.quantity
                gross_part = grant_gross * fraction
                fee_part = grant_fee * fraction
            net_part = -transfer.gain_gbp
            gross_parts.append(gross_part)
            fee_parts.append(fee_part)
            transferred_parts.append(net_part)
            exclusions.append(OptionBridgeExclusion(
                'written', transfer.treatment, transfer.tax_date,
                transfer.quantity, transfer.source_refs, transfer.fx_audits,
                transfer.bridge_ids, decision.evidence, net_part, gross_part, fee_part))
        bridge_gross, bridge_fee = _sum(gross_parts), _sum(fee_parts)
        bridge_net = _sum(transferred_parts)
        with localcontext(Context(prec=200)):
            reported_quantity = grant.quantity - bridge_quantity
            reported_gross = grant_gross - bridge_gross
            reported_grant_fee = grant_fee - bridge_fee
        if abs(reported_quantity) <= REPORTING_TOLERANCE:
            if ordinary:
                raise Sa108ReportingError('Fully assigned grant also has standalone resolutions')
            if grant.proceeds_gbp != bridge_net:
                residuals.append(('Approved full-bridge premium precision ' + instrument_id,
                                  grant.proceeds_gbp - bridge_net))
            continue

        close_cost_parts = []
        fee_parts = [reported_grant_fee]
        for row in ordinary:
            resolution_audit = row.fx_audits[-1]
            if row.treatment == 'close_adjustment':
                audit_gross = option_audit_gbp(resolution_audit, 'gross_cash')
                fee_cost = writer_close_fee_cost(row, resolution_quantities)
                net = row.proceeds_gbp
                with localcontext(Context(prec=200)):
                    close_cost = -net - fee_cost
                if (audit_gross > 0 or net > 0 or close_cost < 0 or
                        row.allowable_cost_gbp != 0 or row.gain_gbp != net):
                    raise Sa108ReportingError('Writer close-out audit does not reconcile')
                close_cost_parts.append(close_cost)
                fee_parts.append(fee_cost)
            elif (option_audit_gbp(resolution_audit, 'gross_cash') != 0 or
                  option_audit_gbp(resolution_audit, 'fee') != 0 or
                  option_audit_gbp(resolution_audit, 'net_cash') != 0 or
                  row.proceeds_gbp != 0 or row.allowable_cost_gbp != 0 or
                  row.gain_gbp != 0):
                raise Sa108ReportingError('Writer expiry adjustment must be zero')
        audited_close_cost = _sum(close_cost_parts)
        fees = _sum(fee_parts)
        expected_gain = _sum(row.gain_gbp for row in (grant,) + rows)
        with localcontext(Context(prec=200)):
            total_cost = reported_gross - expected_gain
            close_gross_cost = total_cost - fees
        if (audited_close_cost < 0 or close_gross_cost < 0):
            raise Sa108ReportingError('Canonical writer disposal does not reconcile')
        identity = _identity(instrument_id, grant.tax_date)
        source_refs = tuple(dict.fromkeys(
            source for row in (grant,) + rows for source in row.source_refs))
        facts.append(ReportingDisposal(
            identity, schedule.tax_year_start, grant.tax_date, 'written_option',
            instrument_id, 'grant', OTHER_ASSETS, identity, reported_quantity,
            reported_gross, fees, close_gross_cost, total_cost, expected_gain, (),
            source_refs, decision.evidence,
            fee_credit_gbp=max(Decimal(0), -reported_grant_fee, -fees)))
        traces.append(OptionReportingTrace(identity, (grant,) + rows,
            bridge_quantity, bridge_gross, bridge_fee, bridge_net))
    return facts, exclusions, traces


def _purchased(schedule, classifications, residuals):
    facts, exclusions, traces, event_sources, groups = [], [], [], set(), {}
    for row in sorted((item for item in schedule.rows
                       if item.category == 'purchased'),
                      key=lambda item: (item.tax_date, item.treatment,
                                        item.source_refs)):
        event_source = row.source_refs[-1]
        if event_source in event_sources:
            raise Sa108ReportingError('Duplicate purchased-option event source')
        event_sources.add(event_source)
        instrument_id = purchased_option_instrument_id(event_source)
        decision = _classification(instrument_id, row.tax_date, classifications)
        if row.treatment == 'exercise_bridge_transfer':
            if (not row.bridge_ids or row.proceeds_gbp != 0 or
                    row.allowable_cost_gbp != 0 or row.gain_gbp != 0):
                raise Sa108ReportingError('Incomplete purchased exercise bridge coverage')
            exclusions.append(OptionBridgeExclusion(
                'purchased', row.treatment, row.tax_date, row.quantity,
                row.source_refs, row.fx_audits, row.bridge_ids,
                decision.evidence))
            continue
        if row.treatment not in ('closure', 'sale', 'expiry') or row.bridge_ids:
            raise Sa108ReportingError('Unsupported purchased-option treatment')
        event_audit = row.fx_audits[-1]
        gross = option_audit_gbp(event_audit, 'gross_cash')
        fee = option_audit_gbp(event_audit, 'fee').copy_negate()
        net = option_audit_gbp(event_audit, 'net_cash')
        if gross < 0 or row.proceeds_gbp != net:
            raise Sa108ReportingError('Purchased-option proceeds audit does not reconcile')
        if row.treatment == 'expiry' and (gross != 0 or fee != 0):
            raise Sa108ReportingError('Purchased-option expiry must have zero proceeds')
        if not row.matching_rules:
            raise Sa108ReportingError('Purchased-option disposal lacks matching results')
        with localcontext(Context(prec=200)):
            total_cost = row.allowable_cost_gbp + fee
            reconcile(row.gain_gbp, gross - total_cost, 'Purchased-option disposal', residuals)
        day_source = row.purchased_disposal_source or event_source
        groups.setdefault((row.tax_date, day_source), []).append((row, gross, fee, decision.evidence))

    for (tax_date, day_source), items in groups.items():
        rows, proceeds, fees, evidence = zip(*items)
        disposal_sources = tuple(row.source_refs[-1] for row in rows)
        grouped = len(rows) > 1
        if (day_source != min(disposal_sources)
                or any(row.purchased_disposal_source != (day_source if grouped else None) for row in rows)):
            raise Sa108ReportingError('Purchased-option daily disposal does not identify its broker executions')
        instrument_id = purchased_option_instrument_id(day_source)
        identity = _identity(instrument_id, tax_date)
        refs = tuple(dict.fromkeys(ref for row in rows for ref in row.source_refs if ref != day_source))
        matches = (tuple(dict.fromkeys(rule for row in rows for rule in row.matching_rules))
                   if grouped else rows[0].matching_rules)
        acquisition_cost = _sum(row.allowable_cost_gbp for row in rows)
        total_fees = _sum(fees)
        gross_proceeds = _sum(proceeds)
        allowable_cost = _sum((acquisition_cost, total_fees))
        gain = rows[0].gain_gbp
        if grouped:
            with localcontext(Context(prec=200)):
                gain = gross_proceeds - allowable_cost
            reconcile(gain, _sum(row.gain_gbp for row in rows),
                      'Purchased-option daily gain and source fills', residuals)
        facts.append(ReportingDisposal(
            identity, schedule.tax_year_start, tax_date, 'purchased_option',
            instrument_id, 'same_day_disposal' if grouped else rows[0].treatment,
            OTHER_ASSETS, identity, _sum(row.quantity for row in rows),
            gross_proceeds, total_fees, acquisition_cost, allowable_cost,
            gain, (), refs + (day_source,),
            ' | '.join(dict.fromkeys(evidence)), matches,
            fee_credit_gbp=_sum(max(Decimal(0), fee.copy_negate()) for fee in fees)))
        traces.append(OptionReportingTrace(identity, rows))
    return facts, exclusions, traces


def adapt_option_schedule(schedule, classifications):
    """Canonicalise a completed schedule without recalculating its lifecycles."""
    if not isinstance(schedule, OptionTaxYearSchedule):
        raise Sa108ReportingError('Option adapter requires OptionTaxYearSchedule')
    year = schedule.tax_year_start
    validate_calculation_year(year)
    if (schedule.period_start != date(year, 4, 6) or
            schedule.period_end != date(year + 1, 4, 5) or
            not isinstance(schedule.rows, tuple) or
            not isinstance(schedule.exceptions, tuple) or
            not isinstance(classifications, tuple) or
            any(not isinstance(item, ReportingClassification)
                for item in classifications)):
        raise Sa108ReportingError('Invalid option reporting adapter inputs')
    if schedule.reconciled is not True:
        raise Sa108ReportingError('Option schedule is not reconciled')
    for row in schedule.rows:
        _validate_row(row, schedule)
    if any(not isinstance(item, OptionAuditException)
           for item in schedule.exceptions):
        raise Sa108ReportingError('Invalid option schedule exception')
    writer_total = _sum(row.gain_gbp for row in schedule.rows
                        if row.category == 'written')
    holder_total = _sum(row.gain_gbp for row in schedule.rows
                        if row.category == 'purchased')
    residuals = []
    reconcile(writer_total, schedule.writer_gain_gbp, 'Option schedule writer total', residuals)
    reconcile(holder_total, schedule.holder_gain_gbp, 'Option schedule holder total', residuals)
    with localcontext(Context(prec=200)):
        combined = writer_total + holder_total
    reconcile(combined, schedule.combined_gain_gbp, 'Option schedule combined total', residuals)

    writer = _writer(schedule, classifications, residuals)
    purchased = _purchased(schedule, classifications, residuals)
    facts = tuple(sorted(writer[0] + purchased[0],
                         key=lambda item: (item.tax_date, item.disposal_id)))
    identities = [item.disposal_id for item in facts]
    if len(identities) != len(set(identities)):
        raise Sa108ReportingError('Duplicate canonical option disposal identity')
    exclusions = tuple(sorted(writer[1] + purchased[1],
                              key=lambda item: (item.tax_date, item.category,
                                                item.treatment, item.source_refs)))
    traces = tuple(sorted(writer[2] + purchased[2],
                          key=lambda item: item.disposal_id))
    issues = tuple(ReportingCompletenessIssue(
        'option_' + item.scope, item.reason, item.source_refs,
        item.blocks_selected_year_completeness)
        for item in schedule.exceptions)
    blocking = any(item.blocks_return_reporting for item in issues)
    if schedule.complete_and_reportable == blocking:
        raise Sa108ReportingError('Option schedule completeness is inconsistent')
    completeness = ReportingCompleteness(
        not blocking, True, schedule.complete_and_reportable, issues)
    return OptionReportingResult(
        schedule.tax_year_start, facts, exclusions, traces, completeness, tuple(residuals))
