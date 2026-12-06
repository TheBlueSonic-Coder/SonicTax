# Copyright (C) 2026 TheBlueSonic-Coder
# SPDX-License-Identifier: GPL-3.0-only

"""Reset the selected investor store while its application is exclusively paused."""
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
import re
import shutil
from tempfile import mkdtemp

from application_store import application_connection
from cgt_db.application import open_application
from cgt_db.eri import EDITION_SQL, _exists
from cgt_db.investor_policies import _save, load_policy_settings
from cgt_db.repository import StaleRevision, database_revision, transaction
from cgt_matching.application_confirmations import load_share_confirmations, save_share_confirmations
from cgt_matching.application_request import ShareConfirmations
from investor_store_backup import DATABASE, RESET_STAGE, _read_error, copy_verified_store, ordinary, verify_database


CLEAR_INVESTMENTS = 'investments'
RESET_ALL = 'all'
_DATABASE_PATHS = {'application.sqlite', 'application.sqlite-wal', 'application.sqlite-shm'}


class ResetRecoveryRequired(RuntimeError):
    """An interrupted reset still owns the store until startup recovery."""


def _managed(relative, full):
    parts = relative.parts
    name = relative.name
    if len(parts) == 1:
        return (name in _DATABASE_PATHS | {'share-inputs.json', 'futures-reviews.json'}
                or bool(re.fullmatch(r'\d{4}-\d{2}-interest-fee-treatment\.json', name)))
    if parts[0] == 'personal-inputs':
        if len(parts) == 2:
            return bool(re.fullmatch(r'\d{4}-\d{4}-ftcr\.json', name)
                        or full and re.fullmatch(r'\d{4}-\d{4}\.json', name))
        return len(parts) == 3 and parts[1] == 'partial-results' and relative.suffix == '.json'
    return False


def _recoverable(relative):
    if _managed(relative, True) or relative == Path('tax-year-policies.json'):
        return True
    # An interrupted reset from the original implementation may have moved reference files.
    parts = relative.parts
    name = relative.name
    if len(parts) != 2:
        return False
    if parts[0] == 'annual-policies':
        return name in ('policies.json', 'revisions.json', 'revisions.lock')
    if parts[0] == 'hmrc-fund-lists':
        return bool(re.fullmatch(r'[\da-f]{64}\.(?:ods|share-classes-v1\.json)', name))
    if parts[0] == 'hmrc-monthly':
        return bool(re.fullmatch(r'\d{4}-\d{2}\.json|[\da-f]{64}\.(xml|csv)', name))
    return False


def _move(source, target):
    for parent in reversed(target.parents):
        if parent.exists() or parent.is_symlink():
            ordinary(parent)
    ordinary(source)
    if target.exists() or target.is_symlink():
        ordinary(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    source.replace(target)


def recover_interrupted_reset(directory):
    """Roll back a reset whose commit marker was never removed, under the store lock."""
    stage = directory / RESET_STAGE
    if not (stage.exists() or stage.is_symlink()):
        return False
    ordinary(stage)
    original = stage / 'original'
    paths = []
    for folder, subfolders, names in stage.walk(on_error=_read_error):
        for name in subfolders + names:
            ordinary(folder / name)
        if folder.is_relative_to(original):
            for name in names:
                source = folder / name
                relative = source.relative_to(original)
                if not _recoverable(relative):
                    raise ValueError('Unexpected file in the interrupted reset.')
                paths.append((source, directory / relative))
    for source, target in paths:
        _move(source, target)
    with application_connection(directory) as db:
        verify_database(db)
    shutil.rmtree(stage)
    return True


def _verified_backup(directory):
    root = directory.with_name(directory.name + '-reset-backups')
    root.mkdir(mode=0o700, exist_ok=True)
    ordinary(root)
    temporary = Path(mkdtemp(prefix='.building-', dir=root))
    try:
        original = copy_verified_store(directory, temporary, temporary)
        timestamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
        backup = root / (timestamp + '-' + temporary.name.removeprefix('.building-'))
        temporary.rename(backup)
    finally:
        if temporary.exists():
            shutil.rmtree(temporary)
    return backup, original


def _prepare_replacement(replacement, backup, mode):
    with closing(open_application(replacement)) as db, application_connection(backup) as original:
        if _exists(original, 'hmrc_fund_editions'):
            # Keep the cached publication history. Match the freshly imported portfolio separately.
            with transaction(db):
                db.execute(EDITION_SQL)
                db.executemany("INSERT INTO hmrc_fund_editions VALUES (?,?,?,?,?,'{}')", original.execute(
                    'SELECT id,published,checked,digest,message FROM hmrc_fund_editions ORDER BY id'))
        if mode == CLEAR_INVESTMENTS:
            profile = load_share_confirmations(original)
            policies = load_policy_settings(original)
            if profile is not None:
                save_share_confirmations(db, ShareConfirmations((), profile.history_start, profile.history_start,
                    uk_resident_confirmed=profile.uk_resident_confirmed, owner_id=profile.owner_id,
                    capacity=profile.capacity))
                retained = {key: policies[key] for key in ('treaty_context', 'treaty_overrides') if key in policies}
                if retained:
                    with transaction(db):
                        _save(db, dict(format_version=1, income=[], **retained))
        verify_database(db)


def reset_investor_store(directory, mode, expected):
    """Verify a backup, prepare a fresh database, then commit by moving the reset marker."""
    directory = Path(directory).resolve(strict=True)
    if mode not in (CLEAR_INVESTMENTS, RESET_ALL) or expected.store != str(directory):
        raise ValueError('Confirm a reset for the currently open investor store.')
    stage = directory / RESET_STAGE
    if stage.exists() or stage.is_symlink():
        raise ResetRecoveryRequired('An earlier reset needs recovery. Close and restart SonicTax.')
    with application_connection(directory) as db:
        if database_revision(db) != expected.digest:
            raise StaleRevision('Investor data changed. Reopen Settings and confirm the reset again.')
    backup, original = _verified_backup(directory)
    stage.mkdir(mode=0o700)
    replacement, displaced = stage / 'replacement', stage / 'original'
    try:
        _prepare_replacement(replacement, backup, mode)
        paths = set(original)
        if (directory / 'application.sqlite-shm').exists():
            paths.add(Path('application.sqlite-shm'))
        for relative in sorted(paths):
            if _managed(relative, mode == RESET_ALL):
                _move(directory / relative, displaced / relative)
        _move(replacement / DATABASE, directory / DATABASE)
        with application_connection(directory):
            pass
        committed = backup / '.completed-reset'
        stage.rename(committed)
    except Exception as error:
        try:
            recover_interrupted_reset(directory)
        except Exception as recovery_error:
            raise ResetRecoveryRequired(
                f'Close and restart SonicTax to recover the interrupted reset. Verified backup: {backup}') from recovery_error
        raise ValueError(f'Reset failed and the previous investor data was restored. Verified backup: {backup}. {error}') from error
    shutil.rmtree(committed, ignore_errors=True)
    return backup
