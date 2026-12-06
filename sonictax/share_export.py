# Copyright (C) 2026 TheBlueSonic-Coder
# SPDX-License-Identifier: GPL-3.0-only

"""One read-only CSV adapter over the current application share result."""
from dataclasses import asdict
from decimal import Context, Decimal, localcontext
from review_notes import editable_note

from cgt_matching.annual_runner import _code_hashes, _csv, _refs, _share_rows
from application_presenter import database_hash, documented_dissolutions
from cgt_matching.application_income_reporting import income_inputs_current
from cgt_matching.hmrc_monthly import reference_files_current
from cgt_matching.futures_reviews import reviews_revision
from result_freshness import database_binding


class ShareCsvUnavailable(ValueError):
    pass


SCOPE = 'Available capital share disposals only; not a final or complete HMRC computation'


def validate_snapshot(directory, year, method, result):
    if (result is None or result.tax_year_start != year or result.fx_method != method
            or database_binding(result) != database_hash(directory)
            or result.code_hashes != _code_hashes() or not income_inputs_current(result)
            or not reference_files_current(result)
            or getattr(result, 'futures_reviews_revision', None) != reviews_revision(directory)):
        raise ShareCsvUnavailable('The calculation is unavailable or out of date. Open Results & Review to refresh it.')


def share_computation_csv(directory, year, method, result, sources):
    """Serialise existing facts only; never calculate, query or update SQLite."""
    def current():
        validate_snapshot(directory, year, method, result)

    current()
    if getattr(result, 'partial_share_pools', False):
        raise ShareCsvUnavailable('Partial share figures are available in Results & Review only.')
    category = result.shares
    share = result.share_calculation
    if category.technical_error or category.result is None or share is None:
        raise ShareCsvUnavailable('A share calculation is not available. See Results & Review for its requirements.')
    facts = category.result.rows
    if not facts:
        raise ShareCsvUnavailable('No classified capital share disposals are available to export. Offshore income gains are not included in this CSV.')
    if share.calculation.tax_year_start != year or share.reporting.tax_year_start != year:
        raise ShareCsvUnavailable('The detailed share calculation belongs to a different tax year.')
    notes = [SCOPE]
    notes.extend(r.message for r in category.requirements + category.qualifications)
    notes.extend(r.reason for r in share.reporting.completeness.issues)
    exclusions = share.reporting.exclusions
    if exclusions:
        notes.append('{} disposal(s) excluded from capital shares: {}'.format(len(exclusions),
            '; '.join('{} {} [{}]'.format(e.instrument_id, e.tax_treatment, _refs(e.source_refs)) for e in exclusions)))
    omitted = len(share.calculation.disposals) - len(facts) - len(exclusions)
    if omitted:
        notes.append('{} unclassified disposal(s) omitted; see Results & Review'.format(omitted))
    qualifications = ' | '.join(dict.fromkeys(notes))
    fact_map = {(f.instrument_id, f.tax_date, _refs(f.source_refs)): f for f in facts}
    if len(fact_map) != len(facts) or any(f not in share.reporting.disposals or f.asset_kind != 'ordinary_share' for f in facts):
        raise ShareCsvUnavailable('The capital share reporting facts are inconsistent; no CSV was produced.')
    rows = []
    dissolutions = documented_dissolutions(result, sources)
    # Existing helpers add matching costs at the established calculation precision.
    with localcontext(Context(prec=200)):
        for raw in _share_rows(share.calculation):
            fact = fact_map.get((raw['instrument_id'], raw['disposal_date'], raw['sources']))
            if fact is None:
                continue  # OIG, other exclusions and unresolved classifications stay outside CGT.
            attrs = [sources.get((int(ref.canonical_id), int(ref.version_id)), {}).get('attrs', {})
                     for ref in fact.source_refs]
            def labels(field):
                return '; '.join(sorted({a[field] for a in attrs if a.get(field)})) or None
            row = dict(uk_tax_year='{}/{}'.format(year, str(year + 1)[-2:]), fx_method=method,
                computation_scope=SCOPE, share_status=category.status,
                investment_name=labels('description'), ticker=labels('symbol'),
                ibkr_conid=labels('conid'), isin=labels('isin'),
                ibkr_transaction_ids=labels('transactionID'), sa108_category=fact.category)
            row.update(raw)
            # The engine calls this rule section104; the existing CSV helper
            # uses section_104. Adapt that spelling here without changing either.
            pool_matches = [m for m in fact.matches if m.rule in ('section104', 'section_104')]
            row['section_104_quantity'] = sum((m.quantity for m in pool_matches), Decimal(0))
            row['section_104_cost_gbp'] = sum((m.cost for m in pool_matches), Decimal(0))
            row.update(allowable_acquisition_costs_gbp=fact.acquisition_cost_gbp,
                matching_allocations=[asdict(m) for m in fact.matches],
                calculation_commission_rebate_audit=[asdict(a) for a in share.calculation.database_result.commission_rebate_allocations],
                calculation_fee_adjustment_audit=[(kind,asdict(ref),reason) for kind,ref,reason in share.calculation.database_result.source_reviews if kind == "commission_rebate"],
                classification_provenance=fact.classification_provenance,
                qualifications=qualifications, database_sha256=result.database_sha256)
            if dissolutions:
                evidence = dissolutions.get(fact.disposal_id)
                row.update(disposal_treatment=fact.treatment,
                           broker_removal_date=evidence.ownership.effective_date if evidence else None,
                           retained_ownership_confirmed=evidence.ownership.confirmed if evidence else None,
                           dissolution_evidence=editable_note(evidence.dissolution.evidence) if evidence else None)
            rows.append(row)
        if len(rows) != len(facts):
            raise ShareCsvUnavailable('A detailed disposal could not be linked to its reporting fact; no CSV was produced.')
        payload = _csv(rows)
    current()  # Reject a changed snapshot during serialisation as well.
    return payload
