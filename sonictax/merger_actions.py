# Copyright (C) 2026 TheBlueSonic-Coder
# SPDX-License-Identifier: GPL-3.0-only

"""Read and submit a merger decision through the existing share-review APIs."""
from dataclasses import dataclass, replace
from datetime import date
from fractions import Fraction
from pathlib import Path
import re

from application_store import application_connection
from cgt_db.repository import database_revision, StaleRevision
from cgt_matching.application_confirmations import load_share_confirmations, save_share_confirmations
from cgt_matching.database import DatabaseAdapterError
from cgt_matching.merger_reconciliation import MergerReconciliation, reconcile_merger
from cgt_matching.merger_review import save_merger_carryover
from cgt_matching.models import SourceRef
from cgt_matching.preparation import HistoricalCostTransfer
from holdings_actions import HoldingsRevision


NO_CASH = 'No cash received'
CASH = 'Cash received'
UNSURE = 'Not sure'
QUALIFYING = 'Qualifying share exchange — carry original cost'
OTHER_TREATMENT = 'Taxable disposal / other treatment'
FINAL_DELIVERY = 'I confirm the displayed shares were finally received and no cash or fractional settlement is missing'
STALE = 'Saved records changed. Reload the latest decision before saving.'


@dataclass(frozen=True)
class MergerChoices:
    cash: str = UNSURE
    treatment: str = UNSURE
    final: bool = False
    notes: str = ''
    numerator: str = ''
    denominator: str = ''
    withdraw: bool = False

    @property
    def qualifying(self):
        return self.cash == NO_CASH and self.treatment == QUALIFYING


@dataclass(frozen=True)
class MergerDecision:
    source: SourceRef
    tax_year: int
    revision: HoldingsRevision
    evidence: MergerReconciliation
    saved: HistoricalCostTransfer | None
    choices: MergerChoices
    editable: bool


@dataclass(frozen=True)
class MergerSaveOutcome:
    status: str
    message: str


def load_merger_decision(directory, event, revision):
    """Decode only decisions this merger review API actually recorded."""
    day = event['day']
    tax_year = day.year - int(day < date(day.year, 4, 6))
    with application_connection(directory) as db:
        if str(Path(directory).resolve()) != revision.store or database_revision(db) != revision.digest:
            raise StaleRevision(STALE)
        profile = load_share_confirmations(db)
        try:
            evidence = reconcile_merger(db, profile, event['target']) if profile else MergerReconciliation(
                'Needs evidence', ('Save investor scope before reviewing this exchange.',))
        except (ValueError, KeyError):
            evidence = MergerReconciliation('Needs evidence', ('Review the current broker evidence before editing this merger.',))
    refs = frozenset(ref for ref, _ in evidence.surrendered + evidence.received)
    event_refs = frozenset(event['refs'])
    saved = None
    ratio = evidence.ratio
    notes = ''
    if not event['stale_review']:
        for fact in event['facts']:
            if (type(fact) is HistoricalCostTransfer and fact.entire_parent_holding
                    and fact.child_cost_gbp is None and frozenset(fact.source_refs) == event_refs):
                provenance, _, optional = fact.provenance.partition('; evidence: ')
                match = re.fullmatch(
                    r'Investor confirmed qualifying UK share exchange and final delivered shares without cash; '
                    r'action .+; sources \d+:\d+ and \d+:\d+; ratio ([1-9]\d*) for ([1-9]\d*)', provenance)
                if match:
                    saved, ratio, notes = fact, tuple(map(int, match.groups())), optional
                    break
    numerator, denominator = (tuple(map(str, ratio)) if ratio else ('', ''))
    choices = MergerChoices(NO_CASH, QUALIFYING, True, notes, numerator, denominator) if saved else MergerChoices(
        numerator=numerator, denominator=denominator)
    editable = (profile is not None and tax_year not in profile.reviewed_requests
                and refs == event_refs and len(evidence.surrendered) == len(evidence.received) == 1
                and (not event['facts'] or saved is not None))
    return MergerDecision(event['target'], tax_year, revision, evidence, saved, choices, editable)


def submit_merger_decision(directory, model, choices):
    if not model.editable:
        return MergerSaveOutcome('invalid', 'The selected merger needs source review before editing.')
    if (choices.cash not in (NO_CASH, CASH, UNSURE)
            or choices.treatment not in (QUALIFYING, OTHER_TREATMENT, UNSURE)):
        return MergerSaveOutcome('invalid', 'Choose a cash answer and UK treatment from the options shown.')
    expected = model.revision
    try:
        with application_connection(directory) as db:
            if str(Path(directory).resolve()) != expected.store or database_revision(db) != expected.digest:
                raise StaleRevision(STALE)
        if choices.qualifying:
            try:
                numerator, denominator = int(choices.numerator), int(choices.denominator)
                if numerator <= 0 or denominator <= 0:
                    raise ValueError
            except ValueError:
                return MergerSaveOutcome('invalid', 'Enter a positive whole-number exchange ratio.')
            choices = replace(choices, notes=choices.notes.strip())
            if (model.saved and choices.final is True and choices.notes == model.choices.notes
                    and Fraction(numerator, denominator) == Fraction(int(model.choices.numerator), int(model.choices.denominator))):
                return MergerSaveOutcome('unchanged', 'Decision unchanged.')
            with application_connection(directory, writable=True) as db:
                save_merger_carryover(db, model.source, numerator, denominator, choices.notes, True, choices.final,
                                      expected_revision=expected.digest)
            return MergerSaveOutcome('saved', 'Merger decision saved.')
        if not (model.saved and choices.withdraw is True):
            return MergerSaveOutcome('invalid', 'Only a confirmed cash-free qualifying share exchange can be saved.')
        with application_connection(directory, writable=True) as db:
            profile = load_share_confirmations(db)
            if profile is None or model.saved not in profile.corporate_action_reviews:
                raise StaleRevision(STALE)
            save_share_confirmations(db, replace(profile, corporate_action_reviews=tuple(
                fact for fact in profile.corporate_action_reviews if fact != model.saved)),
                expected_revision=expected.digest)
        return MergerSaveOutcome('saved', 'Previous merger decision withdrawn. The exchange needs review.')
    except StaleRevision:
        return MergerSaveOutcome('stale', STALE)
    except DatabaseAdapterError:
        return MergerSaveOutcome('invalid', 'Check the current broker evidence before saving this merger.')
    except ValueError as error:
        return MergerSaveOutcome('invalid', str(error))
