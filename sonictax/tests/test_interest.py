# Copyright (C) 2026 TheBlueSonic-Coder
# SPDX-License-Identifier: GPL-3.0-only

import unittest
from dataclasses import replace
from datetime import date
from decimal import Decimal, getcontext

from cgt_db.cash_ledger import CashEvent, CashLedger
from cgt_db.income_fx import convert_income_events
from cgt_db.interest import (DEBIT_INTEREST, EXCLUDED, ORDINARY_INTEREST,
    SECURITIES_LENDING_INTEREST, TAXABLE, InterestCalculationError,
    InterestDecision, calculate_interest)
from cgt_matching.database import AccountAssignment, SourceOccurrence
from cgt_matching.models import SourceRef
from cgt_matching.preparation import MonthlyFxRate


def event(identifier, kind='Broker Interest Received', currency='USD',
          amount='10', day=date(2024, 5, 3), lending=False):
    description = ('USD IBKR MANAGED SECURITIES (SYEP) INTEREST FOR APR-2024'
                   if lending else 'USD CREDIT INT FOR APR-2024')
    if kind == 'Broker Interest Paid':
        description = 'USD DEBIT INT FOR APR-2024'
    return CashEvent(SourceRef(identifier, identifier + '-v'), 'U1', identifier,
        kind, currency, Decimal(amount), day, None, None, '', '', '',
        (('description', description),))


def decision(row, category=ORDINARY_INTEREST, treatment=TAXABLE, year=2024):
    return InterestDecision(row.source, year, category, treatment,
        'Reviewed historical interest classification', 'Review row ' + row.source.canonical_id,
        True)


def rate(month='2024-05'):
    return MonthlyFxRate('USD', month, Decimal('1.25'), 'Reviewed units', True,
        Decimal('0.8000000000'), 'gbp_per_foreign_currency_unit',
        'decimal_places:10', 'HMRC monthly source', 'Reviewed FX table row')


def ledger(*events):
    occurrences = tuple(SourceOccurrence(row.source, 'a' * 64,
        'statement/{}'.format(row.source.canonical_id)) for row in events)
    return CashLedger(tuple(events), occurrences, (), ('a' * 64,),
        (('U1', AccountAssignment('owner', 'personal-taxable', True)),),
        (('U1', ((date(2024, 4, 6), date(2025, 5, 7)),)),))


class InterestTests(unittest.TestCase):
    def test_explicit_observed_period_calculates_without_claiming_full_year_evidence(self):
        row=event('observed',currency='GBP',amount='12.345')
        later=event('later',currency='GBP',day=date(2024,8,1))
        end=date(2024,6,30)
        result=calculate_interest(ledger(row,later),2024,end,{},(decision(row),),period_end=end)
        self.assertEqual(result.taxable_interest_gbp,Decimal('12.345'))
        self.assertEqual(result.evidence_cutoff,end)
        self.assertEqual(len(result.facts),1)
        with self.assertRaisesRegex(InterestCalculationError,'complete tax year'):
            calculate_interest(ledger(row),2024,end,{},(decision(row),))
        with self.assertRaisesRegex(InterestCalculationError,'must equal'):
            calculate_interest(ledger(row),2024,date(2025,4,5),{},(decision(row),),period_end=end)
        with self.assertRaisesRegex(InterestCalculationError,'within the tax year'):
            calculate_interest(ledger(row),2024,end,{},(decision(row),),period_end=date(2024,4,5))

    def test_daily_interest_uses_exact_original_event_rate_and_preserves_decision(self):
        from cgt_matching.models import FxRate
        row = event('daily')
        rates = {('USD', row.event_date): FxRate('USD', row.event_date,
            Decimal('.73'), 'Immutable IBKR rate hash/locator', True)}
        result = calculate_interest(ledger(row), 2024, date(2025, 4, 5), {},
            (decision(row),), 'ibkr_trade_date', rates)
        self.assertEqual(result.taxable_interest_gbp, row.amount * Decimal('.73'))
        self.assertEqual(result.facts[0].fx_rate_date, row.event_date)
        self.assertEqual(result.facts[0].fx_method, 'ibkr_trade_date')
        with self.assertRaisesRegex(InterestCalculationError, 'IBKR daily cash FX'):
            calculate_interest(ledger(row), 2024, date(2025, 4, 5),
                {('USD', '2024-05'): rate()}, (decision(row),), 'ibkr_trade_date', {})

    def calculate(self, rows, decisions=None, rates=None, cutoff=date(2025, 4, 5)):
        return calculate_interest(ledger(*rows), 2024, cutoff,
            {('USD', '2024-05'): rate()} if rates is None else rates,
            tuple(decision(row) for row in rows) if decisions is None else decisions)

    def test_gbp_and_reviewed_foreign_credit_interest(self):
        usd = event('usd')
        gbp = event('gbp', currency='GBP', amount='2.50')
        result = self.calculate((usd, gbp))
        by_source = {item.source.canonical_id: item for item in result.facts}
        self.assertEqual(result.taxable_interest_gbp, Decimal('10.5000000000'))
        self.assertEqual(by_source['usd'].units_per_gbp, Decimal('1.25'))
        self.assertEqual(by_source['usd'].gbp_per_unit, Decimal('0.8000000000'))
        self.assertEqual(by_source['gbp'].rate_provenance,
                         'GBP source amount; identity conversion')

    def test_ordinary_and_securities_lending_are_separate(self):
        ordinary = event('ordinary', amount='3')
        lending = event('lending', amount='4', lending=True)
        result = self.calculate((lending, ordinary), (
            decision(lending, SECURITIES_LENDING_INTEREST), decision(ordinary)))
        self.assertEqual(result.ordinary_interest_gbp, Decimal('2.4000000000'))
        self.assertEqual(result.securities_lending_interest_gbp, Decimal('3.2000000000'))
        self.assertEqual(tuple(item.source.canonical_id for item in result.facts),
                         ('lending', 'ordinary'))

    def test_debit_interest_is_visible_and_never_reduces_taxable_interest(self):
        credit = event('credit')
        debit = event('debit', 'Broker Interest Paid', amount='-20')
        result = self.calculate((credit, debit), (
            decision(credit), decision(debit, DEBIT_INTEREST, EXCLUDED)))
        self.assertEqual(result.taxable_interest_gbp, Decimal('8.0000000000'))
        self.assertEqual(len(result.exclusions), 1)
        self.assertEqual(result.exclusions[0].exact_gbp, Decimal('-16.0000000000'))

    def test_effective_month_and_evidence_cutoff_fail_closed(self):
        june = event('june', day=date(2024, 6, 3))
        with self.assertRaisesRegex(InterestCalculationError, 'Missing or conflicting'):
            self.calculate((june,))
        with self.assertRaisesRegex(InterestCalculationError, 'complete tax year'):
            self.calculate((event('one'),), cutoff=date(2025, 4, 4))

    def test_missing_conflicting_and_unreviewed_classifications_fail(self):
        row = event('one')
        with self.assertRaisesRegex(InterestCalculationError, 'exactly one'):
            self.calculate((row,), ())
        with self.assertRaisesRegex(InterestCalculationError, 'unique'):
            self.calculate((row,), (decision(row), decision(row)))
        with self.assertRaisesRegex(InterestCalculationError, 'reviewed'):
            self.calculate((row,), (replace(decision(row), reviewed=False),))

    def test_category_must_agree_with_source_and_debit_policy(self):
        lending = event('lending', lending=True)
        with self.assertRaisesRegex(InterestCalculationError, 'description'):
            self.calculate((lending,), (decision(lending),))
        debit = event('debit', 'Broker Interest Paid', amount='-1')
        with self.assertRaisesRegex(InterestCalculationError, 'non-deducted'):
            self.calculate((debit,), (decision(debit),))

    def test_duplicate_selected_source_and_missing_provenance_fail(self):
        first = event('same')
        second = replace(event('other'), source=SourceRef('same', 'other-v'))
        with self.assertRaisesRegex(InterestCalculationError, 'unique canonical'):
            self.calculate((first, second), (decision(first), decision(second)))
        empty = replace(ledger(first), source_occurrences=())
        with self.assertRaisesRegex(InterestCalculationError, 'provenance'):
            calculate_interest(empty, 2024, date(2025, 4, 5),
                {('USD', '2024-05'): rate()}, (decision(first),))

    def test_reviewed_rate_precision_and_determinism_ignore_decimal_context(self):
        row = event('one', amount='1.23456789')
        original = getcontext().prec
        try:
            getcontext().prec = 6
            first = self.calculate((row,))
            getcontext().prec = 60
            second = self.calculate((row,))
        finally:
            getcontext().prec = original
        self.assertEqual(first, second)
        self.assertEqual(first.taxable_interest_gbp, Decimal('0.987654312000000000'))

    def test_invalid_or_old_rate_representation_fails_closed(self):
        row = event('one')
        old = MonthlyFxRate('USD', '2024-05', Decimal('1.25'), 'Old input', True)
        with self.assertRaises(InterestCalculationError):
            self.calculate((row,), rates={('USD', '2024-05'): old})
        with self.assertRaises(InterestCalculationError):
            self.calculate((row,), rates={('USD', '2024-05'):
                replace(rate(), reviewed_gbp_per_unit=Decimal('0.8000000001'))})

    def test_existing_income_conversion_scope_is_unchanged(self):
        interest = event('interest')
        self.assertEqual(convert_income_events((interest,), {}, 'event month'), ())
        dividend = replace(interest, broker_type='Dividends')
        converted, = convert_income_events((dividend,),
            {('USD', '2024-05'): MonthlyFxRate('USD', '2024-05',
                Decimal('1.25'), 'Reviewed units', True)}, 'event month')
        self.assertEqual(converted.exact_gbp, Decimal('8'))

    def test_sources_and_occurrences_are_preserved_immutably(self):
        row = event('one')
        source_ledger = ledger(row)
        before = repr(source_ledger)
        result = calculate_interest(source_ledger, 2024, date(2025, 4, 5),
            {('USD', '2024-05'): rate()}, (decision(row),))
        self.assertEqual(repr(source_ledger), before)
        self.assertEqual(result.facts[0].source, row.source)
        self.assertEqual(result.facts[0].source_occurrences,
                         source_ledger.source_occurrences)


if __name__ == '__main__':
    unittest.main()
