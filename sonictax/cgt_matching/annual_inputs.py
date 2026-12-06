"""Non-executable, hash-bound inputs for the unified annual runner."""
import json
from collections.abc import Mapping
from dataclasses import fields, is_dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path

from .runner import RunnerError, _TYPES as SHARE_TYPES, _hash, _object, _no_number
from .option_events import (OptionContractIdentity, ReviewedOptionIdentity,
    ReviewedOptionIdentityEvent, ReviewedOptionQuantityNormalisation)
from cgt_db.cash_completeness import CashCoverageDecision
from cgt_db.interest import InterestDecision
from cgt_db.income_reporting import IncomeReportingDecision
from cgt_db.income_reconciliation import (IssuerClassificationEvidence,
    UkIncomeDecision, WithholdingAdjustmentDecision)
from cgt_db.ftcr_review import FtcrEligibilityDecision, TreatyLimit
from cgt_db.income_fx import CashFxDateReview
from cgt_db.annual_income import InterestReportingDecision
from .treasury_bills import TreasuryBillReview


TYPES = dict(SHARE_TYPES)
TYPES.update((cls.__name__, cls) for cls in (
    CashCoverageDecision, InterestDecision, IncomeReportingDecision,
    IssuerClassificationEvidence, UkIncomeDecision, WithholdingAdjustmentDecision,
    FtcrEligibilityDecision, TreatyLimit, OptionContractIdentity,
    ReviewedOptionIdentity, ReviewedOptionIdentityEvent,
    ReviewedOptionQuantityNormalisation, CashFxDateReview, InterestReportingDecision, TreasuryBillReview))
DECISIONS = {'option_evidence_cutoff', 'option_identity_reviews',
    'income_monthly_rates', 'income_rate_reason', 'income_sources',
    'income_decisions', 'issuer_evidence', 'uk_income_decisions',
    'withholding_adjustments', 'ftcr_eligibility', 'treaty_limits',
    'interest_decisions', 'cash_decisions', 'limitations', 'cash_fx_date_reviews'}
REQUIRED_FILES = {'share_database', 'option_database', 'share_inputs',
                  'interest_classifications'}
OPTIONAL_FILES = {'share_classifications', 'option_classifications', 'personal_inputs',
                  'liability_inputs', 'syep_agreement', 'ftcr_claim_approval'}


def pack(value):
    if type(value) in (str, int, bool) or value is None:
        return value
    if isinstance(value, Decimal) and value.is_finite():
        return {'decimal': str(value)}
    if type(value) is date:
        return {'date': value.isoformat()}
    if isinstance(value, tuple):
        return {'tuple': [pack(item) for item in value]}
    if isinstance(value, Mapping):
        return {'mapping': [[pack(k), pack(v)] for k, v in value.items()]}
    if is_dataclass(value) and TYPES.get(type(value).__name__) is type(value):
        return {'type': type(value).__name__, 'fields': {
            field.name: pack(getattr(value, field.name)) for field in fields(value)
            if not (type(value) is SHARE_TYPES['CalculationRequest'] and
                field.name in ('securities_transfer_reviews','capital_event_reviews','apply_commission_rebates',
                               'rights_movements','apply_fund_periods') and not getattr(value,field.name))
            and not (type(value) is SHARE_TYPES['TaxableShareDistribution'] and field.name == 'uk_dividend_confirmed' and not getattr(value,field.name))}}
    raise RunnerError('Annual inputs accept only allowlisted decisions and exact values')


def unpack(value):
    if type(value) in (str, int, bool) or value is None:
        return value
    if not isinstance(value, dict):
        raise RunnerError('Invalid annual input value')
    if set(value) == {'decimal'} and isinstance(value['decimal'], str):
        number = Decimal(value['decimal'])
        if number.is_finite():
            return number
    elif set(value) == {'date'} and isinstance(value['date'], str):
        return date.fromisoformat(value['date'])
    elif set(value) == {'tuple'} and isinstance(value['tuple'], list):
        return tuple(unpack(item) for item in value['tuple'])
    elif set(value) == {'mapping'} and isinstance(value['mapping'], list):
        result = {}
        for pair in value['mapping']:
            if not isinstance(pair, list) or len(pair) != 2:
                raise RunnerError('Invalid annual input mapping')
            key, item = map(unpack, pair)
            if key in result:
                raise RunnerError('Duplicate annual input mapping key')
            result[key] = item
        return result
    elif set(value) == {'type', 'fields'} and isinstance(value['type'], str):
        cls = TYPES.get(value['type'])
        if cls is SHARE_TYPES['TaxableShareDistribution'] and isinstance(value['fields'], dict) and 'uk_dividend_confirmed' not in value['fields']:
            value = dict(value, fields=dict(value['fields'], uk_dividend_confirmed=False))
        if cls is SHARE_TYPES['CalculationRequest'] and isinstance(value['fields'], dict) and 'option_bridge_inputs' not in value['fields']:
            value = dict(value, fields=dict(value['fields'], option_bridge_inputs={'tuple': []}))
        if cls is SHARE_TYPES['CalculationRequest'] and isinstance(value['fields'], dict) and 'securities_transfer_reviews' not in value['fields']:
            value = dict(value, fields=dict(value['fields'], securities_transfer_reviews={'tuple': []}))
        if cls is SHARE_TYPES['CalculationRequest'] and isinstance(value['fields'],dict) and 'capital_event_reviews' not in value['fields']:
            value = dict(value,fields=dict(value['fields'],capital_event_reviews={'tuple': []}))
        if cls is SHARE_TYPES['CalculationRequest'] and isinstance(value['fields'], dict) and 'rights_movements' not in value['fields']:
            value = dict(value, fields=dict(value['fields'], rights_movements={'tuple': []}))
        if cls is SHARE_TYPES['CalculationRequest'] and isinstance(value['fields'], dict) and 'apply_fund_periods' not in value['fields']:
            value = dict(value, fields=dict(value['fields'], apply_fund_periods=False))
        if cls is SHARE_TYPES['CalculationRequest'] and isinstance(value['fields'], dict) and 'apply_commission_rebates' not in value['fields']:
            value = dict(value, fields=dict(value['fields'], apply_commission_rebates=False))
        if cls is not None and isinstance(value['fields'], dict) and set(
                value['fields']) == {field.name for field in fields(cls)}:
            return cls(**{k: unpack(v) for k, v in value['fields'].items()})
    raise RunnerError('Unsupported annual input type or fields')


def save_annual_inputs(path, tax_year, files, decisions):
    """Freeze existing decisions; no calculated results or workbook outputs."""
    import os
    path = Path(path)
    payload = {'format_version': 1, 'tax_year_start': tax_year,
        'files': {name: {'path': os.path.relpath(str(Path(target).resolve()),
                       str(path.parent.resolve())), 'sha256': _hash(target)}
                  for name, target in sorted(files.items())},
        'decisions': pack(decisions)}
    _validate(payload)
    with path.open('x', encoding='utf8', newline='\n') as stream:
        stream.write(json.dumps(payload, indent=2, sort_keys=True) + '\n')


def _validate(payload):
    if (not isinstance(payload, dict) or set(payload) !=
            {'format_version', 'tax_year_start', 'files', 'decisions'} or
            type(payload['format_version']) is not int or
            payload['format_version'] != 1 or
            type(payload['tax_year_start']) is not int or
            not 2008 <= payload['tax_year_start'] <= 9998):
        raise RunnerError('Unsupported annual input manifest')
    files = payload['files']
    if (not isinstance(files, dict) or not REQUIRED_FILES <= set(files) or
            set(files) - REQUIRED_FILES - OPTIONAL_FILES):
        raise RunnerError('Annual input file dependencies are incomplete or unknown')
    for item in files.values():
        if (not isinstance(item, dict) or set(item) != {'path', 'sha256'} or
                not isinstance(item['path'], str) or not item['path'].strip() or
                not isinstance(item['sha256'], str) or len(item['sha256']) != 64 or
                any(c not in '0123456789abcdef' for c in item['sha256'])):
            raise RunnerError('Invalid annual input file reference')
    decisions = unpack(payload['decisions'])
    if isinstance(decisions, dict) and 'cash_fx_date_reviews' not in decisions:
        decisions['cash_fx_date_reviews'] = ()
    if not isinstance(decisions, dict) or set(decisions) != DECISIONS:
        raise RunnerError('Annual decision fields are incomplete or unknown')
    if (type(decisions['option_evidence_cutoff']) is not date or
            decisions['option_evidence_cutoff'] < date(
                payload['tax_year_start'] + 1, 5, 5)):
        raise RunnerError('Option evidence requires tax-year end plus 30 days')
    if (not isinstance(decisions['income_monthly_rates'], dict) or
            not isinstance(decisions['income_rate_reason'], str) or
            not decisions['income_rate_reason'].strip()):
        raise RunnerError('Explicit reviewed income FX inputs are required')
    for name in DECISIONS - {'income_monthly_rates', 'income_rate_reason',
                             'option_evidence_cutoff'}:
        if not isinstance(decisions[name], tuple):
            raise RunnerError(name + ' must be a fixed tuple')
    expected_types = {'option_identity_reviews': ReviewedOptionIdentity,
        'income_sources': SHARE_TYPES['SourceRef'], 'income_decisions': IncomeReportingDecision,
        'issuer_evidence': IssuerClassificationEvidence, 'uk_income_decisions': UkIncomeDecision,
        'withholding_adjustments': WithholdingAdjustmentDecision,
        'ftcr_eligibility': FtcrEligibilityDecision, 'treaty_limits': TreatyLimit,
        'interest_decisions': InterestDecision, 'cash_decisions': CashCoverageDecision,
        'cash_fx_date_reviews': CashFxDateReview}
    for name, cls in expected_types.items():
        if any(not isinstance(item, cls) for item in decisions[name]):
            raise RunnerError('Invalid decision type in ' + name)
    if any(not isinstance(item, str) or not item.strip()
           for item in decisions['limitations']):
        raise RunnerError('Annual limitations must be explicit text')
    return decisions


def load_annual_inputs(path, tax_year):
    path = Path(path).resolve()
    payload = json.loads(path.read_text(encoding='utf8'), object_pairs_hook=_object,
                         parse_float=_no_number, parse_constant=_no_number)
    decisions = _validate(payload)
    if payload['tax_year_start'] != tax_year:
        raise RunnerError('Annual manifest belongs to another tax year')
    paths, hashes = {}, {path: _hash(path)}
    for name, item in payload['files'].items():
        target = (path.parent / item['path']).resolve()
        actual = _hash(target)
        if actual != item['sha256']:
            raise RunnerError('Annual dependency changed: ' + name)
        paths[name] = target
        hashes[target] = actual
    return paths, decisions, hashes
