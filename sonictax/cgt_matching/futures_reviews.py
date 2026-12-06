"""Local source-version-bound futures reviews without an SQLite migration."""
from dataclasses import dataclass
from datetime import date
from hashlib import sha256
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from .models import SourceRef


FILENAME = 'futures-reviews.json'
TREATMENTS = {
    'match': 'Confirm opening-lot links',
    'capital': 'Confirm capital treatment for the contract',
    'exempt': 'Confirm exemption for the contract',
    'close_cash_verified': 'Confirm closing cash and opening lots',
    'variation': 'Recognise an evidenced settlement payment',
    'cash_expiry': 'Confirm final cash settlement',
    'delivery': 'Confirm physical delivery and the resulting asset posting',
    'collateral': 'Identify a collateral movement',
    'option_link': 'Link an exercised or assigned option to a futures opening',
    'option_cash': 'Confirm a standalone futures-option disposal',
    'transfer': 'Confirm same-owner futures transfer',
}


@dataclass(frozen=True)
class FuturesReview:
    source: SourceRef
    kind: str
    tax_date: date
    cash_date: date
    openings: tuple = ()
    evidence: tuple = ()
    reason: str = ''


def _pack_ref(ref):
    return [ref.canonical_id, ref.version_id]


def _ref(value):
    if (not isinstance(value, list) or len(value) != 2 or
            any(not isinstance(item, str) or not item or item != item.strip() for item in value)):
        raise ValueError('A futures review needs an exact broker source and version')
    return SourceRef(*value)


def _record(review):
    return dict(source=_pack_ref(review.source), kind=review.kind, tax_date=review.tax_date.isoformat(),
                cash_date=review.cash_date.isoformat(), openings=[_pack_ref(ref) for ref in review.openings],
                evidence=list(review.evidence), reason=review.reason)


def decode_review(record):
    kind = record['kind']
    reason = record['reason']
    evidence = tuple(record['evidence'])
    openings = tuple(_ref(ref) for ref in record['openings'])
    if (kind not in TREATMENTS or not isinstance(reason, str) or not reason.strip() or
            not isinstance(record['evidence'], list) or
            any(not isinstance(ref, str) or not ref.strip() for ref in evidence) or
            len(set(evidence)) != len(evidence) or len(set(openings)) != len(openings)):
        raise ValueError('A futures review needs a supported treatment and unique supporting references')
    return FuturesReview(_ref(record['source']), kind, date.fromisoformat(record['tax_date']),
                         date.fromisoformat(record['cash_date']), openings, evidence, reason.strip())


def reviews_revision(directory):
    path = Path(directory) / FILENAME
    try:
        return sha256(path.read_bytes()).hexdigest()
    except FileNotFoundError:
        return None


def load_futures_reviews(directory):
    try:
        value = json.loads((Path(directory) / FILENAME).read_bytes())
    except FileNotFoundError:
        return {}
    if not isinstance(value, dict) or value.get('version') != 1 or not isinstance(value.get('reviews'), list):
        raise ValueError('Unsupported futures review store version')
    records = tuple(decode_review(row) for row in value['reviews'])
    result = {row.source: row for row in records}
    if len(result) != len(records):
        raise ValueError('Duplicate futures source review')
    return result


def save_futures_review(directory, expected_db, expected_reviews, review):
    from annual_policy_store import _locked
    from application_store import application_connection
    from cgt_db.repository import StaleRevision, database_revision

    directory = Path(directory).resolve()
    path = directory / FILENAME
    review = decode_review(_record(review))
    with _locked(path), application_connection(directory) as db:
        def require_current():
            if database_revision(db) != expected_db or reviews_revision(directory) != expected_reviews:
                raise StaleRevision('The source or futures reviews changed. Reopen the review before saving.')

        require_current()
        if not review.source.canonical_id.startswith('futures-') and db.execute(
                'SELECT 1 FROM source_versions WHERE transaction_id=? AND id=?',
                _pack_ref(review.source)).fetchone() is None:
            raise ValueError('The futures source revision no longer exists')
        current = load_futures_reviews(directory)
        if current.get(review.source) == review:
            return False
        current[review.source] = review
        payload = json.dumps(dict(version=1, reviews=[_record(current[key]) for key in sorted(current)]),
                             indent=2, ensure_ascii=False)
        temporary = None
        try:
            with NamedTemporaryFile(dir=directory, delete=False) as output:
                temporary = Path(output.name)
                output.write(payload.encode('utf-8'))
                output.flush()
                os.fsync(output.fileno())
            require_current()
            os.replace(temporary, path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
    return True
