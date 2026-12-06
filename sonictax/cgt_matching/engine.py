"""Ordinary-share identification and Section 104 matching for approved inputs."""
from datetime import date, timedelta
from dataclasses import dataclass
from decimal import Context, Decimal, ROUND_HALF_EVEN, localcontext

from .models import (AcquisitionBalance, Calculation, Coverage, Disposal,
                     LookaheadReservation, Match, OpeningPoolPosition, PoolKey, PoolMovement,
                     PoolSnapshot, SourceRef, Transaction)


ZERO = Decimal('0')
ALLOCATION_QUANTUM = Decimal('1e-40')


class MatchingError(ValueError):
    """Unsupported, incomplete or inconsistent normalised calculation inputs."""


@dataclass(frozen=True)
class RightsPoolMovement:
    key: PoolKey
    day: date
    source_refs: tuple
    quantity: Decimal
    cost: Decimal
    evidence: str


class RightsPoolReview(MatchingError):
    def __init__(self, movement, message):
        self.movement = movement
        super().__init__(message)


def _text(value):
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise MatchingError('Identity fields must be nonempty strings without surrounding whitespace')
    if any(ord(character) < 32 or ord(character) == 127 for character in value):
        raise MatchingError('Identity fields must not contain control characters')


def _date(value):
    if type(value) is not date:
        raise MatchingError('Use explicit calendar dates, not timestamps or strings')


def _number(value, positive=False, fractional_places=18):
    if not isinstance(value, Decimal) or not value.is_finite():
        raise MatchingError('Financial values and quantities must be finite Decimal objects')
    if value < ZERO or (positive and value == ZERO):
        raise MatchingError('Quantities must be positive; consideration and allowable fees nonnegative')
    if value:
        digits = list(value.as_tuple().digits)
        exponent = value.as_tuple().exponent
        while digits and digits[-1] == 0:
            digits.pop()
            exponent += 1
        if value.adjusted() >= 24 or exponent < -fractional_places:
            raise MatchingError('Input range: fewer than 25 integer digits and at most {} fractional places'.format(fractional_places))


def _validate(rows, coverage, cutoff, opening_positions, *, later_sales_are_reservations):
    if not isinstance(coverage, Coverage):
        raise MatchingError('Explicit complete-history declarations are required')
    for value in (coverage.history_start, coverage.complete_through, cutoff):
        _date(value)
    if not date(2008, 4, 6) <= coverage.history_start <= cutoff <= coverage.complete_through:
        raise MatchingError('Unsupported history dates or incomplete calculation interval')
    if coverage.uk_resident_confirmed is not True:
        raise MatchingError('Confirm UK residence throughout the declared history')
    if not isinstance(opening_positions, tuple) or any(
            not isinstance(position, OpeningPoolPosition) for position in opening_positions):
        raise MatchingError('Opening pools must be supplied as a tuple of OpeningPoolPosition values')
    if opening_positions:
        if (coverage.zero_position_confirmed is not False or
                coverage.opening_positions_complete_confirmed is not True):
            raise MatchingError('Opening pools require a complete reviewed starting-position declaration')
        opening_keys = set()
        for position in opening_positions:
            if not isinstance(position.key, PoolKey):
                raise MatchingError('Opening pool needs an explicit normalised share identity')
            for value in (position.key.owner_id, position.key.capacity,
                          position.key.company_id, position.key.share_class,
                          position.provenance):
                _text(value)
            _date(position.as_of)
            if position.as_of != coverage.history_start:
                raise MatchingError('Opening pools must be dated at the complete-history start')
            if position.confirmed is not True:
                raise MatchingError('Every opening pool quantity and cost must be explicitly confirmed')
            if position.key in opening_keys:
                raise MatchingError('Combine duplicate opening positions for the same share-pool identity')
            opening_keys.add(position.key)
            _number(position.quantity, positive=True)
            # Replayed pool costs may contain the engine's own 40-place
            # allocation remainder. Market inputs retain the 18-place limit.
            _number(position.cost, fractional_places=40)
    elif (coverage.zero_position_confirmed is not True or
          coverage.opening_positions_complete_confirmed is not False):
        raise MatchingError('Confirm zero holdings or provide reviewed opening pools at the start of history')
    seen = set()
    latest = None
    for row in rows:
        if not isinstance(row, Transaction) or not isinstance(row.key, PoolKey) or not isinstance(row.source, SourceRef):
            raise MatchingError('Expected normalised transactions, pool keys and source references')
        for value in (row.key.owner_id, row.key.capacity, row.key.company_id, row.key.share_class,
                      row.source.canonical_id, row.source.version_id, row.account_id):
            _text(value)
        _date(row.trade_date)
        if not coverage.history_start <= row.trade_date <= coverage.complete_through:
            raise MatchingError('Transaction lies outside the declared complete history')
        if row.source.canonical_id in seen or row.unresolved_conflict is not False:
            raise MatchingError('Duplicate canonical source or unresolved source version conflict')
        seen.add(row.source.canonical_id)
        if (row.side not in ('buy', 'sell') or row.currency != 'GBP' or
                row.instrument != 'ordinary_share' or row.event != 'ordinary_trade'):
            raise MatchingError('Only explicitly normalised GBP ordinary-share market buys/sells are supported')
        _number(row.quantity, positive=True)
        _number(row.gross)
        _number(row.fees)
        if row.side == 'sell' and (not later_sales_are_reservations or row.trade_date <= cutoff):
            latest = max(latest, row.trade_date) if latest else row.trade_date
    if latest:
        try:
            sufficient = latest + timedelta(days=30) <= coverage.complete_through
        except OverflowError:
            sufficient = False
        if not sufficient:
            scope = 'requested' if later_sales_are_reservations else 'supplied'
            raise MatchingError(f'History must cover 30 calendar days after the last {scope} disposal')


class _Lot:
    def __init__(self, quantity=ZERO, cost=ZERO, refs=(), opening_provenance=()):
        self.quantity, self.cost, self.refs = quantity, cost, refs
        self.opening_provenance = opening_provenance
        self.original_quantity, self.original_cost = quantity, cost
        self.matched_quantity = self.matched_cost = ZERO
        self.pool_quantity = self.pool_cost = ZERO


def _take(lot, quantity):
    if quantity <= ZERO or quantity > lot.quantity:
        raise MatchingError('Invalid allocation quantity')
    cost = lot.cost if quantity == lot.quantity else (
        lot.cost * quantity / lot.quantity).quantize(ALLOCATION_QUANTUM, rounding=ROUND_HALF_EVEN)
    if not ZERO <= cost <= lot.cost:
        raise MatchingError('Allocation exceeds remaining cost')
    lot.quantity -= quantity
    lot.cost -= cost
    return cost


def _days(rows, opening_positions, rights_movements, physical_disposals_through):
    groups = {}
    for row in rows:
        group = groups.setdefault((row.key, row.trade_date), {'buy': [], 'sell': []})
        group[row.side].append(row)
    for movement in rights_movements:
        groups.setdefault((movement.key, movement.day), {'buy': [], 'sell': []})
    days = {}
    for (key, day), group in sorted(groups.items()):
        buys, sells = group['buy'], group['sell']
        lot = _Lot(sum((b.quantity for b in buys), ZERO),
                   sum((b.gross + b.fees for b in buys), ZERO), tuple(b.source for b in buys))
        days[(key, day)] = dict(lot=lot, sell_quantity=sum((s.quantity for s in sells), ZERO),
                                remaining=sum((s.quantity for s in sells), ZERO),
                                gross=sum((s.gross for s in sells), ZERO),
                                fees=sum((s.fees for s in sells), ZERO),
                                refs=tuple(s.source for s in sells), matches=[])
    physical = {position.key: position.quantity for position in opening_positions}
    for (key, day), group in days.items():
        physical[key] = physical.get(key, ZERO) + group['lot'].quantity
        if day <= physical_disposals_through:
            physical[key] -= group['sell_quantity']
    for movement in rights_movements:
        physical[movement.key] += movement.quantity
    if any(quantity < ZERO for quantity in physical.values()):
        raise MatchingError('Negative final holding: declared history does not contain enough subsequent acquisitions')
    return days


def _direct(group, lot, quantity, rule, day):
    cost = _take(lot, quantity)
    lot.matched_quantity += quantity
    lot.matched_cost += cost
    group['remaining'] -= quantity
    match = Match(rule, quantity, cost, day, lot.refs)
    group['matches'].append(match)
    return match


def calculate(transactions, coverage, disposals_through, opening_positions=(), *, rights_movements=(),
              later_sales_are_reservations=False):
    """Recalculate from complete supported history; return immutable audit data.

    Input amounts are absolute GBP Decimals; buy fees increase acquisition cost,
    sell fees reduce net proceeds. No closing pool or prior output is an input.
    Pool quantities/costs are as of disposals_through, excluding later deposits.
    Same-day and 30-day claims by later disposals are reserved. Residual requested
    disposals may use later acquisitions in the declared complete history, earliest
    acquisition first. Future activity beyond that history is unknown.
    Annual adapters can validate only requested disposals. Later sales still
    reserve acquisitions within the supplied evidence before any residual match.
    """
    rows = tuple(transactions)
    # Independent of ambient precision, rounding and traps. Extra integer digits
    # accommodate aggregation; allocation costs use 40 places, never pennies.
    with localcontext(Context(prec=200 + 2 * len(str(len(rows) + 1)), rounding=ROUND_HALF_EVEN)):
        _validate(rows, coverage, disposals_through, opening_positions,
                  later_sales_are_reservations=later_sales_are_reservations)
        rows = tuple(sorted(rows, key=lambda r: (r.trade_date, r.key, r.side, r.source)))
        rights_by_day = {}
        for movement in rights_movements:
            if (not isinstance(movement, RightsPoolMovement) or not isinstance(movement.key, PoolKey)
                    or not isinstance(movement.source_refs, tuple) or not movement.source_refs
                    or any(not isinstance(ref, SourceRef) for ref in movement.source_refs)
                    or not isinstance(movement.cost, Decimal)):
                raise MatchingError('Supply source-bound rights pool movements.')
            _date(movement.day)
            _text(movement.evidence)
            _number(movement.quantity)
            _number(movement.cost.copy_abs(), fractional_places=40)
            slot = movement.key, movement.day
            if (not coverage.history_start < movement.day <= disposals_through
                    or movement.quantity and movement.cost < ZERO
                    or not movement.quantity and movement.cost >= ZERO
                    or slot in rights_by_day
                    or any(row.key == movement.key and row.trade_date == movement.day for row in rows)):
                raise RightsPoolReview(movement, 'Rights movement needs unambiguous ordering in the share pool.')
            rights_by_day[slot] = movement
        physical_disposals_through = disposals_through if later_sales_are_reservations else coverage.complete_through
        days = _days(rows, opening_positions, rights_movements, physical_disposals_through)
        reservations = []
        # All same-day claims, including on future acquisition dates, have priority.
        for (key, day), group in days.items():
            lot = group['lot']
            quantity = min(lot.quantity, group['remaining'])
            if quantity:
                match = _direct(group, lot, quantity, 'same_day', day)
                if day > disposals_through:
                    reservations.append(LookaheadReservation(key, day, lot.refs, group['refs'],
                                                            quantity, match.cost))
        # Reserve every 30-day claim in the supplied history, including future
        # disposals, before Section 104 or subsequent-acquisition allocations.
        for (key, day), group in days.items():
            if not group['remaining']:
                continue
            for (buy_key, buy_day), acquisition in days.items():
                if buy_key != key or not 0 < (buy_day - day).days <= 30:
                    continue
                lot = acquisition['lot']
                quantity = min(lot.quantity, group['remaining'])
                if quantity:
                    match = _direct(group, lot, quantity, 'thirty_day', buy_day)
                    if day > disposals_through:
                        reservations.append(LookaheadReservation(
                            key, buy_day, match.source_refs, group['refs'],
                            quantity, match.cost))
                if not group['remaining']:
                    break
        pools, movements, disposals = {}, [], []
        for position in opening_positions:
            pool = _Lot(position.quantity, position.cost, (), (position.provenance,))
            pools[position.key] = pool
            movements.append(PoolMovement(
                position.key, position.as_of, 'opening_balance', (), ZERO, ZERO,
                position.quantity, position.cost, position.quantity, position.cost,
                (position.provenance,)))
        pending = {}
        for (key, day), group in days.items():
            pool = pools.setdefault(key, _Lot())
            lot = group['lot']
            movement = rights_by_day.get((key, day))
            if movement:
                if not pool.quantity or pool.cost + movement.cost < ZERO:
                    raise RightsPoolReview(movement, 'Rights movement needs a positive prior holding and sufficient allowable cost.')
                before_q, before_c = pool.quantity, pool.cost
                pool.quantity += movement.quantity
                pool.cost += movement.cost
                pool.refs = tuple(sorted(set(pool.refs) | set(movement.source_refs)))
                movements.append(PoolMovement(key, day, 'rights_reorganisation' if movement.quantity else
                    'rights_small_distribution', movement.source_refs, before_q, before_c,
                    movement.quantity, movement.cost, pool.quantity, pool.cost, (movement.evidence,)))
            # The fourth identification stage consumes the earliest still-free
            # acquisitions against earlier residual disposals before they enter
            # the Section 104 holding or any later pool calculation.
            queue = pending.setdefault(key, [])
            if lot.quantity and queue:
                remaining_queue = []
                for disposal_group in queue:
                    quantity = min(lot.quantity, disposal_group['remaining'])
                    if quantity:
                        _direct(disposal_group, lot, quantity,
                                'subsequent_acquisition', day)
                    if disposal_group['remaining']:
                        remaining_queue.append(disposal_group)
                pending[key] = remaining_queue
            if day <= disposals_through and lot.quantity:
                before_q, before_c = pool.quantity, pool.cost
                lot.pool_quantity, lot.pool_cost = lot.quantity, lot.cost
                pool.quantity += lot.quantity
                pool.cost += lot.cost
                pool.refs = tuple(sorted(set(pool.refs) | set(lot.refs)))
                pool.opening_provenance = tuple(sorted(
                    set(pool.opening_provenance) | set(lot.opening_provenance)))
                movements.append(PoolMovement(key, day, 'acquisition', lot.refs,
                    before_q, before_c, lot.quantity, lot.cost, pool.quantity, pool.cost,
                    pool.opening_provenance))
                lot.quantity = lot.cost = ZERO
            if day > disposals_through:
                continue
            quantity = group['remaining']
            if quantity:
                before_q, before_c, refs = pool.quantity, pool.cost, pool.refs
                pool_quantity = min(quantity, pool.quantity)
                if pool_quantity:
                    cost = _take(pool, pool_quantity)
                    group['matches'].append(Match('section104', pool_quantity, cost,
                        None, refs, len(movements), pool.opening_provenance))
                    group['remaining'] -= pool_quantity
                    movements.append(PoolMovement(key, day, 'disposal',
                        tuple(sorted(set(refs) | set(group['refs']))), before_q, before_c,
                        -pool_quantity, -cost, pool.quantity, pool.cost,
                        pool.opening_provenance))
                if not pool.quantity:
                    pool.refs = ()
                    pool.opening_provenance = ()
                if group['remaining']:
                    pending.setdefault(key, []).append(group)
        if any(group['remaining'] for groups in pending.values() for group in groups):
            raise MatchingError('Insufficient Section 104 holding and subsequent acquisitions in the declared complete history')
        for (key, day), group in days.items():
            if day > disposals_through or not group['sell_quantity']:
                continue
            matches = tuple(group['matches'])
            if sum((m.quantity for m in matches), ZERO) != group['sell_quantity']:
                raise MatchingError('Disposal quantity is not fully allocated')
            cost = sum((m.cost for m in matches), ZERO)
            disposals.append(Disposal(key, day, group['refs'], group['sell_quantity'],
                group['gross'], group['fees'], cost, group['gross'] - group['fees'] - cost, matches))
        balances = []
        for (key, day), group in days.items():
            lot = group['lot']
            if not lot.original_quantity:
                continue
            if (lot.original_quantity != lot.matched_quantity + lot.pool_quantity + lot.quantity or
                    lot.original_cost != lot.matched_cost + lot.pool_cost + lot.cost):
                raise MatchingError('Acquisition quantity/cost conservation failed')
            balances.append(AcquisitionBalance(key, day, lot.refs, lot.original_quantity,
                lot.original_cost, lot.matched_quantity, lot.matched_cost, lot.pool_quantity,
                lot.pool_cost, lot.quantity, lot.cost))
        snapshots = []
        for key, pool in sorted(pools.items()):
            changes = [m for m in movements if m.key == key]
            if (sum((m.quantity_change for m in changes), ZERO) != pool.quantity or
                    sum((m.cost_change for m in changes), ZERO) != pool.cost):
                raise MatchingError('Pool quantity/cost conservation failed')
            snapshots.append(PoolSnapshot(key, disposals_through, pool.quantity, pool.cost,
                                          pool.refs, pool.opening_provenance))
        return Calculation(rows, coverage, disposals_through,
            tuple(sorted(disposals, key=lambda d: (d.trade_date, d.key))), tuple(movements),
            tuple(snapshots), tuple(balances), tuple(reservations), tuple(opening_positions))
