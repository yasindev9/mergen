"""Thin parameterized SQLite repositories keeping upper layers SQL-free."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Sequence
from datetime import date, timedelta
from typing import Any

from mergen.domain.errors import EngineError, ReadOnlyViolationError, StorageError
from mergen.domain.models import (
    DerivedMetric,
    Edge,
    Entity,
    EntityAlias,
    Event,
    Evidence,
    Observation,
    ParseStatus,
    RawRecord,
    RunStatus,
    SubjectType,
    SyncRun,
    SyncState,
)


def _translate_sqlite_error(exc: sqlite3.Error, context: str) -> EngineError:
    msg = str(exc).lower()
    if "readonly" in msg or "attempt to write" in msg or "read-only" in msg:
        return ReadOnlyViolationError(f"Salt okunur bağlantıda yazma engellendi ({context}): {exc}")
    return StorageError(f"Depolama hatası ({context}): {exc}")


class _BaseRepository:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def _exec(
        self,
        sql: str,
        params: Sequence[Any] = (),
        *,
        context: str = "query",
    ) -> sqlite3.Cursor:
        try:
            return self._conn.execute(sql, params)
        except sqlite3.Error as exc:
            raise _translate_sqlite_error(exc, context) from exc


class RawRecordRepository(_BaseRepository):
    """Stores unmodified records downloaded by `mergen sync`."""

    def upsert(self, record: RawRecord) -> bool:
        """Insert a raw record if absent. Returns True when a new row was inserted."""
        cursor = self._exec(
            """
            INSERT OR IGNORE INTO raw_records (
                id, adapter_id, slot, source_record_id, content_hash,
                source_url, effective_date, published_at, fetched_at,
                payload_format, payload, parse_status, parse_error_code,
                parse_error_msg, supersedes_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                record.id,
                record.adapter_id,
                record.slot,
                record.source_record_id,
                record.content_hash,
                record.source_url,
                record.effective_date,
                record.published_at,
                record.fetched_at,
                record.payload_format,
                record.payload,
                record.parse_status,
                record.parse_error_code,
                record.parse_error_msg,
                record.supersedes_id,
            ),
            context="raw_records.upsert",
        )
        return cursor.rowcount > 0

    def get_by_id(self, record_id: str) -> RawRecord | None:
        row = self._exec(
            "SELECT * FROM raw_records WHERE id = ?",
            (record_id,),
            context="raw_records.get_by_id",
        ).fetchone()
        return RawRecord(**dict(row)) if row else None

    def list_by_status(
        self,
        status: ParseStatus = "pending",
        *,
        adapter_id: str | None = None,
        limit: int = 500,
    ) -> list[RawRecord]:
        if adapter_id is not None:
            rows = self._exec(
                """
                SELECT * FROM raw_records
                WHERE parse_status = ? AND adapter_id = ?
                ORDER BY fetched_at ASC, id ASC
                LIMIT ?
                """,
                (status, adapter_id, limit),
                context="raw_records.list_by_status",
            ).fetchall()
        else:
            rows = self._exec(
                """
                SELECT * FROM raw_records
                WHERE parse_status = ?
                ORDER BY fetched_at ASC, id ASC
                LIMIT ?
                """,
                (status, limit),
                context="raw_records.list_by_status",
            ).fetchall()
        return [RawRecord(**dict(r)) for r in rows]

    def list_source_record_ids(self, adapter_id: str) -> set[str]:
        """Return existing source_record_id values for skip_existing fast sync."""
        rows = self._exec(
            "SELECT DISTINCT source_record_id FROM raw_records WHERE adapter_id = ?",
            (adapter_id,),
            context="raw_records.list_source_record_ids",
        ).fetchall()
        return {str(r["source_record_id"]) for r in rows}

    def count_distinct_records(self, adapter_id: str) -> int:
        """Return unique source_record_id count stored for an adapter."""
        row = self._exec(
            "SELECT COUNT(DISTINCT source_record_id) AS cnt FROM raw_records WHERE adapter_id = ?",
            (adapter_id,),
            context="raw_records.count_distinct_records",
        ).fetchone()
        return int(row["cnt"]) if row else 0

    def mark_status(
        self,
        record_id: str,
        status: ParseStatus,
        *,
        error_code: str | None = None,
        error_msg: str | None = None,
    ) -> None:
        self._exec(
            """
            UPDATE raw_records
            SET parse_status = ?, parse_error_code = ?, parse_error_msg = ?
            WHERE id = ?
            """,
            (status, error_code, error_msg, record_id),
            context="raw_records.mark_status",
        )


class EntityRepository(_BaseRepository):
    """Stores entities, reversible aliases, and FTS5 index entries."""

    SOURCE_QUALITY_OCR = 10
    SOURCE_QUALITY_DIGITAL = 20
    SOURCE_QUALITY_OFFICIAL = 25

    def _existing_source_quality(self, created_from_raw_id: str | None) -> int:
        if not created_from_raw_id:
            return self.SOURCE_QUALITY_OCR
        raw_row = self._exec(
            "SELECT adapter_id, payload FROM raw_records WHERE id = ?",
            (created_from_raw_id,),
            context="entities.source_quality",
        ).fetchone()
        if raw_row is None:
            return self.SOURCE_QUALITY_OCR
        if str(raw_row["adapter_id"]) == "tr_kap_oda":
            return self.SOURCE_QUALITY_OFFICIAL
        if str(raw_row["adapter_id"]) == "tr_kap":
            try:
                meta = json.loads(str(raw_row["payload"]))
                if str(meta.get("extraction_method") or "").lower() == "rapidocr":
                    return self.SOURCE_QUALITY_OCR
            except (json.JSONDecodeError, TypeError):
                return self.SOURCE_QUALITY_OCR
        return self.SOURCE_QUALITY_DIGITAL

    def _has_manual_override(self, entity_id: str) -> bool:
        row = self._exec(
            """
            SELECT 1 FROM entity_aliases
            WHERE source_entity_id = ?
              AND canonical_entity_id = ?
              AND match_method = 'manual_review'
              AND is_active = 1
            LIMIT 1
            """,
            (entity_id, entity_id),
            context="entities.manual_override",
        ).fetchone()
        return row is not None

    def upsert(self, entity: Entity, *, source_quality: int | None = None) -> None:
        incoming_q = (
            source_quality if source_quality is not None else self.SOURCE_QUALITY_DIGITAL
        )
        existing = self._exec(
            "SELECT created_from_raw_id, canonical_name FROM entities WHERE id = ?",
            (entity.id,),
            context="entities.exists",
        ).fetchone()

        if existing is not None:
            # Never overwrite manual user corrections or higher-quality digital text with OCR.
            if self._has_manual_override(entity.id):
                return
            current_q = self._existing_source_quality(
                str(existing["created_from_raw_id"]) if existing["created_from_raw_id"] else None
            )
            if incoming_q < current_q:
                return
            # Never clobber a rich official name with a bare ticker-only placeholder.
            existing_name = str(existing["canonical_name"] or "").strip()
            incoming_name = entity.canonical_name.strip()
            keep_existing_name = (
                bool(existing_name)
                and entity.primary_code is not None
                and incoming_name.upper() == entity.primary_code.upper()
                and existing_name.upper() != entity.primary_code.upper()
            )
            if keep_existing_name:
                return
            self._exec(
                """
                UPDATE entities
                SET canonical_name = ?,
                    normalized_name = ?,
                    primary_code = COALESCE(?, primary_code),
                    created_from_raw_id = COALESCE(?, created_from_raw_id)
                WHERE id = ?
                """,
                (
                    entity.canonical_name,
                    entity.normalized_name,
                    entity.primary_code,
                    entity.created_from_raw_id,
                    entity.id,
                ),
                context="entities.upsert_update",
            )
        else:
            self._exec(
                """
                INSERT INTO entities (
                    id, entity_type, canonical_name, normalized_name,
                    primary_code, country, created_from_raw_id, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    entity.id,
                    entity.entity_type,
                    entity.canonical_name,
                    entity.normalized_name,
                    entity.primary_code,
                    entity.country,
                    entity.created_from_raw_id,
                    entity.created_at,
                ),
                context="entities.upsert_insert",
            )
        self._exec(
            "DELETE FROM entities_fts WHERE entity_id = ?",
            (entity.id,),
            context="entities_fts.delete",
        )
        self._exec(
            """
            INSERT INTO entities_fts (entity_id, canonical_name, normalized_name, primary_code)
            VALUES (?, ?, ?, ?)
            """,
            (entity.id, entity.canonical_name, entity.normalized_name, entity.primary_code or ""),
            context="entities_fts.insert",
        )

    def get_by_id(self, entity_id: str) -> Entity | None:
        row = self._exec(
            "SELECT * FROM entities WHERE id = ?",
            (entity_id,),
            context="entities.get_by_id",
        ).fetchone()
        return Entity(**dict(row)) if row else None

    def find_by_code(self, code: str) -> Entity | None:
        row = self._exec(
            "SELECT * FROM entities WHERE primary_code = ? ORDER BY id ASC LIMIT 1",
            (code.strip().upper(),),
            context="entities.find_by_code",
        ).fetchone()
        return Entity(**dict(row)) if row else None

    def search_fts(self, query: str, *, limit: int = 20) -> list[Entity]:
        rows = self._exec(
            """
            SELECT e.*
            FROM entities_fts f
            JOIN entities e ON e.id = f.entity_id
            WHERE entities_fts MATCH ?
            LIMIT ?
            """,
            (query, limit),
            context="entities.search_fts",
        ).fetchall()
        return [Entity(**dict(r)) for r in rows]

    def add_alias(self, alias: EntityAlias) -> None:
        self._exec(
            """
            INSERT INTO entity_aliases (
                id, source_entity_id, canonical_entity_id, alias_text,
                match_method, match_score, is_active, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                is_active = excluded.is_active,
                match_score = excluded.match_score
            """,
            (
                alias.id,
                alias.source_entity_id,
                alias.canonical_entity_id,
                alias.alias_text,
                alias.match_method,
                alias.match_score,
                int(alias.is_active),
                alias.created_at,
            ),
            context="entity_aliases.add",
        )

    def deactivate_alias(self, alias_id: str) -> bool:
        """Reversibly unmerge an alias without touching historical records."""
        cursor = self._exec(
            "UPDATE entity_aliases SET is_active = 0 WHERE id = ? AND is_active = 1",
            (alias_id,),
            context="entity_aliases.deactivate",
        )
        return cursor.rowcount > 0

    def resolve_canonical_id(self, entity_id: str) -> str:
        row = self._exec(
            """
            SELECT canonical_entity_id FROM entity_aliases
            WHERE source_entity_id = ? AND is_active = 1
            ORDER BY created_at DESC LIMIT 1
            """,
            (entity_id,),
            context="entity_aliases.resolve",
        ).fetchone()
        return str(row["canonical_entity_id"]) if row else entity_id


class EventRepository(_BaseRepository):
    """Stores dated official events with bitemporal `published_at <= as_of` filtering."""

    def upsert(self, event: Event) -> None:
        self._exec(
            """
            INSERT OR IGNORE INTO events (
                id, event_type, title, summary, primary_entity_id,
                effective_date, published_at, fetched_at, raw_record_id, supersedes_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                event.id,
                event.event_type,
                event.title,
                event.summary,
                event.primary_entity_id,
                event.effective_date,
                event.published_at,
                event.fetched_at,
                event.raw_record_id,
                event.supersedes_id,
            ),
            context="events.upsert",
        )

    def list_for_entity(
        self,
        entity_id: str,
        *,
        as_of: str | None = None,
        limit: int = 200,
    ) -> list[Event]:
        if as_of is not None:
            rows = self._exec(
                """
                SELECT * FROM events
                WHERE primary_entity_id = ? AND published_at <= ?
                ORDER BY published_at ASC, id ASC
                LIMIT ?
                """,
                (entity_id, as_of, limit),
                context="events.list_for_entity",
            ).fetchall()
        else:
            rows = self._exec(
                """
                SELECT * FROM events
                WHERE primary_entity_id = ?
                ORDER BY published_at ASC, id ASC
                LIMIT ?
                """,
                (entity_id, limit),
                context="events.list_for_entity",
            ).fetchall()
        return [Event(**dict(r)) for r in rows]


class EdgeRepository(_BaseRepository):
    """Stores factual structural edges between entities."""

    def upsert(self, edge: Edge) -> None:
        self._exec(
            """
            INSERT INTO edges (
                id, src_entity_id, dst_entity_id, relation_type,
                valid_from, valid_to, published_at, fetched_at,
                source_scope, raw_record_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                valid_to = COALESCE(excluded.valid_to, edges.valid_to)
            """,
            (
                edge.id,
                edge.src_entity_id,
                edge.dst_entity_id,
                edge.relation_type,
                edge.valid_from,
                edge.valid_to,
                edge.published_at,
                edge.fetched_at,
                edge.source_scope,
                edge.raw_record_id,
            ),
            context="edges.upsert",
        )

    def close_edge(self, edge_id: str, valid_to: str) -> None:
        self._exec(
            "UPDATE edges SET valid_to = ? WHERE id = ?",
            (valid_to, edge_id),
            context="edges.close_edge",
        )

    def close_missing_snapshot_edges(
        self,
        src_entity_id: str,
        relation_type: str,
        snapshot_date: str,
        keep_dst_ids: set[str],
    ) -> int:
        """Close prior open snapshot edges absent from the new snapshot report."""
        close_date = (date.fromisoformat(snapshot_date) - timedelta(days=1)).isoformat()
        rows = self._exec(
            """
            SELECT id, dst_entity_id FROM edges
            WHERE src_entity_id = ?
              AND relation_type = ?
              AND source_scope = 'snapshot'
              AND valid_from < ?
              AND (valid_to IS NULL OR valid_to >= ?)
            """,
            (src_entity_id, relation_type, snapshot_date, snapshot_date),
            context="edges.list_open_snapshots",
        ).fetchall()
        closed = 0
        for row in rows:
            if str(row["dst_entity_id"]) not in keep_dst_ids:
                self.close_edge(str(row["id"]), close_date)
                closed += 1
        return closed

    def list_from_entity(
        self,
        src_entity_id: str,
        *,
        relation_type: str | None = None,
        as_of: str | None = None,
    ) -> list[Edge]:
        clauses = ["src_entity_id = ?"]
        params: list[Any] = [src_entity_id]
        if relation_type is not None:
            clauses.append("relation_type = ?")
            params.append(relation_type)
        if as_of is not None:
            clauses.append("published_at <= ?")
            params.append(as_of)
        where = " AND ".join(clauses)
        rows = self._exec(
            f"SELECT * FROM edges WHERE {where} ORDER BY valid_from ASC, id ASC",
            params,
            context="edges.list_from_entity",
        ).fetchall()
        return [Edge(**dict(r)) for r in rows]


class ObservationRepository(_BaseRepository):
    """Stores numeric time-series observations linked to entities or edges."""

    def upsert_many(self, observations: Iterable[Observation]) -> int:
        rows = [
            (
                obs.id,
                obs.subject_type,
                obs.subject_id,
                obs.metric_name,
                obs.value_num,
                obs.unit,
                obs.currency,
                obs.price_adjustment,
                obs.effective_date,
                obs.published_at,
                obs.fetched_at,
                obs.raw_record_id,
            )
            for obs in observations
        ]
        if not rows:
            return 0
        try:
            cursor = self._conn.executemany(
                """
                INSERT OR IGNORE INTO observations (
                    id, subject_type, subject_id, metric_name, value_num,
                    unit, currency, price_adjustment, effective_date,
                    published_at, fetched_at, raw_record_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rows,
            )
            return cursor.rowcount
        except sqlite3.Error as exc:
            raise _translate_sqlite_error(exc, "observations.upsert_many") from exc

    def list_series(
        self,
        subject_type: SubjectType,
        subject_id: str,
        metric_name: str,
        *,
        start_date: str | None = None,
        end_date: str | None = None,
        as_of: str | None = None,
    ) -> list[Observation]:
        clauses = ["subject_type = ?", "subject_id = ?", "metric_name = ?"]
        params: list[Any] = [subject_type, subject_id, metric_name]
        if start_date is not None:
            clauses.append("effective_date >= ?")
            params.append(start_date)
        if end_date is not None:
            clauses.append("effective_date <= ?")
            params.append(end_date)
        if as_of is not None:
            clauses.append("published_at <= ?")
            params.append(as_of)
        where = " AND ".join(clauses)
        rows = self._exec(
            f"SELECT * FROM observations WHERE {where} ORDER BY effective_date ASC, id ASC",
            params,
            context="observations.list_series",
        ).fetchall()
        return [Observation(**dict(r)) for r in rows]


class EvidenceRepository(_BaseRepository):
    """Stores provenance excerpts and N:M links to events, edges, and observations."""

    def upsert(self, evidence: Evidence) -> None:
        cursor = self._exec(
            """
            INSERT OR IGNORE INTO evidence (
                id, adapter_id, source_url, published_at, fetched_at,
                raw_excerpt, content_hash
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                evidence.id,
                evidence.adapter_id,
                evidence.source_url,
                evidence.published_at,
                evidence.fetched_at,
                evidence.raw_excerpt,
                evidence.content_hash,
            ),
            context="evidence.upsert",
        )
        if cursor.rowcount > 0:
            self._exec(
                "INSERT INTO evidence_fts (evidence_id, raw_excerpt) VALUES (?, ?)",
                (evidence.id, evidence.raw_excerpt),
                context="evidence_fts.insert",
            )

    def link_record(self, record_type: str, record_id: str, evidence_id: str) -> None:
        self._exec(
            """
            INSERT OR IGNORE INTO record_evidence (record_type, record_id, evidence_id)
            VALUES (?, ?, ?)
            """,
            (record_type, record_id, evidence_id),
            context="record_evidence.link",
        )

    def get_for_record(self, record_type: str, record_id: str) -> list[Evidence]:
        rows = self._exec(
            """
            SELECT ev.*
            FROM record_evidence re
            JOIN evidence ev ON ev.id = re.evidence_id
            WHERE re.record_type = ? AND re.record_id = ?
            ORDER BY ev.published_at ASC, ev.id ASC
            """,
            (record_type, record_id),
            context="evidence.get_for_record",
        ).fetchall()
        return [Evidence(**dict(r)) for r in rows]


class DerivedMetricsRepository(_BaseRepository):
    """Stores computed metrics separately from factual graph edges."""

    def upsert(self, metric: DerivedMetric) -> None:
        self._exec(
            """
            INSERT INTO derived_metrics (
                id, entity_id, metric_name, status, value_num, value_json,
                reason, suggested_alt, method, window_start, window_end,
                as_of, params_json, lineage_json, computed_at, sync_run_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                status = excluded.status,
                value_num = excluded.value_num,
                value_json = excluded.value_json,
                reason = excluded.reason,
                suggested_alt = excluded.suggested_alt,
                lineage_json = excluded.lineage_json,
                computed_at = excluded.computed_at,
                sync_run_id = excluded.sync_run_id
            """,
            (
                metric.id,
                metric.entity_id,
                metric.metric_name,
                metric.status,
                metric.value_num,
                metric.value_json,
                metric.reason,
                metric.suggested_alt,
                metric.method,
                metric.window_start,
                metric.window_end,
                metric.as_of,
                metric.params_json,
                metric.lineage_json,
                metric.computed_at,
                metric.sync_run_id,
            ),
            context="derived_metrics.upsert",
        )

    def list_for_entity(self, entity_id: str) -> list[DerivedMetric]:
        rows = self._exec(
            """
            SELECT * FROM derived_metrics
            WHERE entity_id = ?
            ORDER BY as_of DESC, metric_name ASC
            """,
            (entity_id,),
            context="derived_metrics.list_for_entity",
        ).fetchall()
        return [DerivedMetric(**dict(r)) for r in rows]


class SyncStateRepository(_BaseRepository):
    """Tracks adapter cursors, health status, and execution run metadata."""

    def upsert_state(self, state: SyncState) -> None:
        self._exec(
            """
            INSERT INTO sync_state (
                adapter_id, last_cursor, last_success_at, last_record_date,
                avg_batch_count, health_status, last_error_code, last_error_message
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(adapter_id) DO UPDATE SET
                last_cursor = excluded.last_cursor,
                last_success_at = excluded.last_success_at,
                last_record_date = excluded.last_record_date,
                avg_batch_count = excluded.avg_batch_count,
                health_status = excluded.health_status,
                last_error_code = excluded.last_error_code,
                last_error_message = excluded.last_error_message
            """,
            (
                state.adapter_id,
                state.last_cursor,
                state.last_success_at,
                state.last_record_date,
                state.avg_batch_count,
                state.health_status,
                state.last_error_code,
                state.last_error_message,
            ),
            context="sync_state.upsert",
        )

    def get_state(self, adapter_id: str) -> SyncState | None:
        row = self._exec(
            "SELECT * FROM sync_state WHERE adapter_id = ?",
            (adapter_id,),
            context="sync_state.get",
        ).fetchone()
        return SyncState(**dict(row)) if row else None

    def start_run(self, run: SyncRun) -> None:
        self._exec(
            """
            INSERT INTO sync_runs (
                run_id, command, started_at, finished_at, status, params_json, summary_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                run.run_id,
                run.command,
                run.started_at,
                run.finished_at,
                run.status,
                run.params_json,
                run.summary_json,
            ),
            context="sync_runs.start",
        )

    def finish_run(
        self,
        run_id: str,
        *,
        status: RunStatus,
        finished_at: str,
        summary_json: str | None = None,
    ) -> None:
        self._exec(
            """
            UPDATE sync_runs
            SET status = ?, finished_at = ?, summary_json = ?
            WHERE run_id = ?
            """,
            (status, finished_at, summary_json, run_id),
            context="sync_runs.finish",
        )
