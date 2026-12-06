# Copyright (C) 2026 TheBlueSonic-Coder
# SPDX-License-Identifier: GPL-3.0-only

"""Funds & Income inventory, classification commands and result projections."""
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
import json
from pathlib import Path
import re

from application_store import application_connection
from cgt_db.application import classification_at, classification_default, investments, save_classification
from cgt_db.cash_ledger import DISTRIBUTION_TYPES
from cgt_db.eri import edition, period_rows
from cgt_db.investor_policies import load_policy_settings
from cgt_db.repository import StaleRevision, database_revision
from cgt_matching.application_confirmations import load_share_confirmations
from cgt_matching.application_income import load_income_reviews
from cgt_matching.models import SourceRef
from holdings_actions import HoldingsRevision
from application_presenter import TREATMENTS, current_decisions, source_records


INTEREST_TYPES = {'Broker Interest Received', 'Broker Interest Paid'}
TAX_TYPE = 'Withholding Tax'


@dataclass(frozen=True)
class FundsIncomeInventory:
    revision: HoldingsRevision
    year: int
    display_date: date
    investments: tuple
    settings: dict
    policies: tuple
    reviews: object
    review_bindings: dict
    nil_reviews: tuple
    sources: dict
    history_start: date | None
    hmrc_list: dict | None = None
    eri_periods: tuple = ()
    accepted_period_sales: tuple = ()
    treasury_bill_reviews: tuple = ()


def load_funds_income(directory, year, *, today=None):
    directory = Path(directory).resolve()
    start, end = date(year, 4, 6), date(year + 1, 4, 5)
    display_date = min(end, max(start, today or date.today()))

    def overlaps(row):
        return (row['effective_from'] <= end.isoformat()
                and (row['effective_to'] is None or row['effective_to'] >= start.isoformat()))

    with application_connection(directory) as db:
        revision = HoldingsRevision(str(directory), database_revision(db))
        settings = load_policy_settings(db)
        raw_sources = source_records(db)
        catalogue = tuple(item for item in investments(db) if item['asset_category'] != 'CASH'
                          and (item['security_key'] or any(raw_sources[ref]['kind'] != 'cash' or
                               raw_sources[ref]['attrs'].get('type') in DISTRIBUTION_TYPES + (TAX_TYPE,)
                               for ref in item['sources'])))
        rows = []
        for item in catalogue:
            key = item['security_key']
            decisions = current_decisions(db, key) if key else ()
            names = set()
            for ref in item['sources']:
                source = raw_sources[ref]
                attrs = source['attrs']
                name = attrs.get('securityName') or (attrs.get('description') if source['kind'] == 'trade' else '')
                if name and name.strip():
                    names.add(name.strip())
            rows.append(dict(item, treatment=classification_at(db, key, display_date, (item,)) if key else None,
                             default=classification_default(item, display_date),
                             decisions=decisions,
                             names=tuple(sorted(names)), token=key or item['sources'][0],
                             overrides=tuple(row for row in decisions if overlaps(row))))
        replaced = {p['supersedes'] for p in settings['income']}
        policies = tuple(p for p in settings['income'] if p['id'] not in replaced and overlaps(p))
        reviews, bindings = load_income_reviews(db, year)
        bill_reviews = list(reviews.treasury_bills)
        if any(row['asset_category'] == 'BILL' for row in rows):
            for (other_year,) in db.execute('SELECT tax_year_start FROM income_reviews '
                                            'WHERE tax_year_start != ? ORDER BY tax_year_start', (year,)):
                other_reviews, _ = load_income_reviews(db, other_year)
                bill_reviews.extend(other_reviews.treasury_bills)
        profile = load_share_confirmations(db)
        fund_list, fund_periods = edition(db), period_rows(db)
        nil_reviews = tuple((ref, day, reason) for (ref, day), reason in
                            (profile.reporting_fund_nil_adjustments.items() if profile else ())
                            if start <= day <= end)
        sources = {SourceRef(str(tid), str(vid)): row for (tid, vid), row in raw_sources.items()}
    rows.sort(key=lambda row: (row['symbols'], row['security_key'] or ''))
    return FundsIncomeInventory(revision, year, display_date, tuple(rows), settings, policies,
                                reviews, bindings, nil_reviews, sources, profile.history_start if profile else None,
                                fund_list, fund_periods, tuple(profile.eri_sale_periods) if profile else (),
                                tuple(bill_reviews))


def decision_treatment(row):
    return row['tax_treatment'], row['sa108_category'], row['offshore_fund_status']


def classification_choices(category, saved=None):
    if category == 'OPT':
        choices = {name: value for name, value in TREATMENTS.items()
                   if name == 'Standard options' or value[0] == 'unresolved'}
    elif category == 'STK':
        choices = {name: value for name, value in TREATMENTS.items() if name != 'Standard options'}
    else:
        choices = {}
    if choices and saved and decision_treatment(saved) not in choices.values():
        # Read and revise previously supported decision combinations losslessly.
        choices['Keep the saved treatment'] = decision_treatment(saved)
    return choices


@dataclass(frozen=True)
class ClassificationEdit:
    decision_id: int | None
    treatment: tuple | None
    start: str
    end: str
    note: str
    evidence: str

    @classmethod
    def from_saved(cls, row):
        return cls(row['id'], decision_treatment(row), row['effective_from'], row['effective_to'] or '',
                   row['provenance'], row['independent_evidence'])


@dataclass(frozen=True)
class ClassificationSave:
    status: str
    message: str


def submit_classification(directory, revision, key, edit):
    """Save through the existing API, using its transaction to guard the revision."""
    if str(Path(directory).resolve()) != revision.store:
        return ClassificationSave('stale', 'Reopen the investment in the current investor store.')
    try:
        with application_connection(directory) as db:
            if database_revision(db) != revision.digest:
                raise StaleRevision('Saved inputs changed. Reopen the investment before saving again.')
            item = next((row for row in investments(db) if row['security_key'] == key), None)
            if not key or item is None:
                raise ValueError('Choose an investment with an imported broker identity.')
            saved = next((row for row in current_decisions(db, key) if row['id'] == edit.decision_id), None)
            if edit.decision_id is not None and saved is None:
                raise StaleRevision('This decision has changed. Reopen the investment before saving again.')
            if edit.treatment not in classification_choices(item['asset_category'], saved).values():
                raise ValueError('Choose a supported UK investment tax treatment.')
            if saved and edit == ClassificationEdit.from_saved(saved):
                return ClassificationSave('unchanged', 'Classification unchanged. Current results are retained.')
        try:
            start = date.fromisoformat(edit.start)
            end = date.fromisoformat(edit.end) if edit.end else None
        except ValueError:
            raise ValueError('Enter effective dates in YYYY-MM-DD format.') from None
        with application_connection(directory, writable=True) as db:
            save_classification(db, key, start, end, *edit.treatment,
                                provenance=edit.note or 'Investor-selected investment treatment',
                                independent_evidence=edit.evidence, supersedes=edit.decision_id,
                                expected_revision=revision.digest)
    except StaleRevision as error:
        return ClassificationSave('stale', str(error))
    except ValueError as error:
        return ClassificationSave('invalid', str(error))
    return ClassificationSave('saved', 'Investment classification saved. Results are updating.')


CLASSIFICATION_REQUIREMENTS = {'investment_classification', 'share_classification', 'option_tax_treatment'}


def _source_tokens(inventory):
    return {SourceRef(str(tid), str(vid)): row['token'] for row in inventory.investments
            for tid, vid in row['sources']}


def classification_reviews(inventory, result, option_results=()):
    """Project existing classification and source-bound option requirements."""
    tokens = _source_tokens(inventory)
    known = {row['token'] for row in inventory.investments}
    option_tokens = {row['token'] for row in inventory.investments if row['asset_category'] == 'OPT'}
    classification, option_evidence = defaultdict(list), defaultdict(list)

    def add(requirements, *, options=False):
        for item in requirements:
            affected = {tokens[ref] for ref in item.source_refs if ref in tokens}
            if item.code in CLASSIFICATION_REQUIREMENTS:
                if item.code == 'investment_classification' and not item.source_refs:
                    # Legacy share preparation emits the broker conid in its message.
                    match = re.fullmatch(r'Confirm an effective investment treatment for (?:ISA withdrawal |incoming transfer )?conid (\S+)(?: on \d{4}-\d{2}-\d{2})?', item.message)
                    if match:
                        affected.add(json.dumps(['IBKR', 'STK', 'conid', match[1]], separators=(',', ':')))
                target = classification
            elif options and item.code.startswith('option_'):
                target = option_evidence
                affected.intersection_update(option_tokens)
            else:
                continue
            for token in affected.intersection(known):
                if item not in target[token]:
                    target[token].append(item)

    if result:
        add(result.shares.requirements + result.offshore_income_gains.requirements)
    for snapshot in option_results or ((result,) if result else ()):
        add(snapshot.written_options.requirements + snapshot.purchased_options.requirements, options=True)
    return classification, option_evidence


def classification_review_tokens(inventory, result):
    """Return the affected catalogue rows for the selected calculation."""
    return set(classification_reviews(inventory, result)[0])


def dated_option_treatments(inventory, results):
    """Use only the engine's accepted, dated classification evidence."""
    tokens = _source_tokens(inventory)
    uses = defaultdict(dict)
    for result in results:
        if not result.option_calculation:
            continue
        for use in result.option_calculation.decision_uses:
            token = tokens.get(use['source'])
            if token is not None and token == use['security_key']:
                uses[token][use['reporting_date'], use['source']] = use
    return {token: tuple(items[k] for k in sorted(items)) for token, items in uses.items()}


@dataclass
class CatalogueTreasuryBill:
    redemptions: list = field(default_factory=list)
    saved_reviews: list = field(default_factory=list)
    requirements: list = field(default_factory=list)


def catalogue_treasury_bills(inventory, results):
    """Project saved evidence and current DDS results onto exact catalogue identities."""
    bill_rows = tuple(row for row in inventory.investments if row['asset_category'] == 'BILL')
    source_tokens = {SourceRef(str(tid), str(vid)): row['token'] for row in bill_rows
                     for tid, vid in row['sources']}
    transfer_tokens = {ref: row['token'] for row in bill_rows for ref in row['transfer_tokens']}
    statuses = defaultdict(CatalogueTreasuryBill)

    def pair_token(pair):
        token = source_tokens.get(pair.purchase)
        return token if token == source_tokens.get(pair.redemption) else None

    calculated_reviews = set()
    for result in sorted(results, key=lambda item: item.tax_year_start):
        income = result.investment_income
        if income.result:
            for redemption in income.result.treasury_bill_redemptions:
                token = pair_token(redemption)
                if token is not None:
                    statuses[token].redemptions.append((result.tax_year_start, redemption))
                    if redemption.review is not None:
                        calculated_reviews.add(redemption.review)
        for issue in income.requirements:
            if issue.code != 'treasury_bill_dds':
                continue
            affected = {source_tokens[ref] for ref in issue.source_refs if ref in source_tokens}
            affected.update(transfer_tokens[ref] for ref in getattr(issue, 'transfer_tokens', ())
                            if ref in transfer_tokens)
            for token in affected:
                statuses[token].requirements.append((result.tax_year_start, issue))

    for review in sorted(inventory.treasury_bill_reviews, key=lambda item: item.maturity_date):
        token = pair_token(review)
        if token is not None and review not in calculated_reviews:
            day = review.maturity_date
            year = day.year - ((day.month, day.day) < (4, 6))
            statuses[token].saved_reviews.append((year, review))
    return statuses


def income_requirements(inventory, category):
    """Route the engine's actual requirements to the applicable display section."""
    income = category.result
    event_types = {e.source: e.broker_type for e in income.ledger.events} if income else {}
    sections = {name: [] for name in ('distribution', 'interest', 'withholding')}
    reporting = income.reporting_requirements if income else ()
    for item in dict.fromkeys(category.requirements + reporting):
        code = item.code
        if code.startswith('ftcr_') or code in ('income_ftcr_attribution', 'income_prior_period', 'capital_event_review'):
            continue
        types = {event_types.get(ref, inventory.sources.get(ref, {}).get('attrs', {}).get('type'))
                 for ref in item.source_refs}
        if code == 'treasury_bill_dds' or code.startswith('interest_') or (types & INTEREST_TYPES and not types.intersection(DISTRIBUTION_TYPES + (TAX_TYPE,))):
            section = 'interest'
        elif (code.startswith('withholding_') or code in ('income_prior_period_review',
              'income_correction_or_attribution', 'income_correction_review', 'income_action_identity')
              or TAX_TYPE in types and not types.intersection(DISTRIBUTION_TYPES)):
            section = 'withholding'
        else:
            section = 'distribution'
        sections[section].append(item)
    return sections


def fund_requirements(result):
    """One display row per existing requirement, preserving every source version."""
    items = {}
    for category in (result.shares, result.offshore_income_gains, result.investment_income):
        for item in category.requirements:
            if item.code in ('share_eri_basis', 'share_classification', 'investment_classification',
                             'fund_eri_conflict', 'fund_eri_period'):
                key = (item.code, item.message, item.account_id, frozenset(item.source_refs))
                items.setdefault(key, item)
    return tuple(items.values())
