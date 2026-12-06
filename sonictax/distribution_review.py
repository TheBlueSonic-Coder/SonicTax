# Copyright (C) 2026 TheBlueSonic-Coder
# SPDX-License-Identifier: GPL-3.0-only

"""Shared input validation and exact decision construction for distribution forms."""
import json
import re
from contextlib import nullcontext
from dataclasses import dataclass, replace
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path

from application_store import application_connection
from cgt_db.application import investments
from cgt_db.repository import database_revision, StaleRevision
from cgt_matching.application_confirmations import (load_share_confirmations, save_share_confirmations,
                                                    verified_statement_frontier)
from cgt_matching.application_request import effective_share_confirmations
from cgt_matching.database import _timestamp_day
from cgt_matching.engine import _number
from cgt_matching.hmrc_monthly import load_month
from cgt_matching.models import PoolKey, SourceRef
from cgt_matching.preparation import (InPeriodCostTransfer, TaxableShareDistribution, spin_off_cost_split,
                                      taxable_distribution_value)
from corporate_action_history import fact_refs
from holdings_actions import HoldingsRevision


UNSURE = 'Other treatment / unsure'
CARRYOVER = 'Split original share cost'
FOREIGN = 'Taxable foreign dividend paid in shares'
UK = 'Taxable UK dividend paid in shares'
NOTE_MARKER = ' | Investor supporting-source note: '
DECISION_REFERENCE = 'Investor-confirmed spin-off decision: '
CARRYOVER_CONFIRMATION = (
    'I have checked the evidence and confirm this spin-off qualifies for a UK cost split '
    'and that the valuation date and both market values are supported.')


def taxable_confirmation(uk):
    return ('I have checked the evidence and confirm this is a taxable {} dividend paid in shares, '
            'and that the market value is supported for the distribution date.'
            .format('UK' if uk else 'foreign'))


def supporting_note(reference):
    if reference.startswith(DECISION_REFERENCE):
        encoded = reference.partition(NOTE_MARKER)[2]
        if not encoded:
            return ''
        try:
            note = json.loads(encoded)
            if isinstance(note, str):
                return note
        except ValueError:
            pass
    return reference


def supporting_reference(description, note):
    return description + (NOTE_MARKER + json.dumps(note, ensure_ascii=True) if note else '')


@dataclass(frozen=True)
class DistributionSource:
    ref: SourceRef
    attributes: dict
    day: date
    parent_conid: str
    parent_symbols: tuple
    parent_label: str
    parent_countries: frozenset
    parent_key: PoolKey
    child_key: PoolKey

    @property
    def broker_currency(self):
        currency = self.attributes.get('currency')
        return currency if isinstance(currency, str) and re.fullmatch('[A-Z]{3}', currency) else ''

    @property
    def entitlement(self):
        ratios = {tuple(map(int, ratio)) for ratio in re.findall(r'\bSPINOFF\s+(\d+)\s+FOR\s+(\d+)\b',
                  self.attributes.get('description', '').upper())}
        if len(ratios) == 1:
            (ratio,) = ratios
            if min(ratio) > 0:
                return ratio


@dataclass(frozen=True)
class DistributionChoices:
    treatment: str | None = None
    day: str = ''
    currency: str = ''
    market_value: str = ''
    parent_value: str = ''
    child_value: str = ''
    friday: bool = False
    confirmed: bool = False
    note: str = ''
    valuation_note: str = ''
    withdraw: bool = False


def identify_distribution(ref, attributes, selected, items, profile):
    parents = {item['security_key']: item for item in items
               if item['asset_category'] == 'STK' and item['security_key']
               and not item.get('identity_conflict') and len(item['isins']) == 1
               and item['isins'][0] in attributes.get('description', '')
               and json.loads(item['security_key'])[-1] != attributes['conid']}
    if len(parents) != 1:
        raise ValueError('Import consistent parent security evidence identified by the spin-off description before reviewing allocation.')
    key, parent = next(iter(parents.items()))
    conid = json.loads(key)[-1]
    broker_symbol = re.match(r'^\s*([A-Za-z0-9._-]+)\s*\(' + re.escape(parent['isins'][0]) + r'\)',
                             attributes.get('description', ''))
    symbols = tuple(parent['symbols'])
    parent_label = broker_symbol.group(1) if broker_symbol else ', '.join(filter(None, symbols))
    countries = frozenset(row['issuerCountryCode'] for _, raw, _ in selected.values()
                          if (row := json.loads(raw)).get('assetCategory') == 'STK'
                          and row.get('conid') == conid and row.get('issuerCountryCode'))

    def pool(security):
        return PoolKey(profile.owner_id, profile.capacity,
                       *profile.pool_mappings.get(security, ('IBKR:conid:' + security, 'ordinary')))

    return DistributionSource(ref, attributes, _timestamp_day(attributes['dateTime'], 'spin-off'),
                              conid, symbols, parent_label, countries, pool(conid), pool(attributes['conid']))


def read_choices(source, saved):
    if isinstance(saved, TaxableShareDistribution):
        uk = saved.uk_dividend_confirmed
        return DistributionChoices(UK if uk else FOREIGN, saved.effective_date.isoformat(),
            saved.source_currency, str(saved.value_per_share),
            friday=saved.daily_fx_reference_date == saved.effective_date - timedelta(days=1),
            confirmed=saved.reviewed is True and (source.parent_countries != {'GB'} or uk),
            note=supporting_note(saved.provenance))
    if isinstance(saved, InPeriodCostTransfer):
        return DistributionChoices(CARRYOVER, saved.valuation_date.isoformat() if saved.valuation_date else '',
            saved.valuation_currency, parent_value=str(saved.parent_value) if saved.parent_value is not None else '',
            child_value=str(saved.child_value) if saved.child_value is not None else '', confirmed=saved.reviewed is True,
            note=supporting_note(saved.treatment_reference), valuation_note=supporting_note(saved.valuation_reference))
    return DistributionChoices(currency=source.broker_currency)


def _positive(text):
    try:
        value = Decimal(text)
    except InvalidOperation:
        raise ValueError('Enter a positive market value as a decimal number.') from None
    _number(value, positive=True)
    return value


def build_distribution(source, choices, prior=None):
    """Apply the existing form checks and preserve legacy references on equal inputs."""
    return _build_distribution(source, choices, prior)


def _build_distribution(source, choices, prior=None, *, preview=False):
    if choices.treatment not in (CARRYOVER, FOREIGN, UK):
        raise ValueError('Select a supported treatment before saving.')
    if not preview and choices.confirmed is not True:
        raise ValueError('Confirm the selected treatment and market valuation.')
    try:
        value_day = date.fromisoformat(choices.day)
    except ValueError:
        raise ValueError('Supply the valuation date.') from None
    currency = choices.currency
    if not re.fullmatch('[A-Z]{3}', currency):
        raise ValueError('Supply a three-letter valuation currency.')

    prefix = 'Draft spin-off preview: ' if preview else DECISION_REFERENCE
    ending = '.' if preview else '; confirmed by investor.'
    a, ref = source.attributes, source.ref
    identity = (f"action {a.get('actionID', '')}; source {ref.canonical_id}:{ref.version_id}; "
                f"parent {source.parent_conid}; child {a['conid']}; ")
    if choices.treatment == CARRYOVER:
        parent_value, child_value = _positive(choices.parent_value), _positive(choices.child_value)
        ratio = source.entitlement
        if ratio is None:
            raise ValueError('Broker entitlement ratio is missing or ambiguous.')
        numerator, denominator = ratio
        description = (f'{prefix}split original share cost (cost carryover); '
            f"{identity}action date {source.day}; valuation date {value_day}; received {a['quantity']} shares; "
            f'entitlement {numerator} for {denominator}; parent price {parent_value} {currency}; '
            f'child price {child_value} {currency}{ending}')
        treatment_ref = supporting_reference(description, choices.note)
        valuation_ref = supporting_reference(description, choices.valuation_note)
        if isinstance(prior, InPeriodCostTransfer):
            same_values = (value_day, currency, parent_value, child_value) == (
                prior.valuation_date, prior.valuation_currency, prior.parent_value, prior.child_value)
            treatment_ref = _keep_reference(prior.treatment_reference, treatment_ref, choices.note, same_values)
            valuation_ref = _keep_reference(prior.valuation_reference, valuation_ref, choices.valuation_note, same_values)
        fact = InPeriodCostTransfer(source.parent_key, source.child_key, source.day, Decimal(a['quantity']), None,
            (ref,), description, False, value_day, parent_value, child_value, currency,
            treatment_ref, valuation_ref, True, numerator, denominator)
        if isinstance(prior, InPeriodCostTransfer) and prior.provenance.strip() and replace(fact, provenance=prior.provenance) == prior:
            return prior
        return fact

    uk = choices.treatment == UK
    if len(source.parent_countries) > 1:
        raise ValueError('Contradictory distributing-company evidence requires review.')
    if uk and source.parent_countries != {'GB'}:
        raise ValueError('UK dividend treatment requires consistent UK distributing-company evidence.')
    if not uk and source.parent_countries == {'GB'}:
        raise ValueError('The distributing company is UK-based. Review the UK dividend treatment instead of confirming a foreign dividend.')
    if choices.friday and value_day.weekday() != 5:
        raise ValueError('The Friday rate exception applies only to an evidenced Saturday distribution.')
    fx_day = value_day - timedelta(days=1) if choices.friday else value_day
    amount = _positive(choices.market_value)
    kind = 'UK' if uk else 'foreign'
    description = (f'{prefix}taxable {kind} dividend paid in shares; '
        f"{identity}broker date {source.day}; distribution/valuation date {value_day}; received {a['quantity']} shares; "
        f'market value per child share {amount} {currency}; FX reference date {fx_day}{ending}')
    treatment_ref = date_ref = description
    if isinstance(prior, TaxableShareDistribution):
        if (prior.effective_date, prior.valuation_date, prior.source_currency, prior.value_per_share,
                prior.daily_fx_reference_date, prior.uk_dividend_confirmed) == (value_day, value_day, currency, amount, fx_day, uk):
            treatment_ref = prior.treatment_reference if prior.treatment_reference.strip() else description
            date_ref = prior.date_reference if prior.date_reference.strip() else description
    fact = TaxableShareDistribution(ref, value_day, value_day, currency, amount, fx_day,
        supporting_reference(description, choices.note), True, source.parent_conid,
        treatment_ref, date_ref, source.parent_key.owner_id, source.parent_key.capacity, uk)
    if (isinstance(prior, TaxableShareDistribution) and prior.provenance.strip()
            and choices.note == supporting_note(prior.provenance) and replace(fact, provenance=prior.provenance) == prior):
        return prior
    return fact


def _keep_reference(prior, updated, note, same_values):
    if prior.strip() and (same_values or not prior.startswith(DECISION_REFERENCE)) and note == supporting_note(prior):
        return prior
    return updated


@dataclass(frozen=True)
class DistributionDecision:
    source: DistributionSource
    revision: HoldingsRevision
    saved: InPeriodCostTransfer | TaxableShareDistribution | None
    choices: DistributionChoices
    problem: str = ''

    @property
    def editable(self):
        return not self.problem


@dataclass(frozen=True)
class DistributionSaveOutcome:
    status: str
    message: str
    years: tuple = ()


@dataclass(frozen=True)
class DistributionPreview:
    child_cost: Decimal
    parent_cost: Decimal | None = None


def _tax_year(day):
    return day.year - int(day < date(day.year, 4, 6))


def _check_revision(directory, digest, revision):
    if str(Path(directory).resolve()) != revision.store or digest != revision.digest:
        raise StaleRevision('The selected distribution records changed.')


def load_distribution_decision(directory, event, revision):
    with application_connection(directory) as db:
        _check_revision(directory, database_revision(db), revision)
        profile = load_share_confirmations(db)
        if profile is None:
            raise ValueError('Save investor scope before reviewing a distribution.')
        from cgt_matching.source_resolution import application_versions
        selected, _ = application_versions(db, profile)
        received = [(ref, attributes) for ref, attributes in event['legs'] if Decimal(attributes.get('quantity') or '0') > 0]
        if len(received) != 1:
            raise ValueError('The editor requires one identifiable child receipt.')
        ref, attributes = received[0]
        selected_row = selected.get(int(ref.canonical_id))
        if selected_row is None or str(selected_row[0]) != ref.version_id:
            raise StaleRevision('The selected distribution source changed.')
        source = identify_distribution(ref, attributes, selected, investments(db), profile)
        linked = db.execute(
            "SELECT id FROM broker_transactions WHERE kind IN ('corporate_action', 'cash')").fetchall()
        others = [json.loads(selected[tid][1]) for (tid,) in linked if tid in selected and tid != int(ref.canonical_id)]

    existing = [fact for fact in event['facts'] if fact_refs(fact) & {ref}]
    supported = [fact for fact in existing if type(fact) in (InPeriodCostTransfer, TaxableShareDistribution)]
    saved = supported[0] if len(supported) == 1 else None
    problem = ''
    if event['stale_review'] or (existing and (len(existing) != 1 or saved is None)):
        problem = 'Existing decisions require separate reconciliation before editing.'
    elif saved and (saved not in profile.corporate_action_reviews or _tax_year(saved.effective_date) in profile.reviewed_requests):
        problem = 'This distribution is held in closed reviewed inputs.'
    elif attributes.get('accountId') not in profile.taxable_accounts:
        problem = 'This distribution is outside the saved taxable account scope.'
    elif (not attributes.get('actionID') or len(event['legs']) != 1
            or any(Decimal(attributes.get(field) or '0') != 0 for field in ('amount', 'value', 'proceeds'))
            or any((row.get('accountId'), row.get('actionID')) == (attributes.get('accountId'), attributes['actionID']) for row in others)):
        problem = 'Additional action legs or cash consideration require separate reconciliation.'
    return DistributionDecision(source, revision, saved, read_choices(source, saved), problem)


def _check_valuation_coverage(db, profile, fact):
    if fact.valuation_date > verified_statement_frontier(db, profile):
        raise ValueError('The qualifying valuation date falls beyond verified statement coverage.')


def preview_distribution(directory, model, choices, fx_method, *, preparation=None):
    """Value a draft using the same numerical inputs as save, with no store writes."""
    if not model.editable:
        raise ValueError(model.problem)
    # The valuation function consumes the same data shape as a saved decision.
    # The draft is local to this read and its provenance identifies it as a preview.
    fact = _build_distribution(model.source, replace(choices, note='', valuation_note=''), preview=True)
    with application_connection(directory) as db:
        evidence = preparation.prepared_read(db) if preparation is not None else nullcontext(database_revision(db))
        with evidence as digest:
            _check_revision(directory, digest, model.revision)
            profile = load_share_confirmations(db)
            if profile is None:
                raise StaleRevision('Investor scope changed.')
            if isinstance(fact, InPeriodCostTransfer):
                _check_valuation_coverage(db, profile, fact)
                # Use the broker's entitlement as weights in a £100 illustration.
                parent, child = spin_off_cost_split(Decimal(100), Decimal(fact.ratio_old), fact.parent_value,
                                                    Decimal(fact.ratio_new), fact.child_value)
                return DistributionPreview(child, parent)
            monthly = profile.monthly_fx_rates
            if fx_method == 'hmrc_monthly' and fact.source_currency != 'GBP':
                month = fact.effective_date.strftime('%Y-%m')
                if (fact.source_currency, month) not in monthly:
                    cached, _ = load_month(month, allow_download=False)
                    monthly = {**cached, **monthly}
            effective = effective_share_confirmations(db, profile)
            valued = taxable_distribution_value(db, fact, fx_method, monthly,
                                                effective.version_selections, profile.owner_id, profile.capacity)
            return DistributionPreview(valued['gbp'])


def submit_distribution_decision(directory, model, choices):
    if not model.editable:
        return DistributionSaveOutcome('invalid', model.problem)
    source, prior = model.source, model.saved
    try:
        with application_connection(directory) as db:
            _check_revision(directory, database_revision(db), model.revision)
            profile = load_share_confirmations(db)
        if profile is None:
            raise StaleRevision('Investor scope changed.')
        if choices.treatment == UNSURE and choices.withdraw is True and prior is not None:
            fact = None
        elif prior is not None and model.choices.confirmed and choices == model.choices:
            return DistributionSaveOutcome('unchanged', 'Decision unchanged.')
        else:
            fact = build_distribution(source, choices, prior)
            if isinstance(fact, InPeriodCostTransfer):
                with application_connection(directory) as db:
                    _check_valuation_coverage(db, profile, fact)
            if prior is not None and fact == prior:
                return DistributionSaveOutcome('unchanged', 'Decision unchanged.')
        years = tuple(sorted({_tax_year(item.effective_date) for item in (prior, fact) if item is not None}))
        if any(year in profile.reviewed_requests for year in years):
            raise ValueError('This year has closed reviewed inputs. Reconcile those inputs before editing.')
        facts = tuple(item for item in profile.corporate_action_reviews if item != prior)
        if fact is not None:
            facts += (fact,)
        with application_connection(directory, writable=True) as db:
            save_share_confirmations(db, replace(profile, corporate_action_reviews=facts),
                                     expected_revision=model.revision.digest)
        message = 'Share distribution decision saved.' if fact else 'Previous decision withdrawn. The share distribution needs review.'
        return DistributionSaveOutcome('saved', message, years)
    except StaleRevision:
        return DistributionSaveOutcome('stale', 'Saved records changed. Reload the latest decision before saving.')
    except ValueError as error:
        return DistributionSaveOutcome('invalid', str(error))
