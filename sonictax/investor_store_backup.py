# Copyright (C) 2026 TheBlueSonic-Coder
# SPDX-License-Identifier: GPL-3.0-only

"""Verified local copies of an investor store, shared with development refresh."""
from contextlib import closing
from hashlib import file_digest
import os
import shutil
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory

from application_store import application_connection
from cgt_db.database import FLEX_EVIDENCE_SCHEMA, _validate, _validate_foreign_keys


DATABASE = Path('application.sqlite')
DATABASE_FILES = {DATABASE, Path('application.sqlite-wal')}
RESET_STAGE = '.sonictax-reset'
RUNTIME_PATHS = {'.sonictax-ui', '.sonictax.lock', '.tmp', 'application.sqlite-shm'}


def _read_error(error):
    raise error


def ordinary(path):
    if path.is_symlink() or path.is_junction() or (not path.is_dir() and (
            not path.is_file() or path.stat().st_nlink != 1)):
        raise ValueError(f'Expected an ordinary file or directory: {path.name}.')


def _digest(path):
    with path.open('rb') as handle:
        return file_digest(handle, 'sha256').hexdigest()


def source_manifest(source):
    signatures = {}
    for directory, folders, files in source.walk(on_error=_read_error):
        if directory == source:
            if RESET_STAGE in folders or RESET_STAGE in files:
                raise ValueError('Recover the interrupted investor reset before copying this store.')
            if 'application.sqlite-journal' in files:
                raise ValueError('Finish any active investor save before copying the store.')
            folders[:] = [name for name in folders if name not in RUNTIME_PATHS]
            files = [name for name in files if name not in RUNTIME_PATHS]
        for name in folders + files:
            ordinary(directory / name)
        for name in files:
            path = directory / name
            signatures[path.relative_to(source)] = (path.stat().st_mtime_ns, _digest(path))
    return signatures


def verify_database(db):
    if db.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
        raise ValueError('The investor copy failed SQLite integrity checks.')
    version = db.execute('PRAGMA user_version').fetchone()[0]
    if version >= FLEX_EVIDENCE_SCHEMA:
        _validate(db, version)
    _validate_foreign_keys(db, version)


def copy_verified_store(source, target, work):
    """Hash-check file copies and verify a consistent SQLite snapshot, including WAL."""
    original = source_manifest(source)
    if DATABASE not in original:
        raise ValueError('The source investor store must contain application.sqlite.')
    with TemporaryDirectory(dir=work, prefix='snapshot-') as folder:
        snapshot = Path(folder)
        for relative, (_, digest) in original.items():
            destination = (snapshot if relative in DATABASE_FILES else target) / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            if destination.exists() or destination.is_symlink():
                raise ValueError('Verified copies require a fresh destination.')
            shutil.copyfile(source / relative, destination)
            with destination.open('r+b') as stream:
                os.fsync(stream.fileno())
            if _digest(destination) != digest:
                raise ValueError('Investor files changed during refresh or backup. Finish active saves and retry.')
        if source_manifest(source) != original:
            raise ValueError('Investor files changed during refresh or backup. Finish active saves and retry.')
        with closing(sqlite3.connect(snapshot / DATABASE)) as copied, \
                closing(sqlite3.connect(target / DATABASE)) as backup:
            copied.backup(backup)
            verify_database(backup)
    with application_connection(target):
        pass
    return original
