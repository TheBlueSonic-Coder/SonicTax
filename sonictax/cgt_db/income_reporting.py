"""Source-driven UK income reporting inputs, explicitly before tax relief.

Reviewed classifications and period decisions are inputs. Workbook calculated
totals are not. Foreign withholding is an attributed reporting input only and
is not a foreign tax credit relief calculation.
"""
from dataclasses import dataclass
from decimal import Decimal
from typing import Tuple

from cgt_matching.models import SourceRef
from cgt_db.cash_ledger import CashEvent, DISTRIBUTION_TYPES
from cgt_db.income_fx import IncomeFxConversion


TAXABLE_DIVIDEND = 'taxable_dividend'
TAXABLE_FUND_INTEREST = 'taxable_fund_interest'
UK_REIT_PID = 'uk_reit_pid'
FOREIGN_WITHHOLDING = 'foreign_withholding'
UK_PID_TAX = 'uk_pid_tax'
REPORTING_CATEGORIES = (TAXABLE_DIVIDEND, TAXABLE_FUND_INTEREST, UK_REIT_PID,
                        FOREIGN_WITHHOLDING, UK_PID_TAX)


class IncomeReportingError(ValueError):
    pass


@dataclass(frozen=True)
class IncomeReportingDecision:
    source: SourceRef
    uk_period: str
    category: str
    classification: str
    decision_reference: str
    reviewed: bool


@dataclass(frozen=True)
class IncomeReportingTotals:
    uk_period: str
    taxable_dividends_gbp: Decimal
    pid_net_cash_gbp: Decimal
    pid_tax_gbp: Decimal
    pid_gross_gbp: Decimal
    foreign_withholding_signed_gbp: Decimal
    foreign_withholding_reporting_gbp: Decimal
    distribution_count: int
    withholding_count: int
    status: str = 'Reporting inputs only; foreign tax credit relief not calculated'


def calculate_income_reporting_totals(events, conversions, decisions):
    """Aggregate exact converted sources using reviewed UK decisions.

    All supported distribution/withholding events supplied to this function
    require exactly one reviewed decision. UK PID tax remains separate from
    foreign withholding. Positive foreign-withholding output represents the
    net cash tax charge, including confirmed refunds/reversals.
    """
    event_map = {}
    for event in events:
        if not isinstance(event, CashEvent) or event.source in event_map:
            raise IncomeReportingError('Events must be unique cash source records')
        if event.broker_type in DISTRIBUTION_TYPES + ('Withholding Tax',):
            event_map[event.source] = event
    conversion_map = {}
    for conversion in conversions:
        if not isinstance(conversion, IncomeFxConversion) or conversion.source in conversion_map:
            raise IncomeReportingError('Conversions must be unique income conversion rows')
        conversion_map[conversion.source] = conversion
    decision_map = {}
    for decision in decisions:
        if not isinstance(decision, IncomeReportingDecision) or decision.source in decision_map:
            raise IncomeReportingError('Decisions must be unique income reporting inputs')
        if (not decision.reviewed or decision.category not in REPORTING_CATEGORIES or
                not decision.uk_period.strip() or not decision.classification.strip() or
                not decision.decision_reference.strip()):
            raise IncomeReportingError('Income reporting decisions must be explicit and reviewed')
        decision_map[decision.source] = decision
    if set(event_map) != set(conversion_map) or set(event_map) != set(decision_map):
        raise IncomeReportingError('Every reporting source needs one conversion and reviewed decision')

    totals = {}
    for source, event in event_map.items():
        conversion, decision = conversion_map[source], decision_map[source]
        if conversion.broker_type != event.broker_type:
            raise IncomeReportingError('Conversion type disagrees with source event')
        distribution = event.broker_type in DISTRIBUTION_TYPES
        if distribution and decision.category not in (TAXABLE_DIVIDEND, TAXABLE_FUND_INTEREST, UK_REIT_PID):
            raise IncomeReportingError('Distribution has a withholding classification')
        if not distribution and decision.category not in (FOREIGN_WITHHOLDING, UK_PID_TAX):
            raise IncomeReportingError('Withholding has a distribution classification')
        values = totals.setdefault(decision.uk_period, dict(
            taxable=Decimal(0), pid_net=Decimal(0), pid_tax=Decimal(0),
            foreign=Decimal(0), distributions=0, withholding=0))
        if decision.category == TAXABLE_DIVIDEND:
            values['taxable'] += conversion.exact_gbp
            values['distributions'] += 1
        elif decision.category == TAXABLE_FUND_INTEREST:
            values['distributions'] += 1
        elif decision.category == UK_REIT_PID:
            values['pid_net'] += conversion.exact_gbp
            values['distributions'] += 1
        elif decision.category == UK_PID_TAX:
            if conversion.exact_gbp > 0:
                raise IncomeReportingError('UK PID tax source must be a charge or zero')
            values['pid_tax'] -= conversion.exact_gbp
            values['withholding'] += 1
        else:
            values['foreign'] += conversion.exact_gbp
            values['withholding'] += 1

    result = []
    for period, values in sorted(totals.items()):
        foreign_reporting = -values['foreign']
        if foreign_reporting < 0:
            raise IncomeReportingError('Net foreign withholding is a refund; reporting review required')
        result.append(IncomeReportingTotals(period, values['taxable'],
            values['pid_net'], values['pid_tax'], values['pid_net'] + values['pid_tax'],
            values['foreign'], foreign_reporting, values['distributions'],
            values['withholding']))
    return tuple(result)
