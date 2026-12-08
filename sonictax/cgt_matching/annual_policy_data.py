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
POLICY_DIRECTORY = 'cgt_matching/annual_policies'
_ROOT = Path(__file__).with_name('annual_policies')
_RESOURCE_NAME = re.compile(r'(liability|reporting)-([0-9]{4})(?:-r([1-9][0-9]{0,8}))?\.json')
_ACTIVATION_NAME = re.compile(r'(liability|reporting)-([0-9]{4})\.active\.json')
MAX_POLICY_BYTES = 128 * 1024
_FIELDS = ('component', 'tax_year_start', 'model_version', 'values')
_LEGACY_FIELDS = {'schema_version', 'revision_id', 'content_sha256', 'provenance_sha256', 'evidence'}
LEGACY_REPORTING_YEARS = (2023, 2024, 2025)


@dataclass(frozen=True)
class PolicyIdentity:
    component: str
    tax_year_start: int
    model_version: str
    sha256: str


@dataclass(frozen=True)
class Publication:
    sha256: str
    review: str
    qualification: str = ''


@dataclass(frozen=True)
class Activation:
    selected: int | None
    publications: dict[int, Publication]
    pending: str = ''


def policy_resource_name(name):
    """Return the component, year and revision (None for an activation)."""
    if match := _RESOURCE_NAME.fullmatch(name):
        return match[1], int(match[2]), int(match[3] or 1)
    if match := _ACTIVATION_NAME.fullmatch(name):
        return match[1], int(match[2]), None
    return None


def activation_name(component, year):
    return f'{component}-{year}.active.json'


def matches_publication(filename, raw, expected):
    if sha256(raw).hexdigest() == expected:
        return True
    # Git historically checked out the flat revision-1 assets with CRLF on
    # Windows. Permit only that exact conversion of their reviewed LF bytes.
    identity = policy_resource_name(filename)
    if identity is None or filename != f'{identity[0]}-{identity[1]}.json':
        return False
    lf = raw.replace(b'\r\n', b'\n')
    return lf.replace(b'\n', b'\r\n') == raw and sha256(lf).hexdigest() == expected


def read_activation(raw):
    data = read_policy_json(raw)
    require_fields(data, ('format_version', 'selected', 'publications', 'pending'), 'Policy activation')
    selected, publications, pending = data['selected'], data['publications'], data['pending']
    if (type(data['format_version']) is not int or data['format_version'] != 1
            or not isinstance(publications, dict) or not isinstance(pending, str)):
        raise ValueError('Unsupported annual policy activation format.')
    approved = {}
    for revision, item in publications.items():
        require_fields(item, ('sha256', 'review', 'qualification'), 'Policy publication')
        if (not re.fullmatch(r'[1-9][0-9]{0,8}', revision)
                or not all(isinstance(value, str) for value in item.values())
                or not re.fullmatch(r'[0-9a-f]{64}', item['sha256']) or not item['review'].strip()):
            raise ValueError('Invalid annual policy publication.')
        approved[int(revision)] = Publication(**item)
    if selected is None:
        if not pending.strip():
            raise ValueError('A policy activation without a selected revision needs a pending reason.')
    elif type(selected) is not int or selected not in approved or pending:
        raise ValueError('The selected annual policy revision has no publication or conflicts with its pending state.')
    return Activation(selected, approved, pending)


class Catalogue:
    def __init__(self, files):
        self.files = MappingProxyType(dict(files))
        self.revisions = {}
        self.activations = {}
        self.errors = {}
        for filename, raw in self.files.items():
            identity = policy_resource_name(filename)
            if identity is None:
                continue
            component, year, revision = identity
            key = component, year
            try:
                if not 2008 <= year <= 9998 or len(raw) > MAX_POLICY_BYTES:
                    raise ValueError('Policy resource year or file size is outside the supported range.')
                if revision is None:
                    self.activations[key] = read_activation(raw)
                elif identity in self.revisions:
                    raise ValueError(f'Duplicate definition for revision {revision}.')
                else:
                    self.revisions[identity] = filename
            except (ValueError, UnicodeError) as error:
                self.errors[key] = f'{filename}: {error}'

    def filename(self, component, year, revision):
        if error := self.errors.get((component, year)):
            raise ValueError(error)
        name = self.revisions.get((component, year, revision))
        if name is None:
            raise FileNotFoundError(f'{component} {year} revision {revision} is missing from the policy catalogue.')
        return name

    def approved_bytes(self, component, year, revision):
        name = self.filename(component, year, revision)
        activation = self.activations.get((component, year))
        publication = activation.publications.get(revision) if activation is not None else None
        if publication is None or not matches_publication(name, self.files[name], publication.sha256):
            raise ValueError(f'The bytes for {name} do not match an approved publication.')
        return self.files[name]

    def document(self, component, year, revision):
        return normalise_definition(read_policy_json(self.approved_bytes(component, year, revision)), component, year)

    def selected(self, component, year):
        if error := self.errors.get((component, year)):
            raise ValueError(error)
        selection = self.activations.get((component, year))
        if selection is None or selection.selected is None:
            raise ValueError(selection.pending if selection else 'No annual policy publication is active for this tax year.')
        return selection.selected

    def years(self, component):
        return tuple(sorted({key[1] for key in (*self.revisions, *self.activations, *self.errors)
                             if key[0] == component}))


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
        if start in LEGACY_REPORTING_YEARS:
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


def read_catalogue(root):
    files, unreadable = {}, {}
    for path in sorted(root.glob('*.json')):
        if identity := policy_resource_name(path.name):
            try:
                with path.open('rb') as stream:
                    files[path.name] = stream.read(MAX_POLICY_BYTES + 1)
            except OSError:
                unreadable[identity[:2]] = f'{path.name}: annual policy resource could not be read.'
    catalogue = Catalogue(files)
    catalogue.errors.update(unreadable)
    return catalogue


CATALOGUE = read_catalogue(_ROOT)


def catalogue_status(component, year):
    key = component, year
    if error := CATALOGUE.errors.get(key):
        return 'Unsupported or incompatible', error
    selection = CATALOGUE.activations.get(key)
    if selection is None:
        detail = ('No reviewed publication is active for this tax year.'
                  if year in CATALOGUE.years(component) else '')
        return 'Not yet available', detail
    if selection.selected is None:
        return 'Not yet available', selection.pending
    revision = selection.selected
    try:
        CATALOGUE.approved_bytes(component, year, revision)
    except FileNotFoundError as error:
        return 'Missing', str(error)
    except ValueError as error:
        return 'Unsupported or incompatible', str(error)
    return 'Unsupported or incompatible', ''


def bundled_publication(component, year):
    selection = CATALOGUE.activations.get((component, year))
    if selection is None or selection.selected is None:
        return None, None
    return selection.selected, selection.publications[selection.selected]


def catalogue_years():
    return sorted({year for kind in MODELS for year in CATALOGUE.years(kind)})


def bundled_years(component):
    return tuple(year for (kind, year), activation in CATALOGUE.activations.items()
                 if kind == component and activation.selected is not None)


def bundled_document(component, year):
    return CATALOGUE.document(component, year, CATALOGUE.selected(component, year))


def published_revision(component, year, revision):
    """Load the exact published definition for historical replay."""
    document = CATALOGUE.document(component, year, revision)
    _verify_files(activation_name(component, year), CATALOGUE.filename(component, year, revision))
    return document


def bundled_policy(component, year):
    return definition_parts(bundled_document(component, year))


def load_bundled_policies(component, load):
    policies = {}
    for year in bundled_years(component):
        try:
            policies[year] = load(year)
        except (ValueError, TypeError, OSError):
            # An incompatible year must not prevent other policies or investment calculations from loading.
            continue
    return policies


def verify_bundled_resource(component, year):
    if year in bundled_years(component):
        revision = CATALOGUE.selected(component, year)
        _verify_files(activation_name(component, year), CATALOGUE.filename(component, year, revision))


def _verify_files(*names):
    for name in names:
        try:
            with (_ROOT / name).open('rb') as stream:
                actual = stream.read(MAX_POLICY_BYTES + 1)
        except OSError as error:
            raise ValueError('A bundled annual policy resource is unavailable') from error
        if actual != CATALOGUE.files[name]:
            raise ValueError('Bundled annual policy resources changed while SonicTax was running')
