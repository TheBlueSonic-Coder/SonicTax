"""Load exact, source-bound reviewed SA108 option classifications."""
import hashlib
import json
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Tuple

from .models import SourceRef
from .option_events import OptionContractIdentity
from .option_replay import OptionReplayResult
from .option_reporting import (
    purchased_option_instrument_id, writer_option_instrument_id)
from .sa108_reporting import (
    CAPITAL, NOT_OFFSHORE_FUND, OTHER_ASSETS, ReportingClassification,
    Sa108ReportingError)


@dataclass(frozen=True)
class OptionClassificationSourceEvidence:
    """One reporting identity and the immutable contract that supports it."""
    instrument_id: str
    reporting_kind: str
    reporting_date: date
    source_ref: SourceRef
    contract: OptionContractIdentity
    identity_review_reason: str


@dataclass(frozen=True)
class ReviewedOptionClassificationRecord:
    classification: ReportingClassification
    reporting_kind: str
    source_ref: SourceRef
    contract: OptionContractIdentity
    approval_provenance: str


@dataclass(frozen=True)
class ReviewedOptionClassificationInputs:
    classifications: Tuple[ReportingClassification, ...]
    records: Tuple[ReviewedOptionClassificationRecord, ...]
    canonical_identity_sha256: str


def _text(value, name):
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise Sa108ReportingError(name + ' must be a nonempty trimmed string')
    return value


def _day(value, name):
    _text(value, name)
    try:
        result = date.fromisoformat(value)
    except ValueError:
        raise Sa108ReportingError(name + ' must be an ISO date')
    if result.isoformat() != value:
        raise Sa108ReportingError(name + ' must use canonical ISO format')
    return result


def _decimal(value, name):
    _text(value, name)
    try:
        result = Decimal(value)
    except InvalidOperation:
        raise Sa108ReportingError(name + ' must be an exact decimal string')
    if not result.is_finite():
        raise Sa108ReportingError(name + ' must be finite')
    return result


def canonical_option_identity_sha256(instrument_ids):
    values = tuple(sorted(instrument_ids))
    if (not values or len(values) != len(set(values)) or
            any(not isinstance(item, str) or not item for item in values)):
        raise Sa108ReportingError('Canonical option identities are invalid')
    return hashlib.sha256('\n'.join(values).encode('utf8')).hexdigest()


def option_classification_source_evidence(replay):
    """Derive only the reporting identities required by an immutable replay."""
    if not isinstance(replay, OptionReplayResult) or replay.reconciliation is None:
        raise Sa108ReportingError('Option classification evidence requires replay')
    events = {item.source: item for item in replay.reconciliation.events}
    if len(events) != len(replay.reconciliation.events):
        raise Sa108ReportingError('Option replay contains duplicate event sources')
    evidence = []
    for row in replay.schedule.rows:
        if row.category == 'written' and row.treatment == 'grant':
            reporting_kind, source_ref = 'written', row.source_refs[0]
            instrument_id = writer_option_instrument_id(source_ref)
        elif row.category == 'purchased':
            reporting_kind, source_ref = 'purchased', row.source_refs[-1]
            instrument_id = purchased_option_instrument_id(source_ref)
        else:
            continue
        event = events.get(source_ref)
        if event is None:
            raise Sa108ReportingError('Option reporting source lacks contract evidence')
        evidence.append(OptionClassificationSourceEvidence(
            instrument_id, reporting_kind, row.tax_date, source_ref,
            event.contract, event.identity_review_reason))
    result = tuple(sorted(evidence, key=lambda item: item.instrument_id))
    identities = [item.instrument_id for item in result]
    if len(identities) != len(set(identities)):
        raise Sa108ReportingError('Duplicate canonical option classification identity')
    return result


def _contract(raw):
    required = {'account_id', 'conid', 'underlying_conid', 'put_call', 'strike',
                'expiry', 'multiplier', 'currency'}
    if not isinstance(raw, dict) or set(raw) != required:
        raise Sa108ReportingError('Option classification contract is incomplete')
    return OptionContractIdentity(
        _text(raw['account_id'], 'Option account'),
        _text(raw['conid'], 'Option conid'),
        _text(raw['underlying_conid'], 'Option underlying conid'),
        _text(raw['put_call'], 'Option put/call'),
        _decimal(raw['strike'], 'Option strike'),
        _day(raw['expiry'], 'Option expiry'),
        _decimal(raw['multiplier'], 'Option multiplier'),
        _text(raw['currency'], 'Option currency'))


def _record(raw, evidence):
    required = {
        'instrument_id', 'reporting_kind', 'reporting_date', 'source_version',
        'contract', 'tax_treatment', 'sa108_category', 'offshore_fund_status',
        'evidence', 'approval_provenance'}
    if not isinstance(raw, dict) or set(raw) != required:
        raise Sa108ReportingError('Option classification decision is incomplete')
    instrument_id = _text(raw['instrument_id'], 'Option instrument ID')
    if instrument_id != evidence.instrument_id:
        raise Sa108ReportingError('Unexpected option classification identity')
    kind = _text(raw['reporting_kind'], 'Option reporting kind')
    if kind != evidence.reporting_kind:
        raise Sa108ReportingError('Option reporting kind conflicts with evidence')
    reporting_date = _day(raw['reporting_date'], 'Option reporting date')
    if reporting_date != evidence.reporting_date:
        raise Sa108ReportingError('Option reporting date conflicts with evidence')
    source = raw['source_version']
    if (not isinstance(source, dict) or
            set(source) != {'canonical_id', 'version_id'}):
        raise Sa108ReportingError('Option classification source is invalid')
    source_ref = SourceRef(
        _text(source['canonical_id'], 'Canonical source ID'),
        _text(source['version_id'], 'Source version ID'))
    if source_ref != evidence.source_ref:
        raise Sa108ReportingError('Option classification source version changed')
    contract = _contract(raw['contract'])
    if contract != evidence.contract:
        raise Sa108ReportingError('Option classification contract changed')
    if (raw['tax_treatment'] != CAPITAL or
            raw['sa108_category'] != OTHER_ASSETS or
            raw['offshore_fund_status'] != NOT_OFFSHORE_FUND):
        raise Sa108ReportingError('Unsupported reviewed option classification')
    evidence_text = _text(raw['evidence'], 'Option classification evidence')
    approval = _text(raw['approval_provenance'], 'Option approval provenance')
    classification = ReportingClassification(
        instrument_id, reporting_date, reporting_date, CAPITAL, OTHER_ASSETS,
        NOT_OFFSHORE_FUND, evidence_text, True)
    return ReviewedOptionClassificationRecord(
        classification, kind, source_ref, contract, approval)


def load_reviewed_option_classifications(path, replay, expected_sha256):
    """Validate a complete private decision set against the current replay."""
    expected_sha256 = _text(expected_sha256, 'Expected option identity digest')
    source_evidence = option_classification_source_evidence(replay)
    evidence_by_id = {item.instrument_id: item for item in source_evidence}
    actual_digest = canonical_option_identity_sha256(evidence_by_id)
    if actual_digest != expected_sha256:
        raise Sa108ReportingError('Option replay identity digest mismatch')
    try:
        raw = json.loads(Path(path).read_text(encoding='utf8'))
    except (OSError, ValueError) as error:
        raise Sa108ReportingError(
            'Cannot read reviewed option classification input: ' + str(error))
    if (not isinstance(raw, dict) or
            set(raw) != {'schema_version', 'tax_year_start',
                         'canonical_identity_sha256', 'decisions'} or
            raw['schema_version'] != 1 or
            raw['tax_year_start'] != replay.schedule.tax_year_start or
            not isinstance(raw['decisions'], list)):
        raise Sa108ReportingError('Unsupported reviewed option classification input')
    if raw['canonical_identity_sha256'] != expected_sha256:
        raise Sa108ReportingError('Approved option identity digest mismatch')
    raw_by_id = {}
    for item in raw['decisions']:
        if not isinstance(item, dict):
            raise Sa108ReportingError('Option classification decision is invalid')
        instrument_id = _text(
            item.get('instrument_id'), 'Option instrument ID')
        if instrument_id in raw_by_id:
            raise Sa108ReportingError('Duplicate option classification decision')
        raw_by_id[instrument_id] = item
    if set(raw_by_id) != set(evidence_by_id):
        raise Sa108ReportingError('Missing or unexpected option classifications')
    records = tuple(_record(raw_by_id[instrument_id], evidence_by_id[instrument_id])
                    for instrument_id in sorted(evidence_by_id))
    classifications = tuple(item.classification for item in records)
    if canonical_option_identity_sha256(
            item.instrument_id for item in classifications) != expected_sha256:
        raise Sa108ReportingError('Loaded option identity digest mismatch')
    return ReviewedOptionClassificationInputs(
        classifications, records, actual_digest)
