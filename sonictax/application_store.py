# Copyright (C) 2026 TheBlueSonic-Coder
# SPDX-License-Identifier: GPL-3.0-only

"""Framework-independent access to an existing current investor store."""
import hashlib
from contextlib import contextmanager
from pathlib import Path

from cgt_db.application import (open_application, DECISION_SQL, SHARE_CONFIRMATIONS_SQL,
    OPTION_CONFIRMATIONS_SQL, INCOME_REVIEWS_SQL)
from cgt_matching.database import _readonly_connection, _check_schema


def database_hash(directory):
    return hashlib.sha256((Path(directory) / 'application.sqlite').read_bytes()).hexdigest()


@contextmanager
def application_connection(directory, writable=False):
    """Require an existing current application, never create or migrate one."""
    path = Path(directory).resolve() / 'application.sqlite'
    db = _readonly_connection(path)
    try:
        _check_schema(db)
        expected = {'investment_decisions': DECISION_SQL,
            'share_confirmations': SHARE_CONFIRMATIONS_SQL,
            'option_confirmations': OPTION_CONFIRMATIONS_SQL, 'income_reviews': INCOME_REVIEWS_SQL}
        for name, sql in expected.items():
            row = db.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone()
            if row is None or ' '.join(row[0].split()) != ' '.join(sql.split()):
                raise ValueError('The investor database is missing or has an incompatible application table: ' + name)
        if not writable:
            yield db
            return
    finally:
        db.close()
    db = open_application(directory)
    try:
        yield db
    finally:
        db.close()
