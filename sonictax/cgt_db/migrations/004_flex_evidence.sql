CREATE TABLE flex_statements (
    file_id INTEGER NOT NULL REFERENCES imported_files(id),
    statement_index INTEGER NOT NULL CHECK(statement_index > 0),
    attributes_json TEXT NOT NULL CHECK(json_valid(attributes_json)),
    sections_json TEXT NOT NULL CHECK(json_valid(sections_json)),
    primary_rows_json TEXT NOT NULL CHECK(json_valid(primary_rows_json)),
    PRIMARY KEY(file_id, statement_index)
) WITHOUT ROWID;

CREATE TABLE flex_supporting_rows (
    file_id INTEGER NOT NULL,
    statement_index INTEGER NOT NULL,
    row_index INTEGER NOT NULL CHECK(row_index > 0),
    source_locator TEXT NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('order', 'ancillary')),
    tag TEXT NOT NULL,
    attributes_json TEXT NOT NULL CHECK(json_valid(attributes_json)),
    FOREIGN KEY(file_id, statement_index) REFERENCES flex_statements(file_id, statement_index),
    PRIMARY KEY(file_id, statement_index, row_index),
    UNIQUE(file_id, source_locator)
) WITHOUT ROWID;

CREATE TABLE flex_evidence_proofs (
    file_id INTEGER PRIMARY KEY REFERENCES imported_files(id),
    projection_sha256 TEXT NOT NULL CHECK(length(projection_sha256) = 64)
);

CREATE TRIGGER immutable_flex_statements_update BEFORE UPDATE ON flex_statements
BEGIN SELECT RAISE(ABORT, 'Flex statement evidence is immutable'); END;
CREATE TRIGGER immutable_flex_statements_delete BEFORE DELETE ON flex_statements
BEGIN SELECT RAISE(ABORT, 'Flex statement evidence is immutable'); END;
CREATE TRIGGER immutable_flex_supporting_rows_update BEFORE UPDATE ON flex_supporting_rows
BEGIN SELECT RAISE(ABORT, 'Flex supporting evidence is immutable'); END;
CREATE TRIGGER immutable_flex_supporting_rows_delete BEFORE DELETE ON flex_supporting_rows
BEGIN SELECT RAISE(ABORT, 'Flex supporting evidence is immutable'); END;
CREATE TRIGGER immutable_flex_evidence_proofs_update BEFORE UPDATE ON flex_evidence_proofs
BEGIN SELECT RAISE(ABORT, 'Flex import proofs are immutable'); END;
CREATE TRIGGER immutable_flex_evidence_proofs_delete BEFORE DELETE ON flex_evidence_proofs
BEGIN SELECT RAISE(ABORT, 'Flex import proofs are immutable'); END;
