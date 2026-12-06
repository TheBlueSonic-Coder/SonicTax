# Copyright (C) 2026 TheBlueSonic-Coder
# SPDX-License-Identifier: GPL-3.0-only

"""Read-only option CSV presentation over existing snapshot facts and schedules."""
from dataclasses import asdict, replace
from decimal import Context, Decimal, localcontext

from cgt_matching.annual_runner import _csv, _refs, _option_rows, _apply_option_reporting_rows
from share_export import validate_snapshot, ShareCsvUnavailable


def option_computation_csv(directory, year, method, result, sources, kind):
    validate_snapshot(directory, year, method, result)
    if kind not in ('purchased', 'written'):
        raise ValueError('Select purchased or written options')
    category = getattr(result, kind + '_options')
    options = result.option_calculation
    if getattr(options, 'provisional', None) is not None:
        raise ShareCsvUnavailable('Option computations require annual statement and matching coverage.')
    if category.technical_error or category.result is None or options is None:
        raise ShareCsvUnavailable('This option category is unavailable. See Results & Review.')
    schedule = options.replay.schedule
    if (options.tax_year_start != year or schedule.tax_year_start != year
            or options.fx_method != method or options.database_sha256 != result.database_sha256):
        raise ShareCsvUnavailable('The option result does not match the current snapshot.')
    selected = tuple(r for r in schedule.rows if r.category == kind)
    if not selected:
        raise ShareCsvUnavailable('No {} option computation rows are available.'.format(kind))
    # A category-only view lets existing export helpers work independently of
    # missing facts in other categories. No replay or calculation is performed.
    view = replace(options.replay, schedule=replace(schedule, rows=selected,
        writer_gain_gbp=schedule.writer_gain_gbp if kind == 'written' else Decimal(0),
        holder_gain_gbp=schedule.holder_gain_gbp if kind == 'purchased' else Decimal(0)))
    # Use only the selected source versions retained by this replay.
    attrs = {int(ref.canonical_id): sources.get((int(ref.canonical_id), int(ref.version_id)), {}).get('attrs', {})
             for ref in options.replay.selected_sources}
    report = options.reporting
    facts, traces = {}, {}
    if report is not None:
        if report.tax_year_start != year:
            raise ShareCsvUnavailable('The option reporting facts belong to another tax year.')
        facts = {r.source_refs[0] if kind == 'written' else r.source_refs[-1]: r
                 for r in report.disposals if r.asset_kind == kind + '_option'}
        traces = {t.disposal_id: t for t in report.traces}
    notes = ['Available standalone {} options; not a final or complete HMRC computation'.format(kind)]
    notes.extend(q.message for q in category.requirements + category.qualifications)
    notes.extend(e.reason for e in schedule.exceptions if e.scope == kind)
    if report is not None:
        notes.extend(e.reason for e in report.completeness.issues)
    if report is None:
        notes.append('Canonical reporting facts unavailable; replay computation only. Unavailable gross premiums, separate fees or closing-cost breakdowns remain blank.')
    bridge_rows = [r for r in selected if r.bridge_ids]
    if bridge_rows:
        notes.append('Assignment/exercise bridge transfers are excluded from standalone gains; exclusion rows must not be added as disposals.')
    qualifications = ' | '.join(dict.fromkeys(notes))
    rows = []
    with localcontext(Context(prec=200)):
        writer, holder, unused = _option_rows(view, attrs)
        if report is not None:
            filtered = replace(report, disposals=tuple(facts.values()))
            writer, holder = _apply_option_reporting_rows(writer, holder, filtered)
        raw_rows = writer if kind == 'written' else holder
        realisations = {r.event_source: r for r in options.replay.holder_lifecycle.realisations}
        for raw in raw_rows:
            ref_text = raw['grant_source'] if kind == 'written' else raw['sources'].split(';')[-1]
            ref = next(r for r in options.replay.selected_sources if _refs((r,)) == ref_text)
            fact = facts.get(ref)
            trace = traces.get(fact.disposal_id) if fact is not None else None
            events = trace.rows if trace is not None else tuple(r for r in selected if
                (r.source_refs[0] == ref if kind == 'written' else
                 (r.purchased_disposal_source or r.source_refs[-1]) == ref))
            ordinary = tuple(r for r in events if not r.bridge_ids)
            row = dict(raw, row_type='standalone_computation', option_status=category.status)
            row['classification_provenance'] = fact.classification_provenance if fact is not None else None
            row['event_type'] = ';'.join(dict.fromkeys(r.treatment for r in ordinary))
            row['resolution_dates'] = ';'.join(sorted({str(r.resolution_date) for r in ordinary if r.resolution_date})) or None
            if kind == 'written':
                row['original_grant_contracts'] = raw['contracts']
                row['contracts'] = (fact.quantity if fact is not None else
                    raw['standalone_contracts'])
                row['grant_date'] = raw['disposal_date']
                row['standalone_grant_premium_gbp'] = raw['proceeds_gbp']
                row['closing_costs_excluding_fees_gbp'] = fact.acquisition_cost_gbp if fact is not None else None
                row['grant_adjustments'] = [
                    {key: value for key, value in asdict(r).items() if key != 'purchased_disposal_source'}
                    for r in ordinary]
            else:
                matches = [m for event in ordinary for m in realisations[event.source_refs[-1]].matches]
                if len(ordinary) == 1:
                    row['matching_allocations'] = [asdict(m) for m in matches]
                else:
                    row['broker_execution_audit'] = [asdict(event) for event in ordinary]
                    row['matching_allocations'] = [
                        dict(asdict(m), disposal_source=asdict(event.source_refs[-1]))
                        for event in ordinary for m in realisations[event.source_refs[-1]].matches]
                pool = [m for m in matches if m.rule in ('section104', 'section_104')]
                row['section_104_quantity'] = sum((m.quantity for m in pool), Decimal(0))
                row['section_104_cost_gbp'] = sum((m.cost_gbp for m in pool), Decimal(0))
            rows.append(row)
        for bridge in bridge_rows:
            exclusion = next((e for e in report.bridge_exclusions if e.source_refs == bridge.source_refs), None) if report else None
            transfer = next((t for t in options.replay.holder_lifecycle.exercise_transfers
                             if t.event_source == bridge.source_refs[-1]), None)
            rows.append(dict(row_type='bridge_exclusion', option_status=category.status,
                option_series=attrs.get(int(bridge.source_refs[0].canonical_id), {}).get('symbol'),
                grant_date=bridge.grant_date, resolution_dates=bridge.resolution_date,
                event_type=bridge.treatment, contracts=bridge.quantity, sources=_refs(bridge.source_refs),
                proceeds_gbp=None, total_cost_gbp=None, gain_loss_gbp=None,
                bridge_ids=bridge.bridge_ids,
                transferred_premium_or_cost_gbp=((exclusion.allocated_net_premium_gbp if exclusion is not None else -bridge.gain_gbp) if kind == 'written'
                    else transfer.transferred_cost_gbp if transfer is not None else None)))
        for row in rows:
            row.update(uk_tax_year='{}/{}'.format(year, str(year + 1)[-2:]), fx_method=method,
                       qualifications=qualifications,
                       database_sha256=getattr(result, 'option_replay_sha256', '') or result.database_sha256,
                       calculation_commission_rebate_audit=[asdict(a) for a in options.replay.commission_rebate_allocations])
        columns = list(dict.fromkeys(key for row in rows for key in row))
        payload = _csv([{key: row.get(key) for key in columns} for row in rows])
    validate_snapshot(directory, year, method, result)
    return payload
