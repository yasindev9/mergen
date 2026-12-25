-- mergen initial schema (0001_initial.sql)
-- Three separated layers: raw_records -> processed (5 objects) -> derived_metrics.

CREATE TABLE schema_migrations (
    version         TEXT PRIMARY KEY,
    checksum        TEXT NOT NULL,
    applied_at      TEXT NOT NULL
);

CREATE TABLE sync_runs (
    run_id          TEXT PRIMARY KEY,
    command         TEXT NOT NULL,
    started_at      TEXT NOT NULL,
    finished_at     TEXT,
    status          TEXT NOT NULL,
    params_json     TEXT NOT NULL,
    summary_json    TEXT
);

CREATE TABLE sync_state (
    adapter_id          TEXT PRIMARY KEY,
    last_cursor         TEXT,
    last_success_at     TEXT,
    last_record_date    TEXT,
    avg_batch_count     REAL,
    health_status       TEXT NOT NULL,
    last_error_code     TEXT,
    last_error_message  TEXT
);

CREATE TABLE file_drop_log (
    file_sha256     TEXT PRIMARY KEY,
    adapter_id      TEXT NOT NULL,
    filename        TEXT NOT NULL,
    status          TEXT NOT NULL,
    error_message   TEXT,
    processed_at    TEXT NOT NULL
);

CREATE TABLE raw_records (
    id                  TEXT PRIMARY KEY,
    adapter_id          TEXT NOT NULL,
    slot                TEXT NOT NULL,
    source_record_id    TEXT NOT NULL,
    content_hash        TEXT NOT NULL,
    source_url          TEXT NOT NULL,
    effective_date      TEXT,
    published_at        TEXT,
    fetched_at          TEXT NOT NULL,
    payload_format      TEXT NOT NULL,
    payload             TEXT NOT NULL,
    parse_status        TEXT NOT NULL DEFAULT 'pending',
    parse_error_code    TEXT,
    parse_error_msg     TEXT,
    supersedes_id       TEXT REFERENCES raw_records(id),
    UNIQUE (adapter_id, source_record_id, content_hash)
);

CREATE TABLE entities (
    id                  TEXT PRIMARY KEY,
    entity_type         TEXT NOT NULL,
    canonical_name      TEXT NOT NULL,
    normalized_name     TEXT NOT NULL,
    primary_code        TEXT,
    country             TEXT DEFAULT 'TR',
    created_from_raw_id TEXT REFERENCES raw_records(id),
    created_at          TEXT NOT NULL
);

CREATE TABLE entity_aliases (
    id                  TEXT PRIMARY KEY,
    source_entity_id    TEXT NOT NULL REFERENCES entities(id),
    canonical_entity_id TEXT NOT NULL REFERENCES entities(id),
    alias_text          TEXT NOT NULL,
    match_method        TEXT NOT NULL,
    match_score         REAL,
    is_active           INTEGER NOT NULL DEFAULT 1,
    created_at          TEXT NOT NULL
);

CREATE TABLE entity_reviews (
    id                  TEXT PRIMARY KEY,
    left_entity_id      TEXT NOT NULL REFERENCES entities(id),
    right_entity_id     TEXT NOT NULL REFERENCES entities(id),
    match_method        TEXT NOT NULL,
    match_score         REAL NOT NULL,
    status              TEXT NOT NULL,
    decided_at          TEXT,
    note                TEXT
);

CREATE TABLE events (
    id                  TEXT PRIMARY KEY,
    event_type          TEXT NOT NULL,
    title               TEXT NOT NULL,
    summary             TEXT,
    primary_entity_id   TEXT REFERENCES entities(id),
    effective_date      TEXT,
    published_at        TEXT NOT NULL,
    fetched_at          TEXT NOT NULL,
    raw_record_id       TEXT NOT NULL REFERENCES raw_records(id),
    supersedes_id       TEXT REFERENCES events(id)
);

CREATE TABLE edges (
    id                  TEXT PRIMARY KEY,
    src_entity_id       TEXT NOT NULL REFERENCES entities(id),
    dst_entity_id       TEXT NOT NULL REFERENCES entities(id),
    relation_type       TEXT NOT NULL,
    valid_from          TEXT NOT NULL,
    valid_to            TEXT,
    published_at        TEXT NOT NULL,
    fetched_at          TEXT NOT NULL,
    source_scope        TEXT NOT NULL,
    raw_record_id       TEXT NOT NULL REFERENCES raw_records(id)
);

CREATE TABLE observations (
    id                  TEXT PRIMARY KEY,
    subject_type        TEXT NOT NULL,
    subject_id          TEXT NOT NULL,
    metric_name         TEXT NOT NULL,
    value_num           REAL NOT NULL,
    unit                TEXT NOT NULL,
    currency            TEXT,
    price_adjustment    TEXT NOT NULL DEFAULT 'not_applicable',
    effective_date      TEXT NOT NULL,
    published_at        TEXT NOT NULL,
    fetched_at          TEXT NOT NULL,
    raw_record_id       TEXT NOT NULL REFERENCES raw_records(id)
);

CREATE TABLE evidence (
    id                  TEXT PRIMARY KEY,
    adapter_id          TEXT NOT NULL,
    source_url          TEXT NOT NULL,
    published_at        TEXT NOT NULL,
    fetched_at          TEXT NOT NULL,
    raw_excerpt         TEXT NOT NULL,
    content_hash        TEXT NOT NULL
);

CREATE TABLE record_evidence (
    record_type         TEXT NOT NULL,
    record_id           TEXT NOT NULL,
    evidence_id         TEXT NOT NULL REFERENCES evidence(id),
    PRIMARY KEY (record_type, record_id, evidence_id)
);

CREATE TABLE derived_metrics (
    id                  TEXT PRIMARY KEY,
    entity_id           TEXT REFERENCES entities(id),
    metric_name         TEXT NOT NULL,
    status              TEXT NOT NULL,
    value_num           REAL,
    value_json          TEXT,
    reason              TEXT,
    suggested_alt       TEXT,
    method              TEXT NOT NULL,
    window_start        TEXT,
    window_end          TEXT,
    as_of               TEXT NOT NULL,
    params_json         TEXT NOT NULL,
    lineage_json        TEXT NOT NULL,
    computed_at         TEXT NOT NULL,
    sync_run_id         TEXT REFERENCES sync_runs(run_id)
);

-- Full-text search virtual tables
CREATE VIRTUAL TABLE entities_fts USING fts5(
    entity_id UNINDEXED,
    canonical_name,
    normalized_name,
    primary_code
);

CREATE VIRTUAL TABLE evidence_fts USING fts5(
    evidence_id UNINDEXED,
    raw_excerpt
);

-- Core indexes
CREATE INDEX idx_raw_records_adapter_status ON raw_records(adapter_id, parse_status);
CREATE INDEX idx_entities_code ON entities(primary_code);
CREATE INDEX idx_entities_norm_name ON entities(normalized_name);
CREATE INDEX idx_entity_aliases_src ON entity_aliases(source_entity_id, is_active);
CREATE INDEX idx_events_entity_pub ON events(primary_entity_id, published_at);
CREATE INDEX idx_edges_src_rel_valid ON edges(src_entity_id, relation_type, valid_from, valid_to);
CREATE INDEX idx_edges_dst_rel ON edges(dst_entity_id, relation_type);
CREATE INDEX idx_observations_lookup ON observations(subject_type, subject_id, metric_name, effective_date);
CREATE INDEX idx_derived_metrics_lookup ON derived_metrics(entity_id, metric_name, as_of);
