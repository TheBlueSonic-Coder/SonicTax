# Copyright (C) 2026 TheBlueSonic-Coder
# SPDX-License-Identifier: GPL-3.0-only

"""Independent synthetic examples; no private broker or workbook figures."""
import unittest
import random
from unittest.mock import patch
from dataclasses import replace
from datetime import date, timedelta, datetime
from decimal import Decimal as D, localcontext
from itertools import permutations

from cgt_matching import (Coverage, MatchingError, OpeningPoolPosition, PoolKey,
                          SourceRef, Transaction, calculate)


KEY = PoolKey('owner', 'personal', 'company-A', 'ordinary')
START = date(2024, 1, 1)


def tx(name, day, side, quantity, gross, fees='0', key=KEY, account='A'):
    return Transaction(SourceRef(name, 'v1'), key, day, side, D(quantity), D(gross),
                       D(fees), account)


def run(rows, cutoff=date(2024, 6, 30), through=date(2024, 7, 30)):
    return calculate(rows, Coverage(START, through, True, True), cutoff)


class MatchingTests(unittest.TestCase):
    def test_same_day_aggregates_costs_quantities_and_fees(self):
        day = date(2024, 2, 1)
        result = run([tx('b1', day, 'buy', '2', '20', '2'),
                      tx('b2', day, 'buy', '3', '45', '3'),
                      tx('s1', day, 'sell', '1', '20', '1'),
                      tx('s2', day, 'sell', '3', '60', '2')])
        disposal = result.disposals[0]
        self.assertEqual(disposal.quantity, D('4'))
        self.assertEqual(disposal.gross_proceeds, D('80'))
        self.assertEqual(disposal.disposal_fees, D('3'))
        self.assertEqual(disposal.allowable_cost, D('56'))
        self.assertEqual(disposal.gain, D('21'))
        self.assertEqual(disposal.matches[0].rule, 'same_day')
        self.assertEqual(result.closing_pools[0].quantity, D('1'))
        self.assertEqual(result.closing_pools[0].cost, D('14'))

    def test_pool_average_partial_and_full_depletion(self):
        rows = [tx('b1', START, 'buy', '10', '100', '10'),
                tx('b2', date(2024, 1, 2), 'buy', '10', '300', '10'),
                tx('s1', date(2024, 3, 1), 'sell', '5', '150'),
                tx('s2', date(2024, 4, 1), 'sell', '15', '450')]
        result = run(rows)
        self.assertEqual([d.allowable_cost for d in result.disposals], [D('105'), D('315')])
        self.assertEqual([d.gain for d in result.disposals], [D('45'), D('135')])
        self.assertEqual(result.closing_pools[0].quantity, D('0'))
        self.assertEqual(result.closing_pools[0].cost, D('0'))

    def test_matching_priority_same_day_then_thirty_days_then_pool(self):
        sale = date(2024, 3, 1)
        result = run([tx('old', START, 'buy', '100', '100'),
                      tx('same', sale, 'buy', '10', '20'),
                      tx('sell', sale, 'sell', '50', '200'),
                      tx('later', sale + timedelta(days=10), 'buy', '20', '60')])
        d = result.disposals[0]
        self.assertEqual([(m.rule, m.quantity, m.cost) for m in d.matches],
                         [('same_day', D('10'), D('20')),
                          ('thirty_day', D('20'), D('60')),
                          ('section104', D('20'), D('20'))])
        self.assertEqual(d.gain, D('100'))
        self.assertEqual(result.closing_pools[0].cost, D('80'))

    def test_day_one_thirty_and_thirty_one_boundaries(self):
        sale = date(2024, 3, 1)
        for offset, rule, cost in ((1, 'thirty_day', '30'), (30, 'thirty_day', '30'),
                                   (31, 'section104', '10')):
            with self.subTest(offset=offset):
                r = run([tx('old', START, 'buy', '10', '10'),
                         tx('sale', sale, 'sell', '10', '40'),
                         tx('new', sale + timedelta(days=offset), 'buy', '10', '30')])
                self.assertEqual(r.disposals[0].matches[0].rule, rule)
                self.assertEqual(r.disposals[0].allowable_cost, D(cost))

    def test_global_same_day_priority_on_future_acquisition_date(self):
        sale, future = date(2024, 3, 1), date(2024, 3, 10)
        r = run([tx('old', START, 'buy', '100', '100'),
                 tx('sale1', sale, 'sell', '50', '200'),
                 tx('new', future, 'buy', '60', '180'),
                 tx('sale2', future, 'sell', '40', '200')])
        self.assertEqual([(m.rule, m.quantity) for m in r.disposals[0].matches],
                         [('thirty_day', D('20')), ('section104', D('30'))])
        self.assertEqual(r.disposals[1].allowable_cost, D('120'))
        self.assertEqual(r.closing_pools[0].quantity, D('70'))

    def test_earlier_disposal_gets_competing_later_acquisition_first(self):
        r = run([tx('old', START, 'buy', '100', '100'),
                 tx('s1', date(2024, 3, 1), 'sell', '40', '100'),
                 tx('s2', date(2024, 3, 2), 'sell', '40', '100'),
                 tx('new', date(2024, 3, 10), 'buy', '50', '150')])
        self.assertEqual(r.disposals[0].allowable_cost, D('120'))
        self.assertEqual(r.disposals[1].allowable_cost, D('60'))
        self.assertEqual(r.closing_pools[0].quantity, D('70'))

    def test_earliest_available_acquisition_is_used_first(self):
        r = run([tx('old', START, 'buy', '10', '10'),
                 tx('s', date(2024, 3, 1), 'sell', '6', '60'),
                 tx('b1', date(2024, 3, 2), 'buy', '4', '8'),
                 tx('b2', date(2024, 3, 3), 'buy', '4', '12')])
        self.assertEqual([(m.quantity, m.cost) for m in r.disposals[0].matches],
                         [(D('4'), D('8')), (D('2'), D('6'))])

    def test_month_leap_year_and_tax_year_boundaries(self):
        for sale, purchase in ((date(2024, 1, 31), date(2024, 3, 1)),
                               (date(2024, 2, 28), date(2024, 3, 29)),
                               (date(2024, 4, 5), date(2024, 5, 5))):
            with self.subTest(sale=sale):
                r = run([tx('old', START, 'buy', '1', '1'),
                         tx('s', sale, 'sell', '1', '5'), tx('new', purchase, 'buy', '1', '3')])
                self.assertEqual(r.disposals[0].matches[0].rule, 'thirty_day')

    def test_lookahead_same_day_reservation_is_audited_not_finalised(self):
        cutoff, future = date(2024, 3, 1), date(2024, 3, 10)
        r = run([tx('old', START, 'buy', '100', '100'), tx('s1', cutoff, 'sell', '50', '200'),
                 tx('new', future, 'buy', '60', '180'), tx('s2', future, 'sell', '40', '200')],
                cutoff=cutoff, through=cutoff + timedelta(days=40))
        self.assertEqual(len(r.disposals), 1)
        self.assertEqual(r.disposals[0].allowable_cost, D('90'))
        self.assertEqual(r.lookahead_reservations[0].quantity, D('40'))
        self.assertEqual(r.lookahead_reservations[0].cost, D('120'))
        self.assertEqual(r.closing_pools[0].quantity, D('70'))

    def test_lookahead_unmatched_purchase_does_not_enter_closing_pool(self):
        cutoff = date(2024, 3, 1)
        r = run([tx('old', START, 'buy', '10', '10'), tx('s', cutoff, 'sell', '5', '20'),
                 tx('new', date(2024, 3, 2), 'buy', '8', '24')], cutoff=cutoff)
        self.assertEqual(r.closing_pools[0].quantity, D('10'))
        self.assertEqual(r.acquisition_balances[-1].lookahead_quantity, D('3'))
        self.assertEqual(r.acquisition_balances[-1].lookahead_cost, D('9'))

    def test_pool_spans_accounts_for_one_owner(self):
        r = run([tx('b', START, 'buy', '5', '10', account='broker-A'),
                 tx('s', date(2024, 3, 1), 'sell', '5', '20', account='broker-B')])
        self.assertEqual(len(r.closing_pools), 1)
        self.assertEqual(r.disposals[0].gain, D('10'))

    def test_owner_capacity_company_and_class_keep_pools_separate(self):
        keys = [KEY, replace(KEY, owner_id='other'), replace(KEY, capacity='separate'),
                replace(KEY, company_id='other'), replace(KEY, share_class='preference')]
        r = run([tx('b' + str(i), START, 'buy', '1', str(i + 1), key=k)
                 for i, k in enumerate(keys)])
        self.assertEqual(len(r.closing_pools), 5)
        self.assertEqual(sum(p.cost for p in r.closing_pools), D('15'))

    def test_fractional_quantities_and_fees(self):
        r = run([tx('b', START, 'buy', '1.5', '15', '0.3'),
                 tx('s', date(2024, 3, 1), 'sell', '0.5', '8', '0.2')])
        self.assertEqual(r.disposals[0].allowable_cost, D('5.1'))
        self.assertEqual(r.disposals[0].gain, D('2.7'))
        self.assertEqual(r.closing_pools[0].cost, D('10.2'))

    def test_repeating_cost_allocations_and_final_remainder_conserve_cost(self):
        rows = [tx('b', START, 'buy', '3', '1')]
        rows += [tx('s' + str(i), date(2024, month, 1), 'sell', '1', '1')
                 for i, month in enumerate((2, 3, 4))]
        r = run(rows)
        with localcontext() as context:
            context.prec = 200
            self.assertEqual(sum(d.allowable_cost for d in r.disposals), D('1'))
        self.assertEqual(r.closing_pools[0].cost, D('0'))
        self.assertNotEqual(r.disposals[0].allowable_cost, D('0.33'))

    def test_input_order_does_not_change_results(self):
        rows = [tx('b', START, 'buy', '10', '10'),
                tx('s', date(2024, 3, 1), 'sell', '5', '20'),
                tx('later', date(2024, 3, 10), 'buy', '3', '9')]
        expected = run(rows)
        for ordering in permutations(rows):
            self.assertEqual(run(ordering), expected)

    def test_recalculation_is_deterministic_inputs_and_decimal_context_unchanged(self):
        rows = (tx('b', START, 'buy', '3', '1'), tx('s', date(2024, 3, 1), 'sell', '1', '1'))
        original = tuple(rows)
        with localcontext() as context:
            context.prec = 6
            first = run(rows)
            self.assertEqual(context.prec, 6)
        with localcontext() as context:
            context.prec = 60
            self.assertEqual(first, run(rows))
        self.assertEqual(rows, original)

    def test_every_match_and_movement_has_source_traceability(self):
        rows = [tx('old', START, 'buy', '10', '10'),
                tx('s', date(2024, 3, 1), 'sell', '5', '20')]
        r = run(rows)
        self.assertEqual(r.inputs, tuple(rows))
        self.assertEqual(r.disposals[0].source_refs, (rows[1].source,))
        self.assertEqual(r.disposals[0].matches[0].source_refs, (rows[0].source,))
        index = r.disposals[0].matches[0].pool_movement_index
        self.assertEqual(r.pool_movements[index].cost_before, D('10'))
        self.assertEqual(r.pool_movements[index].cost_after, D('5'))

    def test_acquisition_and_pool_conservation(self):
        r = run([tx('b', START, 'buy', '10', '10'),
                 tx('s', date(2024, 3, 1), 'sell', '7', '20'),
                 tx('b2', date(2024, 3, 10), 'buy', '3', '9')])
        for b in r.acquisition_balances:
            self.assertEqual(b.quantity, b.matched_quantity + b.pool_quantity + b.lookahead_quantity)
            self.assertEqual(b.cost, b.matched_cost + b.pool_cost + b.lookahead_cost)
        self.assertEqual(sum(m.quantity_change for m in r.pool_movements), r.closing_pools[0].quantity)
        self.assertEqual(sum(m.cost_change for m in r.pool_movements), r.closing_pools[0].cost)

    def test_pool_restarts_after_zero(self):
        r = run([tx('b1', START, 'buy', '5', '5'),
                 tx('s1', date(2024, 2, 1), 'sell', '5', '10'),
                 tx('b2', date(2024, 4, 1), 'buy', '2', '8')])
        self.assertEqual(r.closing_pools[0].quantity, D('2'))
        self.assertEqual(r.closing_pools[0].cost, D('8'))
        self.assertEqual(r.closing_pools[0].source_refs, (SourceRef('b2', 'v1'),))

    def test_no_disposals_and_empty_inputs(self):
        self.assertEqual(run([]).disposals, ())
        self.assertEqual(run([]).closing_pools, ())
        self.assertEqual(run([tx('b', START, 'buy', '1', '1')]).disposals, ())

    def test_missing_history_confirmation_or_uk_residence_rejected(self):
        for coverage in (Coverage(START, date(2024, 7, 30), False, True),
                         Coverage(START, date(2024, 7, 30), True, False)):
            with self.assertRaises(MatchingError):
                calculate([], coverage, date(2024, 6, 30))

    def test_reviewed_opening_pool_seeds_cost_quantity_and_audit_provenance(self):
        opening = OpeningPoolPosition(
            KEY, START, D('10'), D('100'), 'Workbook: opening balance row 2', True)
        result = calculate([tx('sale', date(2024, 3, 1), 'sell', '4', '80')],
            Coverage(START, date(2024, 7, 30), False, True, True), date(2024, 6, 30),
            (opening,))
        self.assertEqual(result.disposals[0].allowable_cost, D('40'))
        self.assertEqual(result.disposals[0].matches[0].rule, 'section104')
        self.assertEqual(result.disposals[0].matches[0].opening_provenance,
                         ('Workbook: opening balance row 2',))
        self.assertEqual((result.closing_pools[0].quantity,
                          result.closing_pools[0].cost), (D('6'), D('60')))
        self.assertEqual(result.closing_pools[0].opening_provenance,
                         ('Workbook: opening balance row 2',))
        self.assertEqual(result.pool_movements[0].kind, 'opening_balance')
        self.assertEqual(result.opening_positions, (opening,))

    def test_opening_pool_is_not_misdated_as_a_new_acquisition(self):
        opening = OpeningPoolPosition(KEY, START, D('10'), D('100'), 'reviewed input', True)
        sale_day, buy_day = date(2024, 3, 1), date(2024, 3, 20)
        result = calculate([
            tx('sale', sale_day, 'sell', '3', '90'),
            tx('later-buy', buy_day, 'buy', '3', '30'),
        ], Coverage(START, date(2024, 7, 30), False, True, True), date(2024, 6, 30),
            (opening,))
        self.assertEqual(result.disposals[0].matches[0].rule, 'thirty_day')
        self.assertEqual(result.disposals[0].matches[0].acquisition_date, buy_day)
        self.assertEqual(result.closing_pools[0].quantity, D('10'))
        self.assertEqual(result.closing_pools[0].cost, D('100'))

    def test_opening_balance_and_later_activity_conserve_pool_quantity_and_cost(self):
        opening = OpeningPoolPosition(KEY, START, D('10'), D('100'), 'reviewed input', True)
        result = calculate([
            tx('buy', date(2024, 2, 1), 'buy', '4', '80'),
            tx('sale', date(2024, 3, 1), 'sell', '7', '140'),
        ], Coverage(START, date(2024, 7, 30), False, True, True), date(2024, 6, 30),
            (opening,))
        self.assertEqual(result.closing_pools[0].quantity, D('7'))
        self.assertEqual(result.closing_pools[0].cost, D('90'))
        self.assertEqual(sum((row.quantity_change for row in result.pool_movements), D('0')),
                         result.closing_pools[0].quantity)
        self.assertEqual(sum((row.cost_change for row in result.pool_movements), D('0')),
                         result.closing_pools[0].cost)

    def test_opening_pool_requires_confirmed_complete_date_and_identity(self):
        base = OpeningPoolPosition(KEY, START, D('10'), D('100'), 'reviewed input', True)
        invalid = (
            replace(base, confirmed=False),
            replace(base, provenance=''),
            replace(base, as_of=date(2024, 1, 2)),
        )
        for opening in invalid:
            with self.subTest(opening=opening):
                with self.assertRaises(MatchingError):
                    calculate([], Coverage(START, date(2024, 7, 30), False, True, True),
                              date(2024, 6, 30), (opening,))
        with self.assertRaisesRegex(MatchingError, 'zero holdings'):
            calculate([], Coverage(START, date(2024, 7, 30), False, True),
                      date(2024, 6, 30))
        with self.assertRaisesRegex(MatchingError, 'complete reviewed starting-position'):
            calculate([], Coverage(START, date(2024, 7, 30), True, True, True),
                      date(2024, 6, 30), (base,))
        with self.assertRaisesRegex(MatchingError, 'Unsupported history dates'):
            old_start = date(2000, 1, 1)
            calculate([], Coverage(old_start, date(2024, 7, 30), False, True, True),
                date(2024, 6, 30), (replace(base, as_of=old_start),))

    def test_insufficient_lookahead_rejected(self):
        cutoff = date(2024, 3, 1)
        rows = [tx('b', START, 'buy', '1', '1'), tx('s', cutoff, 'sell', '1', '2')]
        with self.assertRaises(MatchingError):
            run(rows, cutoff=cutoff, through=cutoff + timedelta(days=29))
        self.assertEqual(len(run(rows, cutoff=cutoff, through=cutoff + timedelta(days=30)).disposals), 1)

    def test_later_acquisition_can_resolve_a_temporary_holding_deficit(self):
        sale = date(2024, 3, 1)
        result = run([tx('s', sale, 'sell', '1', '2'),
                      tx('b', sale + timedelta(days=31), 'buy', '1', '1')],
                     cutoff=sale)
        self.assertEqual(result.disposals[0].matches[0].rule, 'subsequent_acquisition')
        self.assertEqual(result.disposals[0].allowable_cost, D('1'))

    def test_unresolved_holding_deficit_is_rejected(self):
        sale = date(2024, 3, 1)
        with self.assertRaisesRegex(MatchingError, 'Negative final holding'):
            run([tx('s', sale, 'sell', '2', '4'),
                 tx('b', sale + timedelta(days=31), 'buy', '1', '1')],
                cutoff=sale)

    def test_same_day_buy_and_sell_can_be_supplied_in_any_order(self):
        day = date(2024, 3, 1)
        r = run([tx('s', day, 'sell', '1', '2'), tx('b', day, 'buy', '1', '1')])
        self.assertEqual(r.disposals[0].gain, D('1'))

    def test_unresolved_conflicts_and_duplicate_canonical_sources_rejected(self):
        row = tx('b', START, 'buy', '1', '1')
        with self.assertRaises(MatchingError):
            run([replace(row, unresolved_conflict=True)])
        for other in (row, replace(row, source=SourceRef('b', 'v2'))):
            with self.assertRaises(MatchingError):
                run([row, other])

    def test_unsupported_events_instruments_and_currency_rejected(self):
        row = tx('b', START, 'buy', '1', '1')
        for changes in (dict(event='exercise'), dict(event='split'), dict(event='transfer'),
                        dict(instrument='option'), dict(currency='USD'), dict(side='short')):
            with self.subTest(changes=changes):
                with self.assertRaises(MatchingError):
                    run([replace(row, **changes)])

    def test_non_decimal_invalid_and_nonfinite_values_rejected(self):
        row = tx('b', START, 'buy', '1', '1')
        for changes in (dict(quantity=1.0), dict(gross=1), dict(fees='1'),
                        dict(quantity=D('0')), dict(quantity=D('-1')), dict(gross=D('-1')),
                        dict(fees=D('-1')), dict(quantity=D('NaN')), dict(gross=D('Infinity'))):
            with self.subTest(changes=changes):
                with self.assertRaises(MatchingError):
                    run([replace(row, **changes)])

    def test_invalid_identity_dates_and_coverage_rejected(self):
        row = tx('b', START, 'buy', '1', '1')
        for changes in (dict(account_id=''), dict(source=SourceRef('', 'v1')),
                        dict(source=SourceRef('b', '')), dict(key=replace(KEY, company_id=' ')),
                        dict(trade_date=datetime(2024, 1, 1)), dict(trade_date=date(2023, 12, 31)),
                        dict(trade_date=date(2025, 1, 1))):
            with self.subTest(changes=changes):
                with self.assertRaises(MatchingError):
                    run([replace(row, **changes)])
        with self.assertRaises(MatchingError):
            calculate([], Coverage(date(2000, 1, 1), date(2024, 7, 30), True, True), date(2024, 6, 30))

    def test_documented_numeric_limits_are_enforced_without_silent_rounding(self):
        row = tx('b', START, 'buy', '1', '1')
        for changes in (dict(quantity=D('1e24')), dict(gross=D('1e24')),
                        dict(quantity=D('1e-19')), dict(fees=D('1e-19'))):
            with self.subTest(changes=changes):
                with self.assertRaises(MatchingError):
                    run([replace(row, **changes)])
        tiny = run([replace(row, quantity=D('1e-18'), gross=D('1.000000000000000000000'))])
        self.assertEqual(tiny.closing_pools[0].cost, D('1'))

    def test_loss_and_fees_exceeding_gross_proceeds(self):
        r = run([tx('b', START, 'buy', '1', '10', '1'),
                 tx('s', date(2024, 3, 1), 'sell', '1', '1', '2')])
        self.assertEqual(r.disposals[0].gain, D('-12'))
        self.assertEqual(r.disposals[0].allowable_cost, D('11'))

    def test_zero_acquisition_cost_is_preserved(self):
        r = run([tx('b', START, 'buy', '3', '0'),
                 tx('s', date(2024, 3, 1), 'sell', '1', '1')])
        self.assertEqual(r.disposals[0].allowable_cost, D('0'))
        self.assertEqual(r.closing_pools[0].cost, D('0'))
        self.assertEqual(r.closing_pools[0].quantity, D('2'))

    def test_outputs_are_immutable(self):
        from dataclasses import FrozenInstanceError
        r = run([tx('b', START, 'buy', '1', '1')])
        with self.assertRaises(FrozenInstanceError):
            r.closing_pools[0].cost = D('99')

    def test_lookahead_requirement_covers_disposals_beyond_requested_cutoff(self):
        cutoff, later_sale = date(2024, 3, 1), date(2024, 4, 10)
        rows = [tx('b', START, 'buy', '10', '10'),
                tx('s1', cutoff, 'sell', '1', '2'),
                tx('s2', later_sale, 'sell', '1', '2')]
        with self.assertRaisesRegex(MatchingError, 'last supplied disposal'):
            run(rows, cutoff=cutoff, through=later_sale + timedelta(days=29))
        result = run(rows, cutoff=cutoff, through=later_sale + timedelta(days=30))
        self.assertEqual(len(result.disposals), 1)

    def test_annual_coverage_reserves_later_thirty_day_claims_before_residual_match(self):
        cutoff = date(2024, 4, 5)
        later_sale = cutoff + timedelta(days=30)
        competing_acquisition = later_sale + timedelta(days=1)
        residual_acquisition = later_sale + timedelta(days=2)
        rows = [tx('sale', cutoff, 'sell', '5', '100'),
                tx('later-sale', later_sale, 'sell', '5', '200'),
                tx('reserved', competing_acquisition, 'buy', '5', '50')]
        # The only supplied purchase is reserved for the later sale. The annual
        # residual still needs evidence of an unreserved subsequent acquisition.
        with self.assertRaisesRegex(MatchingError, 'subsequent acquisitions'):
            calculate(rows, Coverage(START, competing_acquisition, True, True), cutoff,
                      later_sales_are_reservations=True)
        rows.append(tx('residual', residual_acquisition, 'buy', '5', '75'))
        result = calculate(rows, Coverage(START, residual_acquisition, True, True), cutoff,
                           later_sales_are_reservations=True)
        disposal, = result.disposals
        match, = disposal.matches
        self.assertEqual((match.rule, match.acquisition_date, match.cost),
                         ('subsequent_acquisition', residual_acquisition, D('75')))
        self.assertEqual(disposal.gain, D('25'))
        reservation, = result.lookahead_reservations
        self.assertEqual((reservation.trade_date, reservation.quantity, reservation.cost),
                         (competing_acquisition, D('5'), D('50')))

    def test_subsequent_acquisition_after_day_thirty_matches_residual(self):
        sale2 = date(2024, 2, 25)
        later = sale2 + timedelta(days=31)
        result = run([tx('sale2', sale2, 'sell', '10', '250'),
                      tx('later', later, 'buy', '10', '300')],
                     cutoff=sale2)
        disposal = result.disposals[0]
        self.assertEqual([(m.rule, m.quantity, m.cost, m.acquisition_date)
                          for m in disposal.matches],
                         [('subsequent_acquisition', D('10'), D('300'), later)])
        self.assertEqual(disposal.allowable_cost, D('300'))
        self.assertEqual(result.closing_pools[0].quantity, D('0'))
        balance = next(b for b in result.acquisition_balances if b.source_refs == (SourceRef('later', 'v1'),))
        self.assertEqual(balance.matched_quantity, D('10'))
        self.assertEqual(balance.lookahead_quantity, D('0'))

    def test_subsequent_acquisitions_use_earliest_first_and_partial_costs(self):
        sale = date(2024, 2, 25)
        first, second = sale + timedelta(days=31), sale + timedelta(days=39)
        result = run([tx('sale2', sale, 'sell', '8', '250'),
                      tx('later1', first, 'buy', '3', '30'),
                      tx('later2', second, 'buy', '10', '200')],
                     cutoff=date(2024, 4, 30))
        matches = result.disposals[0].matches
        self.assertEqual([(m.rule, m.quantity, m.cost, m.acquisition_date)
                          for m in matches],
                         [('subsequent_acquisition', D('3'), D('30'), first),
                          ('subsequent_acquisition', D('5'), D('100'), second)])
        balance = next(b for b in result.acquisition_balances
                       if b.source_refs == (SourceRef('later2', 'v1'),))
        self.assertEqual((balance.matched_quantity, balance.matched_cost,
                          balance.pool_quantity, balance.pool_cost),
                         (D('5'), D('100'), D('5'), D('100')))
        for acquisition in result.acquisition_balances:
            self.assertEqual(acquisition.quantity,
                             acquisition.matched_quantity + acquisition.pool_quantity +
                             acquisition.lookahead_quantity)
            self.assertEqual(acquisition.cost,
                             acquisition.matched_cost + acquisition.pool_cost +
                             acquisition.lookahead_cost)

    def test_competing_residual_disposals_take_later_acquisitions_chronologically(self):
        sale1, sale2 = date(2024, 2, 25), date(2024, 2, 26)
        first = sale2 + timedelta(days=31)
        second = first + timedelta(days=1)
        result = run([tx('sale1', sale1, 'sell', '4', '100'),
                      tx('sale2', sale2, 'sell', '4', '100'),
                      tx('later1', first, 'buy', '5', '50'),
                      tx('later2', second, 'buy', '3', '60')], cutoff=sale2)
        self.assertEqual([(m.rule, m.quantity, m.cost) for m in result.disposals[0].matches],
                         [('subsequent_acquisition', D('4'), D('40'))])
        self.assertEqual([(m.rule, m.quantity, m.cost) for m in result.disposals[1].matches],
                         [('subsequent_acquisition', D('1'), D('10')),
                          ('subsequent_acquisition', D('3'), D('60'))])

    def test_same_day_and_thirty_day_claims_precede_subsequent_stage(self):
        sale = date(2024, 2, 25)
        future_sale = sale + timedelta(days=31)
        result = run([tx('sale1', sale, 'sell', '5', '100'),
                      tx('shared', future_sale, 'buy', '5', '50'),
                      tx('future_sale', future_sale, 'sell', '10', '200'),
                      tx('later30', future_sale + timedelta(days=1), 'buy', '5', '75'),
                      tx('later_stage4', future_sale + timedelta(days=31), 'buy', '5', '100')],
                     cutoff=future_sale)
        self.assertEqual([(m.rule, m.quantity, m.cost)
                          for m in result.disposals[0].matches],
                         [('subsequent_acquisition', D('5'), D('100'))])
        self.assertEqual([(m.rule, m.quantity, m.cost)
                          for m in result.disposals[1].matches],
                         [('same_day', D('5'), D('50')),
                          ('thirty_day', D('5'), D('75'))])
        self.assertEqual(result.lookahead_reservations, ())

    def test_unmatched_residual_after_declared_complete_history_is_rejected(self):
        sale = date(2024, 1, 25)
        rows = [tx('sale1', sale, 'sell', '5', '100'),
                tx('later', sale + timedelta(days=31), 'buy', '4', '80')]
        with self.assertRaisesRegex(MatchingError, 'subsequent acquisitions'):
            run(rows, cutoff=sale, through=sale + timedelta(days=31))

    def test_database_connections_are_never_used(self):
        with patch('sqlite3.connect', side_effect=AssertionError('Database access forbidden')):
            self.assertEqual(run([tx('b', START, 'buy', '1', '1')]).closing_pools[0].cost, D('1'))

    def test_mixed_same_day_and_thirty_day_cost_remainders_conserve_acquisition(self):
        sale = date(2024, 3, 1)
        r = run([tx('old', START, 'buy', '3', '3'),
                 tx('s', sale, 'sell', '1', '2'),
                 tx('new', date(2024, 3, 10), 'buy', '3', '1'),
                 tx('same', date(2024, 3, 10), 'sell', '1', '2')])
        balance = r.acquisition_balances[-1]
        with localcontext() as context:
            context.prec = 200
            self.assertEqual(balance.matched_cost + balance.pool_cost, D('1'))
            self.assertEqual(balance.matched_quantity + balance.pool_quantity, D('3'))

    def test_hmrc_example_two_quantities_with_independent_assumed_gbp_costs(self):
        # CG51560 example 2 supplies quantities. GBP costs here are synthetic:
        # 500 later shares cost 1000; 1200 pooled shares cost 1200.
        r = run([tx('old', START, 'buy', '2500', '2500'),
                 tx('sale', date(2024, 3, 27), 'sell', '1700', '3400'),
                 tx('later', date(2024, 3, 30), 'buy', '500', '1000')])
        self.assertEqual(r.disposals[0].allowable_cost, D('2200'))
        self.assertEqual(r.disposals[0].gain, D('1200'))
        self.assertEqual(r.closing_pools[0].quantity, D('1300'))
        self.assertEqual(r.closing_pools[0].cost, D('1300'))

    def test_varied_long_only_histories_conserve_total_quantity_and_cost(self):
        # Independent aggregate accounting identities, not expected matches
        # generated by a second copy of the matching algorithm.
        for seed in range(10):
            rng = random.Random(seed)
            rows = [tx('opening', START, 'buy', '20', '200', '1')]
            held = 20
            for index in range(1, 21):
                side = 'buy' if not held or rng.randrange(2) else 'sell'
                quantity = rng.randint(1, 5) if side == 'buy' else rng.randint(1, min(held, 5))
                held += quantity if side == 'buy' else -quantity
                rows.append(tx('r' + str(index), START + timedelta(days=5 * index), side,
                               str(quantity), str(quantity * rng.randint(1, 20)), '0.1'))
            r = run(rows)
            with localcontext() as context:
                context.prec = 200
                spent = sum((t.gross + t.fees for t in rows if t.side == 'buy'), D('0'))
                allocated = sum((d.allowable_cost for d in r.disposals), D('0'))
                self.assertEqual(spent, allocated + r.closing_pools[0].cost)
                self.assertEqual(r.closing_pools[0].quantity, D(held))


if __name__ == '__main__':
    unittest.main()
