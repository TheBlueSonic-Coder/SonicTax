"""Unified local annual calculation and deterministic audit/export pack."""
import argparse
import csv
import hashlib
import io
import json
import sqlite3
import sys
from dataclasses import asdict, replace
from datetime import date
from decimal import Context, Decimal, localcontext
from pathlib import Path

from .preparation import decode_source_attributes
from .annual_inputs import load_annual_inputs, pack
from .runner import RunnerError, _hash, _json, load_reviewed_inputs, run_calculation
from .database import _readonly_connection, _select_versions, _option_share_bridges
from .option_replay import replay_option_tax_year
from .classification_inputs import (ClassificationSourceEvidence,
    load_reviewed_classifications, merge_classification_issues)
from .share_reporting import share_instrument_id, adapt_share_disposals
from .option_classification_inputs import (load_reviewed_option_classifications,
    option_classification_source_evidence, canonical_option_identity_sha256)
from .option_reporting import adapt_option_schedule, option_audit_gbp
from .share_aggregation import aggregate_listed_shares, aggregate_unlisted_shares
from .option_aggregation import aggregate_standalone_options
from .annual_reporting import aggregate_annual_sa108
from .annual_return_policy import capital_policy_mismatch, resolve_return_policy
from .annual_policy_data import verify_bundled_resource
from cgt_db.cash_ledger import read_cash_ledger
from cgt_db.income_fx import convert_income_events, read_ibkr_cash_rates, cash_fx_date_reviews
from cgt_db.income_reconciliation import reconcile_distribution_withholding
from cgt_db.ftcr_review import build_ftcr_review_schedule
from cgt_db.interest import calculate_interest
from cgt_db.interest_classification import load_reviewed_interest_classifications
from cgt_db.cash_completeness import build_cash_completeness_manifest
from cgt_db.annual_income import aggregate_annual_investment_income
from cgt_db.income_reporting import IncomeReportingDecision
from cgt_db.personal_inputs import load_reviewed_personal_inputs, personal_income_view
from cgt_db.annual_liability import load_liability_inputs, calculate_liability, load_claim_approval
from cgt_db.tax_policy import historical_liability_policy, liability_policy
from cgt_db.tax_policy_store import ResolvedLiability


ZERO = Decimal(0)


def _sum(values):
    with localcontext(Context(prec=200)):
        return sum(values, ZERO)


def _selected(path, versions):
    connection = _readonly_connection(path)
    try:
        selected, unused = _select_versions(connection, versions)
        identities = {row[0]: tuple(row[1:]) for row in connection.execute(
            'SELECT t.id,a.broker,a.broker_account_id,t.kind,t.identity_namespace,t.broker_id,t.leg_key '
            'FROM broker_transactions t JOIN accounts a ON a.id=t.account_id')}
        bridges = _option_share_bridges(connection, selected)[2]
        attrs = {key: decode_source_attributes(value[1]) for key, value in selected.items()}
        return selected, identities, bridges, attrs
    finally:
        connection.close()


def verify_snapshot_overlap(share_path, option_path, versions):
    """Require preserved canonical identities, selected evidence and approvals."""
    left = _selected(share_path, versions)
    right = _selected(option_path, versions)
    if not set(left[0]) <= set(right[0]):
        raise RunnerError('Option evidence snapshot is missing reviewed historical sources')
    for key in left[0]:
        if left[0][key] != right[0][key] or left[1][key] != right[1][key]:
            raise RunnerError('Evidence snapshots disagree at source ' + str(key))
    newer = {item.bridge_id: item for item in right[2]}
    if any(newer.get(item.bridge_id) != item for item in left[2]):
        raise RunnerError('Evidence snapshots disagree on approved bridge allocations')
    return left, right


def _refs(values):
    return ';'.join(item.canonical_id + ':' + item.version_id for item in values)


def _totals(rows):
    gains = [row['gain_loss_gbp'] for row in rows]
    return {'disposal_count': len(rows),
        'gross_proceeds_gbp': None if any(row['proceeds_gbp'] is None for row in rows)
            else _sum(row['proceeds_gbp'] for row in rows),
        'allowable_costs_gbp': None if any(row['total_cost_gbp'] is None for row in rows)
            else _sum(row['total_cost_gbp'] for row in rows),
        'gross_gains_gbp': _sum(value for value in gains if value > 0),
        'gross_losses_gbp': -_sum(value for value in gains if value < 0),
        'net_gain_gbp': _sum(gains)}


def _matching(matches, quantity_name, cost_name):
    result = {}
    for rule in ('same_day', 'thirty_day', 'section_104'):
        items = [item for item in matches if item.rule == rule]
        result[rule + '_quantity'] = _sum(getattr(item, quantity_name) for item in items)
        result[rule + '_cost_gbp'] = _sum(getattr(item, cost_name) for item in items)
    return result


def _share_rows(calculation):
    rows = []
    for item in calculation.disposals:
        rows.append(dict(disposal_date=item.trade_date, asset=item.key.company_id,
            instrument_id=share_instrument_id(item.key), quantity=item.quantity,
            proceeds_gbp=item.gross_proceeds, disposal_fees_gbp=item.disposal_fees,
            total_cost_gbp=item.allowable_cost + item.disposal_fees,
            gain_loss_gbp=item.gain, sources=_refs(item.source_refs),
            **_matching(item.matches, 'quantity', 'cost')))
    return rows


def _option_rows(replay, attributes):
    """Present calculated cash and costs; this assigns no SA108 classification."""
    schedule = replay.schedule
    writer, holder, bridges = [], [], []
    full_bridge_residuals = []
    grants = [row for row in schedule.rows
              if row.category == 'written' and row.treatment == 'grant']
    for grant in grants:
        opening = grant.source_refs[0]
        adjustments = [row for row in schedule.rows
            if row.category == 'written' and len(row.source_refs) == 2
            and row.source_refs[0] == opening]
        assignments = [row for row in adjustments if row.bridge_ids]
        bridges.extend(assignments)
        if (assignments and len(assignments) == len(adjustments) and
                abs(_sum(row.quantity for row in assignments) - grant.quantity) <= Decimal('1e-150')):
            # Full assignments are not standalone disposals. Their schedule
            # residual can retain the existing 70-digit bridge projection;
            # validate that boundary exactly, then account for the excluded
            # rows only in reconciliation, never in exported monetary values.
            transferred = _sum(row.gain_gbp for row in assignments)
            with localcontext(Context(prec=70)):
                if +grant.gain_gbp != -transferred:
                    raise RunnerError('Fully assigned option premium disagrees with its bridge projection')
            full_bridge_residuals.append(_sum(
                row.gain_gbp for row in [grant] + assignments))
            continue
        audit = grant.fx_audits[0]
        gross = audit.gross_cash * audit.gbp_per_unit
        gain = _sum(row.gain_gbp for row in [grant] + adjustments)
        refs = tuple(dict.fromkeys(ref for row in [grant] + adjustments
                                   for ref in row.source_refs))
        remaining = grant.quantity - _sum(row.quantity for row in adjustments)
        # Repeating proportional allocations may leave a 200-digit residual.
        if abs(remaining) < Decimal('1e-150'):
            remaining = ZERO
        # Mirror option_reporting._writer's gross-premium apportionment without
        # requiring reviewed SA108 classifications merely to export cash facts.
        # Assigned premiums stay in the share bridge, never in standalone proceeds.
        with localcontext(Context(prec=200)):
            assigned_gross = _sum(
                gross * (row.quantity / grant.quantity) for row in assignments)
            standalone_gross = gross - assigned_gross
            standalone_contracts = grant.quantity - _sum(row.quantity for row in assignments)
            standalone_cost = standalone_gross - gain
        writer.append(dict(disposal_date=grant.tax_date,
            option_series=attributes[int(opening.canonical_id)].get('symbol', ''),
            grant_source=_refs((opening,)), contracts=grant.quantity,
            standalone_contracts=standalone_contracts,
            proceeds_gbp=standalone_gross,
            total_cost_gbp=standalone_cost,
            gain_loss_gbp=gain, unresolved_contracts=remaining,
            gross_cost_status='calculated',
            original_grant_gross_premium_gbp=gross,
            bridge_transfer_net_gbp=-_sum(row.gain_gbp for row in assignments),
            resolution_dates=';'.join(sorted({str(row.resolution_date) for row in adjustments})),
            sources=_refs(refs)))
    holder_real = {item.event_source: item for item in replay.holder_lifecycle.realisations}
    holder_groups = {}
    for row in schedule.rows:
        if row.category != 'purchased':
            continue
        if row.bridge_ids:
            bridges.append(row)
            continue
        source = row.purchased_disposal_source or row.source_refs[-1]
        holder_groups.setdefault((row.tax_date, source), []).append(row)
    has_grouped_disposals = any(len(rows) > 1 for rows in holder_groups.values())
    for (tax_date, source), rows in holder_groups.items():
        executions = tuple(row.source_refs[-1] for row in rows)
        audits = tuple(row.fx_audits[-1] for row in rows)
        matches = tuple(match for ref in executions for match in holder_real[ref].matches)
        refs = tuple(dict.fromkeys(ref for row in rows for ref in row.source_refs if ref != source))
        fees = _sum(option_audit_gbp(audit, 'fee').copy_negate() for audit in audits)
        entry = dict(disposal_date=tax_date,
            option_series=attributes[int(source.canonical_id)].get('symbol', ''),
            contracts=_sum(row.quantity for row in rows),
            event='same_day_disposal' if len(rows) > 1 else rows[0].treatment,
            proceeds_gbp=_sum(option_audit_gbp(audit, 'gross_cash') for audit in audits),
            disposal_fees_gbp=fees, total_cost_gbp=_sum((fees, *(row.allowable_cost_gbp for row in rows))),
            gain_loss_gbp=_sum(row.gain_gbp for row in rows), sources=_refs(refs + (source,)),
            **_matching(matches, 'quantity', 'cost_gbp'))
        if has_grouped_disposals:
            entry['disposal_executions'] = _refs(executions) if len(rows) > 1 else ''
        holder.append(entry)
    with localcontext(Context(prec=250)):
        writer_delta = (_sum((_totals(writer)['net_gain_gbp'], *full_bridge_residuals))
                        - schedule.writer_gain_gbp)
        holder_delta = _totals(holder)['net_gain_gbp'] - schedule.holder_gain_gbp
    if (abs(writer_delta) > Decimal('1e-150') or
            abs(holder_delta) > Decimal('1e-150')):
        raise RunnerError('Exported option totals disagree with the existing tax-year schedule: '
            'writer delta {}; holder delta {}'.format(writer_delta, holder_delta))
    return writer, holder, bridges


def _share_evidence(calculation, attributes):
    return tuple(ClassificationSourceEvidence(share_instrument_id(item.key),
        item.key.company_id, attributes[int(ref.canonical_id)]['conid'],
        attributes[int(ref.canonical_id)].get('isin', ''), item.trade_date, ref)
        for item in calculation.disposals for ref in item.source_refs)


def _issue(scope, reason, sources=(), blocking=True):
    return dict(scope=scope, reason=reason, sources=_refs(sources), blocking=blocking)


def _adapt_approved_options(schedule, inputs, writer_rows):
    """Adapt the complete approved population, including audited bridge splits."""
    return adapt_option_schedule(schedule, inputs.classifications), 'adapted', None


def _apply_option_reporting_rows(writer_rows, holder_rows, report):
    facts = {item.source_refs[0]: item for item in report.disposals if item.asset_kind == 'written_option'}
    traces = {item.disposal_id: item for item in report.traces}
    writer = []
    for row in writer_rows:
        fact = next((item for source, item in facts.items() if _refs((source,)) == row['grant_source']), None)
        if fact is None:
            raise RunnerError('Calculated standalone writer row lacks its reporting fact')
        trace = traces[fact.disposal_id]
        row = dict(row, proceeds_gbp=fact.proceeds_gbp, total_cost_gbp=fact.allowable_costs_gbp,
            disposal_fees_gbp=fact.disposal_fees_gbp, fee_credit_gbp=fact.fee_credit_gbp,
            standalone_contracts=fact.quantity, bridge_contracts=trace.bridge_quantity,
            gross_cost_status='calculated', gain_loss_gbp=fact.gain_gbp)
        writer.append(row)
    if len(writer) != len(facts):
        raise RunnerError('Writer export population differs from complete reporting facts')
    holders = {item.source_refs[-1]: item for item in report.disposals if item.asset_kind == 'purchased_option'}
    holder = []
    for row in holder_rows:
        source = row['sources'].split(';')[-1]
        fact = next((item for ref, item in holders.items() if _refs((ref,)) == source), None)
        if fact is None:
            raise RunnerError('Purchased export lacks its reporting fact')
        holder.append(dict(row, proceeds_gbp=fact.proceeds_gbp, total_cost_gbp=fact.allowable_costs_gbp,
            disposal_fees_gbp=fact.disposal_fees_gbp, fee_credit_gbp=fact.fee_credit_gbp,
            gain_loss_gbp=fact.gain_gbp))
    if len(holder) != len(holders):
        raise RunnerError('Purchased export population differs from complete reporting facts')
    return writer, holder


def run_annual(inputs, tax_year, fx_method='ibkr_trade_date', allow_partial_history=False):
    code_hashes = _code_hashes()
    paths, decisions, hashes = load_annual_inputs(inputs, tax_year)
    if 'ftcr_claim_approval' in paths and 'liability_inputs' not in paths:
        raise RunnerError('FTCR approval requires reviewed liability inputs')
    personal = load_reviewed_personal_inputs(paths['personal_inputs'], tax_year) if 'personal_inputs' in paths else None
    reporting = resolve_return_policy(tax_year)
    liability_rates = liability_policy(tax_year) if 'liability_inputs' in paths else None
    if mismatch := capital_policy_mismatch(liability_rates, reporting):
        raise RunnerError(mismatch)
    if 'ftcr_claim_approval' in paths and liability_rates != historical_liability_policy(tax_year, 1):
        raise RunnerError('This historical FTCR approval requires the original reviewed liability policy. '
                          'Recalculate with the revised policy and reconfirm the claim through Export.')
    capital_mapping = reporting.capital
    request = load_reviewed_inputs(paths['share_inputs'], paths['share_database'])
    if request.disposals_through != date(tax_year + 1, 4, 5):
        raise RunnerError('Reviewed share cutoff belongs to another year')
    left, right = verify_snapshot_overlap(paths['share_database'], paths['option_database'],
                                         request.version_selections)
    with localcontext(Context(prec=200)):
        share_summary, shares = run_calculation(paths['share_database'], paths['share_inputs'],
            tax_year, fx_method, allow_partial_history)
        options = replay_option_tax_year(paths['option_database'], tax_year,
            decisions['option_evidence_cutoff'], request.version_selections,
            request.monthly_fx_rates, decisions['option_identity_reviews'], fx_method,
            account_assignments=request.account_assignments)
        # Compare every shared bridge amount to the same independently revalued
        # immutable allocations used by replay; do not restrict later history.
        from .database import _revalue_option_share_bridges, _verify_files
        from .preparation import reference_rates
        if fx_method == 'ibkr_trade_date':
            connection = _readonly_connection(paths['option_database'])
            try:
                accounts = {row[0] for row in connection.execute('SELECT broker_account_id FROM accounts')}
                unused, parsed, statement_hashes = _verify_files(connection, accounts)
            finally:
                connection.close()
            rates = reference_rates(parsed, statement_hashes, fx_method, {}, right[3].values())
            bridge_values = _revalue_option_share_bridges(right[2], rates)
        else:
            bridge_values = right[2]
        by_bridge = {item.bridge_id: item for item in bridge_values}
        for item in shares.database_result.option_share_bridge_adjustments:
            if by_bridge.get(item.bridge_id) != item:
                raise RunnerError('Share and option bridge FX values disagree')
        ledger = read_cash_ledger(paths['share_database'], request.account_assignments,
                                  request.version_selections)
        wanted = decisions['income_sources']
        if len(set(wanted)) != len(wanted):
            raise RunnerError('Duplicate reviewed income source')
        events = tuple(event for event in ledger.events if event.source in set(wanted))
        if {event.source for event in events} != set(wanted):
            raise RunnerError('Reviewed income source is absent from selected evidence')
        required_cash = tuple(event for event in ledger.events if event.source in
            set(wanted) | {item.source for item in decisions['interest_decisions']})
        date_reviews = decisions['cash_fx_date_reviews'] if fx_method == 'ibkr_trade_date' else ()
        review_map = cash_fx_date_reviews(events, date_reviews)
        daily_rates = read_ibkr_cash_rates(paths['share_database'], required_cash, date_reviews) if fx_method == 'ibkr_trade_date' else None
        missing_income = tuple(event for event in events if fx_method == 'ibkr_trade_date'
            and event.currency != 'GBP' and (event.currency, review_map[event.source].rate_date
                if event.source in review_map else event.event_date) not in daily_rates)
        available_events = tuple(event for event in events if event not in missing_income)
        conversions = convert_income_events(available_events, decisions['income_monthly_rates'],
            decisions['income_rate_reason'] if fx_method == 'hmrc_monthly' else
            'IBKR daily ConversionRate on original cash event date; correction dates retained',
            fx_method, daily_rates, tuple(review for review in date_reviews
                if review.source in {event.source for event in available_events}))
        start, end = date(tax_year, 4, 6), date(tax_year + 1, 4, 5)
        cutoff = decisions['option_evidence_cutoff']
        if any(event.event_date > cutoff for event in events):
            raise RunnerError('Income correction evidence exceeds the declared cutoff')
        reconciliations, ftcr = (), ()
        if not missing_income:
            reconciliations = reconcile_distribution_withholding(ledger, conversions, start, end,
                decisions['issuer_evidence'], decisions['uk_income_decisions'], decisions['withholding_adjustments'])
            ftcr = build_ftcr_review_schedule(reconciliations, decisions['ftcr_eligibility'],
                decisions['treaty_limits'], {item.source: item.rate_provenance for item in conversions})
        interest = calculate_interest(ledger, tax_year, cutoff, decisions['income_monthly_rates'],
            decisions['interest_decisions'], fx_method, daily_rates)
        interest_reviews = load_reviewed_interest_classifications(paths['interest_classifications'], interest, ledger)
        raw_ftcr = ftcr
        # The FTCR engine's excluded-item label is a status, not a country name.
        # Reuse the name already explicitly reviewed for the same country code.
        names = {}
        for item in interest_reviews:
            names.setdefault(item.country_code, set()).add(item.country_name)
        ftcr = tuple(replace(item, country_name=next(iter(names[item.country_code])))
            if item.status == 'excluded' and item.country_name == 'Excluded non-foreign item'
            and len(names.get(item.country_code, ())) == 1 else item for item in ftcr)
        cash = build_cash_completeness_manifest(ledger, tax_year, cutoff, decisions['cash_decisions'])
        income = None
        if not missing_income:
            income = aggregate_annual_investment_income(tax_year, cutoff, conversions,
                decisions['income_decisions'], reconciliations, ftcr, interest, cash, interest_reviews)
        share_rows = _share_rows(shares)
        writer_rows, holder_rows, bridge_rows = _option_rows(options, right[3])
        issues = [_issue('share_history_or_fee', reason) for reason in share_summary['unresolved_exceptions']]
        issues.extend(_issue('option_' + item.scope, item.reason, item.source_refs,
            item.blocks_selected_year_completeness) for item in options.schedule.exceptions)
        if income is not None:
            issues.extend(_issue('income_' + item.scope, item.reason, item.sources, item.blocking)
                          for item in income.issues)
            if not income.ftcr_claim_resolved:
                issues.append(_issue('ftcr_claim', 'Final FTCR claim is unapproved'))
            if income.hs263_schedule is None:
                issues.append(_issue('ftcr_uk_cap',
                    'No UK tax-cap schedule supplied for this FX methodology; historical monthly-FX HS263 results are not reused'))
        else:
            issues.extend(_issue('income_missing_daily_fx',
                'Missing IBKR daily {} to GBP rate on {}; dividend, withholding and FTCR totals unavailable'.format(
                    event.currency, event.event_date), (event.source,)) for event in missing_income)
            issues.extend(_issue('income_cash_tax_treatment', item.reason, (item.source,))
                          for item in cash.facts if item.status == 'unresolved')
            issues.extend(_issue('interest_reporting', item.qualification, (item.source,))
                          for item in interest_reviews if not item.reporting_mapping_complete)
            issues.append(_issue('ftcr_claim', 'FTCR UK cap unavailable and final claim unapproved'))
        issues.extend(_issue('reviewed_limitation', reason) for reason in decisions['limitations'])
        share_classes = ()
        class_inputs = None
        if 'share_classifications' in paths:
            evidence = _share_evidence(shares, left[3])
            class_inputs = load_reviewed_classifications(paths['share_classifications'], evidence,
                tuple(sorted({item.instrument_id for item in evidence})))
            share_classes = class_inputs.classifications
            issues.extend(_issue(item.scope, item.reason, item.source_refs,
                item.blocks_return_reporting) for item in class_inputs.issues)
        share_report = adapt_share_disposals(shares, share_classes)
        if class_inputs is not None:
            share_report = merge_classification_issues(share_report, class_inputs.issues)
        # Preserve engine rows, but keep reviewed income gains outside CGT totals.
        oig_ids = {(item.instrument_id, item.tax_date, _refs(item.source_refs)) for item in share_report.exclusions
                   if item.tax_treatment == 'offshore_income_gain'}
        oig_rows = [row for row in share_rows if (row['instrument_id'], row['disposal_date'], row['sources']) in oig_ids]
        share_rows = [row for row in share_rows if (row['instrument_id'], row['disposal_date'], row['sources']) not in oig_ids]
        issues.extend(_issue(item.scope, item.reason, item.source_refs,
            item.blocks_return_reporting) for item in share_report.completeness.issues)
        option_report = None
        option_inputs = None
        option_reporting_status = 'missing_classifications'
        if 'option_classifications' in paths:
            evidence = option_classification_source_evidence(options)
            digest = canonical_option_identity_sha256(tuple(item.instrument_id for item in evidence))
            option_inputs = load_reviewed_option_classifications(paths['option_classifications'], options, digest)
            option_report, option_reporting_status, dependency = _adapt_approved_options(
                options.schedule, option_inputs, writer_rows)
            if dependency is not None:
                issues.append(dependency)
            if option_report is not None:
                writer_rows, holder_rows = _apply_option_reporting_rows(writer_rows, holder_rows, option_report)
        else:
            issues.append(_issue('option_classification',
                'No reviewed option reporting classifications supplied for this year',
                tuple(dict.fromkeys(ref for row in options.schedule.rows for ref in row.source_refs))))
        issues.extend(_issue('writer_mixed_assignment_reporting',
            'Mixed/partial assignment gross proceeds and costs remain unavailable without approved reporting inputs',
            tuple(row.source_refs[0] for row in options.schedule.rows
                  if row.treatment == 'grant' and _refs(row.source_refs) == item['grant_source']))
            for item in writer_rows if item['gross_cost_status'] != 'calculated')
        annual = None
        if option_report is not None:
            annual = aggregate_annual_sa108(aggregate_listed_shares(share_report, policy=capital_mapping),
                aggregate_unlisted_shares(share_report, policy=capital_mapping),
                aggregate_standalone_options(option_report, policy=capital_mapping), policy=capital_mapping)
        issues.append(_issue('tax_liability',
            'Pack contains investment calculations; final tax liability, loss claims and full return completeness are not calculated'))
        totals = {'shares_and_securities': _totals(share_rows),
                  'written_options': _totals(writer_rows), 'purchased_options': _totals(holder_rows),
                  'combined_calculation': _totals(share_rows + writer_rows + holder_rows)}
        for name, authoritative in (('written_options', options.schedule.writer_gain_gbp),
                                    ('purchased_options', options.schedule.holder_gain_gbp)):
            totals[name]['export_sum_residual_gbp'] = totals[name]['net_gain_gbp'] - authoritative
            totals[name]['net_gain_gbp'] = authoritative
        totals['combined_calculation']['net_gain_gbp'] = _sum(
            totals[name]['net_gain_gbp'] for name in
            ('shares_and_securities', 'written_options', 'purchased_options'))
    # A complete pack can be produced with open decisions, but never labelled final.
    issues = sorted({json.dumps(item, sort_keys=True): item for item in issues}.values(),
                    key=lambda item: (item['scope'], item['sources'], item['reason']))
    summary = dict(format_version=1, tax_year_start=tax_year, fx_method=fx_method,
        income_fx_method=fx_method, status='blocked' if any(item['blocking'] for item in issues) else 'calculated',
        final_tax_figures=False, calculation_totals=totals,
        option_evidence_cutoff=decisions['option_evidence_cutoff'],
        share_history_start=share_summary['history_start'],
        share_complete_through=share_summary['complete_through'],
        option_source_count=len(options.selected_sources),
        option_schedule_rows=len(options.schedule.rows),
        option_schedule_status=options.schedule.status,
        income={name: getattr(income, name) if income is not None else None for name in (
            'uk_taxable_dividends_gbp', 'foreign_taxable_dividends_gbp', 'pid_gross_gbp',
            'pid_tax_gbp', 'ordinary_interest_gbp', 'securities_lending_interest_gbp',
            'taxable_interest_gbp', 'net_foreign_withholding_gbp', 'treaty_limited_candidate_gbp',
            'hs263_permitted_credit_gbp', 'ftcr_claim_status', 'ftcr_claimed_amount_gbp',
            'cash_event_count', 'cash_excluded_count', 'cash_unresolved_count')},
        issues=issues)
    summary['income'].update(ordinary_interest_gbp=interest.ordinary_interest_gbp,
        securities_lending_interest_gbp=interest.securities_lending_interest_gbp,
        taxable_interest_gbp=interest.taxable_interest_gbp,
        cash_event_count=len(cash.facts), cash_excluded_count=cash.excluded_count,
        cash_unresolved_count=cash.unresolved_count,
        ftcr_claim_status='unapproved',
        distribution_totals_status='unavailable_missing_daily_fx' if missing_income else 'calculated',
        missing_daily_fx_sources=_refs(event.source for event in missing_income))
    summary['personal_inputs_status'] = 'applied' if personal is not None else 'not_supplied'
    summary['offshore_income_gains'] = dict(_totals(oig_rows),
        treatment='Income gains excluded from CGT; separate from dividends and interest')
    summary['option_classifications'] = dict(
        status='complete_approved' if option_inputs is not None else 'not_supplied',
        approved_identity_count=len(option_inputs.records) if option_inputs is not None else 0,
        canonical_identity_sha256=option_inputs.canonical_identity_sha256 if option_inputs is not None else None,
        reporting_status=option_reporting_status)
    summary['reviewed_personal_inputs'] = personal
    summary['confirmed_income_inputs'] = personal_income_view(personal, income,
        interest.ordinary_interest_gbp, interest.securities_lending_interest_gbp) if personal is not None else None
    summary['syep_reporting'] = {
        'calculated_category': 'securities_lending_interest',
        'source_count': sum(item.category == 'securities_lending_interest' for item in interest.taxable_facts),
        'exact_gbp': interest.securities_lending_interest_gbp,
        'classification_descriptions': tuple(sorted({item.classification for item in interest.taxable_facts
            if item.category == 'securities_lending_interest'})),
        'reporting_categories': tuple(sorted({item.reporting_category for item in interest_reviews
            if item.calculated_category == 'securities_lending_interest'})),
        'source_country_codes': tuple(sorted({item.country_code for item in interest_reviews
            if item.calculated_category == 'securities_lending_interest'})),
        'final_mapping_complete': all(item.reporting_mapping_complete for item in interest_reviews
            if item.calculated_category == 'securities_lending_interest')}
    audit = dict(shares=asdict(shares), options=asdict(options),
        income=asdict(income) if income is not None else None,
        original_ftcr_review_schedule=tuple(asdict(item) for item in raw_ftcr),
        income_conversions=tuple(asdict(item) for item in conversions),
        unconverted_income_events=tuple(asdict(item) for item in missing_income),
        cash_fx_date_reviews=tuple(asdict(item) for item in date_reviews),
        interest=asdict(interest), interest_reporting_decisions=tuple(asdict(item) for item in interest_reviews),
        cash_manifest=asdict(cash),
        share_reporting=asdict(share_report),
        share_classification_inputs=asdict(class_inputs) if class_inputs else None,
        option_reporting=asdict(option_report) if option_report else None,
        option_classification_inputs=asdict(option_inputs) if option_inputs is not None else None,
        annual_sa108=asdict(annual) if annual else None,
        bridge_fx_comparison=tuple(asdict(item) for item in shares.database_result.option_share_bridge_adjustments))
    audit['reviewed_personal_inputs'] = personal
    tables = {'shares.csv': share_rows, 'written_option_grants.csv': writer_rows,
              'purchased_options.csv': holder_rows,
              'option_schedule.csv': [dict(category=row.category, treatment=row.treatment,
                  tax_date=row.tax_date, grant_date=row.grant_date, resolution_date=row.resolution_date,
                  allocated_contracts=row.quantity, net_proceeds_gbp=row.proceeds_gbp,
                  allowable_cost_gbp=row.allowable_cost_gbp, gain_loss_gbp=row.gain_gbp,
                  sources=_refs(row.source_refs)) for row in options.schedule.rows],
              'bridge_exclusions.csv': [dict(category=row.category, treatment=row.treatment,
                  tax_date=row.tax_date, quantity=row.quantity, sources=_refs(row.source_refs),
                  bridge_ids=';'.join(map(str, row.bridge_ids))) for row in bridge_rows],
              'income_sources.csv': _income_source_rows(events, conversions, decisions['income_decisions'], tax_year),
              'interest.csv': [dict(asdict(row), source=_refs((row.source,))) for row in interest.facts],
              'income_countries.csv': [asdict(row) for row in income.country_subtotals] if income else [],
              'cash_coverage.csv': [dict(asdict(row), source=_refs((row.source,))) for row in cash.facts],
              'issues.csv': issues,
              'cgt_totals.csv': [{'asset_category': name, 'export_sum_residual_gbp': ZERO, **subtotal}
                  for name, subtotal in totals.items()]}
    if personal is not None:
        tables['personal_income_inputs.csv'] = [dict(input_name=name, value=value)
            for name, value in summary['confirmed_income_inputs'].items()]
    tables['offshore_income_gains.csv'] = oig_rows
    if option_report is not None:
        tables['bridge_exclusions.csv'] = [dict(
            category=item.category, treatment=item.treatment,
            quantity=item.quantity, sources=_refs(item.source_refs),
            bridge_ids=';'.join(map(str,item.bridge_ids)),
            allocated_net_premium_gbp=item.allocated_net_premium_gbp,
            allocated_gross_premium_gbp=item.allocated_gross_premium_gbp,
            allocated_grant_fee_gbp=item.allocated_grant_fee_gbp)
            for item in option_report.bridge_exclusions]
    if 'liability_inputs' in paths:
        if fx_method != 'ibkr_trade_date' or 'syep_agreement' not in paths or annual is None:
            raise RunnerError('Liability requires daily IBKR FX, bound SYEP agreement and complete capital reporting inputs')
        settings = load_liability_inputs(paths['liability_inputs'],tax_year)
        liability, hs263 = calculate_liability(personal,income,
            share_rows+writer_rows+holder_rows,oig_rows,settings,policy=liability_rates)
        claim = None
        if 'ftcr_claim_approval' in paths:
            decision_hash = hashlib.sha256(json.dumps(pack(decisions),sort_keys=True,
                separators=(',',':')).encode('utf8')).hexdigest()
            claim = load_claim_approval(paths['ftcr_claim_approval'],tax_year,
                {name:_hash(path) for name,path in paths.items() if name != 'ftcr_claim_approval'},
                decision_hash,liability,hs263)
            chosen = liability['views']['whole_pound_return']
            chosen.update(claim_status='approved',approved_ftcr_claim_gbp=claim.claimed_amount_gbp,
                income_tax_after_approved_ftcr_gbp=chosen['income_tax_after_proposed_ftcr_gbp'],
                total_tax_liability_gbp=chosen['total_tax_liability_after_proposed_ftcr_gbp'])
            liability.update(selected_view='whole_pound_return',claim_approval=asdict(claim),
                total_tax_liability_gbp=chosen['total_tax_liability_gbp'],
                scope='Approved whole-pound return liability before domestic tax deducted/payments; retained evidence qualifications apply')
        income = aggregate_annual_investment_income(tax_year,cutoff,conversions,
            decisions['income_decisions'],reconciliations,ftcr,interest,cash,interest_reviews,
            hs263_schedule=hs263,ftcr_claim_decision=claim)
        summary['tax_liability'] = liability
        summary['liability_status'] = 'approved_ftcr_with_retained_evidence_qualifications' if claim else 'calculated_pending_ftcr_approval_with_retained_limitations'
        summary['income']['hs263_permitted_credit_gbp'] = hs263.permitted_credit_gbp
        summary['income']['ftcr_claim_status'] = income.ftcr_claim_status
        summary['income']['ftcr_claimed_amount_gbp'] = income.ftcr_claimed_amount_gbp
        summary['income']['taxable_interest_gbp_scope'] = 'Broker interest-group reconciliation including SYEP; savings liability uses ordinary interest only'
        summary['confirmed_income_inputs']['liability_calculated'] = True
        summary['confirmed_income_inputs']['scope_note'] = 'Liability calculated separately with SYEP as non-savings fee income; proposed FTCR awaits approval'
        summary['issues'] = [item for item in summary['issues'] if item['scope'] not in ('ftcr_uk_cap','tax_liability')]
        if claim is not None:
            summary['confirmed_income_inputs']['scope_note'] = 'Liability calculated with SYEP as non-savings fee income; whole-pound FTCR approved; retained evidence qualifications apply'
            summary['issues'] = [item for item in summary['issues'] if item['scope'] != 'ftcr_claim' and
                not (item['scope'] == 'reviewed_limitation' and item['reason'] ==
                'Final FTCR claim awaits approval of the newly calculated daily-FX HS263 permitted credit')]
            summary['status'] = 'final_liability_with_evidence_qualifications'
            summary['liability_finalised'] = True
        issues = summary['issues']
        audit['income'] = asdict(income)
        audit['liability_inputs'] = settings
        audit['tax_liability'] = liability
        tables['issues.csv'] = issues
        tables['income_countries.csv'] = [asdict(row) for row in income.country_subtotals]
        tables['personal_income_inputs.csv'] = [dict(input_name=name,value=value)
            for name,value in summary['confirmed_income_inputs'].items()]
        tables['hs263_daily_fx.csv'] = [asdict(row) for row in hs263.rows]
        tables['tax_liability.csv'] = [dict(view=name,
            selected_for_return=claim is not None and name == claim.calculation_view,
            approved_ftcr_claim_gbp=view.get('approved_ftcr_claim_gbp'),
            total_tax_liability_gbp=view.get('total_tax_liability_gbp'),
            income_tax_before_ftcr_gbp=view['income_tax_before_ftcr_gbp'],
            proposed_ftcr_claim_gbp=view['proposed_ftcr_claim_gbp'],
            income_tax_after_proposed_ftcr_gbp=view['income_tax_after_proposed_ftcr_gbp'],
            cgt_gbp=view['capital_gains_tax']['cgt_gbp'],
            total_tax_liability_after_proposed_ftcr_gbp=view['total_tax_liability_after_proposed_ftcr_gbp'],
            claim_status=view['claim_status']) for name,view in liability['views'].items()]
    for path, expected in hashes.items():
        if _hash(path) != expected:
            raise RunnerError('Annual input changed during calculation: ' + str(path))
    if _code_hashes() != code_hashes:
        raise RunnerError('Application source changed during calculation')
    verify_bundled_resource('reporting', tax_year)
    if liability_rates is not None:
        verify_bundled_resource('liability', tax_year)
    provenance = {'input_hashes': {name: _hash(path) for name, path in sorted(paths.items())},
        'annual_inputs_sha256': _hash(inputs), 'source_code_sha256': code_hashes,
        'reporting_policy_identity': asdict(reporting.identity),
        'overlapping_sources_verified': len(left[0]), 'overlapping_bridges_verified': len(left[2]),
        'original_sources_unchanged': True, 'historical_gbp_inputs': 'Fixed reviewed GBP openings/cost decisions remain fixed',
        'writer_attribution': 'Grant tax year, including subsequent resolution evidence; resolution-date cash is not a second disposal',
        'income_fx_dates': 'Original cash event dates; only explicit source-bound FX date reviews override the rate date',
        'cash_fx_date_reviews': tuple(asdict(item) for item in date_reviews)}
    if liability_rates is not None:
        provenance['liability_policy_sha256'] = ResolvedLiability(liability_rates).snapshot()['sha256']
    return summary, audit, tables, provenance


def _income_source_rows(events, conversions, decisions, tax_year):
    converted = {item.source: item for item in conversions}
    reviewed = {item.source: item for item in decisions}
    if len(reviewed) != len(decisions) or set(reviewed) != {event.source for event in events}:
        raise RunnerError('Income review identities do not match selected sources')
    period = '{}/{}'.format(tax_year, str(tax_year + 1)[-2:])
    if any(not isinstance(item, IncomeReportingDecision) or item.reviewed is not True
           or item.uk_period != period or not item.classification.strip()
           or not item.decision_reference.strip() for item in decisions):
        raise RunnerError('Income reviews must be explicit, reviewed and bound to the requested tax year')
    return [dict(source=_refs((event.source,)), account=event.account_id,
        event_date=event.event_date, broker_type=event.broker_type,
        source_currency=event.currency, source_amount=event.amount,
        action_id=event.action_id, reviewed_category=reviewed[event.source].category,
        decision_reference=reviewed[event.source].decision_reference,
        exact_gbp=converted[event.source].exact_gbp if event.source in converted else None,
        fx_rate_date=converted[event.source].fx_rate_date if event.source in converted else event.event_date,
        fx_provenance=converted[event.source].rate_provenance if event.source in converted else 'MISSING: no substitution',
        conversion_status='calculated' if event.source in converted else 'unavailable_missing_daily_fx')
        for event in events]


def _code_paths():
    root = Path(__file__).resolve().parent.parent
    yield 'treasury_bill_evidence.py', root / 'treasury_bill_evidence.py'
    for package in ('cgt_matching', 'cgt_db', 'ibkr_flex'):
        for path in sorted((root / package).rglob('*.py')):
            yield path.relative_to(root).as_posix(), path


def _code_hashes():
    return {name: _hash(path) for name, path in _code_paths()}


def _csv(rows):
    buffer = io.StringIO(newline='')
    if not rows:
        buffer.write('status\r\n')
    else:
        writer = csv.DictWriter(buffer, fieldnames=list(rows[0]))
        writer.writeheader()
        for row in rows:
            writer.writerow({key: json.dumps(value, default=_json, sort_keys=True)
                if isinstance(value, (dict, list, tuple)) else value for key, value in row.items()})
    return b'\xef\xbb\xbf' + buffer.getvalue().encode('utf8')


def write_pack(directory, summary, audit, tables, provenance):
    def document(value):
        return (json.dumps(value, default=_json, indent=2, sort_keys=True) + '\n').encode('utf8')
    files = {'summary.json': document(summary), 'audit.json': document(audit),
             'provenance.json': document(provenance)}
    files.update((name, _csv(rows)) for name, rows in tables.items())
    files['README.md'] = (
        '# Annual investment calculation pack\n\n'
        'Status: ' + summary['status'] + '. Read issues.csv before using any figure.\n\n'
        'CGT and income FX: ' + summary['fx_method'] + '. Exact amounts are unrounded decimal strings.\n\n'
        'Explicit source-bound FX date reviews, including the approved Saturday correction '
        'to Friday rate-date override, are retained with both dates in provenance.json.\n\n'
        'cgt_totals.csv contains calculation totals before unresolved reporting decisions. '
        'Read tax_liability.csv when present for separately calculated liability views. '
        'The selected view records approval when supplied; comparison-view proposals '
        'are not approved claims. Retained source/history qualifications remain. '
        'No balance payable is calculated. Gross losses are positive magnitudes.\n\n'
        'Blank gross proceeds/costs identify mixed assignment reporting that the existing adapter '
        'cannot support. Their engine net gains remain included. Option net totals use the engine '
        'schedule; export_sum_residual_gbp records regrouping residuals below 1e-150 GBP without '
        'changing any calculation or allocation.\n\n'
        'written_option_grants.csv attributes each result to its original grant year; '
        'contracts are original grant-source quantities. option_schedule.csv contains '
        'fractional allocation quantities and later resolution dates. Do not add these '
        'two schedules together. Bridge transfers are excluded from standalone gains.\n\n'
        'shares.csv and purchased_options.csv include matching quantities/costs and disposal fees. '
        'audit.json retains full matching, FX, source, bridge, income and reporting audits.\n\n'
        'Income includes original-date withholding correction legs and reviewed tax-year attribution. '
        'Treaty candidates are not approved FTCR claims. Fixed reviewed GBP history stays fixed.\n\n'
        'Reproduce with the same --inputs, --tax-year and --fx-method into a new directory. '
        'provenance.json hashes all dependencies and Python source files. manifest.json hashes pack files.\n'
    ).encode('utf8')
    files['manifest.json'] = document({'files': {name: hashlib.sha256(content).hexdigest()
                                                for name, content in sorted(files.items())}})
    directory = Path(directory)
    directory.mkdir()
    created = []
    try:
        for name, content in files.items():
            path = directory / name
            with path.open('xb') as stream:
                created.append(path)
                stream.write(content)
    except OSError:
        for path in created:
            path.unlink()
        if not any(directory.iterdir()):
            directory.rmdir()
        raise


def main(argv=None):
    parser = argparse.ArgumentParser(description='Calculate a reviewed annual investment pack locally')
    parser.add_argument('--inputs', required=True, type=Path)
    parser.add_argument('--tax-year', required=True, type=int)
    parser.add_argument('--fx-method', default='ibkr_trade_date', choices=('ibkr_trade_date', 'hmrc_monthly'))
    parser.add_argument('--allow-partial-history', action='store_true')
    parser.add_argument('--output-directory', required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        if args.output_directory.exists():
            raise RunnerError('Output directory already exists; choose a new directory')
        result = run_annual(args.inputs, args.tax_year, args.fx_method, args.allow_partial_history)
        write_pack(args.output_directory, *result)
    except (OSError, ValueError, TypeError, ArithmeticError, KeyError, sqlite3.Error) as exc:
        print('Annual calculation failed: ' + str(exc), file=sys.stderr)
        return 2
    print(json.dumps({'tax_year_start': args.tax_year, 'fx_method': args.fx_method,
        'status': result[0]['status'], 'net_gain_gbp': result[0]['calculation_totals']['combined_calculation']['net_gain_gbp'],
        'issue_count': len(result[0]['issues'])}, default=_json, sort_keys=True))
    return 0


if __name__ == '__main__':
    sys.exit(main())
