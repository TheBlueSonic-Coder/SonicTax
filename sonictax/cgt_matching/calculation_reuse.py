"""Conservative calculation reuse, independent of any UI or policy resolver.

Only valid carried-in pool-cost amount changes are ignored for option/income
inputs. Every other logical DB value, unknown table/field and external input
invalidates. Share/OIG preparation, matching and bridge reconciliation always run.
See DEFAULT_POLICY_MAP.md for the existing engine responsibilities/precedence.
"""
import hashlib
from datetime import date
from pathlib import Path

from .reporting_reuse import calculation_dependencies
from .application_income_reporting import historical_interest_path


def component_inputs(directory, year, method):
    directory = Path(directory).resolve()
    fee = historical_interest_path(directory, year)
    paths = set(directory.glob('*.json')) | set((directory/'personal-inputs').glob('*.json')) | {fee}
    if method == 'hmrc_monthly':
        from .hmrc_monthly import cache_directory
        paths.update(p for p in cache_directory().glob('*') if p.is_file())
    files = tuple((str(p.resolve()), hashlib.sha256(p.read_bytes()).hexdigest() if p.exists() else None)
        for p in sorted(paths))
    try:
        digest = calculation_dependencies(directory/'application.sqlite', pool_cost_only=True)
    except (ValueError, KeyError, TypeError):
        # Invalid or unsupported saved reviews must follow the existing engines.
        return None
    return str(directory), year, method, date.today(), digest, files


def reusable_components(previous, inputs, code_hashes):
    if (previous is None or inputs is None or getattr(previous, 'component_inputs', None) != inputs
            or previous.code_hashes != code_hashes):
        return None, None
    from .application_income_reporting import income_inputs_current
    from .hmrc_monthly import reference_files_current
    if not income_inputs_current(previous) or not reference_files_current(previous):
        return None, None
    options = previous.option_calculation if not (previous.written_options.technical_error
        or previous.purchased_options.technical_error) else None
    income = previous.investment_income
    return options, income.result if not income.technical_error else None
