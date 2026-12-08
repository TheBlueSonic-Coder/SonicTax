# Copyright (C) 2026 TheBlueSonic-Coder
# SPDX-License-Identifier: GPL-3.0-only

"""Validate, apply and restore local annual policies."""

from contextlib import contextmanager
from dataclasses import asdict, dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
import tempfile
from time import monotonic, sleep

from cgt_db.repository import StaleRevision
from cgt_db.tax_policy import liability_from_definition
from cgt_db.tax_policy_store import LegacyLiabilityBinding, legacy_liability_override, policy_values
from cgt_matching.annual_policy_data import MAX_POLICY_BYTES as MAX_UPLOAD_BYTES
from cgt_matching.annual_policy_data import (MODELS, bundled_document, bundled_years, definition_parts,
    normalise_definition, read_policy_json, require_fields, verify_bundled_resource)
from cgt_matching.annual_return_policy import filing_definition, return_from_definition, validate_sa108_references


COMPONENTS = tuple(MODELS)
_MAX_STORE_BYTES = 32 * 1024 * 1024
_STORE = 'annual-policies/policies.json'
_LEGACY_STORE = 'annual-policies/revisions.json'


@dataclass(frozen=True)
class PolicyStore:
    version: str
    selections: dict

    def active(self, year, component):
        return self.selections.get(policy_key(year, component), {}).get('current')

    def can_restore(self, year, component):
        return policy_key(year, component) in self.selections


def policy_key(year, component):
    if type(year) is not int or not 2008 <= year <= 9998 or component not in COMPONENTS:
        raise ValueError('Choose a tax year from 2008 to 9998 and a supported policy component.')
    return f'{component}-{year}'


def _bytes(value):
    return (json.dumps(value, indent=2, sort_keys=True) + '\n').encode('utf-8')


def _migrate_selection_store(state):
    """Project the old event log onto the active and previous selections."""
    require_fields(state, ('version', 'drafts', 'revisions', 'history'), 'Legacy annual policy store')
    if not isinstance(state['revisions'], dict) or not isinstance(state['history'], list):
        raise ValueError('Invalid legacy annual policy store.')
    selections = {}
    for event in state['history']:
        try:
            year, component, target = event['year'], event['component'], event['to']
            key = policy_key(year, component)
            current = None
            if target != 'default':
                entry = state['revisions'][target]
                document = entry['definition']
                current = {'definition': document}
                if component == 'liability':
                    release = entry.get('official_release')
                    provenance = f'SonicTax release {release}' if release else (
                        entry.get('review_note') or 'Investor activation without an evidence note')
                    current['legacy'] = dict(origin='sonictax-release' if release else 'user-configured',
                        provenance=provenance, references=document['values']['parameters'].get('references', []),
                        revision_sha256=document.get('provenance_sha256'))
            previous = selections.get(key, {}).get('current')
            selections[key] = dict(current=current, previous=previous)
        except (TypeError, KeyError) as error:
            raise ValueError('Invalid legacy annual policy selection.') from error
    for key, pair in selections.items():
        for entry in pair.values():
            if entry is not None:
                doc = entry['definition']
                part, year = key.rsplit('-', 1)
                try:
                    entry['definition'] = normalise_definition(doc, part, int(year))
                except ValueError:
                    # Keep an incompatible definition available for diagnosis or replacement.
                    pass
                else:
                    if 'legacy' in entry and not doc.get('source'):
                        entry['definition']['source'] = entry['legacy']['provenance']
    return selections


def local_policy_files(directory):
    return tuple(Path(directory) / name for name in (_STORE, _LEGACY_STORE))


def read_store(directory):
    for path in local_policy_files(directory):
        try:
            with path.open('rb') as stream:
                raw = stream.read(_MAX_STORE_BYTES + 1)
            break
        except FileNotFoundError:
            continue
    else:
        return PolicyStore('missing', {})
    if len(raw) > _MAX_STORE_BYTES:
        raise ValueError('The local annual policy store exceeds its supported size.')
    state = read_policy_json(raw)
    if path.name == Path(_LEGACY_STORE).name and isinstance(state, dict) and type(state.get('version')) is int and state['version'] == 1:
        selections = _migrate_selection_store(state)
    else:
        require_fields(state, ('version', 'selections'), 'Local annual policy store')
        selections = state['selections']
        if type(state['version']) is not int or state['version'] != 2 or not isinstance(selections, dict):
            raise ValueError('Unsupported local annual policy store.')
        for selection in selections.values():
            require_fields(selection, ('current', 'previous'), 'Saved policy selection')
    return PolicyStore(sha256(raw).hexdigest(), selections)


@contextmanager
def _locked(path):
    # A persistent lock file avoids splitting the lock across deleted/recreated
    # files. The OS releases the lock if the process is interrupted.
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix('.lock').open('a+b') as lock:
        if os.name == 'nt':
            from msvcrt import LK_NBLCK, LK_UNLCK, locking

            def acquire():
                lock.seek(0)
                locking(lock.fileno(), LK_NBLCK, 1)

            def release():
                lock.seek(0)
                locking(lock.fileno(), LK_UNLCK, 1)
        else:
            from fcntl import LOCK_EX, LOCK_NB, LOCK_UN, flock

            def acquire():
                flock(lock, LOCK_EX | LOCK_NB)

            def release():
                flock(lock, LOCK_UN)
        until = monotonic() + 5
        while True:
            try:
                acquire()
                break
            except OSError as error:
                if monotonic() >= until:
                    raise StaleRevision('The annual policy store is busy. Reload and try again.') from error
                sleep(.05)
        try:
            yield
        finally:
            release()


def _update(directory, expected, operation):
    folder = Path(directory)
    path = folder / _STORE
    with _locked(folder / _LEGACY_STORE):
        state = read_store(directory)
        if state.version != expected:
            raise StaleRevision('Annual policies changed in another session. Reload saved policies.')
        operation(state.selections)
        raw = _bytes(dict(version=2, selections=state.selections))
        if len(raw) > _MAX_STORE_BYTES:
            raise ValueError('The local annual policy store exceeds its supported size.')
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as output:
                temporary = Path(output.name)
                output.write(raw)
                output.flush()
                os.fsync(output.fileno())
            os.replace(temporary, path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        return PolicyStore(sha256(raw).hexdigest(), state.selections)


def validate_definition(document, year=None, component=None, *, check_references=True):
    document = normalise_definition(document, component, year)
    identity, values = definition_parts(document)
    try:
        if identity.component == 'liability':
            policy = liability_from_definition(identity, values)
        else:
            policy = return_from_definition(identity, values, references=document.get('references', ()))
            if check_references:
                validate_sa108_references(policy)
    except (KeyError, TypeError) as error:
        raise ValueError('Policy fields have unsupported types.') from error
    return document, identity, policy


def parse_definition(raw, year=None, component=None):
    if not isinstance(raw, bytes) or len(raw) > MAX_UPLOAD_BYTES:
        raise ValueError('Choose a policy JSON file no larger than 128 KB.')
    return validate_definition(read_policy_json(raw), year, component)


def export_definition(document):
    document, identity, _ = validate_definition(document)
    raw = _bytes(document)
    if len(raw) > MAX_UPLOAD_BYTES:
        raise ValueError('The policy exceeds the supported file size.')
    return raw, f'{identity.component}-{identity.tax_year_start}.json'


def saved_policy(entry, year, component):
    if not isinstance(entry, dict) or 'definition' not in entry:
        raise ValueError('Invalid saved annual policy.')
    # The resolver adopts canonical references for a matching legacy copy and
    # checks the supplied references before previewing different contents.
    return validate_definition(entry['definition'], year, component, check_references=False)


def bundled_definition(component, year):
    verify_bundled_resource(component, year)
    return validate_definition(bundled_document(component, year), year, component)[0]


def active_entry(directory, state, year, component):
    key = policy_key(year, component)
    if key in state.selections:
        return state.active(year, component)
    if component == 'liability':
        override = legacy_liability_override(directory, year)
        if override is not None:
            parameters = policy_values(override.values)
            parameters.pop('year')
            parameters.pop('references')
            document = dict(component=component, tax_year_start=year, model_version=MODELS[component],
                            values={'parameters': parameters}, source=override.legacy.provenance,
                            references=list(override.legacy.references))
            return dict(definition=document, legacy=asdict(override.legacy))
    return None


def selected_definition(directory, state, year, component):
    active = active_entry(directory, state, year, component)
    if active is not None:
        return saved_policy(active, year, component)[0]
    if year not in bundled_years(component):
        return None
    return bundled_definition(component, year)


def copy_policy(source, year):
    document, identity, policy = validate_definition(source)
    policy_key(year, identity.component)
    if year <= identity.tax_year_start:
        raise ValueError('Choose an earlier tax year to copy.')
    document['tax_year_start'] = year
    document.pop('source', None)
    document.pop('references', None)
    values = document['values']
    if identity.component == 'liability':
        values['parameters']['cgt_change'] = None
    else:
        values['filing'] = filing_definition(policy)
        values['sa108'].update(rate_change_review_from=None, rate_change_adjustment_box=None)
        values['capital_adjustment'] = None
    return document


def apply_policy(directory, expected, year, component, document):
    document, _, policy = validate_definition(document, year, component)
    if len(_bytes(document)) > MAX_UPLOAD_BYTES:
        raise ValueError('The policy exceeds the supported file size.')
    key = policy_key(year, component)

    def apply(selections):
        selection = selections.get(key)
        current = active_entry(directory, PolicyStore(expected, selections), year, component)
        replacement = {'definition': document}
        if current is not None and selection is not None:
            try:
                _, _, installed = saved_policy(current, year, component)
            except ValueError:
                pass
            else:
                if installed == policy:
                    if 'legacy' in current:
                        replacement['legacy'] = current['legacy']
                    selections[key] = dict(selection, current=replacement)
                    return
        selections[key] = dict(current=replacement, previous=current)

    return _update(directory, expected, apply)


def restore_reviewed(directory, expected, year, component, expected_entry):
    """Switch to the reviewed default, or withdraw a local component with no default."""
    key = policy_key(year, component)
    if year in bundled_years(component):
        bundled_definition(component, year)

    def restore(selections):
        previous = active_entry(directory, PolicyStore(expected, selections), year, component)
        if previous is None or previous != expected_entry:
            raise StaleRevision('The local policy changed. Reload saved policies before restoring.')
        selections[key] = dict(current=None, previous=previous)

    return _update(directory, expected, restore)


def restore_previous(directory, expected, year, component):
    key = policy_key(year, component)

    def restore(selections):
        if key not in selections:
            raise ValueError('There is no previous selection for this policy.')
        pair = selections[key]
        if pair['previous'] is not None:
            saved_policy(pair['previous'], year, component)
        selections[key] = dict(current=pair['previous'], previous=pair['current'])

    return _update(directory, expected, restore)


def legacy_liability_binding(entry):
    raw = entry.get('legacy')
    if raw is None:
        return None
    try:
        return LegacyLiabilityBinding(**raw)
    except TypeError as error:
        raise ValueError('Invalid legacy liability binding.') from error
