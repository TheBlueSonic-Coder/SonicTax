"""Load source-bound, reviewed SA108 classification decisions from local JSON.

The loader validates decisions against caller-supplied immutable source evidence.
It does not query or write SQLite, infer a classification, or calculate a gain.
"""
import json
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Optional, Tuple

from .models import SourceRef
from .sa108_reporting import (
    CAPITAL, LISTED_SHARES, OFFSHORE_STATUS_UNRESOLVED, REPORTING_FUND,
    UNRESOLVED, ReportingClassification, ReportingCompleteness, ReportingCompletenessIssue,
    Sa108ReportingError)
from .share_reporting import adapt_share_disposals


REVIEWED_DECISION = 'reviewed_decision'
INDEPENDENTLY_VERIFIED = 'independently_verified'
USER_AUTHORISED_UNVERIFIED = 'user_authorised_unverified'
USER_DIRECTED_REPORTING_FUND = 'user_directed_reporting_fund'
EVIDENCE_STATUSES = (
    REVIEWED_DECISION, INDEPENDENTLY_VERIFIED,
    USER_AUTHORISED_UNVERIFIED, USER_DIRECTED_REPORTING_FUND)


def _text(value, name):
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise Sa108ReportingError(name + ' must be a nonempty trimmed string')
    return value


def _day(value, name):
    _text(value, name)
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        raise Sa108ReportingError(name + ' must be an ISO date')
    if parsed.isoformat() != value:
        raise Sa108ReportingError(name + ' must use canonical ISO format')
    return parsed


def _decimal(value, name):
    _text(value, name)
    try:
        parsed = Decimal(value)
    except InvalidOperation:
        raise Sa108ReportingError(name + ' must be an exact decimal string')
    if not parsed.is_finite():
        raise Sa108ReportingError(name + ' must be finite')
    return parsed


@dataclass(frozen=True)
class ClassificationSourceEvidence:
    """The selected immutable source identity expected by one decision."""
    instrument_id: str
    company_id: str
    conid: str
    isin: str
    tax_date: date
    source_ref: SourceRef

    def __post_init__(self):
        for value, name in (
                (self.instrument_id, 'Evidence instrument ID'),
                (self.company_id, 'Evidence company ID'),
                (self.conid, 'Evidence conid'),
                (self.isin, 'Evidence ISIN')):
            _text(value, name)
        if type(self.tax_date) is not date:
            raise Sa108ReportingError('Evidence tax date must be a date')
        if not isinstance(self.source_ref, SourceRef):
            raise Sa108ReportingError('Evidence source must be a SourceRef')


@dataclass(frozen=True)
class ReviewedClassificationRecord:
    """A classification plus the narrower evidence boundary that supports it."""
    classification: ReportingClassification
    company_id: str
    conid: str
    isin: str
    source_refs: Tuple[SourceRef, ...]
    evidence_status: str
    approval_provenance: str
    listing_evidence: str
    hmrc_reporting_fund_reference: Optional[str] = None
    eri_adjustment_gbp: Optional[Decimal] = None
    acquisition_evidence: Optional[str] = None
    reporting_period_evidence: Optional[str] = None
    issuer_eri_evidence: Optional[str] = None
    authorised_assumption: Optional[str] = None
    blocking_reason: Optional[str] = None


@dataclass(frozen=True)
class ReviewedClassificationInputs:
    classifications: Tuple[ReportingClassification, ...]
    records: Tuple[ReviewedClassificationRecord, ...]
    issues: Tuple[ReportingCompletenessIssue, ...]


def _source_refs(raw):
    if not isinstance(raw, list) or not raw:
        raise Sa108ReportingError('Classification source versions must be nonempty')
    refs = []
    for item in raw:
        if not isinstance(item, dict) or set(item) != {'canonical_id', 'version_id'}:
            raise Sa108ReportingError('Invalid classification source-version entry')
        refs.append(SourceRef(_text(item['canonical_id'], 'Canonical source ID'),
                              _text(item['version_id'], 'Source version ID')))
    result = tuple(refs)
    if len(result) != len(set(result)):
        raise Sa108ReportingError('Duplicate classification source version')
    return result


def _record(raw, evidence_by_ref):
    if not isinstance(raw, dict):
        raise Sa108ReportingError('Classification decision must be an object')
    required = {
        'instrument_id', 'company_id', 'conid', 'isin', 'effective_from',
        'effective_to', 'source_versions', 'tax_treatment', 'sa108_category',
        'offshore_fund_status', 'evidence', 'evidence_status',
        'approval_provenance', 'listing_evidence'}
    optional = {
        'hmrc_reporting_fund_reference', 'eri_adjustment_gbp',
        'authorised_assumption', 'blocking_reason', 'acquisition_evidence',
        'reporting_period_evidence', 'issuer_eri_evidence'}
    if not required <= set(raw) or set(raw) - required - optional:
        raise Sa108ReportingError('Classification decision fields are incomplete or unsupported')
    instrument_id = _text(raw['instrument_id'], 'Instrument ID')
    company_id = _text(raw['company_id'], 'Company ID')
    conid = _text(raw['conid'], 'Conid')
    isin = _text(raw['isin'], 'ISIN')
    start = _day(raw['effective_from'], 'Effective-from')
    end = _day(raw['effective_to'], 'Effective-to')
    if end < start:
        raise Sa108ReportingError('Invalid classification effective period')
    refs = _source_refs(raw['source_versions'])
    status = _text(raw['evidence_status'], 'Evidence status')
    if status not in EVIDENCE_STATUSES:
        raise Sa108ReportingError('Unsupported classification evidence status')
    provenance = _text(raw['approval_provenance'], 'Approval provenance')
    listing = _text(raw['listing_evidence'], 'Listing evidence')

    matched = []
    for ref in refs:
        evidence = evidence_by_ref.get(ref)
        if evidence is None:
            raise Sa108ReportingError('Classification source version is not selected evidence')
        if (evidence.instrument_id != instrument_id or
                evidence.company_id != company_id or evidence.conid != conid or
                evidence.isin != isin):
            raise Sa108ReportingError('Classification identity conflicts with source evidence')
        if not start <= evidence.tax_date <= end:
            raise Sa108ReportingError('Classification date does not cover its source evidence')
        matched.append(evidence)

    hmrc_ref = raw.get('hmrc_reporting_fund_reference')
    eri = raw.get('eri_adjustment_gbp')
    assumption = raw.get('authorised_assumption')
    blocker = raw.get('blocking_reason')
    acquisition = raw.get('acquisition_evidence')
    reporting_period = raw.get('reporting_period_evidence')
    issuer_eri = raw.get('issuer_eri_evidence')
    if status == INDEPENDENTLY_VERIFIED:
        if raw['offshore_fund_status'] == REPORTING_FUND:
            _text(hmrc_ref, 'HMRC reporting-fund reference')
            eri = _decimal(eri, 'ERI adjustment')
            acquisition = _text(acquisition, 'Acquisition evidence')
            reporting_period = _text(
                reporting_period, 'Reporting period evidence')
            issuer_eri = _text(issuer_eri, 'Issuer ERI evidence')
    elif status == USER_DIRECTED_REPORTING_FUND:
        _text(assumption, 'Authorised assumption')
        _text(blocker, 'ERI/cost-basis gap')
        if (assumption != REPORTING_FUND or
                raw['tax_treatment'] != CAPITAL or
                raw['offshore_fund_status'] != REPORTING_FUND or
                raw['sa108_category'] != LISTED_SHARES or
                hmrc_ref is not None or eri is not None):
            raise Sa108ReportingError(
                'User-directed reporting-fund treatment requires explicit capital/listed '
                'routing without an independently verified reference or assumed ERI amount')
    elif status == USER_AUTHORISED_UNVERIFIED:
        _text(assumption, 'Authorised assumption')
        _text(blocker, 'Blocking reason')
        if (raw['tax_treatment'] != UNRESOLVED or
                raw['offshore_fund_status'] != OFFSHORE_STATUS_UNRESOLVED or
                raw['sa108_category'] is not None or hmrc_ref is not None or
                eri is not None):
            raise Sa108ReportingError(
                'Unverified user assumption must remain an unresolved classification')
    elif hmrc_ref is not None or eri is not None or assumption is not None or blocker is not None:
        raise Sa108ReportingError('Ordinary reviewed decision has unsupported fund metadata')

    evidence_text = _text(raw['evidence'], 'Classification evidence')
    classification = ReportingClassification(
        instrument_id, start, end, raw['tax_treatment'], raw['sa108_category'],
        raw['offshore_fund_status'], evidence_text, True)
    return ReviewedClassificationRecord(
        classification, company_id, conid, isin, refs, status, provenance,
        listing, hmrc_ref, eri, acquisition, reporting_period, issuer_eri,
        assumption, blocker)


def load_reviewed_classifications(path, source_evidence,
                                  expected_instrument_ids=()):
    """Read and validate a local reviewed input without consulting calculations."""
    if not isinstance(path, Path):
        path = Path(path)
    if (not isinstance(source_evidence, tuple) or
            any(not isinstance(item, ClassificationSourceEvidence)
                for item in source_evidence)):
        raise Sa108ReportingError('Source evidence must be an immutable tuple')
    evidence_by_ref = {item.source_ref: item for item in source_evidence}
    if len(evidence_by_ref) != len(source_evidence):
        raise Sa108ReportingError('Source evidence contains duplicate versions')
    try:
        raw = json.loads(path.read_text(encoding='utf8'))
    except (OSError, ValueError) as error:
        raise Sa108ReportingError('Cannot read reviewed classification input: ' + str(error))
    if (not isinstance(raw, dict) or set(raw) != {'schema_version', 'decisions'} or
            raw['schema_version'] != 1 or not isinstance(raw['decisions'], list)):
        raise Sa108ReportingError('Unsupported reviewed classification input')
    records = tuple(_record(item, evidence_by_ref) for item in raw['decisions'])

    ordered = tuple(sorted(records, key=lambda item: (
        item.classification.instrument_id,
        item.classification.effective_from,
        item.classification.effective_to,
        tuple(item.source_refs))))
    for index, left in enumerate(ordered):
        for right in ordered[index + 1:]:
            a, b = left.classification, right.classification
            if b.instrument_id != a.instrument_id:
                break
            if b.effective_from <= a.effective_to:
                raise Sa108ReportingError('Duplicate or overlapping classification decisions')

    expected = tuple(expected_instrument_ids)
    if any(not isinstance(item, str) or not item for item in expected) or len(set(expected)) != len(expected):
        raise Sa108ReportingError('Expected instrument identities are invalid')
    present = {item.classification.instrument_id for item in ordered}
    issues = [ReportingCompletenessIssue(
        'share_classification', 'No reviewed classification input for ' + item,
        (), True) for item in sorted(set(expected) - present)]
    for item in ordered:
        if item.classification.tax_treatment == UNRESOLVED:
            issues.append(ReportingCompletenessIssue(
                'share_classification', item.blocking_reason,
                item.source_refs, True))
        elif item.evidence_status == USER_DIRECTED_REPORTING_FUND:
            issues.append(ReportingCompletenessIssue(
                'share_eri_basis',
                'Reporting-fund status applied on explicit user instruction; '
                'ERI/cost-basis completeness remains unresolved: ' + item.blocking_reason,
                item.source_refs, True))
    return ReviewedClassificationInputs(
        tuple(item.classification for item in ordered), ordered, tuple(issues))


def adapt_shares_with_reviewed_classifications(calculation, path,
                                               source_evidence,
                                               expected_instrument_ids=()):
    """Validated local-input boundary for the existing read-only share adapter."""
    inputs = load_reviewed_classifications(
        path, source_evidence, expected_instrument_ids)
    return inputs, merge_classification_issues(
        adapt_share_disposals(calculation, inputs.classifications), inputs.issues)


def merge_classification_issues(result, issues):
    """Retain evidence/basis gaps even when a user's routing is applied."""
    if not issues:
        return result
    combined = result.completeness.issues + tuple(
        item for item in issues if item not in result.completeness.issues)
    blocking = any(item.blocks_return_reporting for item in combined)
    return replace(result, completeness=ReportingCompleteness(
        result.completeness.calculation_complete,
        result.completeness.classification_complete and not blocking,
        result.completeness.return_reportable and not blocking, combined))
