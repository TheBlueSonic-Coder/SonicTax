# Copyright (C) 2026 TheBlueSonic-Coder
# SPDX-License-Identifier: GPL-3.0-only

"""Save investor-supplied facts against the current rights lifecycle."""
from dataclasses import replace
from datetime import date
from decimal import Decimal, InvalidOperation

from application_store import application_connection
from review_notes import decision_reference
from cgt_db.repository import StaleRevision, database_revision
from cgt_matching.application_confirmations import load_share_confirmations, save_share_confirmations
from cgt_matching.rights_lifecycle import rights_lifecycles


def save_terms(directory, revision, event_id, values):
    with application_connection(directory, writable=True) as db:
        if database_revision(db) != revision.digest:
            raise StaleRevision('Saved records changed. Reopen the rights issue before saving.')
        profile = load_share_confirmations(db)
        if profile is None:
            raise ValueError('Confirm the investor account and history first.')
        from cgt_matching.source_resolution import application_versions
        selected, _ = application_versions(db, profile)
        kinds = dict(db.execute('SELECT id,kind FROM broker_transactions'))
        event = next((item for item in rights_lifecycles(selected, kinds) if item.id == event_id), None)
        if event is None:
            raise StaleRevision('The selected rights evidence changed.')
        try:
            valued = Decimal(values['valuation']) if values['valuation'] else None
            terms = dict(refs=tuple(sorted(event.refs)), ordinary=values['ordinary'],
                         part_disposal=values['part_disposal'], valuation=valued,
                         ratio=(int(values['new'] or '0'), int(values['old'] or '0')),
                         evidence=decision_reference(values['evidence'].strip()), **{
                             key: date.fromisoformat(values[key]) if values[key] else None
                             for key in ('effective', 'expiry', 'valuation_date')})
        except (InvalidOperation, ValueError) as error:
            raise ValueError('Enter calendar dates, a whole-number subscription ratio and an exact GBP valuation.') from error
        reviews = dict(profile.rights_terms)
        reviews[event.allocation.ref] = terms
        save_share_confirmations(db, replace(profile, rights_terms=reviews), expected_revision=revision.digest)
