# Copyright (C) 2026 TheBlueSonic-Coder
# SPDX-License-Identifier: GPL-3.0-only

"""Ephemeral pilot navigation/drafts and orchestration over existing actions."""
import asyncio
import hashlib
import logging
import re
import weakref
from dataclasses import dataclass, replace
from datetime import date
from functools import partial
from pathlib import Path
from sqlite3 import Error as SQLiteError, SQLITE_BUSY, SQLITE_LOCKED, connect
from threading import Condition, Lock

from application_store import application_connection
from cgt_db.repository import database_revision, StaleRevision
from cgt_db.tax_policy_store import FILE_NAME as LEGACY_LIABILITY_FILE
from holdings_actions import (HoldingsRevision, load_holdings, transfer_editor,
    submit_transfer_cost)
from cgt_matching.application_calculate import CategoryCalculation, calculate_tax_year
from cgt_matching.preparation import CalculationSource
from cgt_matching.application_income_reporting import historical_interest_path
from cgt_matching.calculation_reuse import component_inputs
from share_export import validate_snapshot
from cgt_matching.annual_runner import _code_hashes, _code_paths
from calculation_jobs import CalculationInputs, CalculationJobs
from cgt_matching.application_confirmations import load_share_confirmations
from corporate_action_history import action_history, calculation_status
from application_presenter import import_files, imported_tax_years, source_records
from merger_actions import load_merger_decision, submit_merger_decision, STALE
from distribution_review import load_distribution_decision, preview_distribution, submit_distribution_decision
from removal_review import RIGHTS, DISSOLUTION, load_removal_decision, submit_removal_decision
from funds_income import (ClassificationEdit, classification_choices, decision_treatment,
                          load_funds_income, submit_classification)
from distribution_payments import submit_distribution_edit
from treasury_bill_reviews import submit_treasury_bill
from distribution_overview import DistributionTableState
from interest_payments import submit_interest_edit
from withholding_payments import submit_withholding_edit
from investor_setup import load_setup, load_gaps, load_settings
from investor_reset import reset_investor_store
from results_review import (IpoConfirmationSave, actionable_review_items, load_evidence,
                            load_review_transactions, review_panel_items, save_source_answer)
from application_export import load_export, reporting_input_files, save_personal_form, save_tax_basis
from result_freshness import append_evidence, database_binding, rebind_calculation, record_option_reuse


REMOVAL_EDITORS = {'removal_edit': RIGHTS, 'dissolution_edit': DISSOLUTION}
SETUP_VIEWS = ('import', 'investor', 'opening', 'transfer_setup', 'source_answer', 'settings', 'export')


def _file_stamp(path):
    try:
        value = path.stat()
    except FileNotFoundError:
        return None
    return value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns, value.st_ctime_ns


def read_error(error):
    cause = error
    while cause is not None:
        code = getattr(cause, 'sqlite_errorcode', 0)
        if (code & 0xFF) in (SQLITE_BUSY, SQLITE_LOCKED):
            return 'The investor database is temporarily busy. Try again in a moment.'
        cause = cause.__cause__ or cause.__context__
    return str(error)


@dataclass
class StatementImport:
    phase: str
    reports: tuple | list = ()
    error: str = ''


class PilotService:
    """One local store; cached queries/results contain no unsaved form values."""

    def __init__(self, directory):
        self.directory = Path(directory).resolve()
        self._inventory = None
        self._inventory_lock = Lock()
        self._corporate_history = None
        self._corporate_lock = Lock()
        self._observer_lock = Lock()
        self._observer = None
        self._observed_file = None
        self._source = CalculationSource()
        self._verified_options = {}
        self._activity = Condition()
        self._maintenance = Lock()
        self._active_operations = 0
        self.store_epoch = 0
        self.resetting = False
        self.reset_blocked = ''
        self.reset_notice = None
        self.statement_import = None
        self._import_task = None
        self.states = weakref.WeakSet()
        self.jobs = CalculationJobs(self.inputs,
            self.calculate, self.valid_snapshot)

    def run_operation(self, epoch, action, *args, **kwargs):
        with self._activity:
            if self.resetting or self.reset_blocked or epoch != self.store_epoch:
                raise StaleRevision('SonicTax is resetting or reloading the investor store.')
            if self.import_active:
                raise StaleRevision('A statement import is in progress.')
            self._active_operations += 1
        try:
            return action(*args, **kwargs)
        finally:
            with self._activity:
                self._active_operations -= 1
                self._activity.notify_all()

    def start_reset(self):
        with self._activity:
            if self.resetting or self.reset_blocked:
                raise ValueError('An investor reset or recovery is already in progress.')
            if self.import_active:
                raise ValueError('Wait for the statement import to finish before resetting.')
            self.resetting = True
        for state in list(self.states):
            state.generation += 1
            state.notify()

    def reset(self, mode, revision):
        with self._maintenance:
            with self._activity:
                if not self.resetting:
                    raise ValueError('Confirm the reset in Settings first.')
                self._activity.wait_for(lambda: self._active_operations == 0)
            try:
                self._close_caches(wait=True)
                return reset_investor_store(self.directory, mode, revision)
            finally:
                self._inventory = self._corporate_history = None
                self._verified_options = {}
                self._source = CalculationSource()
                self.jobs = CalculationJobs(self.inputs, self.calculate, self.valid_snapshot)

    def finish_reset(self, message, *, error=False, blocked=False):
        with self._activity:
            self.store_epoch += 1
            self.reset_notice = message, error
            self.reset_blocked = message if blocked else ''
            self.statement_import = None
            self.resetting = False
        for state in list(self.states):
            state.notify()

    def calculate(self, year, method):
        view = self.jobs.view(year, method)
        previous = view.result
        verified = self._verified_options.get(view.inputs)
        if verified is not None:
            # The import independently proved the option inputs. Provide only
            # that component through the existing calculation reuse path.
            previous = replace(verified, component_inputs=component_inputs(self.directory, year, method),
                               investment_income=CategoryCalculation())
        result = calculate_tax_year(self.directory, year, method, previous=previous, provisional_shares=True,
                                    partial_share_pools=True, provisional_options=True, source=self._source)
        if verified is not None or getattr(previous, 'option_replay_sha256', ''):
            return record_option_reuse(result, previous)
        return result

    def revision(self):
        with application_connection(self.directory) as db:
            return HoldingsRevision(str(self.directory), database_revision(db))

    def inventory(self):
        with self._inventory_lock:
            if self._inventory is None or self._inventory.revision != self.revision():
                self._inventory = load_holdings(self.directory)
            return self._inventory

    def corporate_actions(self, method):
        with self._corporate_lock, application_connection(self.directory) as db:
            revision = HoldingsRevision(str(self.directory), database_revision(db))
            if self._corporate_history is None or self._corporate_history[0] != revision:
                with self._source.prepared_read(db):
                    events = action_history(db, {'sources': source_records(db)}, load_share_confirmations(db),
                                            include_option_splits=True)
                self._corporate_history = revision, events
            _, events = self._corporate_history
        snapshots = self.jobs.checked_results(method, revision)
        return revision, tuple((event, *calculation_status(event, snapshots)) for event in events)

    def submit(self, model, text):
        # The Phase 1 action owns validation, transactions and stale-write checks.
        return submit_transfer_cost(self.directory, model.token, model.revision, model.scope, text)

    def merger_decision(self, event, revision):
        return load_merger_decision(self.directory, event, revision)

    def submit_merger(self, model, choices):
        return submit_merger_decision(self.directory, model, choices)

    def distribution_decision(self, event, revision):
        return load_distribution_decision(self.directory, event, revision)

    def submit_distribution(self, model, choices):
        return submit_distribution_decision(self.directory, model, choices)

    def preview_distribution(self, model, choices, method):
        return preview_distribution(self.directory, model, choices, method, preparation=self._source)

    def removal_decision(self, event, revision):
        return load_removal_decision(self.directory, event, revision, source=self._source)

    def review_requirements(self, revision, result, inventory):
        return load_evidence(self.directory, revision, result, inventory, source=self._source, summary_only=True)

    def review_transactions(self, evidence, result):
        return load_review_transactions(self.directory, evidence, result, source=self._source)

    def submit_removal(self, kind, model, choices):
        return submit_removal_decision(self.directory, model, kind, choices)

    def current(self, year, method, result):
        view = self.jobs.view(year, method)
        return view.current and view.result is result

    def input_files(self, year, method):
        # Include investment evidence files, including any newly created
        # prior-year claim read by the correction-attribution audit. Personal
        # amounts and this year's claim belong to the separate export context.
        fee = historical_interest_path(self.directory, year)
        paths = {path for path in self.directory.glob('*.json') if path.name != LEGACY_LIABILITY_FILE} | {fee}
        for path in (self.directory/'personal-inputs').glob('*.json'):
            match = re.fullmatch(r'(\d{4})-\d{4}(-ftcr)?\.json', path.name)
            if not match or (match[2] and int(match[1]) < year):
                paths.add(path)
        if method == 'hmrc_monthly':
            from cgt_matching.hmrc_monthly import cache_directory
            paths.update(p for p in cache_directory().glob('*') if p.is_file())
        return sorted(paths)

    def inputs(self, year, method):
        files = tuple((str(p.resolve()), hashlib.sha256(p.read_bytes()).hexdigest() if p.exists() else None)
            for p in self.input_files(year, method))
        with application_connection(self.directory) as db:
            revision = HoldingsRevision(str(self.directory), database_revision(db))
            setup_required = db.execute('SELECT 1 FROM share_confirmations WHERE id=1').fetchone() is None
        return CalculationInputs(year, method, revision, tuple(sorted(_code_hashes().items())), files,
                                 investor_setup_required=setup_required)

    def reporting_marker(self, year):
        return tuple((path, _file_stamp(path)) for path in reporting_input_files(self.directory, year))

    def poll_marker(self, year, method, include_reporting=False):
        """Observe commits and replacements. Publication still verifies exact inputs."""
        database = self.directory / 'application.sqlite'
        with self._observer_lock:
            file = _file_stamp(database)
            identity = file[:2] if file else None
            if self._observer is None or identity != self._observed_file:
                if self._observer is not None:
                    self._observer.close()
                    self._observer = None
                self._observer = connect(database.as_uri() + '?mode=ro', uri=True,
                                         isolation_level=None, check_same_thread=False)
                self._observed_file = identity
            version = self._observer.execute('PRAGMA data_version').fetchone()[0]
        paths = (*self.input_files(year, method), *(path for _, path in _code_paths()))
        return (file, version, _file_stamp(database.with_suffix('.sqlite-wal')),
                tuple((path, _file_stamp(path)) for path in paths),
                self.jobs.status_marker(year, method), self.jobs.publication_marker(method),
                self.reporting_marker(year) if include_reporting else None)

    def valid_snapshot(self, year, method, result):
        try:
            validate_snapshot(self.directory, year, method, result)
            return True
        except ValueError:
            return False

    def results(self, year, method):
        if self.resetting or self.reset_blocked:
            raise ValueError('SonicTax is resetting or recovering the investor store.')
        return self.jobs.wait(year, method)

    def request_results(self, year, method, retry=False):
        if self.resetting or self.reset_blocked:
            raise ValueError('SonicTax is resetting or recovering the investor store.')
        return self.jobs.request(year, method, retry=retry)

    def results_status(self, year, method):
        return self.jobs.view(year, method)

    def reuse_after_ipo_confirmation(self, before, after, save):
        if (save.before, save.after) != (before.digest, after.digest):
            return {}
        return self.jobs.rebind(before, after, lambda result, _: rebind_calculation(
            result, save.before, save.after, earliest=save.earliest))

    def saved_change(self, rebound=None):
        # Called on the UI event loop after a successful commit. Only verified
        # publications can continue to show current figures.
        for state in list(self.states):
            view = rebound.get((state.year, state.method)) if rebound and state.view == 'results' else None
            if view is None:
                state.result_is_current = False
            else:
                state.adopt_results(view, state.generation)
            state._poll_marker = None
            state.funds_result = None
            state.funds_results = ()
            # Results shows freshness from result_is_current, which can change
            # after this save as the selected calculation finishes.
            state.notice = ''
            if state.view not in SETUP_VIEWS:
                state.notify()

    @property
    def import_active(self):
        return self.statement_import is not None and bool(self.statement_import.phase)

    def _drain_operations(self):
        with self._activity:
            self._activity.wait_for(lambda: self._active_operations == 0)
        self.jobs.wait_for_idle()

    async def import_statements(self, epoch, worker, year, method, read_uploads):
        """Reserve the store before yielding and keep the batch independent of any page."""
        job = StatementImport('Reading uploaded statements…')
        with self._activity:
            if self.import_active or self.resetting or self.reset_blocked or epoch != self.store_epoch:
                return ()
            self.statement_import = job
        for state in list(self.states):
            state.generation += 1
            state.import_reload = True
            state.loading = False
            state.notify()

        def progress(phase):
            if self.statement_import is job and job.phase:
                job.phase = phase
                for state in list(self.states):
                    state.notify()

        loop = asyncio.get_running_loop()

        async def perform():
            from hmrc_funds import refresh

            try:
                uploads = await read_uploads()
                progress('Waiting for current database work to finish…')
                await worker(self._drain_operations)
                revision = await worker(self.revision)
                job.reports, receipt = await worker(partial(import_files, self.directory, uploads,
                    capture_revision=True, progress=lambda phase: loop.call_soon_threadsafe(progress, phase)))
                accepted = [report for report in job.reports if report['Status'] in ('Imported', 'Already imported')]
                if accepted:
                    progress('Checking HMRC reporting-fund evidence…')
                    try:
                        status = await worker(refresh, self.directory)
                    except (ValueError, OSError, SQLiteError) as error:
                        status = 'HMRC check unavailable. ' + str(error)
                    for report in accepted:
                        report['HMRC reporting funds'] = status
                if await worker(self.revision) != revision:
                    self.saved_change()
                    if any(report['Status'] == 'Imported' for report in accepted):
                        progress('Updating results for the saved statements…')
                        try:
                            await worker(partial(self.refresh_after_import, year, method, receipt=receipt))
                        except Exception:
                            logging.getLogger(__name__).exception('Could not queue calculations after import')
            except Exception as error:
                # Earlier files may have committed even if batch processing failed.
                self.saved_change()
                job.error = read_error(error)
                logging.getLogger(__name__).exception('Could not complete statement import')
            finally:
                with self._activity:
                    job.phase = ''
                for state in list(self.states):
                    state.notify()
            return job.reports

        self._import_task = asyncio.create_task(perform())
        return await asyncio.shield(self._import_task)

    def refresh_after_import(self, year, method, *, source_selection=False, receipt=None):
        verified_options = {}
        evidence = None
        check_import = receipt is not None and self.jobs.published_results()
        with application_connection(self.directory) as db:
            profile = load_share_confirmations(db)
            if check_import:
                before, after, files = receipt
                try:
                    evidence = append_evidence(db, after, files)
                except (ArithmeticError, ValueError, KeyError, TypeError, SQLiteError):
                    evidence = None
        if evidence is not None:
            def verify(result, target):
                rebound = rebind_calculation(result, before, after, earliest=evidence.earliest, fx_from=evidence.fx_from)
                if (rebound is None and evidence.can_reuse_options(result)
                        and database_binding(result) == before):
                    verified_options[target] = result
                return rebound

            self.jobs.rebind(HoldingsRevision(str(self.directory), before),
                             HoldingsRevision(str(self.directory), after), verify)
        self._verified_options = verified_options
        if profile is None or not profile.taxable_accounts:
            return  # A first import still needs investor scope.
        contexts = {(state.year, state.method) for state in self.states
                    if state.view in ('results', 'export')}
        for result in self.jobs.published_results():
            option = result.option_calculation
            grant_year = result.tax_year_start
            if source_selection:
                # The existing version-selection manifest binds every calculation
                # to the reviewed source, including pre-existing snapshots.
                contexts.add((grant_year, result.fx_method))
                continue
            if option is None or grant_year in profile.reviewed_requests:
                continue
            start, end = date(grant_year, 4, 6), date(grant_year + 1, 4, 5)
            if option.provisional is not None or any(
                    start <= lot.event_date <= end and lot.remaining_quantity > 0
                    for lot in option.replay.writer_lifecycle.opening_balances):
                contexts.add((grant_year, result.fx_method))
        self.request_results(year, method)
        for context in sorted(contexts - {(year, method)}):
            self.request_results(*context)

    def close(self, wait=False):
        with self._maintenance:
            self._close_caches(wait)

    def _close_caches(self, wait):
        self.jobs.close(wait=wait)
        if wait:
            self._source.close()
        with self._observer_lock:
            if self._observer is not None:
                self._observer.close()
                self._observer = None


@dataclass
class CostDraft:
    model: object
    text: str
    message: str = ''
    status: str = ''
    stale: bool = False


@dataclass
class CorporateDraft:
    model: object
    choices: object
    message: str = ''
    stale: bool = False


@dataclass
class ClassificationDraft:
    row: dict
    revision: HoldingsRevision
    edit: ClassificationEdit | None = None
    context: dict | None = None
    message: str = ''
    stale: bool = False
    checking_options: bool = False


class PilotState:
    """Server memory owned by one browser tab, never a decision store."""

    def __init__(self, service, tab_id='', worker=asyncio.to_thread, *, allow_unreviewed_policies=False):
        self.service, self.tab_id = service, tab_id
        self.allow_unreviewed_policies = allow_unreviewed_policies
        self.store_epoch = service.store_epoch
        self.worker = partial(worker, service.run_operation, self.store_epoch)
        self._worker = worker
        self.import_reload = service.import_active
        self.view, self.token = 'import', None
        self.year, self.method = 2025, 'ibkr_trade_date'
        self.targeted_year = None
        self.inventory = None
        self.setup = None
        self.app_settings = None
        self.export_model = None
        self.export_personal_expanded = {}
        self.export_drafts = {}
        self._export_marker = None
        self.setup_gaps = {}
        self.funds_inventory = None
        self.funds_result = None
        self.funds_results = ()
        self.funds_filter, self.funds_search, self.funds_page = 'All', '', 1
        self.investments_tab = 'catalogue'
        self.eri_fund = None
        self.income_tab = 'distributions'
        self.distribution_draft = None
        self.distribution_feedback = ''
        self.distribution_investment = None
        self.distribution_summary_table = DistributionTableState(sort='Investment')
        self.distribution_payment_table = DistributionTableState(sort='Newest first')
        self.interest_table = DistributionTableState(sort='Newest first')
        self.interest_draft = None
        self.interest_feedback = ''
        self.treasury_bill_draft = None
        self.treasury_bill_feedback = ''
        self.withholding_table = DistributionTableState(sort='Newest first')
        self.withholding_draft = None
        self.withholding_feedback = ''
        self.classification_draft = None
        self.classification_feedback = ''
        self.corporate_revision = None
        self.corporate_rows = ()
        self.corporate_filter = 'All'
        self.corporate_review_context = None
        self.corporate_review_refs = frozenset()
        self.corporate_review_saved = set()
        self.corporate_review_changed = False
        self.corporate_review_bill = None
        self.corporate_publication = ()
        self.corporate_model = None
        self.corporate_error = ''
        self.corporate_feedback = {}
        self.corporate_drafts = {}
        self.drafts = {}
        self.result = None
        self.review_evidence = None
        self.review_category = None
        self.review_focus = None
        self.review_expanded = False
        self.review_error = ''
        self._review_loading = None
        self.review_return = None
        self.return_to_review = None
        self.review_from_import = False
        self.version_review_evidence = None
        self.result_is_current = False
        self.calculation_status = 'idle'
        self.calculation_error = ''
        self.investor_setup_required = False
        self.on_change = None
        self.result_revision = None
        self._poll_marker = None
        self.generation = 0
        self.loading, self.error, self.notice = False, '', ''
        self._save_task = None
        service.states.add(self)

    def notify(self):
        if self.on_change:
            try:
                self.on_change()
            except Exception:
                # A disconnected tab cannot change a committed save's outcome
                # or prevent other tabs from being invalidated.
                logging.getLogger(__name__).exception('Could not refresh pilot tab')

    @property
    def saving(self):
        return self._save_task is not None and not self._save_task.done()

    @property
    def import_reports(self):
        job = self.service.statement_import
        return job.reports if job else ()

    @property
    def statement_years(self):
        if self.setup is None:
            return ()
        return tuple(year for year in imported_tax_years(self.setup.data) if 2008 <= year <= date.today().year)

    def accept_setup(self, model, *, choose_year):
        self.setup = model
        if choose_year and self.year != self.targeted_year:
            years = self.statement_years
            if years and self.year not in years:
                self.year = years[-1]

    async def import_statements(self, read_uploads):
        if self.saving or self.loading:
            return ()
        return await self.service.import_statements(self.store_epoch, self._worker, self.year, self.method, read_uploads)

    @property
    def in_funds_pages(self):
        return self.view in ('investments', 'income')

    @property
    def in_corporate(self):
        return self.view == 'corporate' or self.editing_corporate

    @property
    def editing_corporate(self):
        return self.view in ('merger_edit', 'distribution_edit') or self.view in REMOVAL_EDITORS

    def corporate_draft(self):
        return self.corporate_drafts.get((self.view, self.token))

    def discard_corporate_draft(self):
        self.corporate_drafts.pop((self.view, self.token), None)

    def draft_key(self, model):
        return (model.revision.store, model.scope, model.token)

    def draft(self):
        if self.inventory is None or self.token is None:
            return None
        # A source/scope change must not quietly attach old text to a new identity.
        return next((d for d in self.drafts.values() if d.model.token == self.token
            and d.model.revision.store == str(self.service.directory)), None)

    def begin(self, view, token=None):
        self.generation += 1
        self._poll_marker = None
        self.export_drafts.clear()
        self.view, self.token = view, token
        if view == 'export' and token == 'personal-tax':
            self.export_personal_expanded[self.year] = True
        self.loading, self.error = True, ''
        self.classification_draft = None
        self.distribution_draft = None
        self.distribution_feedback = ''
        self.interest_draft = None
        self.interest_feedback = ''
        self.treasury_bill_feedback = ''
        self.withholding_draft = None
        self.withholding_feedback = ''
        if view == 'income' and token is not None:
            self.income_tab = token[0] if isinstance(token, tuple) else 'distributions'
        if self.result is not None and (self.result.tax_year_start != self.year or self.result.fx_method != self.method):
            self.result, self.result_is_current = None, False
            self.review_evidence = None
            self.review_expanded = False
            self.review_category = None
        if view == 'results':
            self.result_is_current = False  # recheck before describing figures as current
        return self.generation

    def adopt_results(self, view, generation):
        if generation != self.generation:
            return
        targeted = self.token == 'requirements' or isinstance(self.token, tuple) and self.token[:1] == ('requirements',)
        if view.current and view.result is not self.result and not targeted:
            actions = actionable_review_items(review_panel_items(view.result))
            self.review_expanded = bool(actions)
            if actions and self.review_category not in {name for name, _ in actions}:
                self.review_category = None
        if not view.current or view.result is not self.result:
            self.review_evidence = None
            self.review_error = ''
        self.result, self.result_is_current = view.result, view.current
        self.result_revision = view.inputs.database
        self.investor_setup_required = view.inputs.investor_setup_required
        self.calculation_status, self.calculation_error = view.status, view.error
        self.error = ''

    async def prepare_review_evidence(self):
        if not self.result_is_current or self.review_evidence is not None:
            return
        result, revision, generation = self.result, self.result_revision, self.generation
        loading = generation, id(result)
        if self._review_loading == loading:
            return
        self._review_loading = loading
        year, method = self.year, self.method
        try:
            evidence = await self.worker(self.service.review_requirements, revision, result, self.inventory)
            current = await self.worker(self.service.current, year, method, result)
        except StaleRevision:
            current = False
        except Exception as error:
            if generation == self.generation and result is self.result:
                self.review_error = str(error)
            return
        finally:
            if self._review_loading == loading:
                self._review_loading = None
        if generation == self.generation and result is self.result and revision == self.result_revision:
            self.result_is_current = current and self.result_is_current
            if self.result_is_current:
                if evidence.inventory is not None:
                    self.inventory = evidence.inventory
                self.review_evidence = evidence

    async def prepare_review_transactions(self, evidence):
        generation, result = self.generation, self.result
        if not self.result_is_current or self.review_evidence is not evidence:
            raise StaleRevision('Open current results before inspecting transactions.')
        rows = await self.worker(self.service.review_transactions, evidence, result)
        current = await self.worker(self.service.current, self.year, self.method, result)
        if not current or not self.result_is_current or self.generation != generation or self.review_evidence is not evidence:
            raise StaleRevision('Saved inputs changed while preparing transaction evidence.')
        return rows

    async def load(self, generation, retry=False, *, refresh_results=False, refresh_setup=False):
        try:
            if refresh_setup:
                model = await self.worker(load_setup, self.service.directory)
                if generation != self.generation:
                    return
                self.accept_setup(model, choose_year=True)
            if self.view == 'results':
                view = await self.worker(self.service.request_results, self.year, self.method, retry) if (
                    (refresh_results or retry) and not self.investor_setup_required
                ) else await self.worker(self.service.results_status, self.year, self.method)
                self.adopt_results(view, generation)
                return
            if self.view == 'export':
                view = await self.export_results(generation, retry=retry)
                if generation == self.generation:
                    await self.load_export_context(view, generation)
                return
            if self.view == 'settings':
                settings = await self.worker(load_settings, self.service.directory)
                if generation == self.generation:
                    self.app_settings = settings
                return
            if self.view in ('source_answer', 'about', 'help'):
                return
            if self.view in ('import', 'investor', 'opening'):
                model = await self.worker(partial(load_setup, self.service.directory,
                                                   include_conflicts=self.view == 'import'))
                gaps, inventory = {}, None
                if self.view == 'investor' and generation == self.generation:
                    year = self.year
                    gaps = await self.worker(load_gaps, self.service.directory, model, year)
                if self.view in ('investor', 'opening') and model.profile and generation == self.generation:
                    inventory = await self.worker(self.service.inventory)
                    if inventory.revision != model.revision:
                        raise StaleRevision('Saved records changed. Reload the investor information.')
                if generation == self.generation:
                    self.accept_setup(model, choose_year=self.view == 'import')
                    self.setup_gaps = gaps
                    if self.view in ('investor', 'opening'):
                        self.inventory = inventory
                    self.error = ''
                return
            if self.in_funds_pages:
                await self.load_funds(generation)
                return
            if self.in_corporate:
                await self.load_corporate(generation)
                return
            inventory = await self.worker(self.service.inventory)
            if generation != self.generation:
                return
            self.inventory = inventory
            if self.view == 'editor':
                model = transfer_editor(inventory, self.token)
                draft = self.draft()
                if draft is None:
                    self.drafts[self.draft_key(model)] = CostDraft(model, model.cost_text)
                elif draft.model.revision != inventory.revision:
                    draft.stale = True
                    draft.message = 'Saved records changed. Review the latest saved value before submitting again.'
        except Exception as error:
            if generation == self.generation:
                self.result_is_current = False
                self.error = 'Could not read the selected corporate-action records.' if self.in_corporate else read_error(error)
        finally:
            if generation == self.generation:
                self.loading = False

    async def export_results(self, generation, *, retry=False):
        year, method = self.year, self.method
        view = await self.worker(self.service.results_status, year, method)
        if (generation == self.generation and not view.current and not view.inputs.investor_setup_required
                and (retry or view.status == 'idle')):
            return await self.worker(self.service.request_results, year, method, retry)
        return view

    async def load_export_context(self, view, generation, reporting_marker=None):
        year, method = self.year, self.method
        if reporting_marker is None:
            reporting_marker = await self.worker(self.service.reporting_marker, year)
        result = view.result if view.current else None
        for _ in range(2):
            if generation != self.generation:
                return False
            model = await self.worker(partial(load_export, self.service.directory, year, method, result,
                                              view.inputs.database, allow_unreviewed=self.allow_unreviewed_policies))
            current_marker = await self.worker(self.service.reporting_marker, year)
            if generation != self.generation:
                return False
            if current_marker == reporting_marker:
                self.export_model = model
                self._export_marker = current_marker
                self.investor_setup_required = view.inputs.investor_setup_required
                self.calculation_status, self.calculation_error = view.status, view.error
                self.error = ''
                return True
            # Another save crossed this load. Never install the superseded report.
            reporting_marker = current_marker
        raise StaleRevision('Saved reporting inputs changed while preparing Export. Checking the latest saved information.')

    async def save_setup(self, action, *args, **kwargs):
        if self.saving:
            return
        generation = self.generation

        async def perform():
            revision = await self.worker(self.service.revision)
            result = await self.worker(partial(action, self.service.directory, *args, **kwargs))
            if action is save_personal_form:
                model = args[0] if args else kwargs['model']
                if not model.has_saved_personal_inputs:
                    self.export_personal_expanded[model.year] = False
            if action in (save_personal_form, save_tax_basis) and generation == self.generation:
                self.export_drafts.pop(action, None)
            current = await self.worker(self.service.revision)
            if current != revision:
                rebound = None
                if action is save_source_answer and isinstance(result, IpoConfirmationSave):
                    try:
                        rebound = await self.worker(self.service.reuse_after_ipo_confirmation, revision, current, result)
                    except Exception:
                        logging.getLogger(__name__).exception('Could not verify earlier results after the IPO confirmation')
                self.service.saved_change(rebound)
                if action is save_source_answer:
                    target = args[1] if len(args) > 1 else kwargs['target']
                    if target.kind == 'version':
                        try:
                            await self.worker(partial(self.service.refresh_after_import, self.year, self.method,
                                                      source_selection=True))
                        except Exception:
                            logging.getLogger(__name__).exception('Could not queue calculations after source review')
            if generation == self.generation:
                await self.load(generation)
            return result

        self._save_task = asyncio.create_task(perform())
        return await asyncio.shield(self._save_task)

    async def load_funds(self, generation):
        year, method = self.year, self.method
        inventory = await self.worker(load_funds_income, self.service.directory, year)
        results = await self.worker(self.service.jobs.checked_results, method, inventory.revision)
        if generation == self.generation:
            self.funds_inventory = inventory
            self.adopt_funds_results(results)
            if self.view == 'investments' and self.token:
                if self.token == 'futures':
                    self.investments_tab, self.token = 'futures', None
                    return
                if self.token == 'eri':
                    self.investments_tab, self.token = 'eri', None
                    return
                key, day, decision, *scope = self.token
                self.token = None
                self.investments_tab = 'catalogue'
                self.open_classification(key)
                self.classification_draft.context = decision
                self.select_classification_period((decision or {}).get('id'))
                draft = self.classification_draft
                if draft.edit.decision_id is None:
                    draft.edit = replace(draft.edit, start=day.isoformat(), end='' if scope == ['fund'] else day.isoformat())
            draft = self.classification_draft
            if draft and draft.revision != inventory.revision:
                draft.stale = True
                draft.message = 'Saved inputs changed. Reopen the investment before saving again.'
            for draft in (self.distribution_draft, self.interest_draft, self.withholding_draft,
                          self.treasury_bill_draft):
                if draft and draft.revision != inventory.revision:
                    draft.stale = True
                    draft.message = 'Saved inputs changed. Reopen the treatment before saving again.'

    async def save_distribution_payment(self):
        def submit(draft, year):
            return submit_distribution_edit(self.service.directory, draft.revision, year, draft.edit)

        return await self._save_income_payment('distribution', submit)

    async def save_interest_payment(self):
        return await self._save_income_payment(
            'interest', partial(submit_interest_edit, self.service.directory))

    async def save_treasury_bill(self):
        return await self._save_income_payment(
            'treasury_bill', partial(submit_treasury_bill, self.service.directory))

    async def save_withholding_payment(self):
        return await self._save_income_payment(
            'withholding', partial(submit_withholding_edit, self.service.directory))

    async def _save_income_payment(self, section, submit):
        if self.saving:
            return await asyncio.shield(self._save_task)
        attribute = section + '_draft'
        draft = getattr(self, attribute)
        if not draft or not draft.edit or draft.stale:
            return None
        year, method, submitted = self.year, self.method, replace(draft)
        grouped_bill = self.corporate_review_bill if section == 'treasury_bill' else None

        async def perform():
            try:
                outcome = await self.worker(submit, submitted, year)
            except Exception:
                logging.getLogger(__name__).exception('Could not confirm income treatment save')
                draft.stale = True
                draft.message = 'Could not confirm the save. Reopen the treatment before retrying.'
                return None
            if outcome.status in ('invalid', 'stale'):
                draft.message = outcome.message
                draft.stale = outcome.status == 'stale'
                return outcome
            message = outcome.message
            if outcome.status == 'saved':
                self.service.saved_change()
                if grouped_bill:
                    if self.corporate_review_bill == grouped_bill:
                        self.corporate_review_saved.add(grouped_bill)
                        self.corporate_review_changed = True
                        self.notice = message
                else:
                    try:
                        await self.worker(self.service.request_results, year, method)
                    except Exception:
                        message = 'Treatment saved. Use Update results to restart the calculation.'
                        self.notice = message
                    if self.in_funds_pages:
                        await self.load(self.generation)
            if outcome.status in ('saved', 'unchanged') and getattr(self, attribute) is draft:
                setattr(self, attribute, None)
                setattr(self, section + '_feedback', message)
            return outcome

        self._save_task = asyncio.create_task(perform())
        return await asyncio.shield(self._save_task)

    def open_classification(self, token):
        row = next(item for item in self.funds_inventory.investments if item['token'] == token)
        self.classification_draft = ClassificationDraft(row, self.funds_inventory.revision)
        self.classification_feedback = ''

    def edit_classification(self, current):
        draft = self.classification_draft
        draft.context = current
        row = draft.row
        prior = row['overrides'][-1]['id'] if row['overrides'] else None
        self.select_classification_period((current or {}).get('id') or prior)

    def adopt_funds_results(self, results):
        self.funds_results = results
        self.funds_result = next((result for result in results if result.tax_year_start == self.year), None)

    async def check_option_treatment(self, year):
        """Explicitly request a historical result without changing the selected year."""
        draft = self.classification_draft
        if not draft or draft.edit or draft.stale or draft.checking_options:
            return
        generation, method = self.generation, self.method
        draft.checking_options, draft.message = True, ''

        def prepare():
            self.service.request_results(year, method, retry=True)
            self.service.results(year, method)

        try:
            await self.worker(prepare)
            if generation == self.generation and self.classification_draft is draft:
                await self.revalidate()
        except Exception:
            draft.message = 'The treatment check could not finish. See Results & Review for calculation details.'
        finally:
            draft.checking_options = False

    def select_classification_period(self, decision_id):
        draft = self.classification_draft
        row = next((row for row in draft.row['decisions'] if row['id'] == decision_id), None)
        current = draft.context
        initial = decision_treatment(current) if current else None
        if initial not in classification_choices(draft.row['asset_category']).values():
            initial = None
        draft.edit = ClassificationEdit.from_saved(row) if row else ClassificationEdit(
            None, initial, '', '', '', '')
        if not draft.stale:
            draft.message = ''

    async def save_classification(self):
        if self.saving:
            return await asyncio.shield(self._save_task)
        draft = self.classification_draft
        if not draft or not draft.edit or draft.stale:
            return None
        year, method, edit = self.year, self.method, draft.edit

        async def perform():
            try:
                outcome = await self.worker(submit_classification, self.service.directory,
                                            draft.revision, draft.row['security_key'], edit)
            except Exception:
                draft.stale = True
                draft.message = 'Could not confirm the save. Reopen the investment before retrying.'
                return None
            if outcome.status != 'saved':
                draft.message = outcome.message
                draft.stale = outcome.status == 'stale'
                if outcome.status == 'unchanged' and self.classification_draft is draft:
                    self.classification_draft = None
                    self.classification_feedback = outcome.message
                return outcome
            # Every result context uses the database revision. Rebuild the
            # selected annual result through the existing full coordinator.
            self.service.saved_change()
            message = outcome.message
            try:
                await self.worker(self.service.request_results, year, method)
            except Exception:
                message = 'Classification saved. Use Update results to restart the calculation.'
                self.notice = message
            if self.in_funds_pages:
                generation = self.generation
                await self.load(generation)
                if generation == self.generation and self.classification_draft is draft:
                    self.classification_draft = None
                    self.classification_feedback = message
            return outcome

        self._save_task = asyncio.create_task(perform())
        return await asyncio.shield(self._save_task)

    async def load_corporate(self, generation):
        publication = self.service.jobs.publication_marker(self.method)
        revision, rows = await self.worker(self.service.corporate_actions, self.method)
        if generation != self.generation:
            return
        event = next((event for event, _, _ in rows if event['id'] == self.token), None)
        partial_view = None
        if event:
            candidate = await self.worker(self.service.results_status, self.year, self.method)
            if candidate.current and candidate.inputs.database == revision:
                partial_view = candidate
        model, message = None, ''
        load_decision = None
        if event and event['route'] == 'merger':
            load_decision = self.service.merger_decision
        elif event and any(a.get('type') == 'SO' and a.get('assetCategory') == 'STK' for _, a in event['legs']):
            load_decision = self.service.distribution_decision
        elif event and not event.get('rights') and any(
                a.get('type') == 'DW' and a.get('assetCategory') == 'STK' for _, a in event['legs']):
            load_decision = self.service.removal_decision
        if load_decision:
            try:
                model = await self.worker(load_decision, event, revision)
            except StaleRevision:
                # Keep the history revision so the next poll reloads the event.
                message = STALE
            except (ValueError, KeyError):
                message = ('Review the selected broker removal and investor scope before editing.'
                           if load_decision == self.service.removal_decision else
                           'Review the current broker and parent-security evidence before editing this action.')
        if generation != self.generation:
            return
        self.corporate_revision, self.corporate_rows = revision, rows
        self.corporate_publication = publication
        self.corporate_model, self.corporate_error = model, message
        self.corporate_partial_view = partial_view
        if self.view == 'corporate' and self.review_return and model:
            issue = self.review_focus[1] if self.review_focus else None
            message = getattr(issue, 'message', '').lower()
            selected_row = next(row for row in rows if row[0] is event)
            pending = selected_row[1] == 'Needs review' and event['id'] not in self.corporate_review_saved
            if load_decision == self.service.removal_decision:
                if 'dissolution' in message and model.can_edit(DISSOLUTION):
                    self.view = 'dissolution_edit'
                elif (message or pending and self.corporate_review_context) and not model.rights and model.can_edit(RIGHTS):
                    self.view = 'removal_edit'
            elif pending and self.corporate_review_context and model.editable:
                self.view = 'merger_edit' if event['route'] == 'merger' else 'distribution_edit'
        draft = self.corporate_draft()
        if draft and draft.model.revision != revision:
            draft.stale, draft.message = True, STALE
        if self.editing_corporate and draft is None and model:
            removal_kind = REMOVAL_EDITORS.get(self.view)
            editable = model.can_edit(removal_kind) if removal_kind else model.editable
            if editable:
                choices = model.choices(removal_kind) if removal_kind else model.choices
                self.corporate_feedback.pop(self.token, None)
                self.corporate_drafts[self.view, self.token] = CorporateDraft(model, choices)

    async def save_corporate(self):
        if self.saving:
            return await asyncio.shield(self._save_task)
        draft = self.corporate_draft()
        if not self.editing_corporate or draft is None or draft.stale:
            return None
        token, choices, method = self.token, draft.choices, self.method
        draft_key = (self.view, token)
        merger = self.view == 'merger_edit'
        removal_kind = REMOVAL_EDITORS.get(self.view)
        if removal_kind:
            submit = partial(self.service.submit_removal, removal_kind)
        else:
            submit = self.service.submit_merger if merger else self.service.submit_distribution
        year = draft.model.tax_year if merger else self.year
        grouped_review = self.corporate_review_context == (self.year, method)

        async def perform():
            try:
                outcome = await self.worker(submit, draft.model, choices)
            except Exception:
                draft.stale = True
                draft.message = 'Could not confirm the save. Reload the saved decision before retrying.'
                return None
            draft.message = outcome.message
            draft.stale = outcome.status == 'stale'
            if outcome.status in ('saved', 'unchanged'):
                self.corporate_drafts.pop(draft_key, None)
                self.corporate_feedback[token] = outcome.message
            if outcome.status == 'saved':
                self.service.saved_change()
                self.notice = outcome.message
                if grouped_review:
                    if self.corporate_review_context == (self.year, method):
                        self.corporate_review_changed = True
                        if getattr(choices, 'withdraw', False):
                            self.corporate_review_saved.discard(token)
                        else:
                            self.corporate_review_saved.add(token)
                else:
                    try:
                        years = (year,) if merger else dict.fromkeys((year, *outcome.years))
                        for affected_year in years:
                            await self.worker(self.service.request_results, affected_year, method)
                    except Exception:
                        self.notice += ' Recalculation could not start. Open Results & Review to update it.'
            # Stay on the investor's latest destination if they navigated during the save.
            if (self.view, self.token) == draft_key and not self.review_return and outcome.status in ('saved', 'unchanged'):
                await self.load(self.begin('corporate', token))
            return outcome

        self._save_task = asyncio.create_task(perform())
        return await asyncio.shield(self._save_task)

    async def reset_draft(self, *, keep_text=False):
        generation = self.generation
        inventory = await self.worker(self.service.inventory)
        if generation != self.generation:
            return
        model = transfer_editor(inventory, self.token)
        draft = self.draft()
        text = draft.text if keep_text and draft else model.cost_text
        for key, value in list(self.drafts.items()):
            if value.model.token == self.token:
                del self.drafts[key]
        self.inventory = inventory
        self.drafts[self.draft_key(model)] = CostDraft(model, text,
            'Latest saved value: £' + model.cost_text + '. Review your entry, then select Save.' if keep_text else '')

    async def save(self):
        if self.saving:
            return await asyncio.shield(self._save_task)
        draft = self.draft()
        if draft is None or draft.stale:
            return None
        submitted_text = draft.text

        async def perform():
            try:
                outcome = await self.worker(self.service.submit, draft.model, submitted_text)
                draft.status, draft.message = outcome.status, outcome.message
                draft.stale = outcome.status == 'stale'
                if outcome.status == 'saved':
                    self.service.saved_change()
                    self.notice = outcome.message
                    # Start work now, without awaiting its calculation. Requests
                    # from later navigation/tabs join this same input-specific job.
                    try:
                        view = await self.worker(self.service.request_results, self.year, self.method)
                        self.calculation_status, self.calculation_error = view.status, view.error
                    except Exception as error:
                        self.calculation_status, self.calculation_error = 'failed', str(error)
                        self.notice = outcome.message + ' Recalculation could not start; try Update results.'
                    # Keep the old binding until a fresh model is read back.
                    inventory = await self.worker(self.service.inventory)
                    model = transfer_editor(inventory, draft.model.token)
                    from decimal import Decimal
                    if Decimal(model.cost_text) == Decimal(submitted_text):
                        draft.model, draft.stale = model, False
                        if draft.text == submitted_text:
                            draft.text = model.cost_text
                    else:
                        draft.stale = True
                        draft.message = 'Your change saved, then the records changed again. Review the latest saved value.'
                    self.inventory = inventory
                return outcome
            except Exception as error:
                # Readback may fail after a commit: retain the entry, require
                # reconciliation rather than blindly submitting the old command.
                draft.stale = True
                draft.status = 'failed'
                draft.message = 'Could not confirm the saved outcome. Review the latest saved value before retrying. ' + str(error)
                self.result_is_current = False
                return None

        self._save_task = asyncio.create_task(perform())
        return await asyncio.shield(self._save_task)

    async def revalidate(self):
        """Invalidate visible state after other-tab writes or reconnects."""
        generation = self.generation
        marker = await self.worker(self.service.poll_marker, self.year, self.method, self.view == 'export')
        if generation != self.generation or marker == self._poll_marker:
            return False
        changed = await self._revalidate_visible(marker[-1])
        if generation == self.generation:
            self._poll_marker = marker
        return changed

    async def _revalidate_visible(self, reporting_marker=None):
        if self.view == 'export':
            generation = self.generation
            view = await self.export_results(generation)
            result = view.result if view.current else None
            if generation != self.generation:
                return False
            if (self.export_model is not None and self.export_model.result is result
                    and self._export_marker == reporting_marker and not self.error):
                setup_required = view.inputs.investor_setup_required
                changed = (self.calculation_status, self.calculation_error, self.investor_setup_required) != (
                    view.status, view.error, setup_required)
                self.calculation_status, self.calculation_error = view.status, view.error
                self.investor_setup_required = setup_required
                return changed
            return await self.load_export_context(view, generation, reporting_marker)
        if self.view == 'import':
            generation = self.generation
            revision = await self.worker(self.service.revision)
            if generation != self.generation or (not self.error and self.setup and revision == self.setup.revision):
                return False
            await self.load(generation)
            return generation == self.generation
        if self.view in SETUP_VIEWS:
            # Keep form fields bound to their displayed snapshot until reload or save.
            return False
        if self.in_funds_pages:
            generation = self.generation
            revision = await self.worker(self.service.revision)
            if generation != self.generation:
                return False
            if self.funds_inventory is None or revision != self.funds_inventory.revision or self.error:
                self.error = ''
                await self.load(generation)
                return generation == self.generation
            results = await self.worker(self.service.jobs.checked_results, self.method, revision)
            if generation != self.generation:
                return False
            changed = tuple(map(id, results)) != tuple(map(id, self.funds_results))
            self.adopt_funds_results(results)
            return changed
        if self.view == 'results':
            generation = self.generation
            view = await self.worker(self.service.results_status, self.year, self.method)
            if generation != self.generation:
                return False
            previous = (id(self.result), self.result_is_current, self.calculation_status, self.calculation_error,
                        self.investor_setup_required, self.error)
            self.adopt_results(view, generation)
            return previous != (id(self.result), self.result_is_current, self.calculation_status,
                                self.calculation_error, self.investor_setup_required, self.error)
        revision = await self.worker(self.service.revision)
        if self.in_corporate:
            publication = self.service.jobs.publication_marker(self.method)
            if self.loading or self.error or (revision == self.corporate_revision and publication == self.corporate_publication):
                return False
            generation = self.generation
            await self.load(generation)
            return generation == self.generation
        changed = False
        draft = self.draft()
        if draft and not self.saving and revision != draft.model.revision and not draft.stale:
            draft.stale, changed = True, True
            draft.message = 'Saved records changed. Review the latest saved value before submitting again.'
        return changed
