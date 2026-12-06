"""Atomic incremental ingestion of supplied records; no XML parsing."""
import hashlib
import json
import sqlite3
from contextlib import contextmanager


class StaleRevision(ValueError):
    """A displayed database snapshot no longer matches the writer's snapshot."""


def database_revision(connection):
    """Hash SQLite's consistent database image, including committed WAL pages.

    Consumers performing several reads must hold a read transaction. Writers
    compare this after BEGIN IMMEDIATE, before mutating the current profile.
    This is ephemeral concurrency evidence, never a stored schema revision.
    """
    return hashlib.sha256(connection.serialize()).hexdigest()


@contextmanager
def transaction(connection, *, expected_revision=None):
    if connection.in_transaction:
        raise ValueError('Nested imports are not supported')
    connection.execute('BEGIN IMMEDIATE')
    try:
        if expected_revision is not None and database_revision(connection) != expected_revision:
            raise StaleRevision('Saved records changed. Reopen the editor before saving.')
        yield
        connection.commit()
    except BaseException:
        connection.rollback()
        raise


def _text(value, name):
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise ValueError(name + ' must be a nonempty string without surrounding whitespace')
    if any(ord(character) < 32 or ord(character) == 127 for character in value):
        raise ValueError(name + ' must not contain control characters')
    return value


def _store_records(connection, xml, original_name, broker, account, records):
    """Store a batch for one account, even if these XML bytes already exist.

    Multiple accounts/batches can ingest the same file. Locators must identify
    records globally within that file, including account context. No whole-file
    completion is inferred. `duplicate` means bytes already stored, not records
    skipped; `occurrences_added` reports new records in this batch. On reimport,
    return all unresolved conflicts associated with the file, across accounts.
    """
    if not connection.in_transaction:
        raise ValueError('Record storage requires an active transaction')
    if not isinstance(xml, bytes):
        raise TypeError('XML must be bytes')
    broker = _text(broker, 'broker')
    account = _text(account, 'account')
    digest = hashlib.sha256(xml).hexdigest()
    added = 0
    existing = connection.execute(
        'SELECT id,xml FROM imported_files WHERE sha256=?', (digest,)
    ).fetchone()
    if existing:
        file_id = existing[0]
        if existing[1] != xml:
            raise ValueError('Stored hash does not match XML bytes')
    else:
        file_id = connection.execute(
            'INSERT INTO imported_files(sha256,xml,original_name) VALUES(?,?,?)',
            (digest, xml, str(original_name))
        ).lastrowid
    found = connection.execute(
        'SELECT id FROM accounts WHERE broker=? AND broker_account_id=?',
        (broker, account)
    ).fetchone()
    account_id = found[0] if found else connection.execute(
        'INSERT INTO accounts(broker,broker_account_id) VALUES(?,?)', (broker, account)
    ).lastrowid
    for record in records:
        kind = record['kind']
        if kind not in ('trade', 'cash', 'corporate_action'):
            raise ValueError('Unknown transaction kind')
        namespace = _text(record['namespace'], 'namespace')
        broker_id = _text(record['broker_id'], 'broker_id')
        locator = _text(record['locator'], 'locator')
        leg = record.get('leg_key', '')
        action_id = ''
        if kind == 'corporate_action':
            leg = _text(leg, 'leg_key')
            action_id = _text(record['action_id'], 'action_id')
        elif leg != '':
            raise ValueError('Trades and cash transactions must have an empty leg_key')
        attributes = record['attributes']
        if not isinstance(attributes, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in attributes.items()
        ):
            raise TypeError('Original attributes must be strings; floats are forbidden')
        payload = json.dumps(attributes, sort_keys=True, ensure_ascii=True,
                             separators=(',', ':'))
        identity = (account_id, kind, namespace, broker_id, leg)
        found = connection.execute(
            'SELECT id FROM broker_transactions WHERE account_id=? AND kind=? '
            'AND identity_namespace=? AND broker_id=? AND leg_key=?', identity
        ).fetchone()
        if found:
            tid = found[0]
        else:
            tid = connection.execute(
                'INSERT INTO broker_transactions'
                '(account_id,kind,identity_namespace,broker_id,leg_key) VALUES(?,?,?,?,?)',
                identity
            ).lastrowid
            if kind == 'corporate_action':
                # First-seen canonical grouping remains unchanged. Each source
                # version below independently preserves its incoming grouping.
                connection.execute('INSERT INTO corporate_actions VALUES(?,?)',
                                   (tid, action_id))
            else:
                table = {'trade': 'broker_trades', 'cash': 'cash_transactions'}[kind]
                connection.execute('INSERT INTO ' + table + ' VALUES(?)', (tid,))
        version = connection.execute(
            'SELECT id FROM source_versions WHERE transaction_id=? '
            'AND attributes_json=? AND action_id=?', (tid, payload, action_id)
        ).fetchone()
        vid = version[0] if version else connection.execute(
            'INSERT INTO source_versions(transaction_id,attributes_json,action_id) '
            'VALUES(?,?,?)', (tid, payload, action_id)
        ).lastrowid
        occurrence = connection.execute(
            'SELECT transaction_id,version_id FROM statement_occurrences '
            'WHERE file_id=? AND source_locator=?', (file_id, locator)
        ).fetchone()
        if occurrence:
            if occurrence != (tid, vid):
                raise sqlite3.IntegrityError('Source locator already identifies different data')
        else:
            connection.execute(
                'INSERT INTO statement_occurrences'
                '(file_id,source_locator,transaction_id,version_id) VALUES(?,?,?,?)',
                (file_id, locator, tid, vid)
            )
            added += 1
    conflicts = []
    rows = connection.execute(
        'SELECT DISTINCT o.transaction_id,o.version_id FROM statement_occurrences o '
        'WHERE o.file_id=? AND (SELECT count(*) FROM source_versions v '
        'WHERE v.transaction_id=o.transaction_id)>1 ORDER BY o.transaction_id,o.version_id',
        (file_id,)
    ).fetchall()
    for tid, vid in rows:
        others = connection.execute(
            'SELECT id FROM source_versions WHERE transaction_id=? AND id<>? ORDER BY id',
            (tid, vid)
        ).fetchall()
        conflicts.append({'transaction_id': tid, 'version_id': vid,
                          'existing_version_ids': [row[0] for row in others]})
    return {'file_id': file_id, 'duplicate': bool(existing),
            'occurrences_added': added, 'conflicts': conflicts}


def import_records(connection, xml, original_name, broker, account, records):
    """Atomically store a caller-supplied incremental batch for one account.

    No whole-file completeness is inferred. The Flex importer uses the same
    storage helper within its complete-file transaction.
    """
    with transaction(connection):
        return _store_records(connection, xml, original_name, broker, account, records)
