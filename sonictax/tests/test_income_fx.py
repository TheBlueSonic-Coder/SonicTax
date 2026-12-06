# Copyright (C) 2026 TheBlueSonic-Coder
# SPDX-License-Identifier: GPL-3.0-only

import unittest
from datetime import date
from decimal import Decimal, getcontext
from types import SimpleNamespace

from cgt_db.income_fx import convert_income_events, CashFxDateReview
from cgt_matching.models import SourceRef, FxRate
from cgt_matching.preparation import MonthlyFxRate


class IncomeFxTests(unittest.TestCase):
    def test_explicit_friday_review_retains_both_dates_and_never_spreads_to_other_sources(self):
        saturday, friday = date(2026, 1, 24), date(2026, 1, 23)
        first = self.event('Withholding Tax', 'USD', '-10', saturday)
        review = CashFxDateReview(first.source, saturday, 'USD', friday,
            'User approved this source only', True)
        rate = FxRate('USD', friday, Decimal('.73287'), 'Immutable IBKR Friday', True)
        row, = convert_income_events((first,), {}, 'Reviewed date exception',
            'ibkr_trade_date', {('USD', friday): rate}, (review,))
        self.assertEqual(row.exact_gbp, Decimal('-7.32870'))
        self.assertEqual(row.event_date, saturday)
        self.assertEqual(row.fx_rate_date, friday)
        self.assertIn('User approved this source only', row.rate_provenance)
        other = self.event('Withholding Tax', 'USD', '-5', saturday)
        other.source = SourceRef('other', 'other-v')
        with self.assertRaisesRegex(ValueError, 'IBKR daily cash FX'):
            convert_income_events((first, other), {}, 'Event date', 'ibkr_trade_date',
                {('USD', friday): rate}, (review,))
        from dataclasses import replace
        for bad in (replace(review, reviewed=False), replace(review, currency='EUR'),
                    replace(review, event_date=friday), replace(review, rate_date=date(2026,1,26))):
            with self.assertRaisesRegex(ValueError, 'disagrees'):
                convert_income_events((first,), {}, 'Event date', 'ibkr_trade_date',
                    {('USD', friday): rate}, (bad,))

    def test_daily_cash_uses_event_date_and_retains_correction_fx(self):
        day = date(2026, 1, 24)
        event = self.event('Withholding Tax', 'USD', '-1.25', day)
        rate = FxRate('USD', day, Decimal('.75'), 'Immutable IBKR hash/locator', True)
        row, = convert_income_events((event,), {}, 'Original correction event date',
            'ibkr_trade_date', {('USD', day): rate})
        self.assertEqual(row.exact_gbp, Decimal('-.9375'))
        self.assertEqual(row.fx_rate_date, day)
        self.assertEqual(row.fx_method, 'ibkr_trade_date')
        self.assertEqual(row.rate_provenance, rate.source)

    def test_daily_missing_or_wrong_date_never_uses_monthly_or_previous_day(self):
        day = date(2024, 5, 2)
        wrong = FxRate('USD', date(2024, 5, 1), Decimal('.75'), 'IBKR', True)
        for rates in ({}, {('USD', day): wrong}):
            with self.assertRaisesRegex(ValueError, 'IBKR daily cash FX'):
                convert_income_events((self.event(),), self.rates(), 'Event date',
                    'ibkr_trade_date', rates)

    def event(self, kind='Dividends', currency='USD', amount='12.34', day=date(2024, 5, 2)):
        return SimpleNamespace(source=SourceRef('cash-1', 'version-2'),
            broker_type=kind, currency=currency, amount=Decimal(amount), event_date=day)

    def rates(self):
        return {('USD', '2024-05'): MonthlyFxRate('USD', '2024-05',
            Decimal('1.25'), 'Synthetic reviewed HMRC monthly source', True)}

    def test_monthly_conversion_retains_exact_and_explicit_rounded_amount(self):
        row, = convert_income_events((self.event(),), self.rates(),
            'Use event-date calendar month; HMRC monthly reference')
        self.assertEqual(row.gbp_per_unit, Decimal('0.8'))
        self.assertEqual(row.exact_gbp, Decimal('9.872'))
        self.assertEqual(row.rounded_gbp, Decimal('9.87'))
        self.assertEqual(row.rate_month, '2024-05')
        self.assertEqual(row.rate_provenance, 'Synthetic reviewed HMRC monthly source')
        self.assertIn('Unclassified', row.classification_status)

    def test_negative_withholding_and_gbp_identity_are_preserved(self):
        first = self.event('Withholding Tax', 'USD', '-1.25')
        second = self.event('Payment In Lieu Of Dividends', 'GBP', '2.675')
        second.source = SourceRef('cash-2', 'version-2')
        converted, identity = convert_income_events((first, second), self.rates(), 'Event date month')
        self.assertEqual(converted.exact_gbp, Decimal('-1.00'))
        self.assertEqual(identity.exact_gbp, Decimal('2.675'))
        self.assertEqual(identity.rounded_gbp, Decimal('2.68'))
        self.assertEqual(identity.rate_provenance, 'GBP source amount; identity conversion')

    def test_missing_month_or_reason_fails_without_fallback(self):
        with self.assertRaisesRegex(ValueError, 'Missing or invalid'):
            convert_income_events((self.event(day=date(2024, 6, 30)),), self.rates(), 'event month')
        with self.assertRaisesRegex(ValueError, 'explicit reason'):
            convert_income_events((self.event(),), self.rates(), ' ')

    def test_unreviewed_or_invalid_rate_fails(self):
        bad = {('USD', '2024-05'): MonthlyFxRate('USD', '2024-05',
            Decimal('1.25'), 'Synthetic', False)}
        with self.assertRaisesRegex(ValueError, 'Missing or invalid'):
            convert_income_events((self.event(),), bad, 'event month')

    def test_repeated_source_reference_is_rejected(self):
        with self.assertRaisesRegex(ValueError, 'unique source reference'):
            convert_income_events((self.event(), self.event()), self.rates(), 'event month')

    def test_calculation_precision_does_not_depend_on_ambient_decimal_context(self):
        previous = getcontext().prec
        try:
            getcontext().prec = 7
            first, = convert_income_events((self.event(),), self.rates(), 'event month')
            getcontext().prec = 60
            second, = convert_income_events((self.event(),), self.rates(), 'event month')
            self.assertEqual(first, second)
            self.assertEqual(first.exact_gbp, Decimal('9.872'))
        finally:
            getcontext().prec = previous

    def test_two_versions_of_one_canonical_record_cannot_be_counted_twice(self):
        other = self.event()
        other.source = SourceRef('cash-1', 'version-3')
        with self.assertRaisesRegex(ValueError, 'unique source reference'):
            convert_income_events((self.event(), other), self.rates(), 'event month')

    def test_invalid_amount_currency_and_rate_are_rejected(self):
        for amount in (1.5, Decimal('NaN'), Decimal('Infinity')):
            event = self.event()
            event.amount = amount
            with self.subTest(amount=amount), self.assertRaises(ValueError):
                convert_income_events((event,), self.rates(), 'event month')
        with self.assertRaises(ValueError):
            convert_income_events((self.event(currency='usd'),), self.rates(), 'event month')
        for units in (Decimal(0), Decimal('-1'), Decimal('NaN'), 1.25):
            rates = {('USD', '2024-05'): MonthlyFxRate('USD', '2024-05', units, 'Source', True)}
            with self.subTest(rate=units), self.assertRaises(ValueError):
                convert_income_events((self.event(),), rates, 'event month')

    def test_report_date_does_not_silently_select_another_month(self):
        event = self.event()
        event.report_date = date(2026, 1, 26)
        row, = convert_income_events((event,), self.rates(), 'Explicit event-date convention')
        self.assertEqual(row.rate_month, '2024-05')
        self.assertEqual(event.report_date, date(2026, 1, 26))

    def test_unrelated_cash_is_not_converted_into_income(self):
        self.assertEqual(convert_income_events((self.event(kind='Deposits & Withdrawals'),),
            {}, 'event month'), ())


if __name__ == '__main__':
    unittest.main()
