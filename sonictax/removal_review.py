# Copyright (C) 2026 TheBlueSonic-Coder
# SPDX-License-Identifier: GPL-3.0-only

"""Read and submit exceptional capital-event decisions through the existing APIs."""
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path

from application_store import application_connection
from cgt_matching.preparation import CalculationSource
from cgt_db.repository import database_revision, StaleRevision
from cgt_db.security_transfers import transfers
from cgt_matching.application_confirmations import load_share_confirmations
from cgt_matching.capital_event_reviews import CapitalEventReview, save_capital_event
from cgt_matching.models import SourceRef
from cgt_matching.transfer_history import _scope, isa_review, transfer_cost_review
from holdings_actions import HoldingsRevision
from review_notes import decision_reference, editable_note


RIGHTS = 'administrative_removal'
DISSOLUTION = 'dissolution'
RIGHTS_CONFIRMATION = 'I confirm ownership rights and tax cost continued after the broker removal.'
DISSOLUTION_CONFIRMATION = 'I confirm the documented event ended all remaining rights and no earlier disposal or claim recognised this loss.'


def _year(day):
    return day.year - int(day < date(day.year, 4, 6))


@dataclass(frozen=True)
class RemovalChoices:
    evidence: str = ''
    confirmed: bool = False
    day: str = ''
    quantity: str = ''
    proceeds: str = ''


@dataclass(frozen=True)
class TransferEvidence:
    kind: str
    day: str
    quantity: str


@dataclass(frozen=True)
class RemovalDecision:
    source: SourceRef
    revision: HoldingsRevision
    day: date
    removed: Decimal
    scope: tuple
    rights: CapitalEventReview | None
    dissolution: CapitalEventReview | None
    transfers: tuple[TransferEvidence, ...]
    closed_years: frozenset
    problem: str = ''

    def saved(self, kind):
        return self.rights if kind == RIGHTS else self.dissolution

    def can_edit(self, kind):
        if self.problem or (kind == DISSOLUTION and not (self.rights and self.rights.confirmed is True)):
            return False
        prior = self.saved(kind)
        if kind == RIGHTS:
            return _year(self.day) not in self.closed_years
        return not prior or _year(prior.effective_date) not in self.closed_years

    def choices(self, kind):
        saved = self.saved(kind)
        if not saved:
            return RemovalChoices()
        return RemovalChoices(editable_note(saved.evidence), saved.confirmed, saved.effective_date.isoformat(),
                              str(saved.quantity), str(saved.proceeds_gbp))


@dataclass(frozen=True)
class RemovalSaveOutcome:
    status: str
    message: str
    years: tuple = ()


def _check_revision(directory, db, revision):
    if str(Path(directory).resolve()) != revision.store or database_revision(db) != revision.digest:
        raise StaleRevision('Saved records changed. Reload the latest decision before saving.')


def load_removal_decision(directory, event, revision, *, source=None):
    with application_connection(directory) as db, (source or CalculationSource()).prepared_read(db) as digest:
        if str(Path(directory).resolve()) != revision.store or digest != revision.digest:
            raise StaleRevision('Saved records changed. Reload the latest decision before saving.')
        profile = load_share_confirmations(db)
        if profile is None:
            raise ValueError('Save investor scope before reviewing this removal.')
        from cgt_matching.source_resolution import application_versions
        selected, _ = application_versions(db, profile)
        ref = event['target']
        row = selected.get(int(ref.canonical_id))
        if row is None or str(row[0]) != ref.version_id:
            raise StaleRevision('The selected broker removal changed.')
        attributes = dict(event['legs'])[ref]
        removed = Decimal(attributes.get('quantity') or '0').copy_negate()
        related_transfers = []
        for transfer in transfers(db):
            a = transfer.attributes
            if (a.get('conid') != attributes.get('conid') or a.get('direction') != 'IN'
                    or transfer.identity[1] not in profile.taxable_accounts):
                continue
            isa = isa_review(profile, transfer)
            ordinary = transfer_cost_review(profile, transfer.token)
            if isa and isa.get('confirmed') is True:
                related_transfers.append(TransferEvidence('Reviewed ISA withdrawal', a['date'], str(isa['quantity'])))
            elif ordinary:
                related_transfers.append(TransferEvidence('Reviewed ordinary transfer', a['date'], a['quantity']))

    facts = [f for f in event['facts'] if isinstance(f, CapitalEventReview) and f.source == ref]
    rights = [f for f in facts if f.kind == RIGHTS]
    dissolution = [f for f in facts if f.kind == DISSOLUTION]
    problem = ''
    if (len(event['legs']) != 1 or not attributes.get('conid') or removed <= 0
            or any(Decimal(attributes.get(field) or '0') != 0 for field in ('proceeds', 'amount', 'value'))):
        problem = 'This review requires an identified zero-cash securities removal.'
    elif attributes.get('accountId') not in profile.taxable_accounts:
        problem = 'This broker removal is outside the saved taxable account scope.'
    elif (event['stale_review'] or len(facts) != len(event['facts'])
            or len(rights) > 1 or len(dissolution) > 1
            or any(f not in profile.corporate_action_reviews for f in facts)):
        problem = 'The existing decisions need separate reconciliation before editing.'
    elif any((f.owner_id, f.capacity) != (profile.owner_id, profile.capacity) for f in facts):
        problem = 'The saved ownership scope needs review before editing.'
    return RemovalDecision(ref, revision, event['day'], removed, _scope(profile),
        next(iter(rights), None), next(iter(dissolution), None), tuple(related_transfers),
        frozenset(profile.reviewed_requests), problem)


def submit_removal_decision(directory, model, kind, choices):
    if kind not in (RIGHTS, DISSOLUTION) or not model.can_edit(kind):
        return RemovalSaveOutcome('invalid', model.problem or 'Review the continued ownership and applicable closed inputs first.')
    try:
        with application_connection(directory) as db:
            _check_revision(directory, db, model.revision)
        if kind == RIGHTS:
            day, quantity, proceeds = model.day, model.removed, Decimal(0)
        else:
            try:
                day = date.fromisoformat(choices.day)
                quantity, proceeds = Decimal(choices.quantity), Decimal(choices.proceeds)
            except (ValueError, InvalidOperation):
                return RemovalSaveOutcome('invalid', 'Enter the documented date, exact remaining quantity and proceeds. Enter 0 for confirmed zero proceeds.')
        if _year(day) in model.closed_years:
            return RemovalSaveOutcome('invalid', 'This event date falls in closed reviewed inputs.')
        prior = model.saved(kind)
        reference = decision_reference(choices.evidence)
        if prior and prior.confirmed is True and quantity.is_finite() and proceeds.is_finite() and (
                day, quantity, proceeds, reference, choices.confirmed) == (
                prior.effective_date, prior.quantity, prior.proceeds_gbp, prior.evidence, prior.confirmed):
            return RemovalSaveOutcome('unchanged', 'Decision unchanged.')
        with application_connection(directory, writable=True) as db:
            save_capital_event(db, model.source, kind, day, quantity, proceeds, reference, choices.confirmed,
                               model.scope, expected_revision=model.revision.digest)
        years = {_year(day)}
        if prior:
            years.add(_year(prior.effective_date))
        message = ('Continued ownership review saved.' if kind == RIGHTS else
                   'Documented dissolution saved. Results & Review checks the remaining holding and statement coverage.')
        return RemovalSaveOutcome('saved', message, tuple(sorted(years)))
    except StaleRevision as error:
        return RemovalSaveOutcome('stale', str(error))
    except ValueError as error:
        return RemovalSaveOutcome('invalid', str(error))
