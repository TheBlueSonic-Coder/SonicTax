"""Explicit HMRC monthly conversion inputs for source cash income records.

This module prepares GBP comparison inputs only. It does not decide the UK
income category, tax year, foreign tax credit, or treatment of payment in lieu.
"""
from dataclasses import dataclass
from datetime import date
from decimal import Context, Decimal, ROUND_HALF_UP, localcontext
import re

from cgt_matching.models import SourceRef
from cgt_matching.models import FxRate

from cgt_matching.preparation import MonthlyFxRate


INCOME_TYPES = ('Dividends', 'Payment In Lieu Of Dividends', 'Withholding Tax')
ROUNDING_METHOD = 'ROUND_HALF_UP to GBP 0.01 per source event; high-precision result retained'


@dataclass(frozen=True)
class CashFxDateReview:
    source: SourceRef
    event_date: date
    currency: str
    rate_date: date
    decision_reference: str
    reviewed: bool


@dataclass(frozen=True)
class IncomeFxConversion:
    source: SourceRef
    broker_type: str
    event_date: date
    source_currency: str
    source_amount: Decimal
    rate_month: str
    rate_reason: str
    units_per_gbp: Decimal
    gbp_per_unit: Decimal
    # High-precision Decimal result of division; repeating reciprocals are an
    # approximation at the documented context precision, not a finite exact rational.
    exact_gbp: Decimal
    rounded_gbp: Decimal
    rate_provenance: str
    classification_status: str = 'Unclassified source input; UK treatment requires review'
    fx_method: str = 'hmrc_monthly'
    fx_rate_date: object = None


def convert_income_events(events, monthly_rates, rate_reason,
                          fx_method='hmrc_monthly', daily_rates=None,
                          fx_date_reviews=()):
    """Convert exact source amounts using explicitly reviewed monthly rates.

    ``monthly_rates`` maps (currency, YYYY-MM) to the adapter's reviewed
    ``MonthlyFxRate``. GBP rows use a fixed 1:1 rate. No date fallback occurs.
    """
    if not isinstance(rate_reason, str) or not rate_reason.strip():
        raise ValueError('An explicit reason for the monthly FX date choice is required')
    if fx_method not in ('hmrc_monthly', 'ibkr_trade_date'):
        raise ValueError('Unsupported income FX method')
    events = tuple(events)
    reviews = cash_fx_date_reviews(events, fx_date_reviews)
    if reviews and fx_method != 'ibkr_trade_date':
        raise ValueError('Cash FX date reviews apply only to IBKR daily FX')
    result, seen = [], set()
    for event in events:
        if event.broker_type not in INCOME_TYPES:
            continue
        currency, day, amount = event.currency, event.event_date, event.amount
        if (not isinstance(event.source, SourceRef) or type(day) is not date or
                not isinstance(event.source.canonical_id, str) or not event.source.canonical_id.strip() or
                not isinstance(event.source.version_id, str) or not event.source.version_id.strip() or
                event.source.canonical_id in seen):
            raise ValueError('Income source needs a unique source reference and event date')
        seen.add(event.source.canonical_id)
        if (not isinstance(currency, str) or not re.fullmatch(r'[A-Z]{3}', currency) or
                not isinstance(amount, Decimal) or not amount.is_finite()):
            raise ValueError('Income source needs an exact amount and three-letter currency')
        month = day.strftime('%Y-%m')
        review = reviews.get(event.source)
        rate_day = review.rate_date if review is not None else day
        if currency == 'GBP':
            units, provenance = Decimal(1), 'GBP source amount; identity conversion'
            daily = Decimal(1)
        elif fx_method == 'ibkr_trade_date':
            rate = daily_cash_rate(daily_rates, currency, rate_day, event.source)
            daily, provenance = rate.gbp_per_unit, rate.source
            if review is not None:
                provenance += '; event date {}; reviewed rate date {}; {}'.format(
                    day, rate_day, review.decision_reference)
            with localcontext(Context(prec=200)):
                units = Decimal(1) / daily
        else:
            rate = monthly_rates.get((currency, month))
            if (not isinstance(rate, MonthlyFxRate) or rate.currency != currency or
                    rate.month != month or rate.reviewed is not True or
                    not isinstance(rate.units_per_gbp, Decimal) or
                    not rate.units_per_gbp.is_finite() or rate.units_per_gbp <= 0 or
                    not isinstance(rate.provenance, str) or not rate.provenance.strip()):
                raise ValueError('Missing or invalid reviewed HMRC monthly rate for {} {}'.format(currency, month))
            units, provenance = rate.units_per_gbp, rate.provenance
        with localcontext(Context(prec=max(200, len(amount.as_tuple().digits) +
                                           len(units.as_tuple().digits) + 10))):
            gbp_per_unit = daily if fx_method == 'ibkr_trade_date' else Decimal(1) / units
            exact = amount * daily if fx_method == 'ibkr_trade_date' else amount / units
            rounded = exact.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        result.append(IncomeFxConversion(event.source, event.broker_type, day,
            currency, amount, month, rate_reason.strip(), units, gbp_per_unit,
            exact, rounded, provenance, fx_method=fx_method,
            fx_rate_date=rate_day if fx_method == 'ibkr_trade_date' else None))
    return tuple(result)


def daily_cash_rate(rates, currency, day, source=None):
    # Transaction fallbacks remain source-bound: two rows on the same day may
    # legitimately have different broker conversions.
    rate = (rates.get((source, currency, day), rates.get((currency, day)))
            if isinstance(rates, dict) else None)
    if (not isinstance(rate, FxRate) or rate.currency != currency or
            rate.rate_date != day or rate.reviewed is not True or
            not isinstance(rate.gbp_per_unit, Decimal) or
            not rate.gbp_per_unit.is_finite() or rate.gbp_per_unit <= 0 or
            not isinstance(rate.source, str) or not rate.source.strip()):
        raise ValueError('Missing or invalid IBKR daily cash FX for {} {}'.format(currency, day))
    return rate


def cash_fx_date_reviews(events, reviews):
    by_source = {event.source: event for event in events}
    result = {}
    for review in reviews:
        if not isinstance(review, CashFxDateReview) or review.source in result:
            raise ValueError('Cash FX date reviews must be unique source-bound decisions')
        event = by_source.get(review.source)
        if (event is None or review.reviewed is not True or
                type(review.event_date) is not date or type(review.rate_date) is not date or
                review.event_date != event.event_date or review.currency != event.currency or
                review.currency == 'GBP' or review.rate_date > review.event_date or
                not isinstance(review.decision_reference, str) or not review.decision_reference.strip()):
            raise ValueError('Cash FX date review disagrees with immutable source evidence')
        result[review.source] = review
    return result


def read_ibkr_cash_rates(database_path, events, fx_date_reviews=()):
    """Reuse immutable ConversionRate evidence for original cash event dates."""
    from .cash_broker_evidence import read_cash_broker_evidence, transaction_gbp_rate
    from cgt_matching.preparation import reference_rates
    parsed, hashes, evidence = read_cash_broker_evidence(database_path)
    events = tuple(events)
    reviews = cash_fx_date_reviews(events, fx_date_reviews)
    dates = tuple({'currency': event.currency,
                   'tradeDate': (reviews[event.source].rate_date
                        if event.source in reviews else event.event_date).strftime('%d-%b-%y')}
                  for event in events)
    rates = reference_rates(parsed, hashes, 'ibkr_trade_date', {}, dates)
    for event in events:
        # An explicit decision is authoritative even if its chosen rate is
        # absent: retain that requirement rather than substituting another rate.
        if event.source in reviews or (event.currency, event.event_date) in rates:
            continue
        fallback = transaction_gbp_rate(event, evidence)
        if fallback is not None:
            value, provenance = fallback
            rates[event.source, event.currency, event.event_date] = FxRate(
                event.currency, event.event_date, value, provenance, True)
    return rates
