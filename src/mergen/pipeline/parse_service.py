"""Offline parse orchestration: converts `raw_records` into processed graph tables."""

# Author: Yasin Durak | https://github.com/yasindev9/mergen

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field

from mergen.adapters.registry import load_enabled_adapters
from mergen.config import WorkspacePaths
from mergen.domain.errors import ConfigError, EngineError
from mergen.domain.ids import deterministic_id
from mergen.domain.models import RawRecord, RunStatus, SyncRun, utc_now_iso
from mergen.storage import (
    EdgeRepository,
    EntityRepository,
    EventRepository,
    EvidenceRepository,
    ObservationRepository,
    RawRecordRepository,
    SyncStateRepository,
    open_write_connection,
)


@dataclass
class ParseSummary:
    run_id: str
    total_considered: int = 0
    parsed: int = 0
    skipped: int = 0
    rejected: int = 0
    entities_upserted: int = 0
    observations_inserted: int = 0
    evidence_linked: int = 0
    skipped_reasons: dict[str, int] = field(default_factory=dict)
    rejected_reasons: dict[str, int] = field(default_factory=dict)


def _raw_source_quality(raw: RawRecord) -> int:
    """Rank source fidelity: official KAP API > digital PDF > OCR PDF."""
    if raw.adapter_id == "tr_kap_oda":
        return EntityRepository.SOURCE_QUALITY_OFFICIAL
    if raw.adapter_id == "tr_kap":
        try:
            payload = json.loads(raw.payload)
            if str(payload.get("extraction_method") or "").lower() == "rapidocr":
                return EntityRepository.SOURCE_QUALITY_OCR
        except (json.JSONDecodeError, TypeError):
            return EntityRepository.SOURCE_QUALITY_OCR
    return EntityRepository.SOURCE_QUALITY_DIGITAL


def _select_records(
    raw_repo: RawRecordRepository,
    *,
    adapter_id: str | None,
    reparse: bool,
    conn_sql_limit: int = 10_000,
) -> list[RawRecord]:
    if not reparse:
        return raw_repo.list_by_status("pending", adapter_id=adapter_id, limit=conn_sql_limit)

    collected: list[RawRecord] = []
    for status in ("pending", "parsed", "skipped", "rejected"):
        collected.extend(
            raw_repo.list_by_status(status, adapter_id=adapter_id, limit=conn_sql_limit)
        )
    collected.sort(
        key=lambda r: (r.effective_date or r.published_at or "9999-12-31", r.fetched_at, r.id)
    )
    return collected


def run_parse(
    paths: WorkspacePaths,
    *,
    adapter_ids: list[str] | None = None,
    reparse: bool = False,
) -> ParseSummary:
    """Parse local `raw_records` offline into entities, events, edges, observations, evidence."""
    if not paths.db_path.exists():
        raise ConfigError(
            f"Veritabanı bulunamadı: {paths.db_path}. "
            "Önce `mergen init` ve `mergen sync` çalıştırın."
        )

    adapters = {
        a.manifest.id: a
        for a in load_enabled_adapters(
            adapter_ids
            or ["tr_tefas", "tr_evds", "tr_spk", "tr_kap", "tr_kap_oda", "tr_tcmb_ppk"]
        )
    }
    conn = open_write_connection(paths.db_path)
    try:
        raw_repo = RawRecordRepository(conn)
        ent_repo = EntityRepository(conn)
        evt_repo = EventRepository(conn)
        edg_repo = EdgeRepository(conn)
        obs_repo = ObservationRepository(conn)
        evd_repo = EvidenceRepository(conn)
        state_repo = SyncStateRepository(conn)

        started_at = utc_now_iso()
        run_id = deterministic_id(
            "run",
            "parse",
            time.time_ns(),
            reparse,
            ",".join(sorted(adapters)),
        )
        state_repo.start_run(
            SyncRun(
                run_id=run_id,
                command="parse",
                started_at=started_at,
                status="running",
                params_json=json.dumps(
                    {"reparse": reparse, "adapters": sorted(adapters.keys())},
                    ensure_ascii=False,
                ),
            )
        )

        summary = ParseSummary(run_id=run_id)
        records: list[RawRecord] = []
        if adapter_ids:
            for aid in adapter_ids:
                records.extend(_select_records(raw_repo, adapter_id=aid, reparse=reparse))
        else:
            records = _select_records(raw_repo, adapter_id=None, reparse=reparse)
        records.sort(
            key=lambda r: (r.effective_date or r.published_at or "9999-12-31", r.fetched_at, r.id)
        )

        summary.total_considered = len(records)
        for raw in records:
            adapter = adapters.get(raw.adapter_id)
            if adapter is None:
                continue

            try:
                batch = adapter.parse_raw(raw)
                conn.execute("BEGIN IMMEDIATE;")
                if batch.skipped_reason is not None:
                    raw_repo.mark_status(raw.id, "skipped", error_msg=batch.skipped_reason)
                    conn.execute("COMMIT;")
                    summary.skipped += 1
                    s_key = f"{raw.adapter_id}: {batch.skipped_reason}"
                    summary.skipped_reasons[s_key] = summary.skipped_reasons.get(s_key, 0) + 1
                    continue

                source_q = _raw_source_quality(raw)
                for entity in batch.entities:
                    ent_repo.upsert(entity, source_quality=source_q)
                    summary.entities_upserted += 1
                for alias in batch.aliases:
                    ent_repo.add_alias(alias)
                for event in batch.events:
                    evt_repo.upsert(event)
                for edge in batch.edges:
                    edg_repo.upsert(edge)
                if batch.snapshot_src_entity_id and batch.snapshot_date:
                    keep_ids = {
                        e.dst_entity_id
                        for e in batch.edges
                        if e.relation_type == "HOLDS" and e.source_scope == "snapshot"
                    }
                    edg_repo.close_missing_snapshot_edges(
                        batch.snapshot_src_entity_id,
                        "HOLDS",
                        batch.snapshot_date,
                        keep_ids,
                    )
                if batch.observations:
                    summary.observations_inserted += obs_repo.upsert_many(batch.observations)
                for evd in batch.evidence:
                    evd_repo.upsert(evd)
                for rec_type, rec_id, evd_id in batch.evidence_links:
                    evd_repo.link_record(rec_type, rec_id, evd_id)
                    summary.evidence_linked += 1

                raw_repo.mark_status(raw.id, "parsed")
                conn.execute("COMMIT;")
                summary.parsed += 1
            except (EngineError, ValueError) as exc:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                code = exc.code if isinstance(exc, EngineError) else "record_invalid"
                msg = exc.message if isinstance(exc, EngineError) else str(exc)
                raw_repo.mark_status(raw.id, "rejected", error_code=code, error_msg=msg)
                summary.rejected += 1
                short_msg = msg.splitlines()[0][:64]
                r_key = f"{raw.adapter_id}: {short_msg}"
                summary.rejected_reasons[r_key] = summary.rejected_reasons.get(r_key, 0) + 1

        final_status: RunStatus = (
            "degraded" if summary.rejected > 0 and summary.parsed == 0 else "ok"
        )
        state_repo.finish_run(
            run_id,
            status=final_status,
            finished_at=utc_now_iso(),
            summary_json=json.dumps(summary.__dict__, ensure_ascii=False),
        )
        return summary
    finally:
        conn.close()
