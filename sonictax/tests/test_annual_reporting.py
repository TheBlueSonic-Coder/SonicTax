# Copyright (C) 2026 TheBlueSonic-Coder
# SPDX-License-Identifier: GPL-3.0-only

"""Focused synthetic tests for the annual SA108 reporting result."""
import unittest
from dataclasses import replace
from datetime import date
from decimal import Decimal

from cgt_matching.annual_reporting import aggregate_annual_sa108
from cgt_matching.models import SourceRef
from cgt_matching.option_aggregation import aggregate_standalone_options
from cgt_matching.sa108_reporting import (
    LISTED_SHARES, NON_REPORTING_FUND, OFFSHORE_INCOME_GAIN,
    UNLISTED_SHARES, ReportingCompleteness, ReportingCompletenessIssue,
    ReportingExclusion, Sa108ReportingError)
from cgt_matching.share_aggregation import (
    aggregate_listed_shares, aggregate_unlisted_shares)
from cgt_matching.share_reporting import ShareReportingResult
from tests.test_option_aggregation import (
    exclusion as bridge_exclusion, purchased, result as option_result, written)
from tests.test_share_aggregation import fact


def share_subtotals(facts, tax_year=2025, completeness=None, exclusions=()):
    if completeness is None:
        completeness = ReportingCompleteness(True, True, True, ())
    result = ShareReportingResult(
        tax_year, tuple(facts), completeness, tuple(exclusions))
    return aggregate_listed_shares(result), aggregate_unlisted_shares(result)


def option_subtotal(items=(), tax_year=2025, exclusions=(), completeness=None):
    return aggregate_standalone_options(option_result(
        tuple(items), tax_year=tax_year, exclusions=tuple(exclusions),
        completeness=completeness))


def oig(identifier='oig', tax_year=2025):
    day = date(tax_year, 6, 1)
    source = SourceRef(identifier + '-sale', identifier + '-version')
    return ReportingExclusion(
        identifier, tax_year, day, 'ordinary_share', 'fund-' + identifier,
        OFFSHORE_INCOME_GAIN, NON_REPORTING_FUND, Decimal('1'),
        Decimal('100'), Decimal('1'), Decimal('60'), Decimal('61'),
        Decimal('39'), (), (source,), 'Reviewed OIG decision')


class AnnualReportingTests(unittest.TestCase):
    def test_combines_all_categories_with_exact_reconciliation(self):
        listed = fact('listed', date(2025, 5, 1), '100.0000007',
                      '40.0000002', source_number=1)
        unlisted = fact('unlisted', date(2025, 5, 2), '20.0000003',
                        '30.0000004', category=UNLISTED_SHARES,
                        source_number=2)
        listed_total, unlisted_total = share_subtotals((unlisted, listed))
        option = written('option', date(2025, 6, 1), '50.0000005',
                         '10.0000001')
        annual = aggregate_annual_sa108(
            listed_total, unlisted_total, option_subtotal((option,)))
        self.assertEqual(annual.disposal_count, 3)
        self.assertEqual(annual.gross_proceeds_gbp, Decimal('170.0000015'))
        self.assertEqual(annual.allowable_costs_gbp, Decimal('80.0000007'))
        self.assertEqual(annual.gross_gains_gbp, Decimal('100.0000009'))
        self.assertEqual(annual.gross_losses_gbp, Decimal('10.0000001'))
        self.assertEqual(annual.net_gain_gbp, Decimal('90.0000008'))
        self.assertEqual([item.category for item in annual.categories],
                         [LISTED_SHARES, UNLISTED_SHARES,
                          'other_property_assets_and_gains'])

    def test_oig_and_bridge_exclusions_are_preserved_not_counted(self):
        listed = fact('listed', date(2025, 5, 1), '10', '5')
        excluded = oig()
        listed_total, unlisted_total = share_subtotals(
            (listed,), exclusions=(excluded,))
        bridge = bridge_exclusion('exercise', date(2025, 7, 1),
                                  category='purchased', bridge_id=11)
        annual = aggregate_annual_sa108(
            listed_total, unlisted_total,
            option_subtotal((), exclusions=(bridge,)))
        self.assertEqual(annual.disposal_count, 1)
        self.assertEqual(annual.gross_proceeds_gbp, Decimal('10'))
        self.assertEqual(annual.reporting_exclusions, (excluded,))
        self.assertEqual(annual.bridge_exclusions, (bridge,))
        self.assertIn(excluded.source_refs[0], annual.source_refs)

    def test_duplicate_identity_across_categories_fails_closed(self):
        listed = fact('duplicate', date(2025, 5, 1), '10', '5')
        unlisted = fact('other', date(2025, 5, 2), '20', '8',
                        category=UNLISTED_SHARES, source_number=2)
        listed_total, unlisted_total = share_subtotals((listed, unlisted))
        duplicate = replace(unlisted_total.facts[0],
                            disposal_id=listed.disposal_id)
        unlisted_total = replace(
            unlisted_total, facts=(duplicate,),
            disposal_ids=(listed.disposal_id,))
        with self.assertRaisesRegex(Sa108ReportingError, 'across categories'):
            aggregate_annual_sa108(
                listed_total, unlisted_total, option_subtotal())

    def test_exclusion_cannot_also_be_an_sa108_fact(self):
        listed = fact('same', date(2025, 5, 1), '10', '5')
        excluded = replace(oig(), disposal_id='same')
        listed_total, unlisted_total = share_subtotals(
            (listed,), exclusions=(excluded,))
        with self.assertRaisesRegex(Sa108ReportingError, 'also appears'):
            aggregate_annual_sa108(
                listed_total, unlisted_total, option_subtotal())

    def test_duplicate_bridge_identity_fails_closed(self):
        listed_total, unlisted_total = share_subtotals(())
        first = bridge_exclusion('first', date(2025, 6, 1), bridge_id=4)
        second = bridge_exclusion('second', date(2025, 7, 1), bridge_id=4)
        subtotal = option_subtotal(exclusions=(first,))
        subtotal = replace(subtotal, bridge_exclusions=(first, second))
        with self.assertRaisesRegex(Sa108ReportingError, 'Duplicate bridge'):
            aggregate_annual_sa108(listed_total, unlisted_total, subtotal)

    def test_conflicting_category_or_corrupt_totals_fail_closed(self):
        listed_total, unlisted_total = share_subtotals((
            fact('listed', date(2025, 5, 1), '10', '5'),))
        with self.assertRaisesRegex(Sa108ReportingError, 'another scope'):
            aggregate_annual_sa108(
                replace(listed_total, category=UNLISTED_SHARES),
                unlisted_total, option_subtotal())
        with self.assertRaisesRegex(Sa108ReportingError, 'does not reconcile'):
            aggregate_annual_sa108(
                replace(listed_total, gross_proceeds_gbp=Decimal('999')),
                unlisted_total, option_subtotal())

    def test_completeness_manifest_deduplicates_shared_issues(self):
        source = SourceRef('history', 'history-version')
        share_issue = ReportingCompletenessIssue(
            'share_calculation', 'Historical source coverage incomplete',
            (source,), True)
        share_complete = ReportingCompleteness(False, True, False,
                                               (share_issue,))
        listed_total, unlisted_total = share_subtotals(
            (fact('listed', date(2025, 5, 1), '10', '5'),),
            completeness=share_complete)
        option_issue = ReportingCompletenessIssue(
            'option_classification', 'Option classification unresolved',
            (), True)
        option_complete = ReportingCompleteness(True, False, False,
                                                (option_issue,))
        annual = aggregate_annual_sa108(
            listed_total, unlisted_total,
            option_subtotal(completeness=option_complete))
        self.assertEqual(len(annual.completeness.issues), 2)
        shared = next(item for item in annual.completeness.issues
                      if item.issue_category == 'share_calculation')
        self.assertEqual(set(shared.reporting_scopes),
                         {LISTED_SHARES, UNLISTED_SHARES})
        self.assertFalse(annual.completeness.calculation_complete)
        self.assertFalse(annual.completeness.classification_complete)
        self.assertFalse(annual.completeness.sa108_reportable)
        self.assertEqual(annual.status, 'blocked_annual_result')
        self.assertIn('entire Self Assessment',
                      annual.completeness.scope_note)

    def test_complete_categories_produce_reportable_annual_result(self):
        listed_total, unlisted_total = share_subtotals(())
        annual = aggregate_annual_sa108(
            listed_total, unlisted_total, option_subtotal())
        self.assertTrue(annual.completeness.sa108_reportable)
        self.assertEqual(annual.status, 'complete_and_reportable')

    def test_results_are_deterministic_from_input_order(self):
        earlier = fact('earlier', date(2025, 5, 1), '10', '4',
                       source_number=1)
        later = fact('later', date(2025, 6, 1), '20', '8',
                     source_number=2)
        forward = share_subtotals((earlier, later))
        reverse = share_subtotals((later, earlier))
        option_forward = option_subtotal((
            written('writer', date(2025, 7, 1)),
            purchased('holder', date(2025, 8, 1))))
        option_reverse = option_subtotal((
            purchased('holder', date(2025, 8, 1)),
            written('writer', date(2025, 7, 1))))
        self.assertEqual(
            aggregate_annual_sa108(forward[0], forward[1], option_forward),
            aggregate_annual_sa108(reverse[0], reverse[1], option_reverse))

    def test_same_implementation_supports_both_configured_years(self):
        current = share_subtotals((), tax_year=2025)
        previous = share_subtotals((), tax_year=2024)
        current_result = aggregate_annual_sa108(
            current[0], current[1], option_subtotal(tax_year=2025))
        previous_result = aggregate_annual_sa108(
            previous[0], previous[1], option_subtotal(tax_year=2024))
        self.assertEqual((current_result.tax_year_start,
                          previous_result.tax_year_start), (2025, 2024))

    def test_mixed_or_unsupported_tax_years_fail_closed(self):
        current = share_subtotals((), tax_year=2025)
        previous_options = option_subtotal(tax_year=2024)
        with self.assertRaisesRegex(Sa108ReportingError, 'different tax years'):
            aggregate_annual_sa108(current[0], current[1], previous_options)
        unsupported = tuple(replace(item, tax_year_start=2026)
                            for item in current)
        unsupported_options = replace(option_subtotal(), tax_year_start=2026)
        with self.assertRaisesRegex(Sa108ReportingError, 'No reviewed'):
            aggregate_annual_sa108(
                unsupported[0], unsupported[1], unsupported_options)


if __name__ == '__main__':
    unittest.main()
