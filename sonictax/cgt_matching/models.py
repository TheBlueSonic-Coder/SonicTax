"""Immutable normalised inputs and auditable calculation results."""
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Optional, Tuple


@dataclass(frozen=True, order=True)
class PoolKey:
    owner_id: str
    capacity: str
    company_id: str
    share_class: str


@dataclass(frozen=True, order=True)
class SourceRef:
    canonical_id: str
    version_id: str


@dataclass(frozen=True)
class FxRate:
    """Caller-reviewed GBP per one source-currency unit on one event date."""
    currency: str
    rate_date: date
    gbp_per_unit: Decimal
    source: str
    reviewed: bool


@dataclass(frozen=True)
class FxConversion:
    """Exact source amount, supplied rate and GBP result for audit."""
    source: SourceRef
    component: str
    source_currency: str
    source_amount: Decimal
    rate_date: date
    gbp_per_unit: Decimal
    gbp_amount: Decimal
    rate_source: str


@dataclass(frozen=True)
class Transaction:
    source: SourceRef
    key: PoolKey
    trade_date: date
    side: str
    quantity: Decimal
    gross: Decimal
    fees: Decimal
    account_id: str
    currency: str = 'GBP'
    instrument: str = 'ordinary_share'
    event: str = 'ordinary_trade'
    unresolved_conflict: bool = False


@dataclass(frozen=True)
class Coverage:
    history_start: date
    complete_through: date
    zero_position_confirmed: bool
    uk_resident_confirmed: bool
    opening_positions_complete_confirmed: bool = False


@dataclass(frozen=True)
class OpeningPoolPosition:
    """Caller-reviewed pool quantity and cost at the complete-history start."""
    key: PoolKey
    as_of: date
    quantity: Decimal
    cost: Decimal
    provenance: str
    confirmed: bool


@dataclass(frozen=True)
class Match:
    rule: str
    quantity: Decimal
    cost: Decimal
    acquisition_date: Optional[date]
    source_refs: Tuple[SourceRef, ...]
    pool_movement_index: Optional[int] = None
    opening_provenance: Tuple[str, ...] = ()


@dataclass(frozen=True)
class Disposal:
    key: PoolKey
    trade_date: date
    source_refs: Tuple[SourceRef, ...]
    quantity: Decimal
    gross_proceeds: Decimal
    disposal_fees: Decimal
    allowable_cost: Decimal
    gain: Decimal
    matches: Tuple[Match, ...]


@dataclass(frozen=True)
class PoolMovement:
    key: PoolKey
    trade_date: date
    kind: str
    source_refs: Tuple[SourceRef, ...]
    quantity_before: Decimal
    cost_before: Decimal
    quantity_change: Decimal
    cost_change: Decimal
    quantity_after: Decimal
    cost_after: Decimal
    opening_provenance: Tuple[str, ...] = ()
    disposal_specific_cost: Decimal = Decimal(0)


@dataclass(frozen=True)
class PoolSnapshot:
    key: PoolKey
    as_of: date
    quantity: Decimal
    cost: Decimal
    source_refs: Tuple[SourceRef, ...]
    opening_provenance: Tuple[str, ...] = ()


@dataclass(frozen=True)
class AcquisitionBalance:
    key: PoolKey
    trade_date: date
    source_refs: Tuple[SourceRef, ...]
    quantity: Decimal
    cost: Decimal
    matched_quantity: Decimal
    matched_cost: Decimal
    pool_quantity: Decimal
    pool_cost: Decimal
    lookahead_quantity: Decimal
    lookahead_cost: Decimal


@dataclass(frozen=True)
class LookaheadReservation:
    key: PoolKey
    trade_date: date
    acquisition_refs: Tuple[SourceRef, ...]
    disposal_refs: Tuple[SourceRef, ...]
    quantity: Decimal
    cost: Decimal


@dataclass(frozen=True)
class Calculation:
    inputs: Tuple[Transaction, ...]
    coverage: Coverage
    disposals_through: date
    disposals: Tuple[Disposal, ...]
    pool_movements: Tuple[PoolMovement, ...]
    closing_pools: Tuple[PoolSnapshot, ...]
    acquisition_balances: Tuple[AcquisitionBalance, ...]
    lookahead_reservations: Tuple[LookaheadReservation, ...]
    opening_positions: Tuple[OpeningPoolPosition, ...] = ()
    quantity_basis: str = 'source_date_units'
