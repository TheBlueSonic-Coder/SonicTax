# Copyright (C) 2026 TheBlueSonic-Coder
# SPDX-License-Identifier: GPL-3.0-only

"""Revision-checked Treasury bill review commands for the investor interface."""
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path

from application_store import application_connection
from cgt_db.repository import StaleRevision, database_revision
from cgt_matching.application_confirmations import load_share_confirmations
from cgt_matching.application_income import load_income_reviews, save_income_reviews
from cgt_matching.application_request import effective_share_confirmations
from cgt_matching.treasury_bills import TreasuryBillReview, prepare_treasury_bills, validate_review
from cgt_matching.treasury_catalogue import fiscal_data_source
from funds_income import ClassificationSave
from treasury_bill_evidence import local_treasury_auction


@dataclass(frozen=True)
class TreasuryBillEdit:
    candidate: object
    issue_date: str
    maturity_date: str
    price_per_100: str
    auction_source: str
    acquisition_date: str
    entitlement_evidence: str
    reviewed: bool


@dataclass
class TreasuryBillDraft:
    revision: object
    edit: TreasuryBillEdit
    message: str = ''
    stale: bool = False


def submit_treasury_bill(directory, draft, year):
    if str(Path(directory).resolve()) != draft.revision.store:
        return ClassificationSave('stale', 'Reopen the Treasury bill in the current investor store.')
    expected = draft.revision.digest
    edit = draft.edit
    displayed = edit.candidate
    try:
        review = TreasuryBillReview(displayed.purchase, displayed.redemption, displayed.cusip,
            date.fromisoformat(edit.issue_date), date.fromisoformat(edit.maturity_date),
            Decimal(edit.price_per_100.strip()), edit.auction_source.strip(),
            date.fromisoformat(edit.acquisition_date), edit.entitlement_evidence.strip(), edit.reviewed)
        validate_review(review, year)
        if fiscal_data_source(review.auction_source, review.cusip, review.issue_date):
            old = displayed.saved_review
            terms = (review.issue_date.isoformat(), review.maturity_date.isoformat(),
                     review.price_per_100, review.auction_source)
            saved_terms = ((old.issue_date.isoformat(), old.maturity_date.isoformat(),
                            old.price_per_100, old.auction_source) if old else ())
            if terms != saved_terms:
                auction, issue = local_treasury_auction(displayed)
                if issue or auction is None or terms != (auction.issue_date, auction.maturity_date,
                                                         Decimal(auction.price_per_100), auction.result_url):
                    raise ValueError('The proposed terms do not match the verified local Treasury Fiscal Data record.')
        if review.maturity_date != displayed.broker_report_date:
            raise ValueError('The contractual maturity must match the broker report date for this workflow.')
        if review.acquisition_date not in (displayed.trade_date, displayed.settlement_date):
            raise ValueError('Select the evidenced date from the available broker dates.')
        with application_connection(directory, writable=True) as db:
            if database_revision(db) != expected:
                raise StaleRevision('Saved inputs changed. Reopen the Treasury bill before saving.')
            profile = load_share_confirmations(db)
            if profile is None:
                raise ValueError('Confirm the investor and account scope before reviewing Treasury bills.')
            profile = effective_share_confirmations(db, profile)
            reviews, _ = load_income_reviews(db, year)
            _, candidates, _ = prepare_treasury_bills(db, profile, year, date(year + 1, 4, 5), reviews.treasury_bills)
            if displayed not in candidates:
                raise StaleRevision('The broker pair or saved review changed. Reopen the Treasury bill.')
            if displayed.saved_review == review:
                return ClassificationSave('unchanged', 'Treasury bill review is already saved.')
            updated = replace(reviews, treasury_bills=tuple(r for r in reviews.treasury_bills
                if r.redemption.canonical_id != review.redemption.canonical_id) + (review,))
            save_income_reviews(db, year, updated, expected_revision=expected)
        return ClassificationSave('saved', 'Treasury bill evidence saved. Updating results.')
    except StaleRevision as error:
        return ClassificationSave('stale', str(error))
    except (ValueError, InvalidOperation) as error:
        return ClassificationSave('invalid', str(error))
