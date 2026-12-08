# Copyright (C) 2026 TheBlueSonic-Coder
# SPDX-License-Identifier: GPL-3.0-only

"""SonicPolicy maintains reviewed SonicTax annual policy files offline."""

import argparse
from dataclasses import asdict
from difflib import unified_diff
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile

from annual_policy_store import (_locked, active_entry, copy_policy, parse_definition, policy_key, read_store,
                                 restore_reviewed, validate_definition)
from cgt_db.tax_policy_store import ResolvedLiability
from cgt_matching.annual_policy_data import (Activation, Catalogue, MAX_POLICY_BYTES, MODELS, POLICY_DIRECTORY,
                                            Publication, activation_name, matches_publication, policy_resource_name,
                                            read_catalogue, read_policy_json, require_fields)
from cgt_matching.annual_return_policy import capital_policy_mismatch
from investor_store_lock import investor_store_lock


ROOT = Path(__file__).resolve().parent / POLICY_DIRECTORY


def encoded(value):
    return (json.dumps(value, indent=2, ensure_ascii=False) + '\n').encode('utf-8')


def read_bytes(path):
    with path.open('rb') as stream:
        return stream.read(MAX_POLICY_BYTES + 1)


def activation_bytes(state):
    return encoded(dict(format_version=1, selected=state.selected, pending=state.pending,
                        publications={str(revision): asdict(item) for revision, item in state.publications.items()}))


def validate_pair(liability, reporting):
    if error := capital_policy_mismatch(liability, reporting):
        raise ValueError(error)


def validate_catalogue(catalogue, *, check_pairs=True):
    """Validate every published revision and every active pair using the runtime policy models."""
    if catalogue.errors:
        raise ValueError(next(iter(catalogue.errors.values())))
    active = {}
    approved_files = set()
    for (component, year), activation in catalogue.activations.items():
        for revision in activation.publications:
            raw = catalogue.approved_bytes(component, year, revision)
            _, _, policy = parse_definition(raw, year, component)
            approved_files.add(catalogue.filename(component, year, revision))
            if revision == activation.selected:
                active[component, year] = policy
    if check_pairs:
        for year in {key[1] for key in active}:
            validate_pair(active.get(('liability', year)), active.get(('reporting', year)))
    return approved_files


def validate_candidate(path):
    document, identity, policy = parse_definition(read_bytes(path))
    if (name := policy_resource_name(path.name)) is not None and name[:2] != (identity.component, identity.tax_year_start):
        raise ValueError('The proposed filename and policy year or component disagree.')
    return document, identity, policy


def validate_candidate_pair(catalogue, identity, candidate):
    other = 'reporting' if identity.component == 'liability' else 'liability'
    year = identity.tax_year_start
    activation = catalogue.activations.get((other, year))
    if activation and activation.selected is not None:
        _, _, counterpart = validate_definition(catalogue.document(other, year, activation.selected))
        pair = (candidate, counterpart) if other == 'reporting' else (counterpart, candidate)
        validate_pair(*pair)


def atomic_write(path, data):
    temporary = None
    try:
        with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def apply_publication(root, current, name, definitions, activation, *, stage_pair=False):
    next_state = Catalogue(dict(current.files) | definitions | {name: activation})
    validate_catalogue(next_state, check_pairs=not stage_pair)
    for filename, content in definitions.items():
        destination = root / filename
        if destination.exists() or destination.is_symlink():
            if read_bytes(destination) != content:
                raise ValueError(f'A different immutable definition already exists at {filename}.')
        else:
            atomic_write(destination, content)
    if current.files.get(name) != activation:
        atomic_write(root / name, activation)


def check_selection(catalogue, expected, component, year):
    key = component, year
    if expected is not None and catalogue.activations.get(key) != expected.activations.get(key):
        raise ValueError('The publication record changed. Refresh the catalogue and review the current revision.')


def publish(root, draft, review, qualification='', *, stage_pair=False, expected_catalogue=None):
    raw = read_bytes(draft)
    _, identity, _ = parse_definition(raw)
    component, year = identity.component, identity.tax_year_start
    hint = policy_resource_name(draft.name)
    if (hint is not None and hint[:2] != (component, year)) or not review.strip():
        raise ValueError('Check the draft filename and supply the independent review reference.')
    digest = sha256(raw).hexdigest()
    item = Publication(digest, review.strip(), qualification.strip())
    with _locked(root / '.sonicpolicy'):
        catalogue = read_catalogue(root)
        check_selection(catalogue, expected_catalogue, component, year)
        previous = catalogue.activations.get((component, year), Activation(None, {}))
        if previous.publications.get(previous.selected) == item:
            catalogue.approved_bytes(component, year, previous.selected)
            return previous.selected
        revisions = {number for kind, start, number in catalogue.revisions if (kind, start) == (component, year)}
        staged = sorted(revision for revision in revisions - previous.publications.keys()
                        if catalogue.files[catalogue.filename(component, year, revision)] == raw)
        revision = staged[-1] if staged else max({0, *revisions, *previous.publications}) + 1
        filename = catalogue.revisions.get((component, year, revision), f'{component}-{year}-r{revision}.json')
        new = Activation(revision, previous.publications | {revision: item})
        apply_publication(root, catalogue, activation_name(component, year), {filename: raw}, activation_bytes(new),
                          stage_pair=stage_pair)
        return revision


def export_update(root, component, year, output, *, expected_catalogue=None):
    catalogue = read_catalogue(root)
    check_selection(catalogue, expected_catalogue, component, year)
    validate_catalogue(catalogue)
    activation = catalogue.activations.get((component, year))
    if activation is None or activation.selected is None:
        raise ValueError('Choose an active approved policy to export.')
    # A component update carries its complete approval history, including files
    # a recipient could have missed while skipping an earlier update.
    files = {catalogue.filename(component, year, revision): catalogue.approved_bytes(component, year, revision)
             for revision in activation.publications}
    name = activation_name(component, year)
    output.mkdir()
    for filename, content in (files | {name: catalogue.files[name]}).items():
        atomic_write(output / filename, content)


def install(root, update, *, stage_pair=False):
    incoming = read_catalogue(update)
    if len(incoming.activations) != 1:
        raise ValueError('Supply a SonicPolicy update folder with one component activation.')
    key, selection = next(iter(incoming.activations.items()))
    definitions = validate_catalogue(incoming)
    name = activation_name(*key)
    if selection.selected is None or set(incoming.files) != definitions | {name}:
        raise ValueError('The update must contain only the active component and its approved revisions.')
    with _locked(root / '.sonicpolicy'):
        catalogue = read_catalogue(root)
        previous = catalogue.activations.get(key)
        if previous:
            if any(selection.publications.get(revision) != item for revision, item in previous.publications.items()):
                raise ValueError('The update would remove or rewrite a published revision.')
            if previous.selected is not None and selection.selected < previous.selected:
                raise ValueError('This update would switch to an older revision. Use SonicPolicy rollback explicitly.')
        # Keep an equivalent legacy CRLF checkout file in place.
        candidates = {}
        for revision, item in selection.publications.items():
            filename = incoming.filename(*key, revision)
            if (*key, revision) in catalogue.revisions:
                present = catalogue.filename(*key, revision)
                if not matches_publication(present, catalogue.files[present], item.sha256):
                    raise ValueError(f'The update conflicts with the existing definition {present}.')
            else:
                candidates[filename] = incoming.files[filename]
        apply_publication(root, catalogue, name, candidates, incoming.files[name], stage_pair=stage_pair)
    return selection.selected


def shipped_files(catalogue_root):
    manifest = catalogue_root.parents[1] / 'POLICY-MANIFEST.json'
    try:
        data = read_policy_json(manifest.read_bytes())
    except FileNotFoundError:
        return None
    require_fields(data, ('format_version', 'files'), 'Shipped policy manifest')
    files = data['files']
    if (type(data['format_version']) is not int or data['format_version'] != 1 or not isinstance(files, dict)
            or any(policy_resource_name(name) is None or not isinstance(digest, str)
                   or not re.fullmatch(r'[0-9a-f]{64}', digest) for name, digest in files.items())):
        raise ValueError('Invalid shipped policy manifest.')
    return files


def locally_selected(catalogue, name, manifest):
    return manifest is None or sha256(catalogue.files[name]).hexdigest() != manifest.get(name)


def merge_upgrade(source, target, old_manifest, new_manifest):
    """Merge immutable publications and retain an explicit older selection."""
    validate_catalogue(source, check_pairs=False)
    validate_catalogue(target, check_pairs=False)
    writes = {}
    for (component, year), prior in source.activations.items():
        name = activation_name(component, year)
        supplied = target.activations.get((component, year))
        publications = dict(supplied.publications) if supplied else {}
        for revision, approval in prior.publications.items():
            identity = component, year, revision
            shipped_approval = publications.get(revision)
            if shipped_approval is not None and shipped_approval != approval:
                raise ValueError(f'Conflicting published history for {component} {year} revision {revision}.')
            if existing := target.revisions.get(identity):
                if not matches_publication(existing, target.files[existing], approval.sha256):
                    raise ValueError(f'Conflicting policy definition for {component} {year} revision {revision}.')
            else:
                writes[source.filename(*identity)] = source.approved_bytes(*identity)
            publications[revision] = approval

        keep_prior = supplied is None or locally_selected(source, name, old_manifest)
        if supplied is not None and new_manifest is not None and locally_selected(target, name, new_manifest):
            if keep_prior and (prior.selected, prior.pending) != (supplied.selected, supplied.pending):
                raise ValueError(f'The new folder already has a different local selection for {component} {year}.')
            keep_prior = False
        chosen = prior if keep_prior else supplied
        merged = Activation(chosen.selected, publications, chosen.pending)
        if merged != supplied:
            writes[name] = source.files[name] if merged == prior else activation_bytes(merged)
    validate_catalogue(Catalogue(dict(target.files) | writes))
    return writes


def upgrade(root, previous_program):
    """Carry the previous catalogue into a separately extracted installation."""
    previous = previous_program.resolve(strict=True)
    choices = [path.resolve() for path in (previous / POLICY_DIRECTORY, previous / 'sonictax' / POLICY_DIRECTORY)
               if path.is_dir()]
    if len(choices) != 1 or not root.is_dir() or choices[0] == root.resolve():
        raise ValueError('Choose the previous SonicTax program folder and a separate extracted new installation.')
    old_root = choices[0]
    old_manifest = shipped_files(old_root)
    source = read_catalogue(old_root)
    if not source.revisions or (old_manifest is not None and old_manifest.keys() - source.files.keys()):
        raise ValueError('The previous installation is missing policy catalogue files. Use its complete program backup.')
    with _locked(root / '.sonicpolicy'):
        target = read_catalogue(root)
        new_manifest = shipped_files(root)
        if not target.activations or (new_manifest is not None and new_manifest.keys() - target.files.keys()):
            raise ValueError('The new installation is missing bundled policy catalogue files. Extract it again.')
        writes = merge_upgrade(source, target, old_manifest, new_manifest)
        # Write every missing immutable definition before switching any active records.
        # The old installation remains available and re-running is safe after an I/O failure.
        for name in sorted(writes, key=lambda name: policy_resource_name(name)[2] is None):
            atomic_write(root / name, writes[name])
    return len(writes)


def rollback(root, component, year, revision, *, stage_pair=False, expected_catalogue=None):
    with _locked(root / '.sonicpolicy'):
        catalogue = read_catalogue(root)
        check_selection(catalogue, expected_catalogue, component, year)
        catalogue.approved_bytes(component, year, revision)
        previous = catalogue.activations[component, year]
        state = Activation(revision, previous.publications)
        apply_publication(root, catalogue, activation_name(component, year), {}, activation_bytes(state),
                          stage_pair=stage_pair)


def history(root, component, year, effective_hash=None):
    catalogue = read_catalogue(root)
    activation = catalogue.activations.get((component, year))
    if activation is None:
        raise ValueError('No publication record for this component and year.')
    if activation.pending:
        print(activation.pending)
    for revision, publication in sorted(activation.publications.items()):
        _, identity, policy = parse_definition(catalogue.approved_bytes(component, year, revision), year, component)
        hashes = [identity.sha256]
        if component == 'liability':
            hashes.append(ResolvedLiability(policy).snapshot()['sha256'])
        if effective_hash and effective_hash not in hashes:
            continue
        print(f"Revision {revision}{' (active)' if activation.selected == revision else ''} · {publication.review}")
        print(f'  File: {catalogue.filename(component, year, revision)}')
        print(f"  Effective SHA-256: {' · '.join(hashes)}")
        if publication.qualification:
            print(f'  {publication.qualification}')


def recover(folder, component, year):
    folder = folder.resolve(strict=True)
    with investor_store_lock(folder):
        state = read_store(folder)
        entry = active_entry(folder, state, year, component)
        if entry is None:
            raise ValueError('This investor folder has no local selection for that policy.')
        restore_reviewed(folder, state.version, year, component, entry)


def main(arguments=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--catalogue', type=Path, default=ROOT)
    commands = parser.add_subparsers(dest='command', required=True)
    for action in ('validate', 'copy', 'compare', 'publish'):
        command = commands.add_parser(action)
        command.add_argument('file', type=Path)
        if action == 'copy':
            command.add_argument('year', type=int)
            command.add_argument('output', type=Path)
        if action == 'compare':
            command.add_argument('other', type=Path)
        if action == 'publish':
            command.add_argument('--review', required=True)
            command.add_argument('--qualification', default='')
            command.add_argument('--stage-pair', action='store_true')
    installation = commands.add_parser('install')
    installation.add_argument('update', type=Path)
    installation.add_argument('--stage-pair', action='store_true')
    commands.add_parser('upgrade', help='carry reviews and selections from the previous program folder').add_argument(
        'previous_program', type=Path)
    for action in ('history', 'export', 'rollback', 'recover'):
        command = commands.add_parser(action)
        command.add_argument('component', choices=MODELS)
        command.add_argument('year', type=int)
        if action == 'history':
            command.add_argument('--effective-hash')
        if action == 'export':
            command.add_argument('output', type=Path)
        if action == 'rollback':
            command.add_argument('revision', type=int)
            command.add_argument('--stage-pair', action='store_true')
        if action == 'recover':
            command.add_argument('investor_folder', type=Path)
            command.add_argument('--confirm', required=True, help='Type the exact component and year, e.g. reporting-2026.')
    options = parser.parse_args(arguments)
    root, action = options.catalogue.resolve(), options.command
    try:
        if action == 'validate':
            _, identity, candidate = validate_candidate(options.file)
            validate_candidate_pair(read_catalogue(root), identity, candidate)
            print(f'{identity.component} {identity.tax_year_start} · {identity.model_version} · {identity.sha256}')
        elif action == 'copy':
            document, _, _ = validate_candidate(options.file)
            with options.output.open('xb') as stream:
                stream.write(encoded(copy_policy(document, options.year)))
        elif action == 'compare':
            left, _, _ = validate_candidate(options.file)
            right, _, _ = validate_candidate(options.other)
            print(''.join(unified_diff(encoded(left).decode().splitlines(True), encoded(right).decode().splitlines(True),
                                       str(options.file), str(options.other))), end='')
        elif action == 'publish':
            revision = publish(root, options.file, options.review, options.qualification, stage_pair=options.stage_pair)
            print(f'Published revision {revision}.')
        elif action == 'install':
            revision = install(root, options.update, stage_pair=options.stage_pair)
            print(f'Installed revision {revision}. Restart SonicTax when all matching updates are installed.')
        elif action == 'upgrade':
            count = upgrade(root, options.previous_program)
            print(f'Policy catalogue verified for this upgrade. Updated {count} policy files.')
        elif action == 'history':
            history(root, options.component, options.year, options.effective_hash)
        elif action == 'export':
            export_update(root, options.component, options.year, options.output)
        elif action == 'rollback':
            rollback(root, options.component, options.year, options.revision, stage_pair=options.stage_pair)
            print(f'Selected approved revision {options.revision}. Restart SonicTax to load it.')
        elif action == 'recover':
            if options.confirm != policy_key(options.year, options.component):
                raise ValueError('Confirmation must match the component and year exactly.')
            recover(options.investor_folder, options.component, options.year)
            print('The previous local selection was archived. Restart SonicTax and check policy status.')
    except (OSError, ValueError) as error:
        parser.exit(1, f'SonicPolicy: {error}\n')


if __name__ == '__main__':
    main()
