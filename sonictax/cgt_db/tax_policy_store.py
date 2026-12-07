"""Exact liability snapshots and the read-only legacy override adapter."""

from dataclasses import asdict, dataclass, field, replace
from datetime import date
from decimal import Decimal
import hashlib
import json
from pathlib import Path

from .tax_policy import LiabilityPolicy, liability_policy, parse_liability_values
from cgt_matching.annual_policy_data import bundled_document, read_policy_json, verify_bundled_resource


FILE_NAME = 'tax-year-policies.json'
_BUILTIN_PROVENANCE = 'Built-in policy; see referenced HMRC sources'


def policy_values(policy):
    def encode(value):
        if isinstance(value, (Decimal, date)):
            return str(value)
        if isinstance(value, tuple):
            return [encode(item) for item in value]
        return value
    return {key: encode(value) for key, value in asdict(policy).items()}


def policy_snapshot(policy, origin='built-in', provenance=_BUILTIN_PROVENANCE):
    record = dict(format_version=1, origin=origin, provenance=provenance, values=policy_values(policy))
    encoded = json.dumps(record, sort_keys=True, separators=(',', ':')).encode('utf8')
    record['sha256'] = hashlib.sha256(encoded).hexdigest()
    return record


@dataclass(frozen=True)
class LegacyLiabilityBinding:
    origin: str
    provenance: str
    references: tuple
    revision_sha256: str | None = None

    def snapshot(self, policy):
        return policy_snapshot(replace(policy, references=tuple(self.references)), self.origin, self.provenance)


@dataclass(frozen=True)
class ResolvedLiability:
    values: LiabilityPolicy
    legacy: LegacyLiabilityBinding | None = field(default=None, compare=False)
    bundled: bool = field(default=False, compare=False)

    def snapshot(self):
        return policy_snapshot(self.values, 'annual-policy', '')


def _read_legacy_override(path, year):
    try:
        raw = read_policy_json(path.read_bytes())
    except FileNotFoundError:
        return None
    if (not isinstance(raw, dict) or set(raw) != {'format_version', 'policies'}
            or type(raw['format_version']) is not int or raw['format_version'] != 1
            or not isinstance(raw['policies'], list)):
        raise ValueError('Unsupported legacy liability override format.')
    match = None
    for entry in raw['policies']:
        if (not isinstance(entry, dict) or set(entry) != {'values', 'provenance'}
                or not isinstance(entry['provenance'], str) or not entry['provenance'].strip()):
            raise ValueError('Invalid saved legacy liability override.')
        policy = parse_liability_values(entry['values'])
        if policy.year == year:
            if match is not None:
                raise ValueError('Duplicate legacy liability override for this tax year.')
            match = policy, entry['provenance']
    return match


def resolve_liability(directory, year):
    """Resolve a bundled policy or its existing version 1 override."""
    built_in = liability_policy(year)
    verify_bundled_resource('liability', year)
    override = legacy_liability_override(directory, year)
    if override is not None:
        if override.values.cgt_change != built_in.cgt_change:
            raise ValueError('Configured CGT change structure is not supported for this year')
        return override
    try:
        references = tuple(bundled_document('liability', year).get('references', ()))
    except KeyError:
        references = built_in.references
    legacy = LegacyLiabilityBinding('built-in', _BUILTIN_PROVENANCE, references)
    return ResolvedLiability(built_in, legacy, bundled=True)


def legacy_liability_override(directory, year):
    match = _read_legacy_override(Path(directory) / FILE_NAME, year) if directory is not None else None
    if match is None:
        return None
    policy, source = match
    legacy = LegacyLiabilityBinding('user-configured', source, policy.references)
    return ResolvedLiability(replace(policy, references=()), legacy)


def resolve_policy(directory, year):
    resolved = resolve_liability(directory, year)
    return resolved.values, resolved.snapshot()
