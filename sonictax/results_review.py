# Copyright (C) 2026 TheBlueSonic-Coder
# SPDX-License-Identifier: GPL-3.0-only

"""Revision-bound result evidence and links to existing review actions."""
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal
import json
from pathlib import Path
from sqlite3 import Error as SQLiteError

from application_store import application_connection
from review_notes import decision_reference
from cgt_db.cash_ledger import DISTRIBUTION_TYPES
from cgt_db.repository import database_revision, StaleRevision
from cgt_matching.application_confirmations import (load_share_confirmations,
    save_reporting_fund_nil_adjustment, save_share_confirmations, updating_share_confirmations)
from cgt_matching.annual_inputs import pack
from cgt_matching.capital_event_reviews import CapitalEventReview
from cgt_matching.database import SourceReview, VersionSelection, _day, _timestamp_day, _verify_files, is_ipo_purchase
from cgt_matching.models import SourceRef
from cgt_matching.preparation import CalculationSource
from cgt_matching.source_resolution import automatic_version_selections
from corporate_action_history import action_history
from distribution_payments import exceptional_bindings
from holdings_actions import HoldingsInventory, holdings_inventory, outstanding_transfers
from result_freshness import ipo_confirmation_earliest
from cgt_matching.application_income import IncomeReviews, load_income_reviews
from application_presenter import CATEGORIES, catalogue, source_records, transaction_details
from application_review import (issue_family, pairs, save_cash_fx_date,
                              save_payment_answers, treatment_work)


@dataclass(frozen=True)
class ReviewTarget:
    label: str
    view: str
    token: object = None
    corporate_event: bool = False
    acknowledgement_only: bool = False


@dataclass(frozen=True)
class SourceAnswer:
    kind: str
    ref: SourceRef
    day: date | None = None
    additional_refs: tuple[SourceRef, ...] = ()

    @property
    def refs(self):
        return (self.ref, *self.additional_refs)


@dataclass(frozen=True)
class IpoConfirmationSave:
    before: str
    after: str
    earliest: date


@dataclass(frozen=True)
class PendingCapitalEvent:
    investment: str
    event_type: str
    effective_date: date
    required_through: date
    target: ReviewTarget


@dataclass(frozen=True)
class SourceConflict:
    target: SourceAnswer
    label: str
    date: str
    kind: str
    changed_fields: tuple[str, ...]
    impact: str
    evidence_needed: str
    files: dict[int, tuple[str, ...]]
    tax_year: int | None = None
    automatic_version: int | None = None


@dataclass(frozen=True)
class ReviewEvidence:
    revision: object
    sources: dict
    accounts: tuple
    questions: dict
    transactions: tuple
    pending_capital_events: tuple[PendingCapitalEvent, ...] = ()
    conflicts: tuple[SourceConflict, ...] = ()
    corporate_events: tuple = ()
    inventory: HoldingsInventory | None = None
    income_reviews: IncomeReviews | None = None


def _conflict_guidance(sources, automatic):
    if automatic:
        return ('The execution reference differs. Both versions give the same calculation inputs.', '')
    asset_categories = {source['attrs'].get('assetCategory') for source in sources}
    kinds = {source['kind'] for source in sources}
    trade_evidence = ('Check the IBKR trade confirmation or ask IBKR for a corrected execution record '
                      'that identifies the same transaction and confirms the fields shown below.')
    if kinds == {'trade'} and asset_categories == {'OPT'}:
        return ('Written or purchased option gains can change. A linked assignment or exercise can '
                'also change gains on the underlying investment.', trade_evidence)
    if kinds == {'trade'} and asset_categories <= {'FUT', 'FOP'}:
        return ('Futures gains can change. A linked delivery can also change gains on the delivered investment.',
                trade_evidence)
    if kinds == {'trade'} and asset_categories == {'STK'}:
        return ('Share or offshore income gains matching can change, including later disposals that use '
                'the affected holding. Linked options and commission rebates may also be affected.', trade_evidence)
    if kinds == {'trade'}:
        return ('Gains and costs that use this trade or a linked event can change.', trade_evidence)
    if kinds == {'cash'}:
        return ('Investment income or withholding can change, including earlier years with linked corrections. '
                'Gains can change if the payment is linked to an investment cost or commission rebate.',
                'Check the IBKR cash activity or correction notice for this payment. Ask IBKR to confirm the '
                'correct amount, currency and posting date if the reports disagree.')
    return ('Gains and income that use this corporate action or a linked event can change.',
            'Ask IBKR for the corrected corporate-action entry and compare it with the issuer notice and the '
            'position or cash movements in your account.')


def _conflict_tax_year(variants):
    years = set()
    for attrs in variants:
        value = attrs.get('tradeDate') or attrs.get('dateTime') or attrs.get('reportDate')
        if not value:
            return None
        try:
            day = _day(value, 'source review') if len(value) == 9 else _timestamp_day(value, 'source review')
        except ValueError:
            return None
        years.add(day.year - (day < date(day.year, 4, 6)))
    return next(iter(years)) if len(years) == 1 else None


def _source_conflicts(db, profile):
    """Project saved manual choices and narrowly proven automatic resolutions."""
    grouped = {}
    for tid, vid, account, kind, attrs in db.execute(
            'SELECT v.transaction_id,v.id,a.broker_account_id,t.kind,v.attributes_json '
            'FROM source_versions v JOIN broker_transactions t ON t.id=v.transaction_id '
            'JOIN accounts a ON a.id=t.account_id WHERE v.transaction_id IN '
            '(SELECT transaction_id FROM source_versions GROUP BY transaction_id HAVING count(*)>1) '
            'ORDER BY v.transaction_id,v.id'):
        grouped.setdefault(tid, {})[vid] = dict(account=account, kind=kind, attrs=json.loads(attrs))
    files = {}
    for tid, vid, file_id, name in db.execute(
            'SELECT DISTINCT o.transaction_id,o.version_id,f.id,f.original_name '
            'FROM statement_occurrences o JOIN imported_files f ON f.id=o.file_id '
            'WHERE o.transaction_id IN (SELECT transaction_id FROM source_versions '
            'GROUP BY transaction_id HAVING count(*)>1) ORDER BY f.id'):
        files.setdefault((tid, vid), []).append(name or f'Import {file_id}')
    selections = profile.version_selections if profile else {}
    automatic = automatic_version_selections(db, profile) if grouped else {}
    conflicts, sources = [], {}
    for tid, versions in grouped.items():
        ids = tuple(versions)
        choice = selections.get(tid)
        if (isinstance(choice, VersionSelection) and choice.version_id in ids
                and tuple(sorted(choice.acknowledged_version_ids)) == ids and choice.reason.strip()):
            continue
        variants = tuple(source['attrs'] for source in versions.values())
        changed = tuple(sorted(key for key in set().union(*variants)
                               if len({(key in attrs, attrs.get(key)) for attrs in variants}) > 1))
        label = ' / '.join(dict.fromkeys(((attrs.get('description') if attrs.get('assetCategory') == 'OPT' else None)
                                          or attrs.get('symbol') or attrs.get('description') or attrs.get('type')
                                          or attrs.get('conid') or 'Broker record') for attrs in variants))
        days = ' / '.join(dict.fromkeys(day for attrs in variants if (
                         day := attrs.get('tradeDate') or attrs.get('dateTime') or attrs.get('reportDate'))))
        target = SourceAnswer('version', SourceRef(str(tid), str(ids[0])))
        kind = versions[ids[0]]['kind'].replace('_', ' ').capitalize()
        choice = automatic.get(tid)
        impact, evidence_needed = _conflict_guidance(versions.values(), choice is not None)
        conflicts.append(SourceConflict(target, label, days, kind, changed, impact, evidence_needed,
                                        {vid: tuple(files.get((tid, vid), ())) for vid in ids},
                                        _conflict_tax_year(variants), choice.version_id if choice else None))
        sources.update({(tid, vid): row for vid, row in versions.items()})
    return tuple(conflicts), sources


def import_conflict_evidence(db, revision, profile):
    conflicts, sources = _source_conflicts(db, profile)
    return ReviewEvidence(revision, sources, (), {item.target: (ReviewTarget(
        'Review conflicting source versions', 'source_answer', item.target),) for item in conflicts
        if item.automatic_version is None}, (),
        conflicts=conflicts)


_HISTORY = {'investor_confirmations', 'investor_scope', 'account_universe', 'account_taxability',
            'residence', 'share_fee_policy', 'account_history', 'income_history', 'history_coverage', 'option_history'}
_FORWARD_COVERAGE = {'statement_coverage_waiting', 'provisional_matching_coverage',
                     'provisional_option_period', 'provisional_option_matching'}


def review_issues(category, name):
    related = getattr(category.result, 'reporting_requirements', ()) if name == 'investment_income' else ()
    return tuple(dict.fromkeys(category.requirements + category.qualifications + related))


def ftcr_only(issue):
    return issue.code.startswith('ftcr_') or issue.code == 'income_ftcr_attribution'


def investment_review_issues(category, name):
    return tuple(issue for issue in review_issues(category, name) if not ftcr_only(issue))


def review_panel_items(result):
    for name, _ in CATEGORIES:
        category = getattr(result, name, None)
        if category is not None:
            for issue in investment_review_issues(category, name):
                yield name, issue, issue in category.qualifications and issue not in category.requirements


def actionable_review_items(items):
    return tuple((name, issue) for name, issue, qualified in items
                 if not qualified and issue.code not in _FORWARD_COVERAGE)


def awaiting_matching_statements(category):
    return bool(category.result is None and not category.technical_error and category.requirements
                and all(issue.code in _FORWARD_COVERAGE for issue in category.requirements))


def _pending_disposals(profile, result):
    window = getattr(result, 'provisional_share_window', None)
    year = result.tax_year_start
    if not window or profile is None or year in profile.reviewed_requests:
        return {}
    cutoff, evidence_through = window
    end = date(year + 1, 4, 5)
    reviews = tuple(review for review in profile.corporate_action_reviews
                    if isinstance(review, CapitalEventReview) and review.confirmed is True
                    and (review.owner_id, review.capacity) == (profile.owner_id, profile.capacity))
    retained = {review.source for review in reviews if review.kind == 'administrative_removal'}
    # BEN-1 uses the disposal cutoff for documented extinguishments. The
    # administrative removal itself is a nonposting event.
    return {review.source: (review.effective_date, review.effective_date + (evidence_through - cutoff))
            for review in reviews if review.kind == 'dissolution' and review.source in retained
            and cutoff < review.effective_date <= end and review not in result.dissolution_reviews}


@contextmanager
def _verified_review_connection(directory, revision, source):
    if str(Path(directory).resolve()) != revision.store:
        raise StaleRevision('Saved inputs changed while preparing review evidence.')
    with application_connection(directory) as db, (source or CalculationSource()).prepared_read(db) as digest:
        if digest != revision.digest:
            raise StaleRevision('Saved inputs changed while preparing review evidence.')
        accounts = tuple(row[0] for row in db.execute('SELECT broker_account_id FROM accounts ORDER BY broker_account_id'))
        # A gated or rebound calculation may not have verified this revision yet.
        _verify_files(db, set(accounts))
        yield db, accounts


def load_evidence(directory, revision, result, inventory, *, source=None, summary_only=False):
    needed = [(label, issue) for name, label in CATEGORIES
              for issue in investment_review_issues(getattr(result, name), name)]
    with _verified_review_connection(directory, revision, source) as (db, accounts):
        profile = load_share_confirmations(db)
        if any(issue.code == 'securities_transfer_history' for _, issue in needed):
            if inventory is None or inventory.revision != revision:
                inventory = holdings_inventory(db, revision, profile)
        elif inventory is not None and inventory.revision != revision:
            inventory = None
        class_codes = {'share_classification', 'investment_classification', 'option_tax_treatment', 'share_eri_basis'}
        needs_treatment = any(issue.code in class_codes for _, issue in needed)
        items, sources = catalogue(db) if needs_treatment or not summary_only else ((), source_records(db))
        data = {'items': items, 'sources': sources}
        conflicts, _ = _source_conflicts(db, profile)
        waiting = _pending_disposals(profile, result)
        work = treatment_work(db, data, result.tax_year_start, result, needed) if needs_treatment else ()
        corporate = action_history(db, data, profile, review_result=result if summary_only else None) if waiting or any(
            sources.get(pair, {}).get('kind') == 'corporate_action' for _, issue in needed
            for pair in pairs(issue.source_refs)) else ()
        pending = []
        for event in corporate:
            if event['route'] == 'removal' and not event['stale_review'] and event['target'] in waiting:
                effective, required = waiting[event['target']]
                pending.append(PendingCapitalEvent(event['label'], 'Documented dissolution', effective, required,
                    ReviewTarget('View corporate action', 'corporate', event['id'])))
        income_reviews, _ = load_income_reviews(db, result.tax_year_start)
        restricted = exceptional_bindings(income_reviews)
        partial_events = {item.event_id for item in getattr(result, 'partial_exclusions', ())}
        questions = {issue: tuple(targets(issue, result.fx_method, inventory, profile, data, work,
                                          corporate, restricted, partial_events, conflicts))
                     for _, issue in needed}
        _group_cash_reviews(questions, sources)
        transactions = () if summary_only else tuple(transaction_details(result, sources, items))
    return ReviewEvidence(revision, sources, accounts, questions, transactions,
                          tuple(sorted(pending, key=lambda event: (event.effective_date, event.investment))), conflicts,
                          tuple(corporate), inventory, income_reviews)


def load_review_transactions(directory, evidence, result, *, source=None):
    with _verified_review_connection(directory, evidence.revision, source) as (db, _):
        items, _ = catalogue(db, sources=evidence.sources)
        return tuple(transaction_details(result, evidence.sources, items))


def _group_cash_reviews(questions, sources):
    """Share a review action across matching cash records in the selected year."""
    groups = {}
    for issue, links in questions.items():
        if issue.code != 'cash_treatment':
            continue
        for link in links:
            if link.view != 'source_answer' or link.token.kind != 'cash':
                continue
            ref = link.token.ref
            source = sources[int(ref.canonical_id), int(ref.version_id)]
            attrs = source['attrs']
            description = attrs.get('description', '').strip().casefold()
            if not description:
                continue
            amount = Decimal(attrs['amount'])
            sign = (amount > 0) - (amount < 0)
            identity = tuple(attrs.get(field, '') for field in
                             ('type', 'currency', 'conid', 'symbol', 'assetCategory', 'isin', 'securityID', 'actionID'))
            key = (source['account'], description, identity, sign)
            groups.setdefault(key, set()).add(link)

    shared = {}
    for links in groups.values():
        if len(links) > 1:
            first, *others = sorted(link.token.ref for link in links)
            target = ReviewTarget(f'Review {len(links)} cash movements', 'source_answer',
                                  SourceAnswer('cash', first, additional_refs=tuple(others)))
            shared.update(dict.fromkeys(links, target))
    if shared:
        for issue, links in questions.items():
            if issue.code == 'cash_treatment':
                grouped_links = []
                for link in links:
                    target = shared.get(link, link) if link.view == 'source_answer' else link
                    if target not in grouped_links:
                        grouped_links.append(target)
                questions[issue] = tuple(grouped_links)


def transfer_requirement_records(issue, inventory):
    """Link the displayed requirement to the same account and exact transfer context."""
    return tuple(row for row, reason in inventory.problems if
        (not issue.account_id or issue.account_id == row.identity[1]) and
        '{} · {} · {}: {}'.format(row.attributes.get('symbol', row.identity[2]),
                                 row.attributes['date'], row.attributes['quantity'], reason) == issue.message)


def targets(issue, method, inventory, profile, data, work, corporate, restricted, partial_events=(), conflicts=()):
    code = issue.code
    if code.startswith('futures_') and code != 'futures_source_version':
        yield ReviewTarget('Review futures evidence', 'investments', 'futures')
        return
    if code in ('fund_eri_conflict', 'fund_eri_period', 'fund_status_history', 'share_eri_basis'):
        yield ReviewTarget('Open fund reporting periods', 'investments', 'eri')
        if code != 'share_eri_basis':
            return
    if code in _FORWARD_COVERAGE:
        yield ReviewTarget('Open Import for statements', 'import')
        return
    refs = set(issue.source_refs)
    route = issue_family(code, issue.message)[0]
    if code == 'ipo_execution_review':
        for ref in sorted(refs):
            source = data['sources'].get((int(ref.canonical_id), int(ref.version_id)), {})
            if source.get('kind') == 'trade' and is_ipo_purchase(source['attrs']):
                symbol = source['attrs'].get('symbol') or 'share'
                yield ReviewTarget(f'Review {symbol} IPO purchase', 'source_answer', SourceAnswer('ipo', ref))
        return
    if code == 'treasury_bill_dds':
        ref = next((ref for ref in sorted(refs)
                    if data['sources'].get((int(ref.canonical_id), int(ref.version_id)), {}).get(
                        'attrs', {}).get('type') == 'TM'), None)
        yield ReviewTarget('Review Treasury bill', 'income', ('interest', ref, code))
        return
    if code == 'income_country':
        yield ReviewTarget('Review dividend source country', 'export', ('income-country', tuple(sorted(refs))))
        return
    if route == 'caveat':
        return
    if code == 'share_fee_policy' and profile and refs:
        yield ReviewTarget('Review recorded investment fees', 'investor', ('source-fees', tuple(sorted(refs))))
        return
    if code in _HISTORY:
        yield ReviewTarget('Review account and history information', 'investor')
    elif code == 'option_starting_positions':
        yield ReviewTarget('Edit option starting position', 'investor', 'options')
    elif code == 'opening_positions':
        if not profile or not profile.opening_positions and profile.starting_holdings_answer != 'held':
            yield ReviewTarget('Confirm the starting holdings answer', 'investor')
        else:
            yield ReviewTarget('Review opening holdings', 'opening')
    elif code == 'securities_transfer_history':
        tokens = {row.token for row in transfer_requirement_records(issue, inventory)}
        resolved = [model for model in inventory.editors if model.token in tokens]
        if resolved:
            yield from (ReviewTarget(f'Review {model.symbol} transferred cost', 'editor', model.token)
                        for model in resolved)
        else:
            _, _, other = outstanding_transfers(inventory) if inventory.profile else ((), (), ())
            pending = [row for row, _ in other if row.token in tokens]
            if pending:
                yield from (ReviewTarget('Review this transfer', 'transfer_setup', ('transfer-review', row.token))
                            for row in pending)
            else:
                yield ReviewTarget('Review transfer costs and ownership', 'transfer_setup')
    elif route in ('treatment', 'fund_basis'):
        for task in work:
            for day, entry in task['dates'].items():
                matches = refs & entry['refs']
                if route == 'fund_basis':
                    for ref in sorted(matches):
                        if profile and (ref, day) not in profile.reporting_fund_nil_adjustments:
                            yield ReviewTarget(f'Check income for {task["label"]} sale · {day:%d %b %Y}', 'source_answer',
                                               SourceAnswer('nil', ref, day))
                elif matches or issue.message == f'Confirm an effective investment treatment for conid {json.loads(task["key"])[-1]} on {day}':
                    yield ReviewTarget(f'Edit {task["label"]} treatment on {day}', 'investments',
                                       (task['key'], day, entry['decision']))
    elif route == 'conflict' and profile:
        tids = {ref.canonical_id for ref in refs}
        for conflict in conflicts:
            if conflict.automatic_version is None and (not tids or conflict.target.ref.canonical_id in tids):
                yield ReviewTarget('Review conflicting source versions', 'source_answer', conflict.target)
    for event in corporate:
        if not refs.intersection(event['refs']):
            continue
        if event.get('rights') and event['review_candidate']:
            yield ReviewTarget(f'Review {event["ticker_label"]} rights issue', 'corporate', event['id'],
                               corporate_event=True, acknowledgement_only=(
                                   event.get('verified_mixed_expiry', False)
                                   or (event.get('lapse_evidence') or {}).get('mixed_subscription', False)
                                   or any(leg.role == 'warrant' for leg in event['rights'].legs)))
        elif event['route'] == 'merger':
            yield ReviewTarget(f'Review {event["ticker_label"]} merger', 'merger_edit', event['id'])
        elif event['route'] == 'spinoff':
            yield ReviewTarget(f'Review {event["ticker_label"]} distribution', 'distribution_edit', event['id'])
        elif event['route'] == 'removal':
            yield ReviewTarget(f'Review {event["ticker_label"]} removal', 'corporate', event['id'])
        elif event['id'] in partial_events:
            yield ReviewTarget(f'Review {event["ticker_label"]} corporate action', 'corporate',
                               event['id'], corporate_event=True)
    if route not in ('treatment', 'fund_basis', 'conflict', 'ftcr', 'caveat') and code not in _HISTORY:
        for ref in sorted(refs):
            source = data['sources'].get((int(ref.canonical_id), int(ref.version_id)), {})
            if source.get('kind') != 'cash':
                continue
            broker_type = source['attrs'].get('type')
            if broker_type == 'Withholding Tax':
                yield ReviewTarget('Review withholding source', 'income', ('withholding', ref, code))
            elif broker_type in DISTRIBUTION_TYPES:
                if route == 'fx' and method == 'ibkr_trade_date':
                    yield ReviewTarget('Review cash FX date', 'source_answer', SourceAnswer('fx', ref))
                elif code in ('income_classification', 'fund_payment_evidence') and ref.canonical_id not in restricted:
                    yield ReviewTarget('Review this payment', 'income', ('distributions', ref, code))
            elif broker_type in ('Broker Interest Received', 'Broker Interest Paid'):
                yield ReviewTarget('Review interest source', 'income', ('interest', ref, code))
            elif route == 'cash':
                yield ReviewTarget('Review cash movement', 'source_answer', SourceAnswer('cash', ref))
    if code == 'missing_acquisition_history' or route == 'calculation':
        yield ReviewTarget('Open Import for additional evidence', 'import')


def _save_ipo_confirmation(db, ref, reason, revision):
    tid, vid = int(ref.canonical_id), int(ref.version_id)
    row = db.execute('SELECT t.kind, v.attributes_json FROM source_versions v '
        'JOIN broker_transactions t ON t.id=v.transaction_id WHERE t.id=? AND v.id=?', (tid, vid)).fetchone()
    profile = load_share_confirmations(db)
    attrs = json.loads(row[1]) if row and row[0] == 'trade' else {}
    if profile is None or not is_ipo_purchase(attrs):
        raise ValueError('The displayed source is no longer eligible for IPO execution review.')
    reviews = dict(profile.ipo_execution_reviews)
    reviews[tid] = SourceReview(vid, decision_reference(reason))
    earliest = None
    ids = tuple(row[0] for row in db.execute('SELECT id FROM source_versions WHERE transaction_id=?', (tid,)))
    if (ids == (vid,) and tid not in profile.version_selections
            and (tid not in profile.ipo_execution_reviews or profile.ipo_execution_reviews[tid].version_id == vid)):
        earliest = ipo_confirmation_earliest(attrs)
    updated = replace(profile, ipo_execution_reviews=reviews)
    if earliest is None:
        save_share_confirmations(db, updated, expected_revision=revision)
        return None
    payload_sql = 'SELECT payload FROM share_confirmations WHERE id=1'
    before = json.loads(db.execute(payload_sql).fetchone()[0])
    old_reviews = before['fields'].pop('ipo_execution_reviews', pack({}))
    changes = db.total_changes
    with updating_share_confirmations(db, updated, expected_revision=revision):
        after = json.loads(db.execute(payload_sql).fetchone()[0])
        new_reviews = after['fields'].pop('ipo_execution_reviews', None)
        precise = (db.total_changes == changes + 1 and before == after
                   and old_reviews == pack(profile.ipo_execution_reviews) and new_reviews == pack(reviews))
        data_version = db.execute('PRAGMA main.data_version').fetchone()
    if precise:
        try:
            # Open a fresh read snapshot for the committed digest. data_version
            # detects another connection committing in the gap after our write.
            db.execute('BEGIN')
            committed = database_revision(db)
            if db.execute('PRAGMA main.data_version').fetchone() == data_version:
                return IpoConfirmationSave(revision, committed, earliest)
        except SQLiteError:
            pass  # A save succeeded. Normal invalidation covers failed proof.
        finally:
            db.rollback()
    return None


def save_source_answer(directory, evidence, target, year, reason='', confirmed=False, choice=''):
    reason = (reason or '').strip()
    if target.kind != 'version' and confirmed is not True:
        if target.kind == 'nil':
            raise ValueError('Confirm that the adjustment is zero before saving.')
        if target.kind == 'cash':
            raise ValueError('Confirm the treatment for the displayed cash movements before saving.')
        raise ValueError('Confirm the decision for this broker record before saving.')
    if not any(link.view == 'source_answer' and link.token == target
               for links in evidence.questions.values() for link in links):
        raise ValueError('Recalculate to re-establish the exact source and review question.')
    revision = evidence.revision.digest
    with application_connection(directory, writable=True) as db:
        if database_revision(db) != revision:
            raise StaleRevision('Saved records changed. Recalculate before reopening this question.')
        if target.kind == 'nil':
            save_reporting_fund_nil_adjustment(db, target.ref, target.day, reason, expected_revision=revision)
        elif target.kind == 'ipo':
            return _save_ipo_confirmation(db, target.ref, reason, revision)
        elif target.kind == 'version':
            tid = int(target.ref.canonical_id)
            versions = tuple(vid for transaction, vid in evidence.sources if transaction == tid)
            if type(choice) is not int or choice not in versions or len(versions) < 2:
                raise ValueError('Choose the version supported by your broker evidence.')
            if not reason:
                raise ValueError('Enter the broker evidence that confirms this version.')
            profile = load_share_confirmations(db)
            if profile is None:
                raise ValueError('Save investor information before recording a source version selection.')
            selections = dict(profile.version_selections)
            selections[tid] = VersionSelection(choice, tuple(sorted(versions)), reason)
            save_share_confirmations(db, replace(profile, version_selections=selections), expected_revision=revision,
                                     source_version_review=(tid, reason))
        elif target.kind == 'fx':
            save_cash_fx_date(db, year, (target.ref,), date.fromisoformat(choice), decision_reference(reason),
                              expected_revision=revision)
        elif target.kind == 'cash':
            save_payment_answers(db, year, target.refs, 'cash', choice, decision_reference(reason), expected_revision=revision)
