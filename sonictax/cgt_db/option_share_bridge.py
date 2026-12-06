"""Persistence and validation for caller-reviewed option/share links."""
import re
import sqlite3
from datetime import date, datetime
from decimal import Context, Decimal, InvalidOperation, localcontext

from cgt_matching.preparation import decode_source_attributes

from .repository import transaction


def _decimal(value, name, *, positive=False):
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError(name + ' must be an exact decimal string')
    try:
        result = Decimal(value)
    except InvalidOperation:
        raise ValueError(name + ' must be an exact decimal string')
    if not result.is_finite() or (positive and result <= 0):
        raise ValueError(name + ' is outside the supported range')
    return result


def _sum(values):
    with localcontext(Context(prec=200)):
        return sum(values, Decimal(0))


def _source(connection, transaction_id, version_id):
    row = connection.execute(
        'SELECT t.account_id,t.kind,v.attributes_json FROM source_versions v '
        'JOIN broker_transactions t ON t.id=v.transaction_id '
        'WHERE v.id=? AND t.id=?', (version_id, transaction_id)).fetchone()
    if not row:
        raise ValueError('Bridge source does not identify an existing immutable version')
    if row[1] != 'trade' or not connection.execute(
            'SELECT 1 FROM broker_trades WHERE transaction_id=?', (transaction_id,)).fetchone():
        raise ValueError('Option/share bridge sources must be broker trades')
    try:
        attributes = decode_source_attributes(row[2])
    except (TypeError, ValueError):
        raise ValueError('Bridge source attributes are invalid')
    return row[0], attributes


def _same_required(option, share, field):
    if not option.get(field) or option.get(field) != share.get(field):
        raise ValueError('Option assignment and share execution have different ' + field)


def _verify_link(connection, assignment_id, assignment_version,
                 share_id, share_version, linked_quantity):
    assignment_account, assignment = _source(connection, assignment_id, assignment_version)
    share_account, share = _source(connection, share_id, share_version)
    if assignment_account != share_account:
        raise ValueError('Option assignment and share execution must be in the same account')
    option_notes = set(assignment.get('notes', '').split(';'))
    exercise = 'Ex' in option_notes and 'A' not in option_notes
    if (assignment.get('assetCategory') != 'OPT' or
            assignment.get('transactionType') != 'BookTrade' or
            not (option_notes & {'A', 'Ex'}) or {'A', 'Ex'} <= option_notes):
        raise ValueError('Assignment source must be an explicitly flagged option BookTrade')
    share_type = share.get('transactionType')
    share_notes = set(share.get('notes', '').split(';'))
    if (share.get('assetCategory') != 'STK' or
            share.get('levelOfDetail') != 'EXECUTION' or
            not (share_type == 'ExchTrade' or
                 (share_type == 'BookTrade' and ('Ex' if exercise else 'A') in share_notes))):
        raise ValueError('Linked share source must be an ordinary or assignment stock execution')
    for field in ('accountId', 'positionActionID', 'tradeDate'):
        _same_required(assignment, share, field)
    if assignment.get('underlyingConid') != share.get('conid'):
        raise ValueError('Share execution is not the option assignment underlying')
    option_quantity = _decimal(assignment.get('quantity', ''), 'assignment quantity')
    multiplier = _decimal(assignment.get('multiplier', ''), 'contract multiplier', positive=True)
    share_quantity = _decimal(share.get('quantity', ''), 'share quantity')
    if exercise:
        if (assignment.get('putCall') != 'C' or assignment.get('buySell') != 'SELL' or
                option_quantity >= 0 or share.get('buySell') != 'BUY' or share_quantity <= 0 or
                not option_notes <= {'Ex', 'C'} or not share_notes <= {'Ex', 'C'}):
            raise ValueError('Exercise bridge supports only a purchased call closed into acquired shares')
    elif option_quantity <= 0:
        raise ValueError('Written assignment quantity must be positive')
    linked = _decimal(linked_quantity, 'linked share quantity', positive=True)
    if linked > share_quantity.copy_abs() or linked > option_quantity.copy_abs() * multiplier:
        raise ValueError('Linked share quantity exceeds the assignment or share execution')
    return assignment, share, linked


def _verify_allocation(connection, assignment, allocation):
    premium_id = allocation.get('premium_transaction_id')
    version_id = allocation.get('premium_version_id')
    if type(premium_id) is not int or type(version_id) is not int:
        raise ValueError('Premium allocation must identify an immutable source version')
    _premium_account, premium = _source(connection, premium_id, version_id)
    if premium.get('accountId') != assignment.get('accountId'):
        raise ValueError('Premium source must belong to the assignment account')
    if (premium.get('assetCategory') != 'OPT' or
            premium.get('transactionType') != 'ExchTrade' or
            premium.get('openCloseIndicator') != 'O' or
            premium.get('conid') != assignment.get('conid')):
        raise ValueError('Premium source must be an opening execution for the assigned option')
    currency = allocation.get('source_currency')
    if currency != premium.get('currency') or not re.fullmatch(r'[A-Z]{3}', currency or ''):
        raise ValueError('Premium currency does not match its immutable source')
    source_amount = allocation.get('source_amount')
    if source_amount != premium.get('netCash'):
        raise ValueError('Premium source amount does not match original netCash')
    source = _decimal(source_amount, 'premium source amount')
    if 'Ex' in assignment.get('notes', '').split(';'):
        if (premium.get('buySell') != 'BUY' or source >= 0 or
                _decimal(premium.get('quantity', ''), 'purchased option quantity') <= 0):
            raise ValueError('Purchased-call exercise needs a paid opening premium')
    allocated = _decimal(allocation.get('allocated_source_amount', ''),
                          'allocated premium amount')
    rate = _decimal(allocation.get('fx_rate', ''), 'FX rate', positive=True)
    adjustment = _decimal(allocation.get('gbp_adjustment', ''), 'GBP adjustment')
    if source == 0 or allocated == 0 or (source > 0) != (allocated > 0):
        raise ValueError('Allocated premium must have the source sign and be nonzero')
    if allocated.copy_abs() > source.copy_abs():
        raise ValueError('Allocated premium exceeds its source cash flow')
    rate_date = allocation.get('fx_rate_date', '')
    try:
        parsed_date = date.fromisoformat(rate_date)
    except (TypeError, ValueError):
        raise ValueError('FX rate date must be an ISO calendar date')
    source_date = premium.get('tradeDate')
    try:
        source_day = datetime.strptime(source_date or '', '%d-%b-%y').date()
    except (TypeError, ValueError):
        raise ValueError('Premium source has an invalid tradeDate')
    try:
        assignment_day = datetime.strptime(assignment.get('tradeDate') or '', '%d-%b-%y').date()
    except (TypeError, ValueError):
        raise ValueError('Option assignment has an invalid tradeDate')
    if parsed_date != source_day:
        raise ValueError('FX rate date must match the premium source trade date')
    if source_day > assignment_day:
        raise ValueError('Premium source must predate or coincide with the assignment')
    for field in ('fx_rate_source', 'allocation_method'):
        value = allocation.get(field)
        if not isinstance(value, str) or not value.strip() or value != value.strip():
            raise ValueError(field + ' must be a nonempty provenance string')
    return (premium_id, version_id, currency, source_amount,
            allocation['allocated_source_amount'], allocation['fx_rate'], rate_date,
            allocation['fx_rate_source'], allocation['gbp_adjustment'],
            allocation['allocation_method']), allocated, adjustment, rate


def add_option_share_bridge(connection, *, assignment_transaction_id,
                             assignment_version_id, share_transaction_id,
                             share_version_id, linked_share_quantity,
                             adjustment_target, review_status, review_reason,
                             premium_allocations):
    """Store one reviewed link and its exact premium allocation provenance.

    Source records remain immutable. Repeating an identical call is idempotent;
    changing a previously stored bridge is rejected instead of replacing it.
    """
    if adjustment_target not in ('acquisition_cost', 'disposal_proceeds'):
        raise ValueError('Unsupported adjustment target')
    if review_status not in ('pending', 'approved', 'exception'):
        raise ValueError('Unsupported bridge review status')
    if not isinstance(review_reason, str) or not review_reason.strip() or review_reason != review_reason.strip():
        raise ValueError('Bridge review reason must be nonempty')
    if not isinstance(premium_allocations, (tuple, list)):
        raise TypeError('Premium allocations must be a sequence')
    if not connection.in_transaction:
        raise ValueError('Bridge storage requires an active transaction')
    assignment, _share, _linked = _verify_link(
        connection, assignment_transaction_id, assignment_version_id,
        share_transaction_id, share_version_id, linked_share_quantity)
    if 'Ex' in assignment.get('notes', '').split(';') and adjustment_target != 'acquisition_cost':
        raise ValueError('Purchased-call exercise premium must adjust share acquisition cost')
    existing = connection.execute(
        'SELECT id,assignment_transaction_id,assignment_version_id,share_transaction_id,'
        'share_version_id,linked_share_quantity,adjustment_target,review_status,review_reason '
        'FROM option_share_bridges WHERE assignment_version_id=? AND share_version_id=?',
        (assignment_version_id, share_version_id)).fetchone()
    existing_id = existing[0] if existing else None
    rows = []
    seen = set()
    for allocation in premium_allocations:
        row, allocated, _adjustment, _rate = _verify_allocation(
            connection, assignment, allocation)
        key = row[:2]
        if key in seen:
            raise ValueError('Duplicate premium source in one bridge')
        seen.add(key)
        prior = connection.execute(
            'SELECT allocated_source_amount FROM option_premium_allocations '
            'WHERE premium_transaction_id=? AND premium_version_id=? '
            'AND (? IS NULL OR bridge_id<>?)',
            key + (existing_id, existing_id)).fetchall()
        prior_total = _sum(_decimal(value, 'existing allocation').copy_abs()
                           for (value,) in prior)
        source_total = _decimal(row[3], 'premium source amount').copy_abs()
        if _sum((prior_total, allocated.copy_abs())) > source_total:
            raise ValueError('Premium source is already allocated beyond its available amount')
        rows.append(row)
    if review_status == 'approved' and not rows:
        raise ValueError('An approved bridge must have premium allocation provenance')
    expected = (assignment_transaction_id, assignment_version_id,
                share_transaction_id, share_version_id, linked_share_quantity,
                adjustment_target, review_status, review_reason)
    if existing:
        if tuple(existing[1:]) != expected:
            raise sqlite3.IntegrityError('A different bridge already exists for these source versions')
        bridge_id = existing[0]
        stored = connection.execute(
            'SELECT premium_transaction_id,premium_version_id,source_currency,source_amount,'
            'allocated_source_amount,fx_rate,fx_rate_date,fx_rate_source,gbp_adjustment,'
            'allocation_method FROM option_premium_allocations WHERE bridge_id=? ORDER BY id',
            (bridge_id,)).fetchall()
        if stored != sorted(rows, key=lambda row: (row[0], row[1])):
            raise sqlite3.IntegrityError('Existing bridge premium allocations differ')
        return bridge_id
    cursor = connection.execute(
        'INSERT INTO option_share_bridges(assignment_transaction_id,assignment_version_id,'
        'share_transaction_id,share_version_id,linked_share_quantity,adjustment_target,'
        'review_status,review_reason) VALUES(?,?,?,?,?,?,?,?)', expected)
    bridge_id = cursor.lastrowid
    for row in rows:
        connection.execute(
            'INSERT INTO option_premium_allocations(bridge_id,premium_transaction_id,'
            'premium_version_id,source_currency,source_amount,allocated_source_amount,fx_rate,'
            'fx_rate_date,fx_rate_source,gbp_adjustment,allocation_method) '
            'VALUES(?,?,?,?,?,?,?,?,?,?,?)', (bridge_id,) + row)
    return bridge_id


def import_option_share_bridge(connection, **values):
    """Atomically store a bridge and all premium allocations."""
    with transaction(connection):
        return add_option_share_bridge(connection, **values)
