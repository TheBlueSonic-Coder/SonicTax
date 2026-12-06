"""Read-only orchestration of existing calculation and SA108 reporting stages."""
from dataclasses import dataclass, replace
from datetime import date
from pathlib import Path
from typing import Mapping, Tuple

from .annual_reporting import AnnualSa108Result, aggregate_annual_sa108
from .classification_inputs import (
    ClassificationSourceEvidence, ReviewedClassificationInputs,
    load_reviewed_classifications)
from .database import (
    CalculationRequest, TaxYearCalculation, calculate_tax_year_from_database)
from .option_aggregation import (
    StandaloneOptionSubtotal, aggregate_standalone_options)
from .option_classification_inputs import (
    ReviewedOptionClassificationInputs,
    load_reviewed_option_classifications)
from .option_replay import OptionReplayResult, replay_option_tax_year
from .option_reporting import (
    OptionReportingResult, adapt_option_schedule,
    purchased_option_instrument_id, writer_option_instrument_id)
from .sa108_reporting import (
    ReportingCompleteness, ReportingCompletenessIssue, Sa108ReportingError,
    sa108_policy)
from .share_aggregation import (
    ShareCategorySubtotal, aggregate_listed_shares,
    aggregate_unlisted_shares)
from .share_reporting import ShareReportingResult, adapt_share_disposals


class AnnualCoordinatorDependencyError(Sa108ReportingError):
    """Required reviewed reporting input is absent or ambiguous."""

    def __init__(self, message, issues):
        super().__init__(message)
        self.issues = tuple(issues)


@dataclass(frozen=True)
class AnnualCoordinatorResult:
    """Annual result and every immutable intermediate reporting boundary."""
    tax_year_start: int
    evidence_cutoff: date
    share_calculation: TaxYearCalculation
    option_replay: OptionReplayResult
    classification_inputs: ReviewedClassificationInputs
    option_classification_inputs: ReviewedOptionClassificationInputs
    share_reporting: ShareReportingResult
    option_reporting: OptionReportingResult
    listed_shares: ShareCategorySubtotal
    unlisted_shares: ShareCategorySubtotal
    standalone_options: StandaloneOptionSubtotal
    annual_result: AnnualSa108Result


def _option_classification_dependencies(schedule, classifications):
    requirements = []
    for row in schedule.rows:
        if row.category == 'written' and row.treatment == 'grant':
            requirements.append((writer_option_instrument_id(row.source_refs[0]),
                                 row.tax_date, row.source_refs))
        elif row.category == 'purchased':
            requirements.append((purchased_option_instrument_id(row.source_refs[-1]),
                                 row.tax_date, row.source_refs))
    issues = []
    for instrument_id, tax_date, refs in sorted(
            requirements, key=lambda item: (item[1], item[0], item[2])):
        matches = [item for item in classifications
                   if item.instrument_id == instrument_id and
                   item.effective_from <= tax_date and
                   (item.effective_to is None or tax_date <= item.effective_to)]
        if len(matches) != 1:
            reason = ('Missing reviewed option reporting classification for '
                      if not matches else
                      'Overlapping option reporting classifications for ')
            issues.append(ReportingCompletenessIssue(
                'option_classification', reason + instrument_id, refs, True))
    return tuple(issues)


def _merge_classification_issues(result, issues):
    if not issues:
        return result
    combined = result.completeness.issues + tuple(
        item for item in issues if item not in result.completeness.issues)
    completeness = ReportingCompleteness(
        result.completeness.calculation_complete, False, False, combined)
    return replace(result, completeness=completeness)


def coordinate_annual_sa108(
        database_path, tax_year_start, evidence_cutoff, share_request,
        share_fx_method, version_selections, reviewed_monthly_rates,
        share_classification_path, share_source_evidence,
        expected_share_instrument_ids, option_classification_path,
        option_classification_sha256,
        option_identity_reviews=None):
    """Assemble one annual result without recalculating reporting amounts.

    ``share_request`` remains the established reviewed calculation input. The
    separate replay arguments are required to equal its source-version and, for
    HMRC-monthly share mode, monthly-rate inputs so both calculations consume the
    same reviewed evidence. The explicit cutoff is never defaulted.
    """
    policy = sa108_policy(tax_year_start)
    if type(evidence_cutoff) is not date:
        raise Sa108ReportingError('Annual evidence cutoff must be explicit')
    if evidence_cutoff < policy.period_end:
        raise Sa108ReportingError('Annual evidence cutoff precedes tax-year end')
    if not isinstance(share_request, CalculationRequest):
        raise Sa108ReportingError('Annual coordinator requires CalculationRequest')
    if not isinstance(version_selections, Mapping):
        raise Sa108ReportingError('Annual source-version decisions must be a mapping')
    if share_request.version_selections != version_selections:
        raise Sa108ReportingError(
            'Share and option replay source-version decisions disagree')
    if not isinstance(reviewed_monthly_rates, Mapping):
        raise Sa108ReportingError('Annual reviewed monthly FX must be a mapping')
    if (share_fx_method == 'hmrc_monthly' and
            share_request.monthly_fx_rates != reviewed_monthly_rates):
        raise Sa108ReportingError('Share and option replay monthly FX inputs disagree')
    if (not isinstance(share_source_evidence, tuple) or
            any(not isinstance(item, ClassificationSourceEvidence)
                for item in share_source_evidence)):
        raise Sa108ReportingError('Annual share source evidence must be immutable')
    database_path = Path(database_path)
    share_calculation = calculate_tax_year_from_database(
        database_path, share_request, tax_year_start, share_fx_method)
    option_replay = replay_option_tax_year(
        database_path, tax_year_start, evidence_cutoff,
        version_selections, reviewed_monthly_rates, option_identity_reviews,
        share_fx_method,
        share_calculation.database_result.option_share_bridge_adjustments,
        account_assignments=share_request.account_assignments)
    if (share_calculation.tax_year_start != tax_year_start or
            option_replay.schedule.tax_year_start != tax_year_start):
        raise Sa108ReportingError('Coordinator component returned another tax year')

    classification_inputs = load_reviewed_classifications(
        share_classification_path, share_source_evidence,
        expected_share_instrument_ids)
    share_reporting = adapt_share_disposals(
        share_calculation, classification_inputs.classifications)
    share_reporting = _merge_classification_issues(
        share_reporting, classification_inputs.issues)

    option_classification_inputs = load_reviewed_option_classifications(
        option_classification_path, option_replay, option_classification_sha256)
    option_classifications = option_classification_inputs.classifications
    dependencies = _option_classification_dependencies(
        option_replay.schedule, option_classifications)
    if dependencies:
        raise AnnualCoordinatorDependencyError(
            'Annual result requires reviewed option reporting classifications',
            dependencies)
    option_reporting = adapt_option_schedule(
        option_replay.schedule, option_classifications)

    listed = aggregate_listed_shares(share_reporting, policy=policy)
    unlisted = aggregate_unlisted_shares(share_reporting, policy=policy)
    options = aggregate_standalone_options(option_reporting, policy=policy)
    annual = aggregate_annual_sa108(listed, unlisted, options, policy=policy)
    return AnnualCoordinatorResult(
        tax_year_start, evidence_cutoff, share_calculation, option_replay,
        classification_inputs, option_classification_inputs,
        share_reporting, option_reporting,
        listed, unlisted, options, annual)
