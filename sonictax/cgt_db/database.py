"""Portable initialisation and ordered transactional SQL migrations."""
import sqlite3
from pathlib import Path


MIGRATIONS = ('001_initial.sql', '002_integrity.sql', '003_option_share_bridge.sql',
              '004_flex_evidence.sql', '005_flex_statement_reference.sql')
SCHEMA_VERSION = len(MIGRATIONS)
FLEX_EVIDENCE_SCHEMA = 4


def uses_prepared_flex_evidence(connection):
    version = connection.execute('PRAGMA user_version').fetchone()[0]
    return FLEX_EVIDENCE_SCHEMA <= version <= SCHEMA_VERSION


def _apply(connection, filename):
    sql = (Path(__file__).parent / 'migrations' / filename).read_text(encoding='utf-8')
    statement = ''
    for line in sql.splitlines(True):
        statement += line
        if sqlite3.complete_statement(statement):
            connection.execute(statement)
            statement = ''
    if statement.strip():
        raise ValueError('Incomplete migration SQL: ' + filename)


def _objects(connection):
    return {(kind, name): ' '.join(sql.split()) for kind, name, sql in
            connection.execute('SELECT type,name,sql FROM sqlite_master WHERE sql IS NOT NULL')}


def _expected(version):
    reference = sqlite3.connect(':memory:')
    try:
        for filename in MIGRATIONS[:version]:
            _apply(reference, filename)
        return _objects(reference)
    finally:
        reference.close()


def _validate(connection, version):
    actual = _objects(connection)
    for key, definition in _expected(version).items():
        if actual.get(key) != definition:
            raise ValueError('Missing or changed schema object: {}'.format(key[1]))


def _validate_records(connection):
    invalid = connection.execute(
        "SELECT id FROM broker_transactions WHERE "
        "(kind IN ('trade','cash') AND leg_key<>'') OR "
        "(kind='corporate_action' AND length(trim(leg_key))=0)"
    ).fetchone()
    if invalid:
        raise ValueError('Existing transaction has an invalid leg identity')
    for table, kind in (('broker_trades', 'trade'), ('cash_transactions', 'cash'),
                        ('corporate_actions', 'corporate_action')):
        if connection.execute(
            'SELECT s.transaction_id FROM ' + table + ' s JOIN broker_transactions t '
            'ON t.id=s.transaction_id WHERE t.kind<>?', (kind,)
        ).fetchone():
            raise ValueError('Existing transaction has an incorrect subtype')


def _validate_foreign_keys(connection, version):
    if version != FLEX_EVIDENCE_SCHEMA:
        violation = connection.execute('PRAGMA foreign_key_check').fetchone()
        if violation:
            raise ValueError('Database has foreign key violations in ' + violation[0])
        return

    # Schema validation has checked the exact definition of this table. Its
    # only foreign key has two non-null INTEGER columns. Checking each pair
    # once avoids repeatedly seeking the same large WITHOUT ROWID parent.
    if connection.execute('''
        SELECT 1 FROM (
            SELECT DISTINCT file_id, statement_index FROM flex_supporting_rows
        ) AS child
        WHERE NOT EXISTS (
            SELECT 1 FROM flex_statements AS parent
            WHERE parent.file_id = child.file_id
              AND parent.statement_index = child.statement_index
        ) LIMIT 1
    ''').fetchone():
        raise ValueError('Database has foreign key violations in flex_supporting_rows')

    # Include every other main-schema table, including application tables and
    # any additional tables, using SQLite's own check for their relationships.
    for (name,) in connection.execute(
            "SELECT name FROM main.sqlite_schema WHERE type = 'table' AND name <> 'flex_supporting_rows'"):
        if connection.execute("SELECT 1 FROM pragma_foreign_key_check(?, 'main') LIMIT 1", (name,)).fetchone():
            raise ValueError('Database has foreign key violations in ' + name)


def _begin_schema_transaction(connection):
    foreign_keys = True
    while True:
        connection.execute(f'PRAGMA foreign_keys = {int(foreign_keys)}')
        connection.execute('BEGIN IMMEDIATE')
        version = connection.execute('PRAGMA user_version').fetchone()[0]
        # Older populated schemas rebuild source_versions. Fresh creation and
        # the index-only migration from v4 can enforce foreign keys throughout.
        enforce = not 0 < version < FLEX_EVIDENCE_SCHEMA
        if enforce == foreign_keys:
            return version
        connection.rollback()
        foreign_keys = enforce


def connect(path):
    """Open, validate and migrate a database; reject damaged/unknown schemas."""
    connection = sqlite3.connect(str(Path(path)), isolation_level=None)
    try:
        connection.execute('PRAGMA recursive_triggers = ON')
        version = _begin_schema_transaction(connection)
        if version > len(MIGRATIONS):
            raise ValueError('Unsupported database version: {}'.format(version))
        if version == 0 and _objects(connection):
            raise ValueError('Refusing to initialise a nonempty unversioned database')
        if version:
            _validate(connection, version)
        for index in range(version, len(MIGRATIONS)):
            _apply(connection, MIGRATIONS[index])
            if MIGRATIONS[index] == '004_flex_evidence.sql':
                from .flex_evidence import backfill
                backfill(connection)
            connection.execute('PRAGMA user_version = {}'.format(index + 1))
        if version != len(MIGRATIONS):
            _validate(connection, len(MIGRATIONS))
        _validate_records(connection)
        _validate_foreign_keys(connection, len(MIGRATIONS))
        connection.commit()
        connection.execute('PRAGMA foreign_keys = ON')
        if connection.execute('PRAGMA foreign_keys').fetchone() != (1,):
            raise ValueError('SQLite foreign key support is required')
        return connection
    except BaseException:
        if connection.in_transaction:
            connection.rollback()
        connection.close()
        raise
