# Copyright (C) 2026 TheBlueSonic-Coder
# SPDX-License-Identifier: GPL-3.0-only

"""The existing investor facts and IBKR evidence used by setup forms."""
from contextlib import nullcontext
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path

from application_store import application_connection
from application_export import checked_personal_write, save_tax_basis, write_tax_basis
from cgt_db.investor_policies import legacy_etf_opt_outs, load_policy_settings, save_automatic_fund_treatments
from cgt_db.repository import StaleRevision, database_revision, transaction
from cgt_matching.application_confirmations import (
    load_share_confirmations, save_empty_statement_gaps,
    unconfirmed_statement_gaps, updating_share_confirmations, verified_statement_frontier,
)
from cgt_matching.application_options import (
    OptionConfirmations, load_option_confirmations, write_option_confirmations,
)
from cgt_matching.application_request import ShareConfirmations
from cgt_matching.transfer_history import (_day, _scope, confirm_same_owner, isa_withdrawal_candidate,
                                           save_isa_withdrawal, save_transfer_costs)
from holdings_actions import HoldingsRevision, _parse_cost, outstanding_transfers
from results_review import ReviewEvidence, import_conflict_evidence
from review_notes import decision_reference
from personal_tax_inputs import personal_path, write_personal_bytes
from application_presenter import confirm_starting_holdings, overview, save_starting_holding


@dataclass(frozen=True)
class InvestorSetup:
    revision: HoldingsRevision
    data: dict
    profile: ShareConfirmations | None
    options: OptionConfirmations | None
    conflicts: ReviewEvidence | None = None
    coverage_through: date | None = None


@dataclass(frozen=True)
class ApplicationSettings:
    revision: HoldingsRevision
    profile_saved: bool
    etf_opt_outs: tuple
    treaty_settings: dict


def load_settings(directory):
    store = str(Path(directory).resolve())
    with application_connection(store) as db:
        settings = load_policy_settings(db)
        return ApplicationSettings(HoldingsRevision(store, database_revision(db)),
                                   load_share_confirmations(db) is not None,
                                   legacy_etf_opt_outs(settings),
                                   {key: settings.get(key, []) for key in ('treaty_context', 'treaty_overrides')})


def save_fund_assumptions(directory, model, sales, payments):
    if str(Path(directory).resolve()) != model.revision.store:
        raise StaleRevision('Reopen Settings in the current investor store.')
    if not model.profile_saved:
        raise ValueError('Save investor information before configuring fund treatments.')
    with application_connection(directory, writable=True) as db:
        save_automatic_fund_treatments(db, sales, payments, expected_revision=model.revision.digest)


def load_setup(directory, *, include_conflicts=False):
    store = str(Path(directory).resolve())
    with application_connection(store) as db:
        revision = HoldingsRevision(store, database_revision(db))
        profile = load_share_confirmations(db)
        data = overview(db)
        coverage = verified_statement_frontier(db, profile, periods=data['periods']) if profile else None
        return InvestorSetup(revision, data, profile, load_option_confirmations(db),
                             import_conflict_evidence(db, revision, profile) if include_conflicts else None,
                             coverage if profile and coverage >= profile.history_start else None)


def load_gaps(directory, model, year):
    if not model.profile:
        return {}
    with application_connection(directory) as db:
        if database_revision(db) != model.revision.digest:
            raise StaleRevision('Saved records changed. Reopen the editor.')
        return unconfirmed_statement_gaps(db, model.profile, year, model.data['periods'])


def starting_holdings_answer(profile):
    if profile is None:
        return 'unconfirmed'
    if profile.opening_positions:
        return 'held'
    return profile.starting_holdings_answer or ('none' if profile.zero_holdings_confirmed else 'unconfirmed')


def opening_holdings_confirmed(profile):
    if not profile or not profile.opening_positions:
        return bool(profile and profile.zero_holdings_confirmed and not profile.opening_positions_complete_confirmed)
    return (not profile.zero_holdings_confirmed and profile.opening_positions_complete_confirmed
            and all(row.quantity is not None and row.cost is not None for row in profile.opening_positions))


def _updated_profile(model, values):
    profile = model.profile
    accounts = tuple(values['taxable_accounts'])
    if set(accounts) - set(model.data['accounts']):
        raise ValueError('Select accounts from the imported statements.')
    try:
        start = date.fromisoformat(values['history_start'])
    except ValueError:
        raise ValueError('Enter your investment history start date in YYYY-MM-DD format.') from None
    values.update(taxable_accounts=accounts, history_start=start,
                  zero_holdings_confirmed=values['starting_holdings_answer'] == 'none')
    if profile:
        if profile.opening_positions and (values['starting_holdings_answer'] != 'held' or
                start != profile.history_start):
            raise ValueError('Remove the saved opening holdings before changing their date or starting answer.')
        if values['starting_holdings_answer'] == starting_holdings_answer(profile):
            values.update(starting_holdings_answer=profile.starting_holdings_answer,
                          zero_holdings_confirmed=profile.zero_holdings_confirmed)
        return replace(profile, **values)
    return ShareConfirmations(complete_through=start, **values)


def _updated_options(previous, profile, history_start, zero):
    if history_start is None or not profile or not profile.taxable_accounts:
        return previous
    if previous is None and not history_start and not zero:
        return None
    try:
        day = date.fromisoformat(history_start) if history_start else profile.history_start
    except ValueError:
        raise ValueError('Enter the option history start date in YYYY-MM-DD format.') from None
    if (previous and not zero and day == previous.history_start and previous.zero_positions_confirmed
            and set(previous.zero_position_accounts) != set(profile.taxable_accounts)):
        # An account-scope edit alone leaves the saved confirmation bound to its original accounts.
        return previous
    values = dict(history_start=day, zero_positions_confirmed=zero,
                  zero_position_accounts=profile.taxable_accounts if zero else ())
    return replace(previous, **values) if previous else OptionConfirmations(**values)


def save_investor_information(directory, model, annual, basis, *, history_confirmed=False,
                              option_history_start=None, option_zero=False, **values):
    """Save investor facts together and retain the selected year's separate tax basis."""
    if Path(directory).resolve() != Path(model.revision.store):
        raise StaleRevision('Reopen Investor Information in the current store before saving.')
    if values and model.profile is None and history_confirmed is not True:
        raise ValueError('Check and confirm your investment history start date before saving.')
    changed_basis = annual is not None and basis is not None and basis != annual.value
    updated = _updated_profile(model, values) if values else model.profile
    options = _updated_options(model.options, updated, option_history_start, option_zero)
    changed_profile = updated != model.profile
    changed_options = options != model.options
    if not (changed_profile or changed_options):
        if changed_basis:
            save_tax_basis(directory, annual, basis)
        return False

    year_write = checked_personal_write(directory, annual.year, annual.raw, annual.error) if changed_basis else nullcontext()
    with year_write, application_connection(directory, writable=True) as db:
        if changed_profile:
            # Preserve the legacy coverage field. Calculation derives coverage from verified evidence.
            updated = replace(updated, complete_through=max(updated.history_start,
                verified_statement_frontier(db, updated, periods=model.data['periods'])))
            update = updating_share_confirmations(db, updated, expected_revision=model.revision.digest)
        else:
            update = transaction(db, expected_revision=model.revision.digest)
        wrote_basis = False
        try:
            with update:
                if changed_options:
                    write_option_confirmations(db, options)
                if changed_basis:
                    write_tax_basis(directory, annual, basis)
                    wrote_basis = True
        except BaseException:
            if wrote_basis:
                path = personal_path(directory, annual.year)
                if annual.raw is None:
                    path.unlink()
                else:
                    write_personal_bytes(path, annual.raw)
            raise
    return True


def save_gaps(directory, model, year, reason, confirmed):
    if confirmed is not True:
        raise ValueError('Confirm there is no omitted activity in the displayed intervals.')
    with application_connection(directory, writable=True) as db:
        save_empty_statement_gaps(db, year, model.data['periods'], decision_reference(reason.strip()),
                                 expected_revision=model.revision.digest)


def save_opening(directory, model, key, quantity, cost, reason, confirmed, *, remove=False):
    profile = model.profile
    save_starting_holding(directory, key, quantity, cost, decision_reference(reason), confirmed,
                          (profile.history_start, profile.owner_id, profile.capacity), remove,
                          expected_revision=model.revision.digest)


def save_opening_set(directory, model, confirmed):
    confirm_starting_holdings(directory, confirmed, model.profile.opening_positions,
                             expected_revision=model.revision.digest)


def save_batch(directory, inventory, values):
    amounts = {token: _parse_cost(text) for token, text in values.items() if text.strip()}
    if not amounts:
        raise ValueError('Enter a reviewed cost for at least one transferred holding.')
    with application_connection(directory, writable=True) as db:
        if database_revision(db) != inventory.revision.digest:
            raise StaleRevision('Saved records changed. Reopen the transferred costs before saving.')
        save_transfer_costs(db, amounts, _scope(inventory.profile),
                            expected_revision=inventory.revision.digest)


def save_transfer_ownership(directory, inventory, tokens, reason, confirmed):
    with application_connection(directory, writable=True) as db:
        confirm_same_owner(db, tokens, decision_reference(reason.strip()), confirmed, _scope(inventory.profile),
                           expected_revision=inventory.revision.digest)


def isa_transfer_reviews(inventory):
    _, _, other = outstanding_transfers(inventory)
    return tuple(row for row, reason in other
                 if reason.startswith(('Unmatched or ambiguous internal transfer', 'Correct saved ISA withdrawal review'))
                 and isa_withdrawal_candidate(inventory.profile, row))


def save_isa_transfer(directory, inventory, token, value, evidence, confirmed):
    row = next((row for row in isa_transfer_reviews(inventory) if row.token == token), None)
    if row is None or Path(directory).resolve() != Path(inventory.revision.store):
        raise StaleRevision('Reopen the transfer review for the current investor store.')
    try:
        amount = Decimal(value.strip())
    except InvalidOperation:
        raise ValueError('Enter the reviewed total market value in GBP at the withdrawal date.') from None
    with application_connection(directory, writable=True) as db:
        save_isa_withdrawal(db, row.token, Decimal(row.attributes['quantity']), _day(row), amount,
                            evidence.strip(), confirmed, _scope(inventory.profile),
                            expected_revision=inventory.revision.digest)
