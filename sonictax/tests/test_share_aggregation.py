# Copyright (C) 2026 TheBlueSonic-Coder
# SPDX-License-Identifier: GPL-3.0-only

"""Focused synthetic tests for exact SA108 listed-share aggregation."""
import unittest
from dataclasses import replace
from datetime import date
from decimal import Decimal

from cgt_matching.models import Match, SourceRef
from cgt_matching.sa108_reporting import (
    LISTED_SHARES, NON_REPORTING_FUND, OFFSHORE_INCOME_GAIN, OTHER_ASSETS,
    UNLISTED_SHARES, ReportingCompleteness, ReportingCompletenessIssue,
    ReportingDisposal, ReportingExclusion, Sa108ReportingError)
from cgt_matching.share_aggregation import (
    aggregate_listed_shares, aggregate_unlisted_shares)
from cgt_matching.share_reporting import ShareReportingResult


def fact(identifier, day, proceeds, costs, category=LISTED_SHARES,
         source_number=1, tax_year=2025):
    proceeds, costs = Decimal(proceeds), Decimal(costs)
    source = SourceRef('sale-' + str(source_number),
                       'version-' + str(source_number))
    match_source = SourceRef('buy-' + str(source_number),
                             'buy-version-' + str(source_number))
    fee = Decimal('0.000001')
    acquisition_cost = costs - fee
    match = Match('section104', Decimal('1'), acquisition_cost, None,
                  (match_source,))
    return ReportingDisposal(
        identifier, tax_year, day, 'ordinary_share',
        'instrument-' + str(source_number), 'sale', category, identifier,
        Decimal('1'), proceeds, fee, acquisition_cost, costs,
        proceeds - costs, (match,), (source,), 'Reviewed classification')


def result(facts, tax_year=2025, completeness=None):
    if completeness is None:
        completeness = ReportingCompleteness(True, True, True, ())
    return ShareReportingResult(tax_year, tuple(facts), completeness)


class ListedShareAggregationTests(unittest.TestCase):
    def test_single_group_maps_exact_totals_to_listed_boxes(self):
        item = fact('d1', date(2025, 5, 1), '123.456789', '81.000003')
        subtotal = aggregate_listed_shares(result((item,)))
        self.assertEqual((subtotal.count_box, subtotal.proceeds_box,
                          subtotal.allowable_costs_box, subtotal.gains_box,
                          subtotal.losses_box), ('23', '24', '25', '26', '27'))
        self.assertEqual(subtotal.disposal_count, 1)
        self.assertEqual(subtotal.gross_proceeds_gbp, Decimal('123.456789'))
        self.assertEqual(subtotal.allowable_costs_gbp, Decimal('81.000003'))
        self.assertEqual(subtotal.gross_gains_gbp, Decimal('42.456786'))
        self.assertEqual(subtotal.gross_losses_gbp, Decimal(0))
        self.assertEqual(subtotal.net_gain_gbp, Decimal('42.456786'))

    def test_multiple_groups_keep_gains_losses_and_net_separate(self):
        gain = fact('gain', date(2025, 5, 1), '100.000005', '40.000002',
                    source_number=1)
        loss = fact('loss', date(2025, 6, 1), '20.000001', '50.000004',
                    source_number=2)
        subtotal = aggregate_listed_shares(result((gain, loss)))
        self.assertEqual(subtotal.disposal_count, 2)
        self.assertEqual(subtotal.gross_proceeds_gbp, Decimal('120.000006'))
        self.assertEqual(subtotal.allowable_costs_gbp, Decimal('90.000006'))
        self.assertEqual(subtotal.gross_gains_gbp, Decimal('60.000003'))
        self.assertEqual(subtotal.gross_losses_gbp, Decimal('30.000003'))
        self.assertEqual(subtotal.net_gain_gbp, Decimal('30.000000'))

    def test_group_with_multiple_fill_sources_counts_once_and_retains_sources(self):
        item = fact('group', date(2025, 5, 1), '10', '8')
        second_source = SourceRef('sale-fill-2', 'version-fill-2')
        item = replace(item, source_refs=item.source_refs + (second_source,))
        subtotal = aggregate_listed_shares(result((item,)))
        self.assertEqual(subtotal.disposal_count, 1)
        self.assertEqual(subtotal.disposal_ids, ('group',))
        expected_sources = set(item.source_refs)
        expected_sources.update(item.matches[0].source_refs)
        self.assertEqual(subtotal.source_refs, tuple(sorted(expected_sources)))
        self.assertEqual(subtotal.facts, (item,))

    def test_unlisted_facts_remain_separate_from_listed_subtotal(self):
        listed = fact('listed', date(2025, 5, 1), '10', '5',
                      source_number=1)
        unlisted = fact('unlisted', date(2025, 5, 2), '100', '20',
                        category=UNLISTED_SHARES, source_number=2)
        subtotal = aggregate_listed_shares(result((unlisted, listed)))
        self.assertEqual(subtotal.disposal_count, 1)
        self.assertEqual(subtotal.gross_proceeds_gbp, Decimal('10'))
        self.assertEqual(subtotal.disposal_ids, ('listed',))
        unlisted_subtotal = aggregate_unlisted_shares(
            result((unlisted, listed)))
        self.assertEqual(unlisted_subtotal.category, UNLISTED_SHARES)
        self.assertEqual(unlisted_subtotal.disposal_count, 1)
        self.assertEqual((unlisted_subtotal.count_box,
                          unlisted_subtotal.losses_box), ('31', '35'))
        self.assertEqual(unlisted_subtotal.disposal_ids, ('unlisted',))

    def test_confirmed_oig_exclusion_never_enters_listed_boxes(self):
        listed = fact('listed', date(2025, 5, 1), '10', '5')
        source = SourceRef('fund-sale', 'fund-version')
        excluded = ReportingExclusion(
            'oig', 2025, date(2025, 6, 1), 'ordinary_share', 'fund',
            OFFSHORE_INCOME_GAIN, NON_REPORTING_FUND, Decimal('1'),
            Decimal('100'), Decimal('1'), Decimal('60'), Decimal('61'),
            Decimal('39'), (), (source,), 'Reviewed OIG decision')
        subtotal = aggregate_listed_shares(ShareReportingResult(
            2025, (listed,), ReportingCompleteness(True, True, True, ()),
            (excluded,)))
        self.assertEqual(subtotal.disposal_count, 1)
        self.assertEqual(subtotal.gross_proceeds_gbp, Decimal('10'))
        self.assertNotIn(source, subtotal.source_refs)

    def test_unsupported_share_fact_is_rejected_not_aggregated(self):
        unsupported = fact('other', date(2025, 5, 1), '10', '5',
                           category=OTHER_ASSETS)
        with self.assertRaisesRegex(Sa108ReportingError, 'Unsupported share category'):
            aggregate_listed_shares(result((unsupported,)))

    def test_duplicate_identity_and_count_key_fail_closed(self):
        first = fact('duplicate', date(2025, 5, 1), '10', '5', source_number=1)
        second = fact('second', date(2025, 5, 2), '12', '6', source_number=2)
        with self.assertRaisesRegex(Sa108ReportingError, 'Duplicate canonical'):
            aggregate_listed_shares(result((first, first)))
        second = replace(second, count_key=first.count_key)
        with self.assertRaisesRegex(Sa108ReportingError, 'count identity'):
            aggregate_listed_shares(result((first, second)))

    def test_corrupted_amount_or_missing_provenance_fails_closed(self):
        corrupted = fact('bad', date(2025, 5, 1), '10', '5')
        object.__setattr__(corrupted, 'gain_gbp', Decimal('6'))
        with self.assertRaisesRegex(Sa108ReportingError, 'gain does not reconcile'):
            aggregate_listed_shares(result((corrupted,)))
        missing = fact('missing', date(2025, 5, 1), '10', '5')
        object.__setattr__(missing, 'source_refs', ())
        with self.assertRaisesRegex(Sa108ReportingError, 'source provenance'):
            aggregate_listed_shares(result((missing,)))

    def test_blocked_input_remains_a_blocked_subtotal(self):
        issue = ReportingCompletenessIssue(
            'share_calculation', 'Partial source history', (), True)
        completeness = ReportingCompleteness(True, True, False, (issue,))
        subtotal = aggregate_listed_shares(result((
            fact('d1', date(2025, 5, 1), '10', '5'),),
            completeness=completeness))
        self.assertEqual(subtotal.completeness.issues, (issue,))
        self.assertFalse(subtotal.complete_and_reportable)
        self.assertEqual(subtotal.status, 'blocked_subtotal')

    def test_both_policies_use_same_aggregation(self):
        current = aggregate_listed_shares(result((
            fact('current', date(2025, 5, 1), '10', '5'),)))
        previous_fact = fact('previous', date(2024, 5, 1), '12', '7',
                             tax_year=2024)
        previous = aggregate_listed_shares(result((previous_fact,), tax_year=2024))
        self.assertEqual(current.tax_year_start, 2025)
        self.assertEqual(previous.tax_year_start, 2024)
        self.assertEqual((current.count_box, previous.count_box), ('23', '23'))

    def test_aggregation_is_deterministic_for_input_order(self):
        earlier = fact('earlier', date(2025, 5, 1), '10', '4', source_number=1)
        later = fact('later', date(2025, 6, 1), '20', '8', source_number=2)
        forward = aggregate_listed_shares(result((earlier, later)))
        reverse = aggregate_listed_shares(result((later, earlier)))
        self.assertEqual(forward, reverse)
        self.assertEqual(forward.disposal_ids, ('earlier', 'later'))


if __name__ == '__main__':
    unittest.main()
