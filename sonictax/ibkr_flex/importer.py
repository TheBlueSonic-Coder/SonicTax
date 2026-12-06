"""Complete-file Flex ingestion using the existing SQLite storage foundation."""
import json
from datetime import datetime
from pathlib import Path

from cgt_db.database import uses_prepared_flex_evidence
from cgt_db.repository import _store_records, _text, transaction
from .parser import parse_bytes


class FlexImportError(ValueError):
    """The parsed document cannot be imported completely and consistently."""


def _validate_statement_period(attributes, statement_number):
    # Use the same broker date format as the statement coverage verifier.
    days = []
    for field in ('fromDate', 'toDate'):
        try:
            days.append(datetime.strptime(attributes[field], '%d-%b-%y').date())
        except ValueError as error:
            raise FlexImportError(f'Statement {statement_number}: invalid {field} date') from error
    start, end = days
    if end < start:
        raise FlexImportError(f'Statement {statement_number}: statement period ends before it starts')


def _mapped(record):
    attributes = dict(record.attributes)
    identifier = _text(attributes.get('transactionID'), 'transactionID')
    # Identity uses the supplied broker transaction identifier, never prices,
    # dates, position quantities, execution IDs or a file-relative row number.
    result = dict(kind=record.kind, namespace='transactionID', broker_id=identifier,
                  locator=record.locator, attributes=attributes)
    if record.kind == 'cash':
        # Original dateTime was required by the parser. Require its separate
        # reporting date too, so adjustments cannot lose either date unnoticed.
        _text(attributes.get('reportDate'), 'cash reportDate')
    if record.kind == 'corporate_action':
        result['leg_key'] = identifier
        result['action_id'] = _text(attributes.get('actionID'), 'actionID')
    return result


def _population(connection):
    result = dict(trade=0, cash=0, corporate_action=0)
    result.update(connection.execute('SELECT kind,count(*) FROM broker_transactions GROUP BY kind'))
    return result


def _verify_coverage(connection, file_id, expected):
    actual = {}
    rows = connection.execute(
        'SELECT o.source_locator,a.broker,a.broker_account_id,t.kind,t.identity_namespace,'
        't.broker_id,t.leg_key,v.action_id,v.attributes_json '
        'FROM statement_occurrences o JOIN broker_transactions t ON t.id=o.transaction_id '
        'JOIN accounts a ON a.id=t.account_id JOIN source_versions v ON v.id=o.version_id '
        'WHERE o.file_id=?', (file_id,)
    )
    for locator, broker, account, kind, namespace, identifier, leg, action, attributes in rows:
        actual[locator] = (broker, account, kind, namespace, identifier, leg, action,
                           json.loads(attributes))
    if actual != expected:
        raise FlexImportError('Stored occurrences do not match the complete parsed document')


def import_flex_bytes(connection, xml, original_name='<memory>'):
    """Parse and atomically import every supported transaction in these bytes.

    The entire XML file, including all contained account statements, shares one
    transaction. Orders and ancillary rows are retained as supporting evidence
    and excluded from canonical transactions. No partial document is accepted.
    Completeness is verified on every call, including identical-file reimports.
    """
    parsed = parse_bytes(xml)
    batches = []
    expected = {}
    excluded_orders = 0
    for number, statement in enumerate(parsed.statements, 1):
        _validate_statement_period(statement.attributes, number)
        account = _text(statement.attributes['accountId'], 'accountId')
        batch = []
        for record in statement.records:
            if record.kind == 'order':
                excluded_orders += 1
                continue
            mapped = _mapped(record)
            batch.append(mapped)
            expected[record.locator] = (
                'IBKR', account, record.kind, 'transactionID', mapped['broker_id'],
                mapped.get('leg_key', ''), mapped.get('action_id', ''), mapped['attributes'])
        batches.append((account, batch))
    if connection.execute('PRAGMA foreign_keys').fetchone() != (1,):
        raise FlexImportError('Use a connection with foreign keys enabled')
    if connection.execute('PRAGMA recursive_triggers').fetchone() != (1,):
        raise FlexImportError('Use a connection with recursive triggers enabled')
    with transaction(connection):
        before = _population(connection)
        versions_before = connection.execute('SELECT count(*) FROM source_versions').fetchone()[0]
        for account, records in batches:
            for record in records:
                if record['kind'] == 'corporate_action':
                    old = connection.execute(
                        "SELECT t.leg_key FROM broker_transactions t JOIN accounts a "
                        "ON a.id=t.account_id WHERE a.broker='IBKR' AND a.broker_account_id=? "
                        "AND t.kind='corporate_action' AND t.identity_namespace='transactionID' "
                        'AND t.broker_id=?', (account, record['broker_id'])
                    ).fetchall()
                    if any(row[0] != record['leg_key'] for row in old):
                        raise FlexImportError('Existing corporate-action identity uses a different leg key')
        results = [_store_records(connection, xml, original_name, 'IBKR', account, records)
                   for account, records in batches]
        file_id = results[0]['file_id']
        if uses_prepared_flex_evidence(connection):
            from cgt_db.flex_evidence import verify_import
            try:
                verify_import(connection, file_id, parsed, insert=True)
            except ValueError as error:
                raise FlexImportError(str(error)) from error
        else:
            _verify_coverage(connection, file_id, expected)
        after = _population(connection)
        created = {kind: after[kind] - before[kind] for kind in after}
        added = sum(result['occurrences_added'] for result in results)
        result = dict(
            file_id=file_id, duplicate_file=results[0]['duplicate'],
            complete=True, statement_count=len(parsed.statements),
            parsed_counts=parsed.counts, counts_by_account=parsed.counts_by_account,
            canonical_created=created, unique_transaction_counts=after,
            canonical_reuses=len(expected) - sum(created.values()),
            occurrences_added=added, occurrences_already_present=len(expected) - added,
            source_versions_created=connection.execute('SELECT count(*) FROM source_versions')
            .fetchone()[0] - versions_before,
            conflicts=results[-1]['conflicts'], excluded_order_records=excluded_orders,
            excluded_ancillary_records=sum(r.tag != 'Transfer' for s in parsed.statements for r in s.ancillary_records))
        transfer_count = sum(r.tag == 'Transfer' for s in parsed.statements for r in s.ancillary_records)
        if transfer_count:
            # Retain exact occurrences as supporting evidence separately from trades.
            from cgt_db.security_transfers import transfers
            stored = transfers(connection)
            # Repeated identical rows share a version but retain all occurrences.
            if sum(sum(o[0] == file_id for o in row.occurrences) for row in stored) != transfer_count:
                raise FlexImportError('Transfer occurrences differ from the complete document')
            result['transfer_records'] = transfer_count
            result['unique_transfer_identities'] = len({r.identity for r in stored})
            counts = {}
            for row in stored:
                counts[row.identity] = counts.get(row.identity, 0) + 1
            result['transfer_conflicts'] = tuple(k for k, count in counts.items() if count > 1)
    return result


def import_flex_file(connection, path):
    """Read a file once; preserve those exact bytes and its basename."""
    path = Path(path)
    return import_flex_bytes(connection, path.read_bytes(), path.name)
