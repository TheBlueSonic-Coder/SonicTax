"""Annual policy JSON shared by bundled resources and local imports."""

from copy import deepcopy
from dataclasses import dataclass
from datetime import date
from hashlib import sha256
import json
from pathlib import Path
import re
from types import MappingProxyType

from .runner import _no_number, _object


MODELS = {'liability': 'arising-basis-v1', 'reporting': 'sa-paper-v1'}
SUPPORTED_SCOPE = {'regions': ['England', 'Wales', 'Northern Ireland'],
                   'residence_basis': 'UK resident \u2014 arising basis'}
_ROOT = Path(__file__).with_name('annual_policies')
_RESOURCE_NAME = re.compile(r'(liability|reporting)-([0-9]{4})\.json')
_FIELDS = ('component', 'tax_year_start', 'model_version', 'values')
_LEGACY_FIELDS = {'schema_version', 'revision_id', 'content_sha256', 'provenance_sha256', 'evidence'}
REVIEWED_YEARS = {'liability': (2023, 2024, 2025, 2026), 'reporting': (2023, 2024, 2025)}


@dataclass(frozen=True)
class PolicyIdentity:
    component: str
    tax_year_start: int
    model_version: str
    sha256: str


def _digest(value):
    canonical = json.dumps(value, sort_keys=True, separators=(',', ':'))
    return sha256(canonical.encode('utf-8')).hexdigest()


def require_fields(value, names, label):
    if not isinstance(value, dict) or value.keys() != set(names):
        raise ValueError(f'{label} has missing or unknown fields')


def string_list(value, label, *, count=None):
    if (not isinstance(value, list) or (count is not None and len(value) != count)
            or any(not isinstance(item, str) or not item.strip() for item in value)):
        raise ValueError(f'Invalid {label}')
    return tuple(value)


def read_policy_json(raw):
    try:
        return json.loads(raw, object_pairs_hook=_object, parse_float=_no_number, parse_constant=_no_number)
    except (RecursionError, UnicodeError) as error:
        raise ValueError('The policy file is too deeply nested or has invalid text.') from error


def sa108_edition(year):
    return dict(tax_year_start=year, period_start=date(year, 4, 6).isoformat(),
                period_end=date(year + 1, 4, 5).isoformat(), form_name=f'SA108 {year + 1}')


def _remove_derived(values, expected):
    for key, value in expected.items():
        if key in values:
            supplied = values.pop(key)
            if type(supplied) is not type(value) or supplied != value:
                raise ValueError('Policy year or form edition does not match the tax year.')


def normalise_definition(raw, component=None, year=None):
    """Read old and new JSON into the same portable shape."""
    if not isinstance(raw, dict) or not set(_FIELDS) <= raw.keys():
        raise ValueError('A policy needs a component, tax year, model and values.')
    if raw.keys() - set(_FIELDS) - {'source', 'references'} - _LEGACY_FIELDS:
        raise ValueError('Annual policy has unknown fields.')
    kind, start, model = (raw['component'], raw['tax_year_start'], raw['model_version'])
    if not isinstance(kind, str) or kind not in MODELS or (component is not None and kind != component):
        raise ValueError('Policy component does not match the selection.')
    if type(start) is not int or not 2008 <= start <= 9998 or (year is not None and start != year):
        raise ValueError('Policy tax year does not match the selection or is out of range.')
    if model != MODELS[kind]:
        raise ValueError('Unsupported annual policy model.')
    values = deepcopy(raw['values'])
    if not isinstance(values, dict):
        raise ValueError('Annual policy values must be an object.')
    legacy_evidence = raw.get('evidence')
    legacy_references = legacy_evidence.get('references', []) if isinstance(legacy_evidence, dict) else []
    if kind == 'liability':
        scope = values.pop('supported_scope', SUPPORTED_SCOPE)
        if scope != SUPPORTED_SCOPE:
            raise ValueError('Unsupported taxpayer scope for the liability model.')
        parameters = values.get('parameters')
        if isinstance(parameters, dict):
            _remove_derived(parameters, {'year': start})
            nested_refs = parameters.pop('references', [])
            legacy_references = legacy_references or nested_refs
    else:
        legacy_urls = values.pop('form_urls', [])
        if start in REVIEWED_YEARS['reporting']:
            # Older portable editions used one capital page and omitted taxed UK interest.
            # Interpret those definitions using the printed pages of their own edition.
            if values.get('capital_page') == 'CG2':
                exceptions = ({'other_property_assets_and_gains': 'CG1'} if start == 2023
                              else {'unlisted_shares_and_securities': 'CG3'})
                values.setdefault('capital_section_pages', exceptions)
            if isinstance(values.get('entries'), dict):
                values['entries'].setdefault('taxed_uk_interest', ['TR3 1', 'Taxed UK interest (after tax)', 'down'])
        capital = values.get('sa108')
        if isinstance(capital, dict):
            _remove_derived(capital, sa108_edition(start))
            form_links = [capital.pop(key, None) for key in ('form_url', 'notes_url')]
            legacy_urls = [*(legacy_urls if isinstance(legacy_urls, list) else []), *form_links]
        legacy_references = list(dict.fromkeys(ref for group in (legacy_references, legacy_urls)
            if isinstance(group, list) for ref in group if isinstance(ref, str) and ref.strip()))
    document = dict(component=kind, tax_year_start=start, model_version=model, values=values)
    if raw.get('source') is not None:
        if not isinstance(raw['source'], str):
            raise ValueError('Policy source must be text.')
        if raw['source'].strip():
            document['source'] = raw['source'].strip()
    references = raw.get('references', [ref for ref in legacy_references if isinstance(ref, str) and ref.strip()]
                         if isinstance(legacy_references, list) else [])
    if references is not None:
        references = string_list(references, 'policy references')
        if references:
            document['references'] = list(references)
    return document


def definition_parts(document):
    body = {key: document[key] for key in _FIELDS}
    identity = PolicyIdentity(body['component'], body['tax_year_start'], body['model_version'], _digest(body))
    return identity, body['values']


def parse_policy_definition(payload, component=None, year=None):
    return definition_parts(normalise_definition(read_policy_json(payload), component, year))


def _read_resources():
    resources = {}
    for path in sorted(_ROOT.glob('*.json')):
        match = _RESOURCE_NAME.fullmatch(path.name)
        if match:
            try:
                resources[match[1], int(match[2])] = path.read_bytes()
            except OSError:
                # Unreadable resources are unavailable independently of the other years.
                continue
    return MappingProxyType(resources)


_RESOURCES = _read_resources()
_RESOURCE_HASHES = MappingProxyType({key: sha256(data).hexdigest() for key, data in _RESOURCES.items()})


def bundled_years(component):
    return tuple(year for kind, year in _RESOURCES if kind == component)


def bundled_document(component, year):
    return normalise_definition(read_policy_json(_RESOURCES[component, year]), component, year)


def bundled_policy(component, year):
    return definition_parts(bundled_document(component, year))


def load_bundled_policies(component, load):
    policies = {}
    for year in bundled_years(component):
        try:
            policies[year] = load(year)
        except (ValueError, TypeError):
            # An incompatible year must not prevent other policies or investment calculations from loading.
            continue
    return policies


def verify_bundled_resource(component, year):
    expected = _RESOURCE_HASHES.get((component, year))
    if expected is None:
        return
    path = _ROOT / f'{component}-{year}.json'
    try:
        actual = sha256(path.read_bytes()).hexdigest()
    except OSError as error:
        raise ValueError('A bundled annual policy resource is unavailable') from error
    if actual != expected:
        raise ValueError('Bundled annual policy resources changed while SonicTax was running')
