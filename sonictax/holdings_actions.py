# Copyright (C) 2026 TheBlueSonic-Coder
# SPDX-License-Identifier: GPL-3.0-only

"""Holdings queries and single-transfer actions, independent of UI frameworks.

No navigation, widget state, calculations or refresh callbacks live here.
Persisted facts and their validation continue to use the existing domain APIs.
"""
from dataclasses import dataclass
from decimal import Context, Decimal, InvalidOperation, localcontext
from pathlib import Path

from application_store import application_connection
from cgt_db.repository import database_revision, StaleRevision
from cgt_matching.application_confirmations import load_share_confirmations
from cgt_matching.transfer_history import (review_status, transfer_cost_review,
    save_transfer_cost, _scope, _pool_cost)


@dataclass(frozen=True)
class HoldingsRevision:
    store: str
    digest: str


@dataclass(frozen=True)
class TransferEditor:
    token: tuple
    symbol: str
    date: str
    quantity: str
    cost_text: str
    scope: tuple
    revision: HoldingsRevision
    problem: str = ''


@dataclass(frozen=True)
class HoldingsInventory:
    pairs: tuple
    incoming: tuple
    problems: tuple
    profile: object
    revision: HoldingsRevision
    editors: tuple


@dataclass(frozen=True)
class TransferSaveOutcome:
    status: str
    message: str
    field_errors: tuple = ()


def reviewed_cost_text(prior):
    if prior is None:
        return ''
    with localcontext(Context(prec=200)):
        value = prior['cost'] if prior['kind'] == 'pool_cost' else sum(
            (lot[2] for lot in prior['lots']), Decimal(0))
    return str(value)


def load_holdings(directory):
    """Read inventory, saved facts and revision from one SQLite snapshot."""
    store = str(Path(directory).resolve())
    with application_connection(store) as db:
        # The existing read-only connection already holds a read transaction.
        profile = load_share_confirmations(db)
        revision = HoldingsRevision(store, database_revision(db))
        return holdings_inventory(db, revision, profile)


def holdings_inventory(db, revision, profile):
    pairs, incoming, problems = review_status(db, profile)
    pending = {r.token: reason for r, reason in problems}
    editors = tuple(TransferEditor(row.token,
        row.attributes.get('symbol', row.attributes['conid']),
        row.attributes['date'], row.attributes['quantity'],
        reviewed_cost_text(transfer_cost_review(profile, row.token)),
        _scope(profile), revision, pending.get(row.token, ''))
        for row in incoming if profile and row.identity[1] in profile.taxable_accounts)
    return HoldingsInventory(tuple(pairs), tuple(incoming), tuple(problems),
        profile, revision, editors)


def transfer_editor(inventory, token):
    model = next((m for m in inventory.editors if m.token == token), None)
    if model is None:
        raise StaleRevision('Incoming transfer source changed or account is outside the saved taxable scope')
    return model


def outstanding_transfers(inventory):
    """Return pending cost editors, recognised pairs and other records in scope."""
    accounts = set(inventory.profile.taxable_accounts)
    pending = {row.token for row, _ in inventory.problems}
    arrivals = {row.token for row in inventory.incoming}
    pairs = [pair for pair in inventory.pairs
             if any(row.identity[1] in accounts for row in pair)]
    paired = {row.token for pair in pairs for row in pair}
    other = {row.token: (row, reason) for row, reason in inventory.problems
             if row.identity[1] in accounts and row.token not in arrivals and row.token not in paired}
    return (tuple(editor for editor in inventory.editors if editor.token in pending),
            tuple(pair for pair in pairs if any(row.token in pending for row in pair)),
            tuple(other.values()))


def transfer_review_counts(inventory):
    return tuple(map(len, outstanding_transfers(inventory)))


def open_transfer_edit(directory, token):
    return transfer_editor(load_holdings(directory), token)


def _parse_cost(text):
    try:
        amount = Decimal(text.strip())
    except (InvalidOperation, AttributeError, ValueError):
        raise ValueError('Enter a GBP amount using digits and a decimal point, without commas or a pound sign') from None
    # Use the authoritative existing cost validator, including its precision limit.
    _pool_cost({'confirmed': True, 'cost': amount})
    return amount


def submit_transfer_cost(directory, token, expected_revision, expected_scope, cost_text):
    """Return a save outcome; only `saved` should invalidate a UI snapshot.

    Equal amounts return from a checked read snapshot without opening a writer.
    Changed amounts compare the same revision again inside BEGIN IMMEDIATE at
    the existing profile-save boundary. Competing requests cannot both commit
    from one displayed revision, including requests from different processes.
    """
    try:
        amount = _parse_cost(cost_text)
    except ValueError as error:
        return TransferSaveOutcome('invalid', str(error), (('cost', str(error)),))
    try:
        inventory = load_holdings(directory)
        if inventory.revision != expected_revision:
            raise StaleRevision('The saved records changed; reopen the transfer review before saving')
        model = transfer_editor(inventory, token)
        if model.scope != expected_scope:
            raise StaleRevision('Investor/account scope changed; reopen the transfer review')
        if not model.problem and model.cost_text and amount == Decimal(model.cost_text):
            return TransferSaveOutcome('unchanged', 'Cost unchanged; your saved information and results are retained.')
        with application_connection(directory, writable=True) as db:
            try:
                save_transfer_cost(db, token, amount, expected_scope,
                    expected_revision=expected_revision.digest)
            except ValueError:
                # A competing source/scope change can fail domain validation
                # before reaching the transaction's revision check.
                if database_revision(db) != expected_revision.digest:
                    raise StaleRevision('The saved records changed; reopen the transfer review before saving') from None
                raise
        return TransferSaveOutcome('saved', 'Transferred UK cost saved; transfer date and quantity retained.')
    except StaleRevision as error:
        return TransferSaveOutcome('stale', str(error))
    except ValueError as error:
        return TransferSaveOutcome('invalid', str(error))
    except Exception as error:
        return TransferSaveOutcome('failed', str(error))
