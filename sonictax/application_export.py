# Copyright (C) 2026 TheBlueSonic-Coder
# SPDX-License-Identifier: GPL-3.0-only

"""Annual reporting actions over current results and existing report generators."""
from contextlib import contextmanager
from dataclasses import dataclass, replace
from decimal import Context, Decimal, localcontext
from pathlib import Path
from threading import Lock

from application_store import application_connection
from annual_reporting_scope import CAPITAL_CATEGORIES, capital_dependencies
from cgt_db.investor_policies import load_policy_settings
from cgt_db.repository import database_revision, transaction, StaleRevision
from annual_policy_resolution import AnnualPolicies, resolve_annual_policies
from annual_policy_store import local_policy_files
from cgt_db.tax_policy_store import FILE_NAME as LEGACY_LIABILITY_FILE
from cgt_db.treaty_defaults import CONDITIONS, save_local_rule
from cgt_matching.application_confirmations import load_share_confirmations
from cgt_matching.application_income import _group, load_income_reviews, save_income_reviews
from holdings_actions import HoldingsRevision
from review_notes import decision_reference
import partial_tax_summary as partial_summary
from cgt_computation_pdf import supporting_cgt_pdf
from computation_provenance import computation_reference, computation_snapshot
from foreign_income_presentation import credit_breakdown
from share_export import share_computation_csv, validate_snapshot, ShareCsvUnavailable
from ftcr_choice import (APPLICATION, binding, claim_path, historical_comparison,
                            save_choice, saved_choice)
from income_review import ftcr_questions, reporting_questions, save_eligibility
from application_liability import application_liability
from option_export import option_computation_csv
from personal_tax_inputs import (BASIS, LEGACY_UK_INTEREST, RESIDENCE_BASES, SUPERSEDED_INCOME,
                                 TAX_BASIS_REVIEW_NOTE, VISIBLE_FIELDS,
                                 confirmed_nil_amounts, empty_record, personal_path,
                                 personal_view, read_record, save_personal)
from cgt_db.pension_relief import PENSION_CONFIRMED, RELEVANT_EARNINGS, PensionReliefError
from application_presenter import source_records
from return_reporting import build_return_report, reviewed_interest, use_calculated_ftcr
from section_104_pdf import section_104_pdf, share_pool_labels, year_end_option_replay, year_end_share_audit
from tax_summary_pdf import summary_pdf


_FILE_WRITES = Lock()


def read_optional(path):
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def reporting_input_files(directory, year):
    """Local files that can revise a report without revising investment matches."""
    directory = Path(directory)
    acknowledgements = directory / 'personal-inputs' / 'partial-results'
    return (personal_path(directory, year), claim_path(directory, year),
            directory / LEGACY_LIABILITY_FILE, *local_policy_files(directory),
            *sorted(acknowledgements.glob('*.json')))


@dataclass(frozen=True)
class ExportContext:
    year: int
    method: str
    result: object
    revision: HoldingsRevision | None
    personal_raw: bytes | None
    personal_error: str
    record: dict
    display: dict
    personal: dict
    liability: dict | None
    liability_error: str
    report: dict
    policy: dict | None
    claim_raw: bytes | None
    claim: dict
    comparison: dict | None
    directory: Path
    credit_questions: tuple
    interest_mappings: tuple
    settings: dict
    saved_eligibility: tuple
    partial_summary_available: bool = False
    annual_policies: AnnualPolicies | None = None

    @property
    def has_saved_personal_inputs(self):
        return any(value for name, value in self.record['values'].items() if name != 'residence_basis')

    @property
    def tax_basis(self):
        return TaxBasis(self.year, self.personal_raw, self.display['residence_basis'], self.personal_error,
                        self.directory)

    @property
    def tax_basis_needs_review(self):
        return self.tax_basis.value == RESIDENCE_BASES[1]

    @property
    def can_choose_claim(self):
        # Compatibility for callers that explicitly maintain a historical decision.
        if not self.result or not self.claim.get('readable') or self.personal_error or self.tax_basis_needs_review:
            return False
        try:
            binding(self.year, self.personal, _annual_snapshot(self.result), self.liability,
                    self.directory, annual_policies=self.annual_policies)
        except (OSError, TypeError, ValueError):
            return False
        return True


def _load_personal_record(directory, year):
    raw = None
    try:
        raw = read_optional(personal_path(directory, year))
        return raw, read_record(raw, year), ''
    except (ValueError, OSError) as error:
        return raw, empty_record(year), str(error)


@dataclass(frozen=True)
class TaxBasis:
    year: int
    raw: bytes | None
    value: str
    error: str
    directory: Path


def load_tax_basis(directory, year):
    raw, record, error = _load_personal_record(directory, year)
    return TaxBasis(year, raw, record['values']['residence_basis'], error, Path(directory).resolve())


def _annual_snapshot(result):
    """Project a complete current year while retaining historical exclusions in its audit."""
    if (not getattr(result, 'partial_share_pools', False)
            or result.independent_share_calculation is None
            or partial_summary.current_exclusions(result)
            or result.observed_through is not None
            or result.provisional_share_window is not None
            or getattr(getattr(result, 'option_calculation', None), 'provisional', None) is not None):
        return result
    categories = (result.shares, result.offshore_income_gains, result.purchased_options,
                  result.written_options, result.investment_income)
    if getattr(result, 'futures', None) is not None:
        categories += (result.futures,)
    if any(category.result is None or category.requirements or category.technical_error for category in categories):
        return result
    if any(note.code in ('statement_coverage_waiting', 'unsupported_instrument')
           for category in categories for note in category.qualifications):
        return result
    return replace(result, share_calculation=result.independent_share_calculation, partial_share_pools=False)


def _capital_policy_mismatch(liability, reporting):
    if liability is None or reporting is None:
        return ''
    if liability.annual_exemption != reporting.capital.annual_exempt_amount_individual:
        return 'The liability and reporting policies have different individual CGT exemptions.'
    if liability.cgt_change != reporting.capital.rate_change_review_from:
        return 'The liability and reporting policies have different CGT rate-change dates.'
    return ''


def load_export(directory, year, method, result, revision, *, allow_unreviewed=False):
    policies = resolve_annual_policies(directory, year, allow_unreviewed=allow_unreviewed)
    personal_raw, record, personal_error = _load_personal_record(directory, year)
    display = dict(record['values'])
    personal = personal_view(record)
    basis_needs_review = personal['residence_basis'] == RESIDENCE_BASES[1]
    if not personal['residence_basis']:
        personal['residence_basis'] = RESIDENCE_BASES[0]
    try:
        validate_snapshot(directory, year, method, result)
    except ShareCsvUnavailable:
        result, revision = None, None
    profile = None
    affected_capital = CAPITAL_CATEGORIES
    if result is not None:
        with application_connection(directory) as db:
            if revision is None or database_revision(db) != revision.digest:
                raise StaleRevision('Saved records changed while opening Export. Reopen this page.')
            profile = load_share_confirmations(db)
            if profile is not None and getattr(result, 'partial_share_pools', False) and policies.reporting is not None:
                from cgt_matching.application_request import effective_share_confirmations
                effective = effective_share_confirmations(db, profile)
                affected_capital = capital_dependencies(db, result, effective.version_selections)
    income = result.investment_income.result if result is not None else None
    annual = _annual_snapshot(result)
    liability, liability_error, policy, policy_record = None, '', None, None
    pension_error = ''
    try:
        if policies.liability is None:
            raise ValueError(policies.liability_error)
        policy, policy_record = policies.liability.values, policies.liability.snapshot()
        if result is not None and (profile is None or not profile.uk_resident_confirmed):
            raise ValueError('Confirm UK residence in Investor Information to calculate annual tax liability.')
        calculation_inputs = dict(personal, residence_basis=RESIDENCE_BASES[0]) if basis_needs_review else personal
        liability = application_liability(year, calculation_inputs, annual, policy=policy, policy_record=policy_record,
                                          include_ftcr=not basis_needs_review)
    except PensionReliefError as error:
        liability_error = pension_error = str(error)
    except (ValueError, OSError) as error:
        liability_error = str(error)
    claim_raw, claim, comparison = None, {}, None
    settings, eligibility = {}, ()
    decisions = reviewed_interest(income, year=year)[0] if policies.reporting is not None else ()
    mismatch = _capital_policy_mismatch(policy, policies.reporting)
    report = build_return_report(year, personal, annual, None if mismatch or basis_needs_review else liability, decisions,
                                 scoped_partials=True, affected_capital=affected_capital,
                                 capital_policy=policy if profile and profile.uk_resident_confirmed and not mismatch else None,
                                 reporting_policy=policies.reporting, reporting_error=policies.reporting_error)
    report['policy_qualifications'] = policies.qualifications
    report['development_policy_draft'] = policies.development_draft
    report['notes'].extend(policies.qualifications)
    if pension_error:
        report['pension_relief_unavailable'] = pension_error
    if report['sa106'] and (policies.liability is None or mismatch):
        report['liability_unavailable'] = mismatch or policies.liability_error
        report['notes'].append(report['liability_unavailable'])
    if annual is not result:
        report['notes'].append('Historical holdings remain under review. The excluded holdings have no identified dependency on this year’s investment figures. Brought-forward losses use the saved annual inputs.')
    if basis_needs_review:
        report['tax_basis_needs_review'] = True
        report['arising_basis_estimate'] = liability
    use_calculated_ftcr(report, personal_error or report.get('liability_unavailable') or liability_error
                       or (TAX_BASIS_REVIEW_NOTE if basis_needs_review else ''))
    report['computation_snapshot'] = computation_snapshot(result)
    report['computation_reference'] = (None if personal_error else
        computation_reference(report['computation_snapshot'], personal_raw, policies, report))
    report['supporting_computation_scope'] = result is not None and not result.partial_share_pools
    report['companion_annual_summary'] = (bool(report.get('sa106')) and not report.get('scoped_partial')
        and not getattr(annual, 'partial_share_pools', False) and not basis_needs_review and not personal_error)
    report['ftcr_reconciliation'] = credit_breakdown(report, getattr(income, 'ftcr_items', ()))
    questions = tuple(ftcr_questions(income))
    if report['sa106'] and not report.get('scoped_partial') and not basis_needs_review:
        try:
            claim_raw = read_optional(claim_path(directory, year))
            if mismatch:
                raise ValueError(mismatch)
            claim = saved_choice(directory, year, personal, annual, liability,
                                 annual_policies=policies)
            comparison = historical_comparison(directory, year, personal, annual, liability, claim,
                                               annual_policies=policies)
        except (OSError, ValueError, TypeError) as error:
            claim = dict(choice=None, claim=None, message=str(error), readable=False)
    if result and revision and (questions or report['sa106'] and not report.get('scoped_partial')):
        with application_connection(directory) as db:
            if database_revision(db) != revision.digest:
                raise StaleRevision('Saved records changed while opening Export. Reopen this page.')
            settings = load_policy_settings(db)
            reviews, _ = load_income_reviews(db, year)
            eligibility = reviews.ftcr
    return ExportContext(year, method, result, revision, personal_raw, personal_error, record, display, personal,
                         liability, liability_error, report, policy_record, claim_raw, claim, comparison,
                         Path(directory).resolve(), questions, decisions,
                         settings, eligibility, partial_summary.can_download(
                             result, partial_summary.acknowledged_events(directory, result)),
                         policies)


@contextmanager
def checked_personal_write(directory, year, raw, error):
    """Hold the shared Export and Investor Information lock for a year-record update."""
    if error:
        raise ValueError('Resolve the unreadable personal record before saving.')
    with _FILE_WRITES:
        if read_optional(personal_path(directory, year)) != raw:
            raise StaleRevision('Saved personal information changed. Reload this year before saving.')
        yield


def save_tax_basis(directory, model, basis):
    with checked_personal_write(directory, model.year, model.raw, model.error):
        write_tax_basis(directory, model, basis)


def write_tax_basis(directory, model, basis):
    """Write the selected year's basis while the caller holds the checked record lock."""
    if Path(directory).resolve() != model.directory:
        raise ValueError('The tax basis belongs to a different investor store.')
    values = dict(read_record(model.raw, model.year)['values'], residence_basis=basis)
    save_personal(directory, model.year, model.raw, values, check_pension_basis=False)


def save_personal_form(directory, model, changes, confirm_nil):
    if Path(directory).resolve() != model.directory:
        raise ValueError('The personal information belongs to a different investor store.')
    if 'residence_basis' in changes:
        raise ValueError('Use the tax basis option in Export to save this answer.')
    if LEGACY_UK_INTEREST in changes:
        raise ValueError('Enter outside UK interest in the taxed and untaxed interest fields.')
    allowed_fields = {name for name, _ in VISIBLE_FIELDS} | {
        BASIS, 'taxpayer_region', PENSION_CONFIRMED, RELEVANT_EARNINGS, SUPERSEDED_INCOME,
    }
    if changes.keys() - allowed_fields:
        raise ValueError('Only fields in Personal tax information may be edited here.')
    values = dict(model.record['values'], **changes)
    if confirm_nil:
        values = confirmed_nil_amounts(values, model.display)
    with checked_personal_write(directory, model.year, model.personal_raw, model.personal_error):
        save_personal(directory, model.year, model.personal_raw, values,
                      confirmed_pension_edit=PENSION_CONFIRMED in changes,
                      confirmed_earnings_edit=RELEVANT_EARNINGS in changes)


def _require_current_mapping(current, model):
    previous = model.annual_policies
    if (current.reporting, current.reporting_status) != (previous.reporting, previous.reporting_status):
        raise StaleRevision('The annual reporting mapping changed. Reopen Export for an updated report.')


def _require_current_report(directory, model):
    partial_summary.require_current(directory, model.year, model.method, model.result, model.revision)
    _require_current_policies(directory, model)


def _require_current_policies(directory, model):
    previous = model.annual_policies
    current = resolve_annual_policies(directory, model.year, allow_unreviewed=previous.allow_unreviewed)
    _require_current_mapping(current, model)
    if (read_optional(personal_path(directory, model.year)) != model.personal_raw
            or (current.liability, current.liability_status) != (previous.liability, previous.liability_status)):
        raise StaleRevision('Saved reporting inputs changed. Reopen Export for an updated report.')


def save_credit_choice(directory, model, choice, confirmed):
    if not model.can_choose_claim:
        raise ValueError('Update the current annual calculation before saving a reporting choice.')
    with _FILE_WRITES, application_connection(directory, writable=True) as db:
        with transaction(db, expected_revision=model.revision.digest):
            _require_current_report(directory, model)
            if read_optional(claim_path(directory, model.year)) != model.claim_raw:
                raise StaleRevision('The saved reporting choice changed. Reopen Export.')
            save_choice(directory, model.year, model.personal, _annual_snapshot(model.result), model.liability, choice,
                        confirmed=choice == APPLICATION and confirmed, annual_policies=model.annual_policies)


def save_credit_rule(directory, model, kind, record, old, confirmed):
    validate_snapshot(directory, model.year, model.method, model.result)
    if kind == 'treaty_context' and old is None and not any(q['code'] == 'ftcr_conditions' for q in model.credit_questions):
        raise ValueError('Open the outstanding foreign tax credit requirement to confirm treaty eligibility.')
    _save_credit_rule(directory, model.revision, kind, record, old, confirmed)


def save_treaty_setting(directory, model, kind, record, old, confirmed):
    if not model.profile_saved:
        raise ValueError('Save investor information before configuring treaty rules.')
    if kind == 'treaty_context' and old is None:
        raise ValueError('Confirm new treaty eligibility facts from the foreign tax credit review.')
    _save_credit_rule(directory, model.revision, kind, record, old, confirmed)


def _save_credit_rule(directory, revision, kind, record, old, confirmed):
    if not confirmed:
        raise ValueError('Confirm the rule and the dates it covers.')
    record = dict(record, evidence=decision_reference(record['evidence']))
    if kind == 'treaty_context':
        record = dict(record, conditions=CONDITIONS)
    elif kind == 'treaty_overrides':
        from decimal import InvalidOperation
        try:
            with localcontext(Context(prec=200)):
                rate = Decimal(record['rate']) / 100
        except InvalidOperation as error:
            raise ValueError('Enter a valid withholding percentage.') from error
        if not rate.is_finite():
            raise ValueError('Enter a finite withholding percentage.')
        record = dict(record, rate=str(rate))
    with application_connection(directory, writable=True) as db:
        save_local_rule(db, kind, record, old, expected_revision=revision.digest)


def save_credit_groups(directory, model, question, group_keys, country, status, reason, confirmed):
    if question not in model.credit_questions or not confirmed or not group_keys:
        raise ValueError('Select the groups and confirm the eligibility decision for all their entries.')
    validate_snapshot(directory, model.year, model.method, model.result)
    income = model.result.investment_income.result
    refs = {event.source for event in income.ledger.events
            if event.source in question['refs'] and _group(event) in group_keys}
    with application_connection(directory, writable=True) as db:
        save_eligibility(db, model.year, refs, country, status, reason.strip(),
                         question['code'] == 'ftcr_pil' and status == 'qualifying_candidate',
                         expected_revision=model.revision.digest)


def save_dividend_country(directory, model, question, country, evidence, confirmed):
    validate_snapshot(directory, model.year, model.method, model.result)
    income = model.result.investment_income.result
    if not confirmed or question['code'] != 'income_country' or question not in reporting_questions(income, scope='income'):
        raise ValueError('Confirm the source country for the displayed distribution group.')
    keys = {_group(event) for event in income.ledger.events if event.source in question['refs']}
    refs = {event.source for event in income.ledger.events if _group(event) in keys}
    with application_connection(directory, writable=True) as db:
        save_eligibility(db, model.year, refs, country, 'pending_review', evidence.strip(),
                         expected_revision=model.revision.digest)


def reopen_credit_group(directory, model, decision, confirmed):
    if not confirmed or decision not in model.saved_eligibility:
        raise ValueError('Confirm the exact saved eligibility decision to reopen.')
    validate_snapshot(directory, model.year, model.method, model.result)
    with application_connection(directory, writable=True) as db:
        reviews, _ = load_income_reviews(db, model.year)
        save_income_reviews(db, model.year, replace(reviews, ftcr=tuple(row for row in reviews.ftcr if row != decision)),
                            expected_revision=model.revision.digest)


DOWNLOADS = {
    'partial': ('Download partial tax summary (PDF)', 'partial-tax-summary', 'application/pdf'),
    'figures': ('Download investment figures (PDF)', 'investment-figures', 'application/pdf'),
    'shares': ('Download detailed share computation CSV', 'share-cgt-computation', 'text/csv'),
    'purchased': ('Download purchased options computation CSV', 'purchased-options-computation', 'text/csv'),
    'written': ('Download written options computation CSV', 'written-options-computation', 'text/csv'),
    'written-refunds': ('Download written option tax refunds PDF', 'written-option-tax-refunds', 'application/pdf'),
    'interest-overview': ('Download interest income and expenses PDF', 'interest-income-and-expenses', 'application/pdf'),
    'futures': ('Download futures computation CSV', 'futures-computation', 'text/csv'),
    'cgt': ('Download supporting CGT computation PDF', 'supporting-cgt-computation', 'application/pdf'),
    'section-104': ('Download end-of-year Section 104 status PDF', 'section-104-status', 'application/pdf'),
    'summary': ('Download Self Assessment tax summary PDF', 'self-assessment-tax-summary', 'application/pdf'),
}


def download_report(directory, model, kind):
    _, basename, mime = DOWNLOADS[kind]
    year, method, result = model.year, model.method, model.result
    if kind in ('written-refunds', 'interest-overview'):
        from reference_reports_pdf import interest_overview_pdf, written_option_refunds_pdf

        partial_summary.require_current(directory, year, method, result, model.revision)
        if kind == 'written-refunds':
            with application_connection(directory) as db:
                sources = source_records(db)
            payload = written_option_refunds_pdf(result, sources)
        else:
            payload = interest_overview_pdf(result)
        partial_summary.require_current(directory, year, method, result, model.revision)
        filename = f'{basename}-{year}-{str(year + 1)[-2:]}-{method}.pdf'
    elif kind in ('partial', 'figures'):
        def require_partial():
            partial_summary.require_current(directory, year, method, result, model.revision)
            if kind == 'partial' and not partial_summary.can_download(
                    result, partial_summary.acknowledged_events(directory, result)):
                raise ShareCsvUnavailable('Acknowledge every excluded event before downloading the partial tax summary.')
            if kind == 'figures' and not partial_summary.can_download_figures(result, model.report):
                raise ShareCsvUnavailable('A current investment figures report is unavailable.')
            _require_current_policies(directory, model)

        require_partial()
        payload = partial_summary.investment_pdf(
            result, annual_report=model.report if kind == 'partial' or model.tax_basis_needs_review else None,
            investment_only=kind == 'figures',
            liability_reason=model.liability_error, computation_reference=model.report.get('computation_reference'),
            policy_qualifications=model.annual_policies.qualifications,
            reporting_reason=model.annual_policies.reporting_error)
        require_partial()
        filename = f'{basename}-{year}-{str(year + 1)[-2:]}.pdf'
    elif kind == 'summary':
        if (not model.report.get('sa106') or model.report.get('scoped_partial')
                or getattr(_annual_snapshot(result), 'partial_share_pools', False) or model.personal_error):
            raise ShareCsvUnavailable('An annual report is unavailable for the saved inputs.')
        _require_current_report(directory, model)
        if model.tax_basis_needs_review:
            payload = partial_summary.investment_pdf(result, annual_report=model.report, investment_only=True,
                                                     liability_reason=model.liability_error,
                                                     policy_qualifications=model.annual_policies.qualifications)
            basename = 'arising-basis-estimate'
        else:
            payload = summary_pdf(model.report)
        _require_current_report(directory, model)
        filename = f'{basename}-{year}-{str(year + 1)[-2:]}.pdf'
    else:
        validate_snapshot(directory, year, method, result)
        paired = kind == 'cgt' and model.report.get('computation_reference')
        if paired:
            _require_current_report(directory, model)
        if kind == 'section-104':
            audit, options = year_end_share_audit(result), year_end_option_replay(result)
            if audit is None and options is None:
                raise ShareCsvUnavailable('A year-end share or purchased-option calculation is needed. See Results & Review.')
        with application_connection(directory) as db:
            if database_revision(db) != model.revision.digest:
                raise StaleRevision('Saved inputs changed. Update Results & Review before downloading.')
            sources = source_records(db)
            if kind == 'section-104':
                labels = share_pool_labels(db, audit, sources)
        args = directory, year, method, result, sources
        if kind == 'shares':
            payload = share_computation_csv(*args)
        elif kind == 'futures':
            from futures_export import futures_computation_csv
            payload = futures_computation_csv(directory, year, method, result)
        elif kind == 'cgt':
            payload = supporting_cgt_pdf(*args, annual_report=model.report if paired else None)
        elif kind == 'section-104':
            payload = section_104_pdf(result, audit, options, sources, labels)
        else:
            payload = option_computation_csv(*args, kind)
        validate_snapshot(directory, year, method, result)
        if paired:
            _require_current_report(directory, model)
        filename = f'{basename}-{year}-{year + 1}-{method}.{mime.split("/")[1]}'
    return payload, filename, mime
