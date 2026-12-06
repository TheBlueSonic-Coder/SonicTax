# Copyright (C) 2026 TheBlueSonic-Coder
# SPDX-License-Identifier: GPL-3.0-only

import unittest
from decimal import Context, Decimal, ROUND_FLOOR, localcontext

from cgt_db.hs263 import (Hs263Error, Hs263Item, beneficial_order,
                          calculate_sequential_hs263, optimise_hs263)


def D(value):
    return Decimal(value)


def whole_pound_income_tax(income):
    return income.to_integral_value(rounding=ROUND_FLOOR) * D('.3375')


class Hs263Tests(unittest.TestCase):
    def test_highest_treaty_limited_rate_is_processed_first(self):
        items = (Hs263Item('low', D('100'), D('10')),
                 Hs263Item('high', D('50'), D('10')),
                 Hs263Item('middle', D('80'), D('12')))
        self.assertEqual(tuple(item.item_id for item in beneficial_order(items)),
                         ('high', 'middle', 'low'))

    def test_items_are_removed_successively_and_capped_individually(self):
        def liability(foreign):
            return foreign * D('.20')
        result = calculate_sequential_hs263(
            (Hs263Item('a', D('100'), D('25')),
             Hs263Item('b', D('50'), D('5'))),
            D('160'), liability, 'synthetic', 'exact')
        self.assertEqual(result.rows[0].item_id, 'a')
        self.assertEqual(result.rows[0].liability_with_item_gbp, D('32'))
        self.assertEqual(result.rows[0].liability_without_item_gbp, D('12'))
        self.assertEqual(result.rows[0].permitted_credit_gbp, D('20'))
        self.assertEqual(result.rows[0].uk_tax_restriction_gbp, D('5'))
        self.assertEqual(result.rows[1].liability_with_item_gbp, D('12'))
        self.assertEqual(result.permitted_credit_gbp, D('25'))
        self.assertEqual(result.closing_foreign_income_gbp, D('10'))

    def test_tax_year_rules_are_supplied_by_callback(self):
        item = (Hs263Item('x', D('10'), D('2')),)
        low = calculate_sequential_hs263(item, D('10'),
            lambda income: income * D('.10'), 'year-low', 'exact')
        high = calculate_sequential_hs263(item, D('10'),
            lambda income: income * D('.30'), 'year-high', 'exact')
        self.assertEqual(low.permitted_credit_gbp, D('1'))
        self.assertEqual(high.permitted_credit_gbp, D('2'))

    def test_equal_rates_have_stable_documented_ties(self):
        items = (Hs263Item('z', D('20'), D('2')),
                 Hs263Item('a', D('10'), D('1')),
                 Hs263Item('b', D('30'), D('3')))
        self.assertEqual(tuple(item.item_id for item in beneficial_order(items)),
                         ('b', 'z', 'a'))

    def test_invalid_source_population_fails_closed(self):
        with self.assertRaisesRegex(Hs263Error, 'exceeds'):
            calculate_sequential_hs263((Hs263Item('x', D('11'), D('1')),),
                D('10'), lambda value: value, '2024/25', 'exact')
        with self.assertRaisesRegex(Hs263Error, 'unique'):
            calculate_sequential_hs263(
                (Hs263Item('x', D('1'), D('0')), Hs263Item('x', D('1'), D('0'))),
                D('2'), lambda value: value, '2024/25', 'exact')

    def test_non_monotonic_liability_fails_closed(self):
        with self.assertRaisesRegex(Hs263Error, 'must not increase'):
            calculate_sequential_hs263((Hs263Item('x', D('1'), D('0')),),
                D('1'), lambda value: -value + D('2'), '2024/25', 'exact')

    def test_exhaustive_search_proves_best_order_below_the_general_bound(self):
        items = (Hs263Item('higher_rate', D('.30'), D('.06')),
                 Hs263Item('higher_cap', D('.70'), D('.10')))

        result = optimise_hs263(items, D('1'), whole_pound_income_tax,
                                '2024/25', 'whole_pound_return')

        # The first withdrawal reduces the whole-pound tax base from £1 to £0
        # in either order. Only the first item can receive any UK attribution.
        self.assertEqual(result.baseline_credit_gbp, D('.06'))
        self.assertEqual(result.schedule.permitted_credit_gbp, D('.10'))
        self.assertEqual(result.status, 'proven_maximum')
        self.assertEqual(tuple(row.item_id for row in result.schedule.rows),
                         ('higher_cap', 'higher_rate'))
        self.assertEqual(tuple(row.attributable_uk_tax_gbp for row in result.schedule.rows),
                         (D('.3375'), D('0')))

    def test_recurring_sources_cannot_cross_an_extra_whole_pound_boundary(self):
        with localcontext(Context(prec=200)):
            third = D(1) / D(3)
            two_thirds = D(2) / D(3)
        items = (Hs263Item('a', third, D('.30')),
                 Hs263Item('b', two_thirds, D('.50')),
                 Hs263Item('c', third, D('.20')))
        with localcontext(Context(prec=250)):
            opening = D(1) + sum((item.foreign_income_gbp for item in items), D(0))

        result = optimise_hs263(items, opening, whole_pound_income_tax,
                                '2024/25', 'whole_pound_return')

        # The exact endpoints are £2.33... and £1, so only one £1 block is
        # removed. A rounding residue cannot create a second block of UK tax.
        self.assertEqual(result.schedule.closing_foreign_income_gbp, D(1))
        self.assertEqual(result.schedule.attributable_uk_tax_gbp, D('.3375'))
        self.assertEqual(result.schedule.permitted_credit_gbp, D('.3375'))
        self.assertEqual(result.upper_bound_gbp, D('.3375'))
        self.assertEqual(result.status, 'proven_maximum')

    def test_optimiser_accepts_population_equal_to_high_precision_opening(self):
        with localcontext(Context(prec=200)):
            gross = (D(1) / D(3), D(5) / D(6))
            rounded_total = sum(gross, D(0))
        with localcontext(Context(prec=250)):
            opening = sum(gross, D(0))
            self.assertEqual(rounded_total - opening, D('4E-200'))
        items = (Hs263Item('a', gross[0], D('.01')), Hs263Item('b', gross[1], D('.01')))

        result = optimise_hs263(items, opening, whole_pound_income_tax,
                                '2024/25', 'whole_pound_return')

        self.assertEqual(result.schedule.opening_foreign_income_gbp, opening)
        self.assertEqual(result.schedule.closing_foreign_income_gbp, D(0))
        self.assertEqual(result.schedule.permitted_credit_gbp, D('.01'))
        self.assertEqual(result.status, 'proven_maximum')

    def test_large_search_proves_maximum_when_every_cap_is_attained(self):
        items = (Hs263Item('higher_rate', D('.25'), D('.06')),
                 Hs263Item('higher_cap', D('1.10'), D('.20')))
        items += tuple(Hs263Item(f'lower_rate_{index}', D('1'), D('.01'))
                       for index in range(5))

        result = optimise_hs263(items, D('7.30'), whole_pound_income_tax,
                                '2024/25', 'whole_pound_return')

        # Each £1 source takes its £.01 cap. Removing £1.10 before £.25
        # gives each smaller source one further £1 boundary and its full cap.
        self.assertEqual(result.baseline_credit_gbp, D('.25'))
        self.assertEqual(result.schedule.permitted_credit_gbp, D('.31'))
        self.assertEqual(result.upper_bound_gbp, D('.31'))
        self.assertEqual(result.status, 'proven_maximum')
        self.assertEqual(len(result.schedule.rows), 7)
        self.assertEqual(tuple(row.permitted_credit_gbp for row in result.schedule.rows[-2:]),
                         (D('.20'), D('.06')))

    def test_large_search_below_bound_does_not_claim_to_prove_maximum(self):
        items = tuple(Hs263Item(f'low_{index}', D('10'), D('.50'))
                      for index in range(10))
        items += tuple(Hs263Item(f'high_{index}', D('10'), D('2'))
                       for index in range(10))

        result = optimise_hs263(items, D('200'), lambda income: income * D('.10'),
                                '2024/25', 'exact_ledger')

        # Every £10 item can remove £1 of UK tax. The low group takes £5
        # and the high group takes £10 regardless of order.
        self.assertEqual(result.baseline_credit_gbp, D('15'))
        self.assertEqual(result.schedule.permitted_credit_gbp, D('15'))
        self.assertEqual(result.upper_bound_gbp, D('20'))
        self.assertEqual(result.status, 'best_order_found')
        self.assertEqual(tuple(row.item_id for row in result.schedule.rows),
                         tuple(item.item_id for item in beneficial_order(items)))


if __name__ == '__main__':
    unittest.main()
