"""Persist and verify the source-bound Flex evidence introduced in schema 4."""
from dataclasses import dataclass
from hashlib import sha256
import json
from types import MappingProxyType

from ibkr_flex.parser import Record, Statement, parse_bytes


@dataclass(frozen=True)
class FlexEvidence:
    sha256: str
    statements: tuple[Statement, ...]


def _encode(value):
    return json.dumps(value, ensure_ascii=True, separators=(',', ':'))


def _stored(db, file_id):
    statements = db.execute(
        'SELECT statement_index,attributes_json,sections_json,primary_rows_json '
        'FROM flex_statements WHERE file_id=? ORDER BY statement_index', (file_id,)).fetchall()
    supporting = db.execute(
        'SELECT statement_index,row_index,source_locator,kind,tag,attributes_json '
        'FROM flex_supporting_rows WHERE file_id=? ORDER BY statement_index,row_index', (file_id,)).fetchall()
    occurrences = db.execute(
        'SELECT o.source_locator,a.broker,a.broker_account_id,t.kind,t.identity_namespace,t.broker_id,'
        't.leg_key,v.action_id,v.attributes_json,t.id,v.id FROM statement_occurrences o '
        'JOIN broker_transactions t ON t.id=o.transaction_id JOIN accounts a ON a.id=t.account_id '
        'JOIN source_versions v ON v.id=o.version_id AND v.transaction_id=t.id '
        'WHERE o.file_id=? ORDER BY o.source_locator', (file_id,)).fetchall()
    return statements, supporting, occurrences


def _projection(parsed):
    headers, supporting, occurrences = [], [], {}
    for index, statement in enumerate(parsed.statements, 1):
        account = statement.attributes['accountId']
        headers.append((index, _encode(dict(statement.attributes)),
            _encode({tag: dict(value) for tag, value in statement.section_attributes.items()}),
            _encode([(row.locator, row.tag, tuple(row.attributes)) for row in statement.records])))
        auxiliary = tuple(row for row in statement.records if row.kind == 'order') + statement.ancillary_records
        supporting.extend((index, number, row.locator, row.kind, row.tag, _encode(dict(row.attributes)))
                          for number, row in enumerate(auxiliary, 1))
        for row in statement.records:
            if row.kind == 'order':
                continue
            attrs = dict(row.attributes)
            identity = attrs['transactionID']
            action = row.kind == 'corporate_action'
            occurrences[row.locator] = ('IBKR', account, row.kind, 'transactionID', identity,
                identity if action else '', attrs['actionID'] if action else '', attrs)
    return headers, supporting, occurrences


def _digest(file_hash, rows):
    return sha256(_encode((file_hash, rows)).encode('ascii')).hexdigest()


def verify_import(db, file_id, parsed, *, insert=False):
    """Verify both projections against one parsed original inside the import transaction."""
    headers, supporting, expected = _projection(parsed)
    proof = db.execute('SELECT projection_sha256 FROM flex_evidence_proofs WHERE file_id=?', (file_id,)).fetchone()
    if proof is None and insert:
        db.executemany('INSERT INTO flex_statements VALUES (?,?,?,?,?)',
                       ((file_id, *row) for row in headers))
        db.executemany('INSERT INTO flex_supporting_rows VALUES (?,?,?,?,?,?,?)',
                       ((file_id, *row) for row in supporting))
    actual = _stored(db, file_id)
    actual_primary = {row[0]: (*row[1:8], json.loads(row[8])) for row in actual[2]}
    if actual[:2] != (headers, supporting) or actual_primary != expected:
        raise ValueError('Stored source occurrences or supporting evidence differ from the complete original')
    checksum = _digest(parsed.sha256, actual)
    if proof is None and insert:
        db.execute('INSERT INTO flex_evidence_proofs VALUES (?,?)', (file_id, checksum))
    elif proof != (checksum,):
        raise ValueError('Flex projection differs from its verified import proof')


def backfill(db):
    """Prepare existing originals in the transaction which installs schema v4."""
    if not db.in_transaction:
        raise ValueError('Flex evidence backfill requires an active transaction')
    for file_id, digest, raw in db.execute('SELECT id,sha256,xml FROM imported_files ORDER BY id'):
        if sha256(raw).hexdigest() != digest:
            raise ValueError('Stored original XML does not match its SHA-256 hash')
        verify_import(db, file_id, parse_bytes(raw), insert=True)


def audit(db):
    """Explicitly reconcile retained XML, occurrences, and prepared evidence."""
    checked = 0
    for file_id, digest, raw in db.execute('SELECT id,sha256,xml FROM imported_files ORDER BY id'):
        if sha256(raw).hexdigest() != digest:
            raise ValueError('Stored original XML does not match its SHA-256 hash')
        verify_import(db, file_id, parse_bytes(raw))
        checked += 1
    return checked


def documents(db):
    """Read exact prepared statements. Neither missing records nor weak proofs qualify."""
    from cgt_matching.preparation import decode_source_attributes
    for file_id, digest, raw, proof in db.execute(
            'SELECT f.id,f.sha256,f.xml,p.projection_sha256 FROM imported_files f '
            'LEFT JOIN flex_evidence_proofs p ON p.file_id=f.id ORDER BY f.id'):
        if sha256(raw).hexdigest() != digest:
            raise ValueError('Stored original XML does not match its SHA-256 hash')
        rows = _stored(db, file_id)
        if proof is None or proof != _digest(digest, rows):
            raise ValueError('Flex import proof has missing, extra or changed source occurrences or supporting evidence')
        headers, supporting, canonical = rows
        headers = [(index, json.loads(attrs), json.loads(sections), primary)
                   for index, attrs, sections, primary in headers]
        accounts = {index: attrs['accountId'] for index, attrs, _, _ in headers}
        occurrences = {row[0]: row for row in canonical}
        ordered, ancillary = {}, {}
        for index, _, locator, kind, tag, payload in supporting:
            attrs = MappingProxyType(json.loads(payload))
            row = Record(kind, accounts[index], index, locator, tag, attrs)
            if kind == 'order':
                ordered[locator] = row
            else:
                ancillary.setdefault(index, []).append(row)
        statements = []
        for index, attrs, sections, primary in headers:
            account = attrs['accountId']
            records = []
            for locator, tag, keys in json.loads(primary):
                if locator in ordered:
                    kind, raw_attrs = 'order', ordered[locator].attributes
                else:
                    occurrence = occurrences[locator]
                    kind, raw_attrs = occurrence[3], decode_source_attributes(occurrence[8])
                records.append(Record(kind, account, index, locator, tag,
                                      MappingProxyType({key: raw_attrs[key] for key in keys})))
            statements.append(Statement(MappingProxyType(attrs),
                MappingProxyType({tag: MappingProxyType(value) for tag, value in sections.items()}),
                tuple(records), tuple(ancillary.get(index, ()))))
        yield file_id, FlexEvidence(digest, tuple(statements))
