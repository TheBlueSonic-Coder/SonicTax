"""Read-only option event normalisation and exact quantity reconciliation.

This module deliberately stops before option matching or tax calculation.  It
normalises immutable selected source versions, identifies approved share
bridges, and checks that every closing event can be supported by prior opening
quantity for the same account and broker contract.
"""
import re
import sqlite3
from dataclasses import dataclass, replace
from datetime import date
from decimal import Context, Decimal, InvalidOperation, localcontext
from pathlib import Path
from typing import Mapping, Optional, Tuple

from .models import SourceRef
from .preparation import _source_date, decode_source_attributes, snapshot_path


class OptionReconciliationError(ValueError):
    """The immutable sources cannot be normalised safely."""


@dataclass(frozen=True, order=True)
class OptionContractIdentity:
    account_id: str
    conid: str
    underlying_conid: str
    put_call: str
    strike: Decimal
    expiry: date
    multiplier: Decimal
    currency: str


@dataclass(frozen=True)
class OptionSourceRecord:
    source: SourceRef
    attributes: Mapping[str, str]


@dataclass(frozen=True)
class OptionEvent:
    source: SourceRef
    contract: OptionContractIdentity
    event_date: date
    event_time: str
    event_kind: str
    position_kind: str
    quantity: Decimal
    source_quantity: Decimal
    approved_bridge_ids: Tuple[int, ...] = ()
    reconciliation_contract: Optional[OptionContractIdentity] = None
    identity_review_reason: str = ''


@dataclass(frozen=True)
class ReviewedOptionIdentityEvent:
    """Exact source evidence expected by a reviewed identity decision."""
    source: SourceRef
    contract: OptionContractIdentity
    event_kind: str
    position_kind: str
    quantity: Decimal


@dataclass(frozen=True)
class ReviewedOptionIdentity:
    """Caller-reviewed continuity for one exact broker option contract."""
    evidence: Tuple[ReviewedOptionIdentityEvent, ...]
    reconciliation_contract: OptionContractIdentity
    reason: str
    reviewed: bool
    quantity_normalisations: Tuple['ReviewedOptionQuantityNormalisation', ...] = ()


@dataclass(frozen=True)
class ReviewedOptionQuantityNormalisation:
    """Exact source quantity expressed in reviewed pre-adjustment units."""
    source: SourceRef
    source_quantity: Decimal
    reconciliation_quantity: Decimal
    reason: str


@dataclass(frozen=True)
class OptionReconciliationException:
    source_refs: Tuple[SourceRef, ...]
    contract: Optional[OptionContractIdentity]
    reason: str


@dataclass(frozen=True)
class OptionPosition:
    contract: OptionContractIdentity
    position_kind: str
    opening_quantity: Decimal
    closing_quantity: Decimal
    remaining_quantity: Decimal
    source_refs: Tuple[SourceRef, ...]


@dataclass(frozen=True)
class OptionReconciliation:
    events: Tuple[OptionEvent, ...]
    positions: Tuple[OptionPosition, ...]
    exceptions: Tuple[OptionReconciliationException, ...]


_EVENT_NOTES = {'': None, 'P': None, 'SL': None, 'Ep': 'expiry',
                'A': 'assignment', 'Ex': 'exercise'}


def _decimal(value, field):
    if not isinstance(value, str) or not value or value != value.strip():
        raise OptionReconciliationError('Invalid exact option decimal: ' + field)
    try:
        result = Decimal(value)
    except InvalidOperation:
        raise OptionReconciliationError('Invalid exact option decimal: ' + field)
    if not result.is_finite():
        raise OptionReconciliationError('Non-finite option decimal: ' + field)
    return result


def _day(value, field):
    if not isinstance(value, str):
        raise OptionReconciliationError('Missing option ' + field)
    compact = value.replace('-', '')
    try:
        return _source_date(compact, '%Y%m%d', '%d%b%y')
    except ValueError:
        pass
    raise OptionReconciliationError('Invalid option ' + field)


def _identity(attributes):
    required = ('accountId', 'conid', 'underlyingConid', 'putCall', 'strike',
                'expiry', 'multiplier', 'currency')
    if any(not isinstance(attributes.get(name), str) or not attributes[name]
           for name in required):
        raise OptionReconciliationError('Option contract identity is incomplete')
    put_call = attributes['putCall']
    currency = attributes['currency']
    if put_call not in ('C', 'P') or not re.fullmatch('[A-Z]{3}', currency):
        raise OptionReconciliationError('Option contract identity is unsupported')
    strike = _decimal(attributes['strike'], 'strike')
    multiplier = _decimal(attributes['multiplier'], 'multiplier')
    if strike < 0 or multiplier <= 0:
        raise OptionReconciliationError('Option contract identity has invalid values')
    return OptionContractIdentity(
        attributes['accountId'], attributes['conid'], attributes['underlyingConid'],
        put_call, strike, _day(attributes['expiry'], 'expiry'), multiplier, currency)


def _normalise(record, bridge_ids):
    a = record.attributes
    if a.get('assetCategory') != 'OPT':
        raise OptionReconciliationError('Non-option record supplied for option normalisation')
    contract = _identity(a)
    quantity = _decimal(a.get('quantity'), 'quantity')
    if quantity == 0:
        raise OptionReconciliationError('Zero option event quantity is unsupported')
    side = a.get('buySell')
    open_close = a.get('openCloseIndicator')
    transaction_type = a.get('transactionType')
    notes = a.get('notes', '')
    if notes not in _EVENT_NOTES:
        raise OptionReconciliationError('Unsupported option event notes: ' + notes)
    special = _EVENT_NOTES[notes]
    if transaction_type == 'ExchTrade' and special is None:
        if open_close == 'O' and side in ('BUY', 'SELL'):
            event_kind = 'opening'
        elif open_close == 'C' and side in ('BUY', 'SELL'):
            event_kind = 'closure'
        else:
            raise OptionReconciliationError('Unsupported exchange option event')
    elif (transaction_type == 'BookTrade' and open_close == 'C' and
          special in ('expiry', 'assignment', 'exercise')):
        event_kind = special
    else:
        raise OptionReconciliationError('Unsupported option event classification')
    expected_positive = side == 'BUY'
    if side not in ('BUY', 'SELL') or (quantity > 0) != expected_positive:
        raise OptionReconciliationError('Option quantity sign conflicts with buy/sell side')
    if event_kind == 'assignment':
        position_kind = 'written'
    elif event_kind == 'exercise':
        position_kind = 'purchased'
    elif event_kind == 'opening':
        position_kind = 'purchased' if side == 'BUY' else 'written'
    else:
        position_kind = 'written' if side == 'BUY' else 'purchased'
    raw_time = a.get('dateTime', '')
    time_key = re.sub('[^0-9]', '', raw_time[8:]) if raw_time else ''
    return OptionEvent(record.source, contract, _day(a.get('tradeDate'), 'trade date'),
                       time_key, event_kind, position_kind, abs(quantity), quantity,
                       tuple(sorted(bridge_ids)))


def _event_evidence(event):
    return ReviewedOptionIdentityEvent(event.source, event.contract,
                                       event.event_kind, event.position_kind,
                                       event.quantity)


def _validate_identity_reviews(reviews):
    by_key = {}
    used_sources = set()
    for review in reviews:
        if (not isinstance(review, ReviewedOptionIdentity) or review.reviewed is not True or
                not isinstance(review.evidence, tuple) or not review.evidence or
                not isinstance(review.quantity_normalisations, tuple) or
                not isinstance(review.reconciliation_contract, OptionContractIdentity) or
                not isinstance(review.reason, str) or not review.reason.strip()):
            raise OptionReconciliationError('Invalid reviewed option identity decision')
        key = (review.reconciliation_contract.account_id,
               review.reconciliation_contract.conid)
        sources = set()
        for item in review.evidence:
            if (not isinstance(item, ReviewedOptionIdentityEvent) or
                    not isinstance(item.source, SourceRef) or
                    not isinstance(item.contract, OptionContractIdentity) or
                    item.contract.account_id != key[0] or item.contract.conid != key[1] or
                    item.event_kind not in ('opening', 'closure', 'expiry',
                                            'assignment', 'exercise') or
                    item.position_kind not in ('written', 'purchased') or
                    not isinstance(item.quantity, Decimal) or
                    not item.quantity.is_finite() or item.quantity <= 0 or
                    item.source in sources or item.source in used_sources):
                raise OptionReconciliationError('Invalid reviewed option identity evidence')
            sources.add(item.source)
        normalised_sources = set()
        evidence_by_source = {item.source: item for item in review.evidence}
        for item in review.quantity_normalisations:
            if (not isinstance(item, ReviewedOptionQuantityNormalisation) or
                    not isinstance(item.source, SourceRef) or
                    item.source in normalised_sources or
                    item.source not in evidence_by_source or
                    not isinstance(item.source_quantity, Decimal) or
                    not item.source_quantity.is_finite() or
                    item.source_quantity <= 0 or
                    item.source_quantity != evidence_by_source[item.source].quantity or
                    not isinstance(item.reconciliation_quantity, Decimal) or
                    not item.reconciliation_quantity.is_finite() or
                    item.reconciliation_quantity <= 0 or
                    not isinstance(item.reason, str) or not item.reason.strip()):
                raise OptionReconciliationError(
                    'Invalid reviewed option quantity normalisation')
            normalised_sources.add(item.source)
        if key in by_key:
            raise OptionReconciliationError('Duplicate reviewed option identity decision')
        used_sources.update(sources)
        by_key[key] = review
    return by_key


def reconcile_option_events(records, approved_bridges=None, identity_reviews=()):
    """Normalise records and reconcile quantities without valuing or matching them.

    ``approved_bridges`` maps the exact assignment/exercise ``SourceRef`` to the
    IDs of already-approved bridges.  Bridge values and allocations are neither
    readjusted nor recalculated here. ``identity_reviews`` contains exact,
    caller-reviewed source evidence; it never creates a general symbol alias.
    """
    approved_bridges = approved_bridges or {}
    reviews_by_key = _validate_identity_reviews(identity_reviews)
    events, exceptions = [], []
    seen_sources = set()
    for record in records:
        if not isinstance(record, OptionSourceRecord) or record.source in seen_sources:
            raise OptionReconciliationError('Option source versions must be unique')
        seen_sources.add(record.source)
        contract = None
        try:
            contract = _identity(record.attributes)
            event = _normalise(record, approved_bridges.get(record.source, ()))
            events.append(event)
            if event.event_kind in ('assignment', 'exercise') and not event.approved_bridge_ids:
                exceptions.append(OptionReconciliationException(
                    (record.source,), contract,
                    'Assignment or exercise lacks an approved source-version bridge'))
        except OptionReconciliationError as exc:
            exceptions.append(OptionReconciliationException(
                (record.source,), contract, str(exc)))
    contracts_by_broker_key = {}
    events_by_broker_key = {}
    for event in events:
        key = event.contract.account_id, event.contract.conid
        contracts_by_broker_key.setdefault(key, set()).add(event.contract)
        events_by_broker_key.setdefault(key, []).append(event)
    ambiguous = {key for key, contracts in contracts_by_broker_key.items()
                 if len(contracts) != 1}
    blocked_identity_keys = set()
    reviewed_events = {}
    reviewed_quantities = {}
    for key, review in reviews_by_key.items():
        actual = tuple(sorted((_event_evidence(event)
                               for event in events_by_broker_key.get(key, ())),
                              key=lambda item: (item.source.canonical_id,
                                                item.source.version_id)))
        expected = tuple(sorted(review.evidence,
                                key=lambda item: (item.source.canonical_id,
                                                  item.source.version_id)))
        if actual != expected:
            blocked_identity_keys.add(key)
            exceptions.append(OptionReconciliationException(
                tuple(item.source for item in expected), None,
                'Reviewed option identity evidence is missing or changed'))
            continue
        ambiguous.discard(key)
        for item in actual:
            reviewed_events[item.source] = review
        for item in review.quantity_normalisations:
            reviewed_quantities[item.source] = item.reconciliation_quantity
    for key in sorted(ambiguous):
        blocked_identity_keys.add(key)
        affected = tuple(event.source for event in events_by_broker_key[key])
        exceptions.append(OptionReconciliationException(
            affected, None,
            'Broker contract identity has conflicting immutable attributes'))
    events = [replace(event,
                      quantity=reviewed_quantities.get(event.source,
                                                       event.quantity),
                      reconciliation_contract=reviewed_events[event.source].reconciliation_contract,
                      identity_review_reason=reviewed_events[event.source].reason)
              if event.source in reviewed_events else event for event in events]
    events.sort(key=lambda e: (e.event_date, e.event_time, int(e.source.canonical_id),
                               int(e.source.version_id)))
    balances = {}
    totals = {}
    refs = {}
    blocked = set()
    for event in events:
        broker_key = event.contract.account_id, event.contract.conid
        if broker_key in blocked_identity_keys:
            continue
        key = (event.reconciliation_contract or event.contract), event.position_kind
        refs.setdefault(key, []).append(event.source)
        totals.setdefault(key, [Decimal(0), Decimal(0)])
        if event.event_kind == 'opening':
            totals[key][0] += event.quantity
            balances[key] = balances.get(key, Decimal(0)) + event.quantity
            continue
        totals[key][1] += event.quantity
        available = balances.get(key, Decimal(0))
        if key in blocked:
            exceptions.append(OptionReconciliationException(
                (event.source,), event.contract,
                'Quantity cannot be reconciled after an earlier discrepancy'))
        elif event.quantity > available:
            prior_refs = tuple(refs[key][:-1])
            exceptions.append(OptionReconciliationException(
                prior_refs + (event.source,), event.contract,
                'Closing quantity {} exceeds opening history {}'.format(
                    event.quantity, available)))
            blocked.add(key)
        else:
            balances[key] = available - event.quantity
    positions = []
    for key in sorted(totals):
        contract, position_kind = key
        opening, closing = totals[key]
        remaining = balances.get(key, Decimal(0)) if key not in blocked else Decimal(0)
        positions.append(OptionPosition(contract, position_kind, opening, closing,
                                        remaining, tuple(refs[key])))
    return OptionReconciliation(tuple(events), tuple(positions), tuple(exceptions))


def reconcile_options_from_database(path, version_selections=None,
                                    identity_reviews=()):
    """Read selected immutable option versions and approved bridge identities."""
    selections = version_selections or {}
    uri = snapshot_path(Path(path).resolve()).as_uri() + '?mode=ro'
    connection = sqlite3.connect(uri, uri=True)
    try:
        connection.execute('PRAGMA query_only=ON')
        rows = connection.execute(
            "SELECT t.id,v.id,v.attributes_json FROM broker_transactions t "
            "JOIN source_versions v ON v.transaction_id=t.id WHERE t.kind='trade' "
            "ORDER BY t.id,v.id").fetchall()
        choices = {}
        for transaction_id, version_id, payload in rows:
            attributes = decode_source_attributes(payload)
            if attributes.get('assetCategory') == 'OPT':
                choices.setdefault(transaction_id, []).append(
                    (version_id, attributes))
        records = []
        for transaction_id in sorted(choices):
            candidates = choices[transaction_id]
            selected_id = selections.get(transaction_id)
            if len(candidates) > 1 and selected_id is None:
                raise OptionReconciliationError(
                    'Ambiguous option source versions require an explicit selection')
            if selected_id is None:
                chosen = candidates[0]
            else:
                matches = [row for row in candidates if row[0] == selected_id]
                if len(matches) != 1:
                    raise OptionReconciliationError('Source-version selection is stale')
                chosen = matches[0]
            records.append(OptionSourceRecord(
                SourceRef(str(transaction_id), str(chosen[0])), chosen[1]))
        bridges = {}
        for bridge_id, transaction_id, version_id in connection.execute(
                "SELECT id,assignment_transaction_id,assignment_version_id "
                "FROM option_share_bridges WHERE review_status='approved' ORDER BY id"):
            source = SourceRef(str(transaction_id), str(version_id))
            bridges.setdefault(source, []).append(bridge_id)
        return reconcile_option_events(records, bridges, identity_reviews)
    finally:
        connection.close()
