"""Local, read-only calculation runner around the existing database adapter.

The versioned input file contains only existing CalculationRequest decisions.
No executable imports, workbook results or inferred classifications are loaded.
"""
import argparse
import hashlib
import json
import sys
from collections.abc import Mapping
from dataclasses import asdict, fields, is_dataclass, replace
from datetime import date, timedelta
from decimal import Context, Decimal, localcontext
from pathlib import Path

from . import database as adapter
from . import models, preparation
from .engine import RightsPoolMovement
from .corporate_actions import ShareSplit
from .capital_event_reviews import CapitalEventReview


class RunnerError(ValueError):
    """Invalid local inputs or an unsafe/incomplete calculation request."""


_TYPES = {cls.__name__: cls for cls in (
    adapter.CalculationRequest, adapter.AccountAssignment,
    adapter.SecurityAssignment, adapter.FeeAssessment, adapter.VersionSelection,
    adapter.OptionShareBridgeAdjustment, adapter.OptionPremiumAllocationAudit,
    adapter.SourceReview, models.PoolKey, models.SourceRef, models.FxRate,
    models.Coverage, models.OpeningPoolPosition, ShareSplit,
    preparation.MonthlyFxRate, preparation.SourceFeeAssessment,
    preparation.HistoryPeriod, preparation.HistoricalCostTransfer,
    preparation.ShareDistribution, preparation.PoolCostReduction, preparation.InPeriodCostTransfer,
    preparation.TaxableShareDistribution, CapitalEventReview, RightsPoolMovement)}


def _hash(path):
    snapshot = preparation._SOURCE_SNAPSHOT.get()
    if snapshot and snapshot['copy'] and Path(path).resolve() == snapshot['database']:
        return snapshot['sha256']
    return _file_hash(path)


def _file_hash(path):
    wal = Path(str(path) + '-wal')
    if wal.exists() and wal.stat().st_size:
        raise RunnerError('Use a closed database snapshot; active SQLite WAL is unsupported')
    digest = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()


def _pack(value):
    if type(value) in (str, int, bool) or value is None:
        return value
    if isinstance(value, Decimal) and value.is_finite():
        return {'decimal': str(value)}
    if type(value) is date:
        return {'date': value.isoformat()}
    if isinstance(value, tuple):
        return {'tuple': [_pack(v) for v in value]}
    if isinstance(value, Mapping):
        return {'mapping': [[_pack(k), _pack(v)] for k, v in value.items()]}
    if is_dataclass(value) and type(value).__name__ in _TYPES and type(value) is _TYPES[type(value).__name__]:
        return {'type': type(value).__name__, 'fields':
                {f.name: _pack(getattr(value, f.name)) for f in fields(value)
                 if not (type(value) is adapter.CalculationRequest and
                     f.name in ('securities_transfer_reviews','capital_event_reviews','apply_commission_rebates',
                                'rights_movements','apply_fund_periods') and not getattr(value,f.name))
                 and not (type(value) is preparation.TaxableShareDistribution and f.name == 'uk_dividend_confirmed' and not getattr(value,f.name))}}
    raise RunnerError('Reviewed inputs require supported exact values; floats and nonfinite decimals are prohibited')


def _unpack(value):
    if type(value) in (str, int, bool) or value is None:
        return value
    if not isinstance(value, dict):
        raise RunnerError('Invalid reviewed-input value')
    if set(value) == {'decimal'} and isinstance(value['decimal'], str):
        number = Decimal(value['decimal'])
        if number.is_finite():
            return number
    elif set(value) == {'date'} and isinstance(value['date'], str):
        return date.fromisoformat(value['date'])
    elif set(value) == {'tuple'} and isinstance(value['tuple'], list):
        return tuple(_unpack(v) for v in value['tuple'])
    elif set(value) == {'mapping'} and isinstance(value['mapping'], list):
        result = {}
        for pair in value['mapping']:
            if not isinstance(pair, list) or len(pair) != 2:
                raise RunnerError('Invalid reviewed-input mapping')
            key, item = (_unpack(v) for v in pair)
            if key in result:
                raise RunnerError('Duplicate reviewed-input mapping key')
            result[key] = item
        return result
    elif set(value) == {'type', 'fields'} and value['type'] in _TYPES:
        cls = _TYPES[value['type']]
        supplied = value['fields']
        if cls is preparation.TaxableShareDistribution and isinstance(supplied, dict) and 'uk_dividend_confirmed' not in supplied:
            supplied = dict(supplied, uk_dividend_confirmed=False)
        if cls is adapter.CalculationRequest and isinstance(supplied, dict) and 'option_bridge_inputs' not in supplied:
            supplied = dict(supplied, option_bridge_inputs={'tuple': []})
        if cls is adapter.CalculationRequest and isinstance(supplied, dict) and 'securities_transfer_reviews' not in supplied:
            supplied = dict(supplied, securities_transfer_reviews={'tuple': []})
        if cls is adapter.CalculationRequest and isinstance(supplied,dict) and 'capital_event_reviews' not in supplied:
            supplied = dict(supplied,capital_event_reviews={'tuple': []})
        if cls is adapter.CalculationRequest and isinstance(supplied, dict) and 'rights_movements' not in supplied:
            supplied = dict(supplied, rights_movements={'tuple': []})
        if cls is adapter.CalculationRequest and isinstance(supplied, dict) and 'apply_fund_periods' not in supplied:
            supplied = dict(supplied, apply_fund_periods=False)
        if cls is adapter.CalculationRequest and isinstance(supplied, dict) and 'apply_commission_rebates' not in supplied:
            supplied = dict(supplied, apply_commission_rebates=False)
        if not isinstance(supplied, dict) or set(supplied) != {f.name for f in fields(cls)}:
            raise RunnerError('Missing or unknown fields in ' + cls.__name__)
        return cls(**{k: _unpack(v) for k, v in supplied.items()})
    raise RunnerError('Unsupported reviewed-input type or value')


def _object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise RunnerError('Duplicate JSON field: ' + key)
        result[key] = value
    return result


def _no_number(value):
    raise RunnerError('Financial decimals must be tagged strings, never JSON floating-point numbers')


def save_reviewed_inputs(path, database, request):
    """Export existing reviewed decisions once; never overwrite another file."""
    if not isinstance(request, adapter.CalculationRequest):
        raise RunnerError('An existing reviewed CalculationRequest is required')
    payload = {'format_version': 1, 'database_sha256': _hash(database),
               'request': _pack(request)}
    with Path(path).open('x', encoding='utf8', newline='\n') as stream:
        stream.write(json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + '\n')


def load_reviewed_inputs(path, database):
    """Load the fixed allowlist of input dataclasses, with no dynamic imports."""
    try:
        payload = json.loads(Path(path).read_text(encoding='utf8'),
                             object_pairs_hook=_object, parse_float=_no_number,
                             parse_constant=_no_number)
        if (not isinstance(payload, dict) or set(payload) !=
                {'format_version', 'database_sha256', 'request'} or
                type(payload['format_version']) is not int or payload['format_version'] != 1):
            raise RunnerError('Unsupported or incomplete reviewed-input format')
        if payload['database_sha256'] != _hash(database):
            raise RunnerError('Database snapshot differs from the reviewed input file')
        request = _unpack(payload['request'])
        if not isinstance(request, adapter.CalculationRequest):
            raise RunnerError('Reviewed input root must be CalculationRequest')
        return request
    except (TypeError, ValueError, ArithmeticError) as exc:
        raise RunnerError(str(exc)) from exc


def run_calculation(database, inputs, tax_year, fx_method='ibkr_trade_date',
                    allow_partial_history=False):
    """Calculate a year, optionally retaining an explicitly partial starting year.

    The partial option relaxes only the earlier-history check. It never skips
    account coverage, look-ahead, source conflicts or missing-decision gates.
    """
    if type(tax_year) is not int or not 2008 <= tax_year <= 9998:
        raise RunnerError('Tax year must be a supported integer starting year')
    if fx_method not in ('ibkr_trade_date', 'hmrc_monthly'):
        raise RunnerError('Select IBKR trade-date daily or HMRC monthly FX')
    if type(allow_partial_history) is not bool:
        raise RunnerError('Partial-history selection must be explicit true or false')
    before, input_hash = _hash(database), _hash(inputs)
    request = load_reviewed_inputs(inputs, database)
    if (not isinstance(request.coverage, models.Coverage) or
            type(request.coverage.history_start) is not date or
            type(request.coverage.complete_through) is not date or
            not isinstance(request.unresolved_exceptions, tuple)):
        raise RunnerError('Reviewed coverage dates and exception list are required')
    start, end = date(tax_year, 4, 6), date(tax_year + 1, 4, 5)
    if request.disposals_through != end:
        raise RunnerError('Reviewed input cutoff does not match the requested tax year')
    request = replace(request, fx_method=fx_method)
    partial = not adapter._history_start_covers(database, request, start)
    if partial and not allow_partial_history:
        raise RunnerError('Earlier history is incomplete; explicit --allow-partial-history is required')
    with localcontext(Context(prec=70)):
        if partial:
            if request.coverage.history_start > end or request.coverage.complete_through < end + timedelta(days=30):
                raise RunnerError('Partial calculation still requires in-year history and 30-day look-ahead')
            request = replace(request, limit_to_coverage=True, include_opening_only_pools=True,
                unresolved_exceptions=request.unresolved_exceptions + (
                    'Partial tax-year history: earlier transactions remain unconfirmed; full-year completeness is not asserted',))
            result = adapter.calculate_from_database(database, request, later_sales_are_reservations=True)
            disposals = tuple(d for d in result.calculation.disposals if start <= d.trade_date <= end)
            calculation = adapter.TaxYearCalculation(tax_year, result, disposals)
        else:
            calculation = adapter.calculate_tax_year_from_database(database, request, tax_year, fx_method)
        with localcontext(Context(prec=200)):
            net = sum((d.gain for d in calculation.disposals), Decimal(0))
    if before != _hash(database) or input_hash != _hash(inputs):
        raise RunnerError('Source database or reviewed inputs changed during calculation')
    result = calculation.database_result
    summary = dict(tax_year='{}/{}'.format(tax_year, str(tax_year + 1)[-2:]),
        fx_method=fx_method, status='partial_history' if partial else
            ('conditional' if result.unresolved_exceptions else 'calculated'),
        database_sha256=before, reviewed_inputs_sha256=input_hash,
        net_gain_gbp=net, daily_disposal_groups=len(calculation.disposals),
        closing_pool_count=len(result.closing_pools_in_cutoff_units),
        nonzero_closing_pools=sum(p.quantity != 0 for p in result.closing_pools_in_cutoff_units),
        history_start=request.coverage.history_start,
        complete_through=request.coverage.complete_through,
        unresolved_exceptions=result.unresolved_exceptions)
    return summary, calculation


def _json(value):
    if isinstance(value, (Decimal, date)):
        return str(value)
    raise TypeError('Unsupported result value: ' + type(value).__name__)


def write_result(directory, summary, calculation):
    """Write a new local result directory; existing paths are never replaced."""
    directory = Path(directory)
    # Serialise first so a conversion error cannot create incomplete output.
    documents = {'summary.json': summary, 'calculation.json': asdict(calculation)}
    serialised = {name: json.dumps(data, default=_json, indent=2, sort_keys=True) + '\n'
                  for name, data in documents.items()}
    directory.mkdir()  # Deliberately no exist_ok: never overwrite reviewed results.
    created = []
    try:
        for name, text in serialised.items():
            with (directory / name).open('x', encoding='utf8', newline='\n') as stream:
                created.append(directory / name)
                stream.write(text)
    except OSError:
        # Only remove files this invocation created; never touch pre-existing paths.
        for path in created:
            path.unlink()
        if not any(directory.iterdir()):
            directory.rmdir()
        raise


def main(argv=None):
    parser = argparse.ArgumentParser(description='Run a reviewed local listed-share calculation')
    parser.add_argument('--database', required=True, type=Path)
    parser.add_argument('--inputs', required=True, type=Path)
    parser.add_argument('--tax-year', required=True, type=int, help='Starting year, e.g. 2025 for 2025/26')
    parser.add_argument('--fx-method', choices=('ibkr_trade_date', 'hmrc_monthly'), default='ibkr_trade_date')
    parser.add_argument('--allow-partial-history', action='store_true')
    parser.add_argument('--output-directory', required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        summary, calculation = run_calculation(args.database, args.inputs, args.tax_year,
            args.fx_method, args.allow_partial_history)
        write_result(args.output_directory, summary, calculation)
    except (OSError, ValueError, ArithmeticError, KeyError) as exc:
        print('Calculation failed: ' + str(exc), file=sys.stderr)
        return 2
    print('{} {}: {} GBP; status {}; {} unresolved exception(s).'.format(
        summary['tax_year'], summary['fx_method'], summary['net_gain_gbp'],
        summary['status'], len(summary['unresolved_exceptions'])))
    return 0


if __name__ == '__main__':
    sys.exit(main())
