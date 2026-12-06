"""Exact SA108 aggregation of immutable standalone-option reporting facts."""
from dataclasses import dataclass
from datetime import date
from decimal import Context, Decimal, localcontext
from typing import Tuple

from .models import SourceRef
from .option_audit import OptionTaxYearRow
from .option_reporting import (
    OptionBridgeExclusion, OptionReportingResult, OptionReportingTrace,
    option_audit_gbp, validate_option_source_audit, writer_close_fee_cost,
    writer_close_quantities)
from .reporting_precision import reconcile, REPORTING_TOLERANCE
from .sa108_reporting import (
    OTHER_ASSETS, ReportingCompleteness, ReportingDisposal,
    Sa108ReportingError, sa108_policy)


@dataclass(frozen=True)
class StandaloneOptionSubtotal:
    tax_year_start: int
    category: str
    count_box: str
    proceeds_box: str
    allowable_costs_box: str
    gains_box: str
    losses_box: str
    disposal_count: int
    gross_proceeds_gbp: Decimal
    allowable_costs_gbp: Decimal
    gross_gains_gbp: Decimal
    gross_losses_gbp: Decimal
    net_gain_gbp: Decimal
    disposal_ids: Tuple[str, ...]
    source_refs: Tuple[SourceRef, ...]
    facts: Tuple[ReportingDisposal, ...]
    traces: Tuple[OptionReportingTrace, ...]
    bridge_exclusions: Tuple[OptionBridgeExclusion, ...]
    completeness: ReportingCompleteness
    complete_and_reportable: bool
    status: str
    reconciliation_residuals: Tuple[Tuple[str, Decimal], ...] = ()


def _sum(values):
    with localcontext(Context(prec=200)):
        return sum(values, Decimal(0))


def _valid_sources(sources, allow_empty=False):
    return (isinstance(sources, tuple) and
            (allow_empty or bool(sources)) and
            all(isinstance(item, SourceRef) for item in sources) and
            len(sources) == len(set(sources)))


def _validate_fact(fact, tax_year_start, residuals):
    if not isinstance(fact, ReportingDisposal):
        raise Sa108ReportingError('Option aggregation requires reporting facts')
    if fact.tax_year_start != tax_year_start:
        raise Sa108ReportingError('Option fact belongs to another tax year')
    if fact.asset_kind == 'written_option':
        if fact.treatment != 'grant':
            raise Sa108ReportingError('Unsupported written-option treatment')
    elif fact.asset_kind == 'purchased_option':
        if fact.treatment not in ('closure', 'sale', 'expiry', 'same_day_disposal'):
            raise Sa108ReportingError('Unsupported purchased-option treatment')
        if not fact.matching_rules:
            raise Sa108ReportingError('Purchased-option fact lacks matching evidence')
    else:
        raise Sa108ReportingError('Unsupported fact in option reporting result')
    if fact.category != OTHER_ASSETS:
        raise Sa108ReportingError('Unsupported option reporting category')
    if (not fact.disposal_id or fact.count_key != fact.disposal_id or
            not fact.instrument_id or not fact.classification_provenance):
        raise Sa108ReportingError('Option fact lacks reviewed canonical identity')
    if not _valid_sources(fact.source_refs):
        raise Sa108ReportingError('Option fact lacks unique source provenance')
    amounts = (fact.proceeds_gbp, fact.disposal_fees_gbp,
               fact.acquisition_cost_gbp, fact.allowable_costs_gbp,
               fact.gain_gbp)
    if any(not isinstance(value, Decimal) or not value.is_finite()
           for value in amounts):
        raise Sa108ReportingError('Option fact contains a non-exact amount')
    if (fact.proceeds_gbp < 0 or fact.acquisition_cost_gbp < 0 or
            not isinstance(fact.fee_credit_gbp, Decimal) or not fact.fee_credit_gbp.is_finite() or
            fact.fee_credit_gbp < 0 or
            (fact.fee_credit_gbp and fact.asset_kind not in ('written_option', 'purchased_option')) or
            fact.disposal_fees_gbp + fact.fee_credit_gbp < 0 or
            fact.allowable_costs_gbp + fact.fee_credit_gbp < 0):
        raise Sa108ReportingError('Option fact contains negative proceeds or costs')
    with localcontext(Context(prec=200)):
        reconciled_cost = (
            fact.disposal_fees_gbp + fact.acquisition_cost_gbp)
        reconciled_gain = fact.proceeds_gbp - fact.allowable_costs_gbp
    reconcile(fact.allowable_costs_gbp, reconciled_cost, 'Option fact allowable costs', residuals)
    reconcile(fact.gain_gbp, reconciled_gain, 'Option fact gain', residuals)
    residuals.extend(fact.reconciliation_residuals)


def _validate_trace_sources(trace, fact):
    if (not isinstance(trace, OptionReportingTrace) or
            trace.disposal_id != fact.disposal_id or
            not isinstance(trace.rows, tuple) or not trace.rows):
        raise Sa108ReportingError('Option fact lacks its reporting trace')
    trace_sources = []
    for row in trace.rows:
        if (not isinstance(row, OptionTaxYearRow) or
                row.tax_date != fact.tax_date or
                not isinstance(row.quantity, Decimal) or
                not row.quantity.is_finite() or row.quantity <= 0 or
                not _valid_sources(row.source_refs) or
                not isinstance(row.fx_audits, tuple) or
                len(row.fx_audits) != len(row.source_refs)):
            raise Sa108ReportingError('Option reporting trace is inconsistent')
        for source, audit in zip(row.source_refs, row.fx_audits):
            validate_option_source_audit(audit, source)
            trace_sources.append(source)
    if set(trace_sources) != set(fact.source_refs):
        raise Sa108ReportingError('Option trace source coverage is inconsistent')


def _validate_trace(trace, fact, resolution_quantities, residuals):
    first = trace.rows[0]
    if fact.asset_kind == 'written_option':
        assignments = tuple(row for row in trace.rows[1:]
                            if row.treatment == 'assignment_bridge_transfer')
        ordinary = tuple(row for row in trace.rows[1:]
                         if row.treatment != 'assignment_bridge_transfer')
        if (first.category != 'written' or first.treatment != 'grant' or
                first.grant_date != fact.tax_date or
                abs(first.quantity - fact.quantity - trace.bridge_quantity) > REPORTING_TOLERANCE or
                any(row.category != 'written' or
                    row.treatment not in ('grant', 'close_adjustment',
                                          'expiry_adjustment', 'assignment_bridge_transfer')
                    for row in trace.rows) or
                any(row.fx_audits[0] != first.fx_audits[0] for row in trace.rows[1:]) or
                _sum(row.quantity for row in ordinary) - fact.quantity > REPORTING_TOLERANCE):
            raise Sa108ReportingError('Written-option grant-year trace is inconsistent')
        for value in (trace.bridge_quantity, trace.bridge_gross_premium_gbp,
                      trace.bridge_grant_fee_gbp, trace.bridge_net_premium_gbp):
            if not isinstance(value, Decimal) or not value.is_finite():
                raise Sa108ReportingError('Invalid writer bridge split audit')
        if any(value < 0 for value in (trace.bridge_quantity, trace.bridge_gross_premium_gbp, trace.bridge_net_premium_gbp)):
            raise Sa108ReportingError('Negative writer bridge split audit')
        reconcile(trace.bridge_quantity, _sum(row.quantity for row in assignments),
                  'Writer trace bridge quantity', residuals)
        reconcile(trace.bridge_net_premium_gbp, -_sum(row.gain_gbp for row in assignments),
                  'Writer trace approved bridge premium', residuals)
        with localcontext(Context(prec=200)):
            opening_audit = first.fx_audits[0]
            gross = option_audit_gbp(opening_audit, 'gross_cash')
            fee = -option_audit_gbp(opening_audit, 'fee')
            expected_gross = gross * trace.bridge_quantity / first.quantity
            expected_fee = fee * trace.bridge_quantity / first.quantity
            standalone_gross = gross - trace.bridge_gross_premium_gbp
            standalone_opening_fee = fee - trace.bridge_grant_fee_gbp
            fee_parts = [standalone_opening_fee]
            fee_parts.extend(writer_close_fee_cost(row, resolution_quantities)
                             for row in ordinary if row.treatment == 'close_adjustment')
            fees = _sum(fee_parts)
            credit = max(Decimal(0), -standalone_opening_fee, -fees)
        reconcile(first.proceeds_gbp, option_audit_gbp(opening_audit, 'net_cash'),
                  'Writer source grant proceeds', residuals)
        reconcile(trace.bridge_gross_premium_gbp, expected_gross,
                  'Writer trace allocated bridge gross', residuals)
        reconcile(trace.bridge_grant_fee_gbp, expected_fee,
                  'Writer trace allocated opening fee', residuals)
        reconcile(fact.proceeds_gbp, standalone_gross, 'Writer trace standalone gross', residuals)
        reconcile(fact.disposal_fees_gbp, fees, 'Writer source fees', residuals)
        reconcile(fact.fee_credit_gbp, credit, 'Writer source fee credit', residuals)
        reconcile(_sum(row.gain_gbp for row in trace.rows), fact.gain_gbp,
                  'Written-option grant-year gain', residuals)
    else:
        rows = trace.rows
        sources = {row.source_refs[-1] for row in rows}
        day_source = min(sources)
        grouped = len(rows) > 1
        rules = (tuple(dict.fromkeys(rule for row in rows for rule in row.matching_rules))
                 if grouped else first.matching_rules)
        if (len(sources) != len(rows) or fact.source_refs[-1] != day_source
                or fact.treatment != ('same_day_disposal' if grouped else first.treatment)
                or fact.matching_rules != rules or any(
                    row.category != 'purchased' or row.bridge_ids
                    or row.treatment not in ('closure', 'sale', 'expiry')
                    or row.purchased_disposal_source != (day_source if grouped else None)
                    for row in rows)):
            raise Sa108ReportingError('Purchased-option matching trace is inconsistent')
        reconcile(_sum(row.quantity for row in rows), fact.quantity,
                  'Purchased trace disposal quantity', residuals)
        reconcile(_sum(row.gain_gbp for row in rows), fact.gain_gbp,
                  'Purchased trace disposal gain', residuals)
        reconcile(_sum(row.allowable_cost_gbp for row in rows), fact.acquisition_cost_gbp,
                  'Purchased trace acquisition cost', residuals)
        with localcontext(Context(prec=200)):
            audits = tuple(row.fx_audits[-1] for row in rows)
            fees = tuple(option_audit_gbp(audit, 'fee') for audit in audits)
            credit = _sum(max(Decimal(0), fee) for fee in fees)
            reconcile(fact.disposal_fees_gbp, -_sum(fees), 'Purchased source fees', residuals)
            reconcile(fact.proceeds_gbp, _sum(option_audit_gbp(audit, 'gross_cash') for audit in audits),
                      'Purchased source proceeds', residuals)
        reconcile(fact.fee_credit_gbp, credit, 'Purchased source fee credit', residuals)


def _validate_exclusion(exclusion, tax_year_start):
    if not isinstance(exclusion, OptionBridgeExclusion):
        raise Sa108ReportingError('Invalid option bridge exclusion')
    start, end = date(tax_year_start, 4, 6), date(tax_year_start + 1, 4, 5)
    expected = {'written': 'assignment_bridge_transfer',
                'purchased': 'exercise_bridge_transfer'}
    if (expected.get(exclusion.category) != exclusion.treatment or
            type(exclusion.tax_date) is not date or
            not start <= exclusion.tax_date <= end or
            not isinstance(exclusion.quantity, Decimal) or
            not exclusion.quantity.is_finite() or exclusion.quantity <= 0 or
            not _valid_sources(exclusion.source_refs) or
            not isinstance(exclusion.fx_audits, tuple) or
            len(exclusion.fx_audits) != len(exclusion.source_refs) or
            not isinstance(exclusion.bridge_ids, tuple) or
            not exclusion.bridge_ids or
            len(exclusion.bridge_ids) != len(set(exclusion.bridge_ids)) or
            any(type(item) is not int or item <= 0
                for item in exclusion.bridge_ids) or
            not isinstance(exclusion.evidence, str) or
            not exclusion.evidence.strip()):
        raise Sa108ReportingError('Incomplete option bridge exclusion evidence')
    for source, audit in zip(exclusion.source_refs, exclusion.fx_audits):
        validate_option_source_audit(audit, source)
    allocation = (exclusion.allocated_net_premium_gbp,
                  exclusion.allocated_gross_premium_gbp, exclusion.allocated_grant_fee_gbp)
    if any(value is not None for value in allocation):
        if (exclusion.category != 'written' or
                any(not isinstance(value, Decimal) or not value.is_finite()
                    for value in allocation) or allocation[0] <= 0 or allocation[1] < 0):
            raise Sa108ReportingError('Invalid allocated bridge premium audit')


def aggregate_standalone_options(result, *, policy=None):
    """Aggregate Stage 3A option facts without lifecycle recalculation."""
    if not isinstance(result, OptionReportingResult):
        raise Sa108ReportingError('Option aggregation requires adapter output')
    if (not isinstance(result.disposals, tuple) or
            not isinstance(result.traces, tuple) or
            not isinstance(result.bridge_exclusions, tuple) or
            not isinstance(result.completeness, ReportingCompleteness)):
        raise Sa108ReportingError('Invalid option reporting result')
    policy = sa108_policy(result.tax_year_start) if policy is None else policy
    if policy.tax_year_start != result.tax_year_start:
        raise Sa108ReportingError('Option reporting policy belongs to a different tax year')
    section = policy.section(OTHER_ASSETS)

    identities, count_keys = set(), set()
    residuals = list(result.reconciliation_residuals)
    for fact in result.disposals:
        _validate_fact(fact, result.tax_year_start, residuals)
        if fact.disposal_id in identities:
            raise Sa108ReportingError('Duplicate canonical option disposal identity')
        identities.add(fact.disposal_id)
        if fact.count_key in count_keys:
            raise Sa108ReportingError('Duplicate option count identity')
        count_keys.add(fact.count_key)

    traces_by_id = {}
    for trace in result.traces:
        if (not isinstance(trace, OptionReportingTrace) or
                trace.disposal_id in traces_by_id):
            raise Sa108ReportingError('Duplicate or invalid option reporting trace')
        traces_by_id[trace.disposal_id] = trace
    if set(traces_by_id) != identities:
        raise Sa108ReportingError('Option trace coverage does not match disposals')
    purchased_executions = set()
    for fact in result.disposals:
        trace = traces_by_id[fact.disposal_id]
        _validate_trace_sources(trace, fact)
        if fact.asset_kind == 'purchased_option':
            executions = {row.source_refs[-1] for row in trace.rows}
            if purchased_executions.intersection(executions):
                raise Sa108ReportingError('Purchased-option execution was reported more than once')
            purchased_executions.update(executions)
    resolution_quantities = writer_close_quantities(
        row for trace in result.traces for row in trace.rows)
    for fact in result.disposals:
        _validate_trace(traces_by_id[fact.disposal_id], fact, resolution_quantities, residuals)

    bridge_events, excluded_event_sources, exclusion_pairs = {}, set(), {}
    for exclusion in result.bridge_exclusions:
        _validate_exclusion(exclusion, result.tax_year_start)
        event_source = exclusion.source_refs[-1]
        pair = (exclusion.category, exclusion.source_refs[0], event_source)
        if pair in exclusion_pairs:
            raise Sa108ReportingError('Duplicate option/share bridge exclusion')
        exclusion_pairs[pair] = exclusion
        for bridge_id in exclusion.bridge_ids:
            previous = bridge_events.get(bridge_id)
            if previous is not None and previous != event_source:
                raise Sa108ReportingError('Duplicate option/share bridge exclusion')
            bridge_events[bridge_id] = event_source
        excluded_event_sources.add(event_source)
    for fact in result.disposals:
        trace = traces_by_id[fact.disposal_id]
        assignments = tuple(row for row in trace.rows if row.treatment == 'assignment_bridge_transfer')
        allowed = set()
        for row in assignments:
            exclusion = exclusion_pairs.get(('written', row.source_refs[0], row.source_refs[-1]))
            if (fact.asset_kind != 'written_option' or exclusion is None or
                    exclusion.quantity != row.quantity or exclusion.bridge_ids != row.bridge_ids or
                    exclusion.fx_audits != row.fx_audits or
                    exclusion.allocated_net_premium_gbp != -row.gain_gbp):
                raise Sa108ReportingError('Writer mixed bridge exclusion lacks exact approved trace')
            allowed.add(row.source_refs[-1])
        if set(fact.source_refs).intersection(excluded_event_sources) - allowed:
            raise Sa108ReportingError('Bridge-excluded option was also reported')
        if assignments:
            exclusions_for_trace = [exclusion_pairs['written', row.source_refs[0], row.source_refs[-1]]
                                    for row in assignments]
            reconcile(trace.bridge_gross_premium_gbp,
                _sum(item.allocated_gross_premium_gbp for item in exclusions_for_trace),
                'Writer mixed bridge gross coverage', residuals)
            reconcile(trace.bridge_grant_fee_gbp,
                _sum(item.allocated_grant_fee_gbp for item in exclusions_for_trace),
                'Writer mixed bridge fee coverage', residuals)

    facts = tuple(sorted(result.disposals,
                         key=lambda item: (item.tax_date, item.disposal_id)))
    traces = tuple(traces_by_id[fact.disposal_id] for fact in facts)
    exclusions = tuple(sorted(
        result.bridge_exclusions,
        key=lambda item: (item.tax_date, item.category, item.treatment,
                          item.source_refs, item.bridge_ids)))
    proceeds = _sum(fact.proceeds_gbp for fact in facts)
    costs = _sum(fact.allowable_costs_gbp for fact in facts)
    gains = _sum(fact.gain_gbp for fact in facts if fact.gain_gbp > 0)
    losses = _sum(fact.gain_gbp.copy_negate() for fact in facts if fact.gain_gbp < 0)
    net = _sum(fact.gain_gbp for fact in facts)
    with localcontext(Context(prec=200)):
        gain_reconciliation = gains - losses
        proceeds_reconciliation = proceeds - costs
    reconcile(net, gain_reconciliation, 'Standalone-option subtotal gains/losses', residuals)
    reconcile(net, proceeds_reconciliation, 'Standalone-option subtotal proceeds/costs', residuals)

    source_refs = tuple(sorted(
        {source for fact in facts for source in fact.source_refs} |
        {source for trace in traces for row in trace.rows
         for source in row.source_refs} |
        {source for exclusion in exclusions
         for source in exclusion.source_refs}))
    complete = result.completeness.return_reportable
    status = 'complete_and_reportable' if complete else 'blocked_subtotal'
    return StandaloneOptionSubtotal(
        result.tax_year_start, OTHER_ASSETS, section.count_box,
        section.proceeds_box, section.allowable_costs_box,
        section.gains_box, section.losses_box, len(facts), proceeds, costs,
        gains, losses, net, tuple(fact.disposal_id for fact in facts),
        source_refs, facts, traces, exclusions, result.completeness,
        complete, status, tuple(residuals))
