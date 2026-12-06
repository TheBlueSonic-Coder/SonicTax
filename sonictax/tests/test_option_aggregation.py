# Copyright (C) 2026 TheBlueSonic-Coder
# SPDX-License-Identifier: GPL-3.0-only

"""Focused synthetic tests for exact SA108 standalone-option aggregation."""
import unittest
from dataclasses import replace
from datetime import date
from decimal import Decimal

from cgt_matching.models import SourceRef
from cgt_matching.option_aggregation import aggregate_standalone_options
from cgt_matching.option_audit import OptionSourceAudit, OptionTaxYearRow
from cgt_matching.option_reporting import (
    OptionBridgeExclusion, OptionReportingResult, OptionReportingTrace)
from cgt_matching.sa108_reporting import (
    LISTED_SHARES, OTHER_ASSETS, ReportingCompleteness,
    ReportingCompletenessIssue, ReportingDisposal, Sa108ReportingError)


def source(name):
    return SourceRef(name, 'version-' + name)


def audit(ref, day, gross='0', fee='0'):
    gross, fee = Decimal(gross), Decimal(fee)
    return OptionSourceAudit(ref, day, 'USD', gross, fee, gross + fee,
                             day, Decimal('1'), 'Reviewed FX', True)


def written(identifier, day, proceeds='100', costs='20', quantity='1',
            adjustment='close_adjustment', resolution_day=None):
    opening, resolution = source(identifier + '-open'), source(identifier + '-end')
    proceeds, costs = Decimal(proceeds), Decimal(costs)
    grant_audit = audit(opening, day, proceeds, '0')
    grant = OptionTaxYearRow(
        'written', 'grant', day, day, None, Decimal(quantity), proceeds,
        Decimal(0), proceeds, (opening,), (grant_audit,))
    resolution_day = resolution_day or day
    if adjustment == 'expiry_adjustment':
        end_audit = audit(resolution, resolution_day)
        end_gain = Decimal(0)
    else:
        end_audit = audit(resolution, resolution_day, -costs, '0')
        end_gain = -costs
    end = OptionTaxYearRow(
        'written', adjustment, day, day, resolution_day, Decimal(quantity),
        end_gain, Decimal(0), end_gain, (opening, resolution),
        (grant_audit, end_audit))
    fact = ReportingDisposal(
        identifier, day.year, day, 'written_option', 'instrument-' + identifier,
        'grant', OTHER_ASSETS, identifier, Decimal(quantity), proceeds,
        Decimal(0), costs, costs, proceeds - costs, (),
        (opening, resolution), 'Reviewed option classification')
    return fact, OptionReportingTrace(identifier, (grant, end))


def purchased(identifier, day, proceeds='30', costs='50', treatment='closure'):
    opening, event = source(identifier + '-open'), source(identifier + '-event')
    proceeds, costs = Decimal(proceeds), Decimal(costs)
    opening_audit = audit(opening, day, -costs, '0')
    event_audit = audit(event, day, proceeds, '0')
    row = OptionTaxYearRow(
        'purchased', treatment, day, None, day, Decimal('1'), proceeds,
        costs, proceeds - costs, (opening, event),
        (opening_audit, event_audit), ('section_104',))
    fact = ReportingDisposal(
        identifier, day.year, day, 'purchased_option',
        'instrument-' + identifier, treatment, OTHER_ASSETS, identifier,
        Decimal('1'), proceeds, Decimal(0), costs, costs, proceeds - costs,
        (), (opening, event), 'Reviewed option classification',
        ('section_104',))
    return fact, OptionReportingTrace(identifier, (row,))


def exclusion(identifier, day, category='written', bridge_id=1):
    opening, event = source(identifier + '-open'), source(identifier + '-event')
    treatment = ('assignment_bridge_transfer' if category == 'written' else
                 'exercise_bridge_transfer')
    return OptionBridgeExclusion(
        category, treatment, day, Decimal('1'), (opening, event),
        (audit(opening, day, '10'), audit(event, day)),
        (bridge_id,), 'Reviewed bridge classification')


def result(items, tax_year=2025, exclusions=(), completeness=None):
    if completeness is None:
        completeness = ReportingCompleteness(True, True, True, ())
    facts, traces = zip(*items) if items else ((), ())
    return OptionReportingResult(
        tax_year, tuple(facts), tuple(exclusions), tuple(traces), completeness)


class StandaloneOptionAggregationTests(unittest.TestCase):
    def test_boxes_and_exact_mixed_totals(self):
        gain = written('writer', date(2025, 5, 1),
                       '100.00000000007', '20.00000000002')
        loss = purchased('holder', date(2025, 6, 1),
                         '10.00000000001', '50.00000000006')
        subtotal = aggregate_standalone_options(result((gain, loss)))
        self.assertEqual((subtotal.count_box, subtotal.proceeds_box,
                          subtotal.allowable_costs_box, subtotal.gains_box,
                          subtotal.losses_box), ('14', '15', '16', '17', '19'))
        self.assertEqual(subtotal.disposal_count, 2)
        self.assertEqual(subtotal.gross_proceeds_gbp, Decimal('110.00000000008'))
        self.assertEqual(subtotal.allowable_costs_gbp, Decimal('70.00000000008'))
        self.assertEqual(subtotal.gross_gains_gbp, Decimal('80.00000000005'))
        self.assertEqual(subtotal.gross_losses_gbp, Decimal('40.00000000005'))
        self.assertEqual(subtotal.net_gain_gbp, Decimal('40.00000000000'))

    def test_written_partial_close_is_one_canonical_disposal(self):
        fact, trace = written('partial', date(2025, 5, 1), quantity='2')
        close = replace(trace.rows[1], quantity=Decimal('1'))
        expiry_source = source('partial-expiry')
        expiry = OptionTaxYearRow(
            'written', 'expiry_adjustment', fact.tax_date, fact.tax_date,
            date(2026, 1, 2), Decimal('1'), Decimal(0), Decimal(0), Decimal(0),
            (fact.source_refs[0], expiry_source),
            (trace.rows[0].fx_audits[0], audit(expiry_source, date(2026, 1, 2))))
        fact = replace(fact, source_refs=fact.source_refs + (expiry_source,))
        item = (fact, OptionReportingTrace(fact.disposal_id,
                                           (trace.rows[0], close, expiry)))
        subtotal = aggregate_standalone_options(result((item,)))
        self.assertEqual(subtotal.disposal_count, 1)
        self.assertEqual(len(subtotal.traces[0].rows), 3)

    def test_cross_year_close_retains_grant_year(self):
        item = written('cross', date(2024, 5, 1), resolution_day=date(2025, 7, 1))
        subtotal = aggregate_standalone_options(result((item,), tax_year=2024))
        self.assertEqual(subtotal.tax_year_start, 2024)
        self.assertEqual(subtotal.facts[0].tax_date, date(2024, 5, 1))
        self.assertEqual(subtotal.traces[0].rows[-1].resolution_date,
                         date(2025, 7, 1))

    def test_purchased_closure_and_zero_proceeds_expiry(self):
        closure = purchased('close', date(2025, 6, 1), '60', '40')
        expiry = purchased('expiry', date(2025, 7, 1), '0', '25', 'expiry')
        subtotal = aggregate_standalone_options(result((closure, expiry)))
        self.assertEqual(subtotal.disposal_count, 2)
        self.assertEqual(subtotal.gross_proceeds_gbp, Decimal('60'))
        self.assertEqual(subtotal.gross_losses_gbp, Decimal('25'))
        self.assertEqual(subtotal.facts[1].matching_rules, ('section_104',))

    def test_bridge_exclusions_are_retained_but_not_counted(self):
        item = purchased('standalone', date(2025, 5, 1))
        exercised = exclusion('exercised', date(2025, 6, 1),
                              category='purchased', bridge_id=8)
        exercised = replace(
            exercised,
            source_refs=(item[0].source_refs[0], exercised.source_refs[-1]),
            fx_audits=(item[1].rows[0].fx_audits[0],
                       exercised.fx_audits[-1]))
        assigned = exclusion('assigned', date(2025, 7, 1), bridge_id=9)
        subtotal = aggregate_standalone_options(
            result((item,), exclusions=(exercised, assigned)))
        self.assertEqual(subtotal.disposal_count, 1)
        self.assertEqual([item.bridge_ids for item in subtotal.bridge_exclusions],
                         [(8,), (9,)])
        self.assertTrue(set(exercised.source_refs).issubset(subtotal.source_refs))

    def test_duplicate_identity_count_and_trace_fail_closed(self):
        first = written('duplicate', date(2025, 5, 1))
        with self.assertRaisesRegex(Sa108ReportingError, 'Duplicate canonical'):
            aggregate_standalone_options(result((first, first)))
        second = written('second', date(2025, 6, 1))
        second = (replace(second[0], count_key=first[0].count_key), second[1])
        with self.assertRaisesRegex(Sa108ReportingError, 'canonical identity'):
            aggregate_standalone_options(result((first, second)))
        bad = replace(result((first,)), traces=(first[1], first[1]))
        with self.assertRaisesRegex(Sa108ReportingError, 'trace'):
            aggregate_standalone_options(bad)

    def test_missing_provenance_and_corrupt_arithmetic_fail_closed(self):
        item = written('bad', date(2025, 5, 1))
        missing = item[0]
        object.__setattr__(missing, 'source_refs', ())
        with self.assertRaisesRegex(Sa108ReportingError, 'source provenance'):
            aggregate_standalone_options(result(((missing, item[1]),)))
        corrupt = written('corrupt', date(2025, 5, 2))[0]
        object.__setattr__(corrupt, 'gain_gbp', Decimal('999'))
        with self.assertRaisesRegex(Sa108ReportingError, 'gain does not reconcile'):
            aggregate_standalone_options(result(((
                corrupt, written('corrupt', date(2025, 5, 2))[1]),)))

    def test_wrong_year_and_grant_attribution_fail_closed(self):
        item = written('year', date(2025, 5, 1))
        with self.assertRaisesRegex(Sa108ReportingError, 'another tax year'):
            aggregate_standalone_options(result((item,), tax_year=2024))
        bad_grant = replace(item[1].rows[0], grant_date=date(2025, 5, 2))
        bad_trace = OptionReportingTrace(item[0].disposal_id,
                                         (bad_grant, item[1].rows[1]))
        with self.assertRaisesRegex(Sa108ReportingError, 'grant-year'):
            aggregate_standalone_options(result(((item[0], bad_trace),)))

        excessive = replace(item[1].rows[1], quantity=Decimal('2'))
        bad_trace = OptionReportingTrace(item[0].disposal_id,
                                         (item[1].rows[0], excessive))
        with self.assertRaisesRegex(Sa108ReportingError, 'grant-year'):
            aggregate_standalone_options(result(((item[0], bad_trace),)))

    def test_unsupported_category_and_asset_kind_fail_closed(self):
        item = written('unsupported', date(2025, 5, 1))
        wrong_category = replace(item[0], category=LISTED_SHARES)
        with self.assertRaisesRegex(Sa108ReportingError, 'category'):
            aggregate_standalone_options(result(((wrong_category, item[1]),)))
        wrong_kind = replace(item[0], asset_kind='ordinary_share')
        with self.assertRaisesRegex(Sa108ReportingError, 'Unsupported fact'):
            aggregate_standalone_options(result(((wrong_kind, item[1]),)))

    def test_duplicate_bridge_and_reported_exclusion_fail_closed(self):
        first = exclusion('one', date(2025, 5, 1), bridge_id=7)
        second = exclusion('two', date(2025, 6, 1), bridge_id=7)
        with self.assertRaisesRegex(Sa108ReportingError, 'Duplicate option/share'):
            aggregate_standalone_options(result((), exclusions=(first, second)))
        item = written('overlap', date(2025, 7, 1))
        overlap = replace(first, source_refs=item[0].source_refs,
                          fx_audits=tuple(audit(source, date(2025, 5, 1))
                                          for source in item[0].source_refs))
        with self.assertRaisesRegex(Sa108ReportingError, 'also reported'):
            aggregate_standalone_options(result((item,), exclusions=(overlap,)))

    def test_one_assignment_bridge_can_exclude_multiple_grant_lots(self):
        first = exclusion('first-lot', date(2025, 5, 1), bridge_id=7)
        second = exclusion('second-lot', date(2025, 5, 1), bridge_id=7)
        second = replace(
            second,
            source_refs=(second.source_refs[0], first.source_refs[-1]),
            fx_audits=(second.fx_audits[0], first.fx_audits[-1]))
        subtotal = aggregate_standalone_options(
            result((), exclusions=(first, second)))
        self.assertEqual(len(subtotal.bridge_exclusions), 2)
        self.assertEqual(
            {item.bridge_ids for item in subtotal.bridge_exclusions}, {(7,)})

    def test_blocked_input_remains_labelled_blocked(self):
        item = written('blocked', date(2025, 5, 1))
        issue = ReportingCompletenessIssue(
            'option_history', 'Incomplete earlier lifecycle history',
            item[0].source_refs, True)
        completeness = ReportingCompleteness(False, True, False, (issue,))
        subtotal = aggregate_standalone_options(
            result((item,), completeness=completeness))
        self.assertFalse(subtotal.complete_and_reportable)
        self.assertEqual(subtotal.status, 'blocked_subtotal')
        self.assertEqual(subtotal.completeness.issues, (issue,))

    def test_both_policies_and_input_order_are_deterministic(self):
        earlier = written('earlier', date(2025, 5, 1))
        later = purchased('later', date(2025, 6, 1))
        forward = aggregate_standalone_options(result((earlier, later)))
        reverse = aggregate_standalone_options(result((later, earlier)))
        self.assertEqual(forward, reverse)
        previous = written('previous', date(2024, 5, 1))
        previous_total = aggregate_standalone_options(
            result((previous,), tax_year=2024))
        self.assertEqual((forward.count_box, previous_total.count_box),
                         ('14', '14'))


if __name__ == '__main__':
    unittest.main()
