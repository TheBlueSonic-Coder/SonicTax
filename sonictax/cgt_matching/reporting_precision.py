"""Audit finite-precision reporting re-sums without altering engine amounts."""
from decimal import Decimal, Context, localcontext

from .sa108_reporting import Sa108ReportingError


REPORTING_TOLERANCE = Decimal('1e-150')


def reconcile(actual, expected, label, residuals):
    if any(not isinstance(v, Decimal) or not v.is_finite() for v in (actual, expected)):
        raise Sa108ReportingError(label + ' requires finite Decimal values')
    with localcontext(Context(prec=250)):
        difference = actual - expected
    if abs(difference) > REPORTING_TOLERANCE:
        raise Sa108ReportingError(label + ' does not reconcile')
    if difference:
        residuals.append((label, difference))
