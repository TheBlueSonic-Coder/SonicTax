CREATE TABLE option_share_bridges (
    id INTEGER PRIMARY KEY,
    assignment_transaction_id INTEGER NOT NULL,
    assignment_version_id INTEGER NOT NULL,
    share_transaction_id INTEGER NOT NULL,
    share_version_id INTEGER NOT NULL,
    linked_share_quantity TEXT NOT NULL,
    adjustment_target TEXT NOT NULL CHECK(adjustment_target IN ('acquisition_cost','disposal_proceeds')),
    review_status TEXT NOT NULL CHECK(review_status IN ('pending','approved','exception')),
    review_reason TEXT NOT NULL,
    FOREIGN KEY(assignment_version_id, assignment_transaction_id)
        REFERENCES source_versions(id, transaction_id),
    FOREIGN KEY(share_version_id, share_transaction_id)
        REFERENCES source_versions(id, transaction_id),
    UNIQUE(assignment_version_id, share_version_id),
    CHECK(length(trim(linked_share_quantity)) > 0),
    CHECK(length(trim(review_reason)) > 0)
);

CREATE TABLE option_premium_allocations (
    id INTEGER PRIMARY KEY,
    bridge_id INTEGER NOT NULL REFERENCES option_share_bridges(id),
    premium_transaction_id INTEGER NOT NULL,
    premium_version_id INTEGER NOT NULL,
    source_currency TEXT NOT NULL,
    source_amount TEXT NOT NULL,
    allocated_source_amount TEXT NOT NULL,
    fx_rate TEXT NOT NULL,
    fx_rate_date TEXT NOT NULL,
    fx_rate_source TEXT NOT NULL,
    gbp_adjustment TEXT NOT NULL,
    allocation_method TEXT NOT NULL,
    FOREIGN KEY(premium_version_id, premium_transaction_id)
        REFERENCES source_versions(id, transaction_id),
    UNIQUE(bridge_id, premium_version_id),
    CHECK(length(trim(source_currency)) = 3),
    CHECK(length(trim(source_amount)) > 0),
    CHECK(length(trim(allocated_source_amount)) > 0),
    CHECK(length(trim(fx_rate)) > 0),
    CHECK(length(trim(fx_rate_date)) > 0),
    CHECK(length(trim(fx_rate_source)) > 0),
    CHECK(length(trim(gbp_adjustment)) > 0),
    CHECK(length(trim(allocation_method)) > 0)
);

CREATE TRIGGER validate_option_share_bridge_insert
BEFORE INSERT ON option_share_bridges
WHEN NOT EXISTS(
    SELECT 1 FROM broker_transactions a JOIN broker_trades sa ON sa.transaction_id=a.id
    JOIN broker_transactions s ON s.id=NEW.share_transaction_id
    JOIN broker_trades ss ON ss.transaction_id=s.id
    WHERE a.id=NEW.assignment_transaction_id AND a.kind='trade'
      AND s.kind='trade' AND a.account_id=s.account_id
)
BEGIN SELECT RAISE(ABORT, 'option/share bridge must link trades in one account'); END;

CREATE TRIGGER validate_option_premium_allocation_insert
BEFORE INSERT ON option_premium_allocations
WHEN NOT EXISTS(
    SELECT 1 FROM broker_transactions t JOIN broker_trades b ON b.transaction_id=t.id
    WHERE t.id=NEW.premium_transaction_id AND t.kind='trade'
)
BEGIN SELECT RAISE(ABORT, 'option premium allocation must reference a trade'); END;

CREATE TRIGGER immutable_option_share_bridge_delete
BEFORE DELETE ON option_share_bridges
BEGIN SELECT RAISE(ABORT, 'reviewed bridge records are immutable'); END;
CREATE TRIGGER immutable_option_premium_allocation_update
BEFORE UPDATE ON option_premium_allocations
BEGIN SELECT RAISE(ABORT, 'reviewed bridge records are immutable'); END;
CREATE TRIGGER immutable_option_premium_allocation_delete
BEFORE DELETE ON option_premium_allocations
BEGIN SELECT RAISE(ABORT, 'reviewed bridge records are immutable'); END;
