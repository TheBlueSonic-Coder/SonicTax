"""Securities-transfer evidence projected from immutable imported Flex XML.

Transfers are not trades or corporate actions. Stable account/transaction IDs,
all attribute versions and every file occurrence survive overlapping imports.
No UK cost or beneficial ownership is inferred from broker transfer fields.
"""
import hashlib
import json
from dataclasses import dataclass
from decimal import Decimal
from types import MappingProxyType
from typing import Mapping

from ibkr_flex.parser import parse_bytes
from .database import uses_prepared_flex_evidence


@dataclass(frozen=True)
class SecurityTransfer:
    identity: tuple
    version: str
    attributes: Mapping[str, str]
    occurrences: tuple

    @property
    def token(self):
        return self.identity + (self.version,)


def transfers(db, *, verified_documents=None):
    """Use already verified documents only from the caller's read transaction."""
    from cgt_matching.preparation import _source_snapshot_for, parsed_source_document
    snapshot = _source_snapshot_for(db)
    if snapshot is not None and snapshot.get('security_transfers') is not None:
        return snapshot['security_transfers']
    if verified_documents is not None:
        documents = verified_documents.items()
    elif uses_prepared_flex_evidence(db):
        from cgt_matching.database import _verify_files
        accounts = {row[0] for row in db.execute('SELECT broker_account_id FROM accounts')}
        documents = _verify_files(db, accounts)[1].items()
    else:
        documents = _legacy_transfer_documents(db, snapshot, parsed_source_document)
    result = {}
    for file_id, document in documents:
        for statement in document.statements:
            for row in statement.ancillary_records:
                if row.tag != 'Transfer':
                    continue
                attrs = dict(row.attributes)
                identity = ('IBKR', row.account_id, attrs['transactionID'])
                version = hashlib.sha256(json.dumps(attrs, sort_keys=True,
                    separators=(',', ':'), ensure_ascii=False).encode('utf8')).hexdigest()
                key = identity, version
                entry = result.setdefault(key, [attrs, []])
                entry[1].append((file_id, document.sha256, row.locator))
    rows = tuple(SecurityTransfer(identity, version, MappingProxyType(attrs), tuple(occurrences))
        for (identity, version), (attrs, occurrences) in sorted(result.items()))
    if snapshot is not None:
        snapshot['security_transfers'] = rows
    return rows


def _legacy_transfer_documents(db, snapshot, parsed_source_document):
    parsed = snapshot['verified'][1] if snapshot is not None and snapshot['verified'] is not None else {}
    for file_id, digest, xml in db.execute('SELECT id,sha256,xml FROM imported_files ORDER BY id'):
        if hashlib.sha256(xml).hexdigest() != digest:
            raise ValueError('Imported transfer XML hash differs from its stored digest')
        # XML element names cannot use entity escapes. UTF-16/32 encodings
        # insert NUL bytes into these ASCII names; retain that case too.
        if file_id not in parsed and b'<Transfers' not in xml.replace(b'\x00', b''):
            continue
        yield file_id, parsed.get(file_id) or parsed_source_document(snapshot, file_id, digest, xml, parse_bytes)


def reconcile(rows):
    """Return exact reciprocal internal pairs, external arrivals and exceptions.

    A mechanical pair is only a candidate for same-owner confirmation. Ambiguous
    identities/quantities/links are never chosen by import order or ticker.
    """
    from cgt_matching.database import _day
    versions = {}
    for row in rows:
        versions.setdefault(row.identity, []).append(row)
    issues, eligible, external = [], [], []
    for row in rows:
        a = row.attributes
        reason = ''
        q = Decimal(a['quantity'])
        if a['assetCategory'] == 'CASH' and not a.get('conid') and q == 0:
            # Retained cash-movement evidence, never missing securities or UK
            # acquisition costs. Cash classification remains in its own path.
            continue
        if len(versions[row.identity]) != 1:
            reason = 'Conflicting broker transfer versions; obtain a corrected statement before review'
        elif a['assetCategory'] != 'STK' or not a.get('conid') or not q.is_finite() or not q:
            reason = 'Unsupported transfer instrument or quantity; provide identified securities evidence'
        elif a['direction'] not in ('IN', 'OUT') or (q > 0) != (a['direction'] == 'IN'):
            reason = 'Transfer direction and signed quantity disagree; obtain corrected broker evidence'
        elif a['type'] == 'FOP' and a['direction'] == 'IN':
            external.append(row)
        elif a['type'] == 'INTERNAL':
            eligible.append(row)
        else:
            reason = 'Unsupported transfer type/direction; review ownership and historical basis'
        if reason:
            issues.append((row, reason))
    def matches(x, y):
        a, b = x.attributes, y.attributes
        return (a['direction'] != b['direction'] and x.identity[1] != y.identity[1]
            and a.get('account') == y.identity[1] and b.get('account') == x.identity[1]
            and a['conid'] == b['conid'] and a['assetCategory'] == b['assetCategory']
            and (not a.get('isin') or not b.get('isin') or a['isin'] == b['isin'])
            and _day(a['date'], 'transfer') == _day(b['date'], 'transfer')
            and Decimal(a['quantity']) == -Decimal(b['quantity'])
            and all(not a.get(k) or not b.get(k) or a[k] == b[k] for k in
                ('transactionID', 'positionInstructionID', 'positionInstructionSetID', 'clientReference')))
    candidates = {x.token: [y for y in eligible if matches(x, y)] for x in eligible}
    pairs = []
    for row in eligible:
        found = candidates[row.token]
        if len(found) == 1 and len(candidates[found[0].token]) == 1:
            if row.attributes['direction'] == 'OUT':
                pairs.append((row, found[0]))
        else:
            issues.append((row, 'Unmatched or ambiguous internal transfer; import both reciprocal legs or correct broker identifiers'))
    return tuple(pairs), tuple(external), tuple(issues)
