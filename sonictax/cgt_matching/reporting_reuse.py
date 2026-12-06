"""Logical dependency proofs and narrow interest-reporting refresh.

The fingerprint covers the complete logical SQLite store, including raw XML and
schema. The default excludes two reporting-only fields; pool_cost_only excludes
only validated carried-in cost amounts for the separate calculation reuse path.
Neither is an alternative to the
whole-file entry/exit integrity checks. Unknown inputs invalidate by default.
"""
import hashlib
import json
import pickle
from dataclasses import replace
from decimal import Context, localcontext
from pathlib import Path

from .database import _readonly_connection
from .runner import RunnerError, _hash


def calculation_dependencies(database, *, pool_cost_only=False):
    from .preparation import _source_snapshot_for
    db = _readonly_connection(database)
    snapshot = _source_snapshot_for(db)
    proofs = snapshot['dependency_digests'] if snapshot is not None else {}
    digest = hashlib.sha256()
    def add(value):
        data = pickle.dumps(value, protocol=5)
        digest.update(len(data).to_bytes(8, 'big'))
        digest.update(data)
    try:
        if pool_cost_only in proofs:
            return proofs[pool_cost_only]
        schema = db.execute('SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name').fetchall()
        add(schema)
        add(db.execute('PRAGMA user_version').fetchone())
        for kind, name, unused, sql in schema:
            if kind != 'table':
                continue
            quoted = '"' + name.replace('"', '""') + '"'
            columns = [r[1] for r in db.execute('PRAGMA table_info(' + quoted + ')')]
            rows = []
            for record in db.execute('SELECT * FROM ' + quoted):
                record = list(record)
                if name in ('income_reviews', 'share_confirmations'):
                    index = columns.index('payload')
                    payload = json.loads(record[index])
                    if pool_cost_only:
                        if name == 'share_confirmations':
                            # Only the numeric cost of an already-valid, existing
                            # carried-in pool review is irrelevant to options and
                            # income. Retain its source/scope/confirmation and all
                            # other facts, policies, schema and unknown inputs.
                            from .annual_inputs import pack, unpack
                            from .transfer_history import _pool_cost
                            values = payload.get('fields', {}).get('securities_transfer_reviews', {}).get('tuple', [])
                            costs = []
                            for review_index, value in enumerate(values):
                                review = unpack(value)
                                if (isinstance(review, dict) and review.get('kind') == 'pool_cost'
                                        and set(review) == {'kind','tokens','scope','cost','reason','confirmed'}):
                                    _pool_cost(review)
                                    identity = json.dumps(pack((review['tokens'], review['scope'])), sort_keys=True)
                                    costs.append((review_index, identity, pack(dict(review, cost=0))))
                            # Saving one existing review moves it to the end.
                            # These unique valid pool-cost reviews are consumed
                            # only by shares, which always recalculate. Preserve
                            # every other review and its relative ordering.
                            if costs and len({item[1] for item in costs}) == len(costs):
                                indices = {item[0] for item in costs}
                                values[:] = [v for i,v in enumerate(values) if i not in indices] + [
                                    item[2] for item in sorted(costs, key=lambda item: item[1])]
                    elif name == 'income_reviews':
                        payload['fields'].pop('interest_reporting', None)
                        payload['fields'].setdefault('treasury_bills', {'tuple': []})
                        from dataclasses import fields
                        from .application_income import IncomeReviews
                        from .annual_inputs import pack
                        empty = IncomeReviews()
                        defaults = {f.name: pack(getattr(empty, f.name))
                            for f in fields(empty) if f.name != 'interest_reporting'}
                        if payload == dict(format_version=1, fields=defaults, group_sources=pack({})):
                            continue  # No calculation inputs, including a newly created reporting-only row.
                    elif not pool_cost_only:
                        payload.get('investor_policies', {}).pop('interest_reporting_rules', None)
                    record[index] = json.dumps(payload, sort_keys=True, separators=(',', ':'))
                rows.append(hashlib.sha256(pickle.dumps(record, protocol=5)).digest())
            add((name, sorted(rows)))
        proofs[pool_cost_only] = digest.hexdigest()
        return proofs[pool_cost_only]
    finally:
        db.close()


def refresh_interest_reporting(directory, previous):
    """Return a newly joined annual snapshot, or None to request full calculation."""
    from .annual_runner import _code_hashes
    from .application_income_reporting import income_inputs_current, prepare_income_reporting
    from .application_income import load_income_reviews
    from .hmrc_monthly import reference_files_current
    from .application_confirmations import load_share_confirmations
    from .futures_reviews import reviews_revision
    expected = getattr(previous, 'calculation_dependencies', None)
    if (not expected or previous.code_hashes != _code_hashes() or not income_inputs_current(previous)
            or not reference_files_current(previous)
            or getattr(previous, 'futures_reviews_revision', None) != reviews_revision(directory)):
        return None
    database = Path(directory) / 'application.sqlite'
    before = _hash(database)
    if calculation_dependencies(database) != expected:
        return None
    income = previous.investment_income.result
    if income is None or previous.investment_income.technical_error:
        return None
    db = _readonly_connection(database)
    try:
        profile = replace(load_share_confirmations(db), complete_through=income.evidence_cutoff)
        reviews, bindings = load_income_reviews(db, previous.tax_year_start)
        # Clear derived reporting outputs before applying the current answers.
        base = replace(income, database_sha256=before, annual_income=None,
            ftcr_items=(), source_facts=(), interest_reporting_decisions=(),
            reporting_requirements=(), treaty_policy_uses=(), reporting_components=None,
            reporting_input_hashes=())
        with localcontext(Context(prec=200)):
            refreshed = prepare_income_reporting(db, base, profile, reviews, bindings, directory)
    finally:
        db.close()
    if (before != _hash(database) or previous.code_hashes != _code_hashes()
            or not income_inputs_current(previous) or not reference_files_current(previous)):
        raise RunnerError('Database, code or reporting evidence changed during reporting refresh')
    from .calculation_reuse import component_inputs
    return replace(previous, database_sha256=before,
        component_inputs=component_inputs(directory, previous.tax_year_start, previous.fx_method),
        investment_income=replace(previous.investment_income, result=refreshed),
        # Export validates this joined option snapshot against the current DB.
        # Dependency equality proves that its replay inputs are unchanged.
        option_calculation=replace(previous.option_calculation, database_sha256=before)
            if previous.option_calculation is not None else None)
