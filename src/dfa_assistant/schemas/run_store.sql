-- Run Record Store, schema version 1 (A2 sections 7.3 and 7.9).
-- One SQLite file per carrier. Nothing is ever deleted. Rows are append-only;
-- the only in-place changes allowed are the status-type columns that a
-- reviewer action changes (A2 7.3), and the triggers below enforce that.

PRAGMA foreign_keys = ON;

CREATE TABLE runs (
    run_id            TEXT PRIMARY KEY,
    driver_ref        TEXT NOT NULL,
    driver_class      TEXT NOT NULL CHECK (driver_class IN ('cdl', 'non_cdl')),
    medical_variance  INTEGER NOT NULL CHECK (medical_variance IN (0, 1)),
    evaluation_date   TEXT NOT NULL,
    folder_path       TEXT NOT NULL,
    rule_set_path     TEXT NOT NULL,
    model_id          TEXT,
    model_version     TEXT,
    prompt_version    TEXT,
    created_at        TEXT NOT NULL
);

-- The rule set is pinned once, at Preparation, after it validates (PR-03).
-- The sha256 lets a later step detect a rule-set file edited mid-run.
CREATE TABLE rule_set_pins (
    run_id            TEXT PRIMARY KEY REFERENCES runs(run_id),
    rule_set_id       TEXT NOT NULL,
    rule_set_version  TEXT NOT NULL,
    rule_set_sha256   TEXT NOT NULL,
    pinned_at         TEXT NOT NULL
);

-- How the run was prepared: which OCR engine and version, with which settings (A2 7.9).
CREATE TABLE preparations (
    run_id        TEXT PRIMARY KEY REFERENCES runs(run_id),
    ocr_engine    TEXT NOT NULL,
    ocr_version   TEXT NOT NULL,
    settings      TEXT NOT NULL,
    prepared_at   TEXT NOT NULL
);

-- Page anchors: one row per page of each readable document. Only OCR statistics
-- are kept, never the recognised text (NFR-02: no copy of personal data).
CREATE TABLE pages (
    doc_id      TEXT NOT NULL REFERENCES documents(doc_id),
    page        INTEGER NOT NULL,
    words       INTEGER NOT NULL,
    good_words  INTEGER NOT NULL,
    mean_conf   REAL,
    usable      INTEGER NOT NULL CHECK (usable IN (0, 1)),
    error       TEXT,
    PRIMARY KEY (doc_id, page)
);

-- Which model produced the run's candidate values, how, and with which prompt (FR-07, NFR-13).
CREATE TABLE extractions (
    run_id          TEXT PRIMARY KEY REFERENCES runs(run_id),
    model_id        TEXT NOT NULL,
    model_version   TEXT NOT NULL,
    mode            TEXT NOT NULL CHECK (mode IN ('live', 'recording', 'replay')),
    runtime         TEXT,
    prompt_version  TEXT NOT NULL,
    extracted_at    TEXT NOT NULL
);

-- The run's state is the latest row here; history is never rewritten.
CREATE TABLE run_state_log (
    seq          INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id       TEXT NOT NULL REFERENCES runs(run_id),
    state        TEXT NOT NULL,
    halt_reason  TEXT,
    detail       TEXT,
    at           TEXT NOT NULL
);

CREATE TABLE documents (
    doc_id       TEXT PRIMARY KEY,
    run_id       TEXT NOT NULL REFERENCES runs(run_id),
    filename     TEXT NOT NULL,
    file_type    TEXT NOT NULL,
    size_bytes   INTEGER NOT NULL,
    sha256       TEXT NOT NULL,
    read_state   TEXT NOT NULL CHECK (read_state IN ('readable', 'unreadable')),
    read_reason  TEXT,
    page_count   INTEGER,
    registered_at TEXT NOT NULL,
    UNIQUE (run_id, filename)
);

CREATE TABLE candidate_values (
    value_id     TEXT PRIMARY KEY,
    run_id       TEXT NOT NULL REFERENCES runs(run_id),
    doc_id       TEXT NOT NULL REFERENCES documents(doc_id),
    page         INTEGER NOT NULL,
    field        TEXT NOT NULL,
    value        TEXT NOT NULL,
    origin       TEXT NOT NULL CHECK (origin IN ('model', 'reviewer')),
    model_id     TEXT,
    status       TEXT NOT NULL CHECK (status IN ('candidate', 'accepted', 'corrected', 'rejected')),
    flags        TEXT,
    round        INTEGER NOT NULL,
    replaces     TEXT REFERENCES candidate_values(value_id)
);

CREATE TABLE unresolved_entries (
    entry_id      TEXT PRIMARY KEY,
    run_id        TEXT NOT NULL REFERENCES runs(run_id),
    doc_id        TEXT REFERENCES documents(doc_id),
    reason        TEXT NOT NULL CHECK (reason IN ('unclassified', 'extraction_failed', 'schema_failure', 'no_page_reference', 'value_rejected')),
    affected_item TEXT,
    detail        TEXT
);

CREATE TABLE findings (
    finding_id      TEXT PRIMARY KEY,
    run_id          TEXT NOT NULL REFERENCES runs(run_id),
    round           INTEGER NOT NULL,
    rule_id         TEXT,
    doc_id          TEXT REFERENCES documents(doc_id),
    citation        TEXT NOT NULL,
    outcome         TEXT NOT NULL CHECK (outcome IN ('satisfied', 'missing', 'out_of_date', 'unresolved', 'unreadable')),
    severity        TEXT CHECK (severity IN ('recordkeeping', 'disqualifying')),
    statement       TEXT NOT NULL,
    action_required TEXT,
    anchors         TEXT NOT NULL,
    status          TEXT NOT NULL CHECK (status IN ('candidate', 'accepted', 'corrected', 'rejected')),
    governing_doc   TEXT REFERENCES documents(doc_id),
    superseded      TEXT NOT NULL DEFAULT '[]',
    linked          TEXT NOT NULL DEFAULT '[]',
    CHECK ((rule_id IS NULL) <> (outcome <> 'unreadable'))
);

-- One row per evaluation round: when it ran and which readable documents no rule used.
CREATE TABLE evaluation_rounds (
    run_id        TEXT NOT NULL REFERENCES runs(run_id),
    round         INTEGER NOT NULL,
    unmatched     TEXT NOT NULL,
    evaluated_at  TEXT NOT NULL,
    PRIMARY KEY (run_id, round)
);

-- A reviewer's statement that an unreadable file appears to be a required item (FR-22).
CREATE TABLE item_links (
    link_id   INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id    TEXT NOT NULL REFERENCES runs(run_id),
    rule_id   TEXT NOT NULL,
    doc_id    TEXT NOT NULL REFERENCES documents(doc_id),
    reviewer  TEXT NOT NULL,
    reason    TEXT,
    at        TEXT NOT NULL,
    UNIQUE (run_id, doc_id)
);

CREATE TABLE review_actions (
    action_id    INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id       TEXT NOT NULL REFERENCES runs(run_id),
    item_kind    TEXT NOT NULL CHECK (item_kind IN ('value', 'finding')),
    item_id      TEXT NOT NULL,
    action       TEXT NOT NULL CHECK (action IN ('accept', 'correct', 'reject')),
    prior_value  TEXT,
    new_value    TEXT,
    reason       TEXT,
    reviewer     TEXT NOT NULL,
    at           TEXT NOT NULL,
    CHECK (action = 'accept' OR (reason IS NOT NULL AND length(trim(reason)) > 0))
);

-- Nothing is deleted during a run's life.
CREATE TRIGGER no_delete_runs BEFORE DELETE ON runs BEGIN SELECT RAISE(ABORT, 'append-only: runs'); END;
CREATE TRIGGER no_delete_pins BEFORE DELETE ON rule_set_pins BEGIN SELECT RAISE(ABORT, 'append-only: rule_set_pins'); END;
CREATE TRIGGER no_delete_preparations BEFORE DELETE ON preparations BEGIN SELECT RAISE(ABORT, 'append-only: preparations'); END;
CREATE TRIGGER no_delete_pages BEFORE DELETE ON pages BEGIN SELECT RAISE(ABORT, 'append-only: pages'); END;
CREATE TRIGGER no_delete_extractions BEFORE DELETE ON extractions BEGIN SELECT RAISE(ABORT, 'append-only: extractions'); END;
CREATE TRIGGER no_delete_state BEFORE DELETE ON run_state_log BEGIN SELECT RAISE(ABORT, 'append-only: run_state_log'); END;
CREATE TRIGGER no_delete_documents BEFORE DELETE ON documents BEGIN SELECT RAISE(ABORT, 'append-only: documents'); END;
CREATE TRIGGER no_delete_values BEFORE DELETE ON candidate_values BEGIN SELECT RAISE(ABORT, 'append-only: candidate_values'); END;
CREATE TRIGGER no_delete_unresolved BEFORE DELETE ON unresolved_entries BEGIN SELECT RAISE(ABORT, 'append-only: unresolved_entries'); END;
CREATE TRIGGER no_delete_findings BEFORE DELETE ON findings BEGIN SELECT RAISE(ABORT, 'append-only: findings'); END;
CREATE TRIGGER no_delete_rounds BEFORE DELETE ON evaluation_rounds BEGIN SELECT RAISE(ABORT, 'append-only: evaluation_rounds'); END;
CREATE TRIGGER no_delete_links BEFORE DELETE ON item_links BEGIN SELECT RAISE(ABORT, 'append-only: item_links'); END;
CREATE TRIGGER no_delete_actions BEFORE DELETE ON review_actions BEGIN SELECT RAISE(ABORT, 'append-only: review_actions'); END;

-- Records that are never changed.
CREATE TRIGGER no_update_runs BEFORE UPDATE ON runs BEGIN SELECT RAISE(ABORT, 'immutable: runs'); END;
CREATE TRIGGER no_update_pins BEFORE UPDATE ON rule_set_pins BEGIN SELECT RAISE(ABORT, 'immutable: rule_set_pins'); END;
CREATE TRIGGER no_update_preparations BEFORE UPDATE ON preparations BEGIN SELECT RAISE(ABORT, 'immutable: preparations'); END;
CREATE TRIGGER no_update_pages BEFORE UPDATE ON pages BEGIN SELECT RAISE(ABORT, 'immutable: pages'); END;
CREATE TRIGGER no_update_extractions BEFORE UPDATE ON extractions BEGIN SELECT RAISE(ABORT, 'immutable: extractions'); END;
CREATE TRIGGER no_update_state BEFORE UPDATE ON run_state_log BEGIN SELECT RAISE(ABORT, 'immutable: run_state_log'); END;
CREATE TRIGGER no_update_rounds BEFORE UPDATE ON evaluation_rounds BEGIN SELECT RAISE(ABORT, 'immutable: evaluation_rounds'); END;
CREATE TRIGGER no_update_links BEFORE UPDATE ON item_links BEGIN SELECT RAISE(ABORT, 'immutable: item_links'); END;
CREATE TRIGGER no_update_unresolved BEFORE UPDATE ON unresolved_entries BEGIN SELECT RAISE(ABORT, 'immutable: unresolved_entries'); END;
CREATE TRIGGER no_update_actions BEFORE UPDATE ON review_actions BEGIN SELECT RAISE(ABORT, 'immutable: review_actions'); END;

-- A document may only be downgraded, readable -> unreadable with a reason, when
-- Preparation finds no usable text (A2 7.7). Nothing else about it changes.
CREATE TRIGGER documents_downgrade_only BEFORE UPDATE ON documents
WHEN NOT (OLD.read_state = 'readable' AND NEW.read_state = 'unreadable' AND NEW.read_reason IS NOT NULL
  AND NEW.doc_id IS OLD.doc_id AND NEW.run_id IS OLD.run_id AND NEW.filename IS OLD.filename
  AND NEW.file_type IS OLD.file_type AND NEW.size_bytes IS OLD.size_bytes AND NEW.sha256 IS OLD.sha256
  AND NEW.registered_at IS OLD.registered_at)
BEGIN SELECT RAISE(ABORT, 'documents: only a readable -> unreadable downgrade with a reason is allowed'); END;

-- A value's status may change; nothing else about it may (a correction is a new row).
CREATE TRIGGER value_status_only BEFORE UPDATE ON candidate_values
WHEN NEW.value_id IS NOT OLD.value_id OR NEW.run_id IS NOT OLD.run_id OR NEW.doc_id IS NOT OLD.doc_id
  OR NEW.page IS NOT OLD.page OR NEW.field IS NOT OLD.field OR NEW.value IS NOT OLD.value
  OR NEW.origin IS NOT OLD.origin OR NEW.model_id IS NOT OLD.model_id OR NEW.flags IS NOT OLD.flags
  OR NEW.round IS NOT OLD.round OR NEW.replaces IS NOT OLD.replaces
BEGIN SELECT RAISE(ABORT, 'only status may change on candidate_values'); END;

-- A finding's status, severity, and action text may change (A2 7.3); its outcome and citation may not (PR-17).
CREATE TRIGGER finding_review_fields_only BEFORE UPDATE ON findings
WHEN NEW.finding_id IS NOT OLD.finding_id OR NEW.run_id IS NOT OLD.run_id OR NEW.round IS NOT OLD.round
  OR NEW.rule_id IS NOT OLD.rule_id OR NEW.doc_id IS NOT OLD.doc_id OR NEW.citation IS NOT OLD.citation
  OR NEW.outcome IS NOT OLD.outcome OR NEW.statement IS NOT OLD.statement OR NEW.anchors IS NOT OLD.anchors
  OR NEW.governing_doc IS NOT OLD.governing_doc OR NEW.superseded IS NOT OLD.superseded OR NEW.linked IS NOT OLD.linked
BEGIN SELECT RAISE(ABORT, 'only status, severity, and action may change on findings'); END;
