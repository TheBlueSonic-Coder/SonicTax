# Copyright (C) 2026 TheBlueSonic-Coder
# SPDX-License-Identifier: GPL-3.0-only

"""One guarded calculation worker with revision-specific, shared job ownership."""
from concurrent.futures import CancelledError, ThreadPoolExecutor, wait
from dataclasses import dataclass, replace
from threading import RLock
from time import monotonic


@dataclass(frozen=True)
class CalculationInputs:
    year: int
    method: str
    database: object
    code: tuple
    files: tuple
    investor_setup_required: bool = False


@dataclass
class CalculationJob:
    inputs: CalculationInputs
    status: str = 'queued'
    error: str = ''
    future: object = None
    started: float = 0
    finished: float = 0


@dataclass(frozen=True)
class CalculationView:
    inputs: CalculationInputs
    status: str
    result: object = None
    current: bool = False
    error: str = ''


class CalculationJobs:
    """No UI state or writes. Old successful figures remain labelled historical.

    Jobs are shared across tabs and deduplicated by complete input identity.
    A single worker bounds CPU load. Queued obsolete revisions are cancelled;
    running work may finish but cannot publish over a newer request.
    """

    def __init__(self, inputs, calculate, validate):
        self.inputs, self.calculate, self.validate = inputs, calculate, validate
        self._lock = RLock()
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='holdings-calculation')
        self._jobs, self._latest, self._results = {}, {}, {}
        self._closed = False

    def request(self, year, method, *, retry=False):
        with self._lock:
            key = self.inputs(year, method)
            context = (year, method)
            entry = self._results.get(context)
            if (entry and entry[0] == key and self.validate(year, method, entry[1])
                    and not (retry and getattr(entry[1], 'has_technical_errors', False))):
                return self._view(key)
            job = self._jobs.get(key)
            if job and not (retry and job.status in ('failed', 'superseded', 'complete')):
                return self._view(key)
            if self._closed:
                raise RuntimeError('Calculation service is stopping')
            self._latest[context] = key
            for old_key, old in self._jobs.items():
                if (old_key.year, old_key.method) == context and old_key != key:
                    if old.status in ('queued', 'running'):
                        old.status = 'superseded'
                        if old.future:
                            old.future.cancel()
            job = CalculationJob(key)
            self._jobs[key] = job
            job.future = self._executor.submit(self._execute, job)
            return self._view(key)

    def _execute(self, job):
        key = job.inputs
        context = (key.year, key.method)
        try:
            if self.inputs(*context) != key:
                with self._lock:
                    job.status = 'superseded'
                return
            with self._lock:
                if self._latest.get(context) != key or job.status == 'superseded':
                    job.status = 'superseded'
                    return
                job.status, job.started = 'running', monotonic()
            result = self.calculate(*context)
            if self.inputs(*context) != key or not self.validate(*context, result):
                with self._lock:
                    job.status = 'superseded'
                return
            with self._lock:
                if self._latest.get(context) == key and job.status != 'superseded':
                    self._results[context] = (key, result)
                    job.status = 'complete'
                else:
                    job.status = 'superseded'
        except Exception as error:
            with self._lock:
                job.error = str(error)
                job.status = 'failed' if self._latest.get(context) == key else 'superseded'
        finally:
            job.finished = monotonic()

    def _view(self, key):
        entry = self._results.get((key.year, key.method))
        result = entry[1] if entry else None
        current = bool(entry and entry[0] == key and self.validate(key.year, key.method, result))
        job = self._jobs.get(key)
        status = job.status if job else 'idle'
        # A same-input retry can run while the unaffected figures stay current.
        if current and status not in ('queued', 'running', 'failed'):
            status = 'complete'
        elif not current and status == 'complete':
            status = 'superseded'
        return CalculationView(key, status,
            result, current, job.error if job and job.status == 'failed' else '')

    def view(self, year, method):
        with self._lock:
            return self._view(self.inputs(year, method))

    def checked_results(self, method, revision):
        """Read already published results for this FX method and store revision."""
        with self._lock:
            contexts = [context for context, (key, _) in self._results.items()
                        if key.method == method and key.database == revision]
        views = (self.view(*context) for context in contexts)
        return tuple(view.result for view in views
                     if view.current and view.inputs.database == revision)

    def publication_marker(self, method):
        """Detect new published results without revalidating on each UI poll."""
        with self._lock:
            return tuple((key, id(result)) for key, result in self._results.values() if key.method == method)

    def status_marker(self, year, method):
        with self._lock:
            context = year, method
            job = self._jobs.get(self._latest.get(context))
            entry = self._results.get(context)
            return (job.inputs, job.status) if job else None, id(entry[1]) if entry else None

    def published_results(self):
        """Return last successful results, including those invalidated by an import."""
        with self._lock:
            return tuple(result for _, result in self._results.values())

    def rebind(self, before, after, verify):
        """Advance unchanged publications without marking an earlier replay as new."""
        views = {}
        with self._lock:
            for context, entry in tuple(self._results.items()):
                key, result = entry
                if key.database != before:
                    continue
                target = replace(key, database=after)
                if self.inputs(*context) != target:
                    continue
                rebound = verify(result, target)
                if rebound is None or not self.validate(*context, rebound) or self.inputs(*context) != target:
                    continue
                self._results[context] = (target, rebound)
                self._latest[context] = target
                views[context] = CalculationView(target, 'complete', rebound, True)
                for old_key, job in self._jobs.items():
                    if ((old_key.year, old_key.method) == context and
                            job.status in ('queued', 'running')):
                        job.status = 'superseded'
                        if job.future:
                            job.future.cancel()
        return views

    def wait(self, year, method):
        """Blocking compatibility entry point; browser paths use request/view."""
        view = self.request(year, method)
        if view.current and view.status not in ('queued', 'running'):
            return view.result
        with self._lock:
            job = self._jobs.get(view.inputs)
        if job and job.future:
            try:
                job.future.result()
            except CancelledError:
                # An import can replace a queued job with a verified publication.
                pass
        view = self.view(year, method)
        if not view.current:
            raise ValueError(view.error or 'Saved inputs changed during calculation; request their latest revision')
        return view.result

    def close(self, wait=False):
        with self._lock:
            self._closed = True
        self._executor.shutdown(wait=wait, cancel_futures=True)

    def wait_for_idle(self):
        with self._lock:
            pending = [job.future for job in self._jobs.values() if job.future and not job.future.done()]
        wait(pending)
