"""Explicit, exact share-unit adjustments for confirmed splits only.

This module does not classify broker corporate actions or decide their UK tax
treatment. The caller must confirm that each supplied event is a simple split or
consolidation of the same normalised share pool and provide every source leg.
"""
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal
from fractions import Fraction
import re
from typing import Optional, Tuple

from .models import OpeningPoolPosition, PoolKey, SourceRef, Transaction


class CorporateActionError(ValueError):
    """Invalid, ambiguous or inexact share-split input."""


_IBKR_ACTION_TYPE_LABELS = {
    'OR': 'Asset Purchase', 'BC': 'Bond Conversion', 'BM': 'Bond Maturity',
    'CD': 'Cash Dividend', 'HD': 'Choice Dividend Delivery',
    'HI': 'Choice Dividend Issue', 'CC': 'Contact Consolidation',
    'CA': 'Contract Soulte (a type of cash settlement)',
    'CO': 'Contract Spin Off', 'CS': 'Contract Split',
    'CI': 'Convertible Issue', 'CP': 'Coupon Payment',
    'DW': 'Delist Worthless', 'DI': 'Dividend Rights Issue',
    'ED': 'Expire Dividend Right', 'FA': 'Fee Allocation',
    'FS': 'Forward Split', 'GV': 'Generic Voluntary',
    'IC': 'Issue Change', 'FI': 'Issue Forward Split', 'TC': 'Merger',
    'PC': 'Partial Call Issue', 'RS': 'Reverse Split',
    'PI': 'Share Purchase Issue', 'SO': 'Spin Off',
    'SD': 'Stock Dividend', 'RI': 'Subscribable Rights Issue',
    'SR': 'Subscribe Rights', 'TM': 'Tbill Maturity',
    'TI': 'Tender Issue', 'UE': 'Unknown Event',
    'TO': 'Voluntary Conversion',
}


def broker_action_type_label(code):
    """Return IBKR's documented display label, or None for an unknown code."""
    if not isinstance(code, str):
        return None
    return _IBKR_ACTION_TYPE_LABELS.get(code.strip().upper())


def classify_broker_action(attributes):
    """Return a cautious label hint; this never decides tax treatment.

    IBKR descriptions are retained verbatim by the importer. Known labels can
    guide review, but only a caller-confirmed ShareSplit is applied.
    """
    if not hasattr(attributes, 'get'):
        raise CorporateActionError('Corporate-action attributes must be a mapping')
    code_value = attributes.get('type', '')
    action_description = attributes.get('actionDescription', '')
    description = attributes.get('description', '')
    if not all(isinstance(value, str) for value in
               (code_value, action_description, description)):
        return 'manual_review'
    code = code_value.strip().upper()
    label = ' '.join((action_description + ' ' + description).upper().split())
    if code in ('RS', 'FS') and re.search(
            r'\b(?:FORWARD\s+|REVERSE\s+)?SPLIT\s+\d+\s+FOR\s+\d+\b', label):
        return 'simple_split_candidate'
    if code in ('DI', 'ED', 'RI', 'SR') or 'RIGHTS ISSUE' in label:
        return 'rights_issue_review'
    if code == 'DW' or 'DELIST WORTHLESS' in label or 'DELISTED' in label:
        return 'delisting_review'
    return 'manual_review'


@dataclass(frozen=True)
class ShareSplit:
    """Caller-confirmed ratio of new shares to old shares for one split event."""
    action_id: str
    key: PoolKey
    effective_date: date
    new_shares: int
    old_shares: int
    source_refs: Tuple[SourceRef, ...]
    classification_confirmed: bool
    delivered_quantity: Optional[Decimal] = None
    delivery_provenance: str = ''


@dataclass(frozen=True)
class SplitQuantityAdjustment:
    transaction_source: SourceRef
    action_id: str
    action_sources: Tuple[SourceRef, ...]
    quantity_before: Decimal
    quantity_after: Decimal


@dataclass(frozen=True)
class OpeningPositionAdjustment:
    provenance: str
    action_id: str
    action_sources: Tuple[SourceRef, ...]
    effective_date: date
    quantity_before: Decimal
    quantity_after: Decimal


@dataclass(frozen=True)
class SplitAdjustmentResult:
    transactions: Tuple[Transaction, ...]
    adjustments: Tuple[SplitQuantityAdjustment, ...]
    opening_positions: Tuple[OpeningPoolPosition, ...] = ()
    opening_adjustments: Tuple[OpeningPositionAdjustment, ...] = ()


def _text(value, label):
    if (not isinstance(value, str) or not value or value != value.strip() or
            any(ord(char) < 32 or ord(char) == 127 for char in value)):
        raise CorporateActionError(label + ' must be a nonempty clean string')


def _source(ref):
    if not isinstance(ref, SourceRef):
        raise CorporateActionError('Split source legs must use SourceRef values')
    _text(ref.canonical_id, 'Canonical source ID')
    _text(ref.version_id, 'Source version ID')


def _decimal_from_fraction(value):
    denominator = value.denominator
    twos = fives = 0
    while denominator % 2 == 0:
        denominator //= 2
        twos += 1
    while denominator % 5 == 0:
        denominator //= 5
        fives += 1
    if denominator != 1:
        raise CorporateActionError(
            'Split would create a repeating fractional-share quantity; exact Decimal output is impossible')
    scale = max(twos, fives)
    numerator = value.numerator * (2 ** (scale - twos)) * (5 ** (scale - fives))
    sign = 1 if numerator < 0 else 0
    digits = tuple(int(char) for char in str(abs(numerator)))
    result = Decimal((sign, digits, -scale))
    reduced_digits = list(result.as_tuple().digits)
    exponent = result.as_tuple().exponent
    while reduced_digits and reduced_digits[-1] == 0:
        reduced_digits.pop()
        exponent += 1
    if result <= 0 or result.adjusted() >= 24 or exponent < -18:
        raise CorporateActionError('Adjusted quantity exceeds the matching engine numeric limits')
    return result


def _validate_split(split):
    if not isinstance(split, ShareSplit):
        raise CorporateActionError('Expected caller-confirmed ShareSplit events')
    _text(split.action_id, 'Broker action ID')
    if not isinstance(split.key, PoolKey):
        raise CorporateActionError('A confirmed normalised share-pool identity is required')
    if type(split.effective_date) is not date:
        raise CorporateActionError('Split effective date must be an explicit calendar date')
    if (type(split.new_shares) is not int or type(split.old_shares) is not int or
            split.new_shares <= 0 or split.old_shares <= 0 or
            split.new_shares > 10 ** 18 or split.old_shares > 10 ** 18 or
            split.new_shares == split.old_shares):
        raise CorporateActionError('Split ratio must use positive bounded integer share counts')
    if split.classification_confirmed is not True:
        raise CorporateActionError('Caller must explicitly confirm this is a simple split or consolidation')
    if split.delivered_quantity is not None:
        if (not isinstance(split.delivered_quantity, Decimal) or not split.delivered_quantity.is_finite()
                or split.delivered_quantity <= 0):
            raise CorporateActionError('Delivered split quantity must be a positive exact Decimal')
        _text(split.delivery_provenance, 'Delivered quantity provenance')
    if not isinstance(split.source_refs, tuple) or not split.source_refs:
        raise CorporateActionError('Every split must retain its individual source legs')
    for ref in split.source_refs:
        _source(ref)
    canonical_ids = [ref.canonical_id for ref in split.source_refs]
    if len(set(canonical_ids)) != len(canonical_ids):
        raise CorporateActionError('Split legs contain duplicate or conflicting canonical source versions')


def apply_share_splits(transactions, splits, opening_positions=()):
    """Return adjusted rows and an audit link for each transformed quantity.

    A ratio means ``new_shares / old_shares``. Every transaction before the
    effective date is scaled; rows dated on the effective date are treated as
    already using post-split units. Gross consideration and fees are unchanged.
    A non-terminating fractional result is rejected rather than rounded.
    """
    rows, events, openings = tuple(transactions), tuple(splits), tuple(opening_positions)
    if any(not isinstance(row, Transaction) for row in rows):
        raise CorporateActionError('Expected normalised Transaction inputs')
    transaction_ids = [row.source.canonical_id for row in rows]
    if len(set(transaction_ids)) != len(transaction_ids):
        raise CorporateActionError('Transaction history contains duplicate canonical identities')
    for row in rows:
        _source(row.source)
        if row.unresolved_conflict is not False:
            raise CorporateActionError('Resolve transaction source versions before adjusting quantities')
        if (not isinstance(row.key, PoolKey) or type(row.trade_date) is not date or
                not isinstance(row.quantity, Decimal) or not row.quantity.is_finite() or
                row.quantity <= 0):
            raise CorporateActionError('Transaction identity, date and quantity must be valid')
    for event in events:
        _validate_split(event)
        if event.delivered_quantity is not None:
            raise CorporateActionError('Delivered quantities require the staged database adapter')
    for position in openings:
        if not isinstance(position, OpeningPoolPosition) or not isinstance(position.key, PoolKey):
            raise CorporateActionError('Expected reviewed OpeningPoolPosition values')
        _text(position.provenance, 'Opening-position provenance')
        if (type(position.as_of) is not date or position.confirmed is not True or
                not isinstance(position.quantity, Decimal) or not position.quantity.is_finite() or
                position.quantity <= 0):
            raise CorporateActionError('Opening position needs a confirmed date and positive Decimal quantity')
        if (not isinstance(position.cost, Decimal) or not position.cost.is_finite() or
                position.cost < 0):
            raise CorporateActionError('Opening-position cost must be a finite nonnegative Decimal')
    action_ids = [event.action_id for event in events]
    if len(set(action_ids)) != len(action_ids):
        raise CorporateActionError('A broker action ID cannot be applied more than once')
    event_keys = [(event.key, event.effective_date) for event in events]
    if len(set(event_keys)) != len(event_keys):
        raise CorporateActionError('Combine same-pool split events on one date into one confirmed ratio')

    ordered_events = sorted(events, key=lambda event: (event.effective_date, event.action_id))
    output, adjustments = [], []
    for original in rows:
        row = original
        for event in ordered_events:
            if row.key != event.key or row.trade_date >= event.effective_date:
                continue
            before = row.quantity
            scaled = Fraction(before) * Fraction(event.new_shares, event.old_shares)
            after = _decimal_from_fraction(scaled)
            if after != before:
                adjustments.append(SplitQuantityAdjustment(
                    row.source, event.action_id, event.source_refs, before, after))
                row = replace(row, quantity=after)
        output.append(row)
    adjusted_openings, opening_adjustments = [], []
    for original in openings:
        position = original
        for event in ordered_events:
            if position.key != event.key or position.as_of >= event.effective_date:
                continue
            before = position.quantity
            scaled = Fraction(before) * Fraction(event.new_shares, event.old_shares)
            after = _decimal_from_fraction(scaled)
            if after != before:
                opening_adjustments.append(OpeningPositionAdjustment(
                    position.provenance, event.action_id, event.source_refs,
                    event.effective_date, before, after))
                position = replace(position, quantity=after)
        adjusted_openings.append(position)
    return SplitAdjustmentResult(tuple(output), tuple(adjustments),
                                 tuple(adjusted_openings), tuple(opening_adjustments))


def quantity_in_source_units(quantity, key, day, splits):
    """Undo later unit changes for a historical quantity, without rounding."""
    scaled = Fraction(quantity)
    for event in splits:
        if event.key == key and day < event.effective_date:
            scaled *= Fraction(event.old_shares, event.new_shares)
    return Decimal('0') if scaled == 0 else _decimal_from_fraction(scaled)
