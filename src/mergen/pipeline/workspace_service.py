"""Workspace maintenance commands: clearing data layers and listing synced funds."""

from __future__ import annotations

from dataclasses import dataclass, field

from mergen.config import WorkspacePaths
from mergen.domain.errors import ConfigError
from mergen.storage import open_readonly_connection, open_write_connection

# Delete children before parents to satisfy FOREIGN KEY constraints.
_PROCESSED_TABLES: tuple[str, ...] = (
    "record_evidence",
    "evidence_fts",
    "evidence",
    "observations",
    "edges",
    "events",
    "entity_aliases",
    "entity_reviews",
    "derived_metrics",
    "entities_fts",
    "entities",
)
_RAW_AND_RUN_TABLES: tuple[str, ...] = (
    "raw_records",
    "file_drop_log",
    "sync_state",
    "sync_runs",
)


@dataclass
class ClearSummary:
    parse_only: bool
    deleted_counts: dict[str, int] = field(default_factory=dict)
    raw_records_reset: int = 0

    @property
    def total_deleted(self) -> int:
        return sum(self.deleted_counts.values())


@dataclass
class ClearFundSummary:
    fund_code: str
    deleted_counts: dict[str, int] = field(default_factory=dict)
    kept_shared_companies: int = 0
    orphan_companies_deleted: int = 0

    @property
    def total_deleted(self) -> int:
        return sum(self.deleted_counts.values())


@dataclass(frozen=True)
class FundOverview:
    code: str
    name: str
    isin: str | None
    first_date: str | None
    last_date: str | None
    observation_count: int
    pdr_count: int
    active_holdings: int
    total_holdings: int


def clear_workspace(paths: WorkspacePaths, *, parse_only: bool = False) -> ClearSummary:
    """Clear processed tables only (`parse_only=True`) or wipe all data layers.

    Schema migrations and `config.toml` are always preserved so the workspace remains ready.
    """
    if not paths.db_path.exists():
        raise ConfigError(
            f"Veritabanı bulunamadı: {paths.db_path}. Önce `mergen init` çalıştırın."
        )

    summary = ClearSummary(parse_only=parse_only)
    conn = open_write_connection(paths.db_path)
    try:
        conn.execute("BEGIN IMMEDIATE;")
        targets = _PROCESSED_TABLES if parse_only else (*_PROCESSED_TABLES, *_RAW_AND_RUN_TABLES)
        for table in targets:
            cursor = conn.execute(f"DELETE FROM {table}")
            summary.deleted_counts[table] = max(0, cursor.rowcount)

        if parse_only:
            cursor = conn.execute(
                """
                UPDATE raw_records
                SET parse_status = 'pending', parse_error_code = NULL, parse_error_msg = NULL
                """
            )
            summary.raw_records_reset = max(0, cursor.rowcount)
        conn.execute("COMMIT;")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK;")
        raise
    finally:
        conn.close()

    return summary


def _delete_by_ids(conn: object, table: str, column: str, ids: list[str]) -> int:
    if not ids:
        return 0
    total = 0
    for start in range(0, len(ids), 400):
        chunk = ids[start : start + 400]
        placeholders = ",".join("?" for _ in chunk)
        cur = conn.execute(  # type: ignore[attr-defined]
            f"DELETE FROM {table} WHERE {column} IN ({placeholders})",
            chunk,
        )
        total += max(0, cur.rowcount)
    return total


def clear_fund(paths: WorkspacePaths, fund_code: str) -> ClearFundSummary:
    """Reference-counted single-fund removal preserving shared companies, SPK, and EVDS.

    Any company held by at least one OTHER fund keeps its entity, disclosures, and evidence.
    """
    if not paths.db_path.exists():
        raise ConfigError(
            f"Veritabanı bulunamadı: {paths.db_path}. Önce `mergen init` çalıştırın."
        )

    code = fund_code.strip().upper()
    summary = ClearFundSummary(fund_code=code)
    conn = open_write_connection(paths.db_path)
    try:
        fund_row = conn.execute(
            """
            SELECT id FROM entities
            WHERE entity_type = 'fund' AND UPPER(primary_code) = ?
            ORDER BY id ASC LIMIT 1
            """,
            (code,),
        ).fetchone()
        if fund_row is None:
            raise ConfigError(f"Silinecek fon bulunamadı: {code}")
        fund_id = str(fund_row["id"])

        conn.execute("BEGIN IMMEDIATE;")

        edge_rows = conn.execute(
            "SELECT id, dst_entity_id FROM edges WHERE src_entity_id = ?",
            (fund_id,),
        ).fetchall()
        fund_edge_ids = [str(r["id"]) for r in edge_rows]
        held_company_ids = sorted({str(r["dst_entity_id"]) for r in edge_rows})

        # Determine which companies are still referenced by OTHER funds/entities.
        orphan_ids: list[str] = []
        shared_kept = 0
        for cid in held_company_ids:
            other_ref = conn.execute(
                "SELECT 1 FROM edges WHERE dst_entity_id = ? AND src_entity_id != ? LIMIT 1",
                (cid, fund_id),
            ).fetchone()
            if other_ref is not None:
                shared_kept += 1
            else:
                orphan_ids.append(cid)
        summary.kept_shared_companies = shared_kept
        summary.orphan_companies_deleted = len(orphan_ids)

        # Collect IDs of fund-specific + orphan-company edges/observations/events/raws.
        all_drop_entities = [fund_id, *orphan_ids]
        shared_kept_ids: list[str] = []
        for cid in held_company_ids:
            if cid not in orphan_ids:
                shared_kept_ids.append(cid)

        all_drop_edge_id_set = set(fund_edge_ids)
        for start in range(0, len(orphan_ids), 400):
            chunk = orphan_ids[start : start + 400]
            ph = ",".join("?" for _ in chunk)
            for r in conn.execute(
                f"SELECT id FROM edges WHERE src_entity_id IN ({ph}) OR dst_entity_id IN ({ph})",
                [*chunk, *chunk],
            ).fetchall():
                all_drop_edge_id_set.add(str(r[0]))
        drop_edge_ids = sorted(all_drop_edge_id_set)

        drop_entity_obs_ids: list[str] = []
        for start in range(0, len(all_drop_entities), 400):
            chunk = all_drop_entities[start : start + 400]
            ph = ",".join("?" for _ in chunk)
            drop_entity_obs_ids.extend(
                str(r[0])
                for r in conn.execute(
                    f"SELECT id FROM observations WHERE subject_type = 'entity' "
                    f"AND subject_id IN ({ph})",
                    chunk,
                ).fetchall()
            )
        edge_obs_ids: list[str] = []
        for start in range(0, len(drop_edge_ids), 400):
            chunk = drop_edge_ids[start : start + 400]
            ph = ",".join("?" for _ in chunk)
            edge_obs_ids.extend(
                str(r[0])
                for r in conn.execute(
                    f"SELECT id FROM observations WHERE subject_type = 'edge' "
                    f"AND subject_id IN ({ph})",
                    chunk,
                ).fetchall()
            )
        drop_obs_ids = [*drop_entity_obs_ids, *edge_obs_ids]

        ev_rows: list[tuple[str, str]] = []
        for start in range(0, len(all_drop_entities), 400):
            chunk = all_drop_entities[start : start + 400]
            ph = ",".join("?" for _ in chunk)
            ev_rows.extend(
                (str(r[0]), str(r[1]))
                for r in conn.execute(
                    f"SELECT id, raw_record_id FROM events WHERE primary_entity_id IN ({ph})",
                    chunk,
                ).fetchall()
            )
        target_event_ids = [eid for eid, _ in ev_rows]

        # Include fund-exclusive TEFAS/KAP raw IDs plus event raw IDs for orphan cleanup.
        fund_raw_ids = [
            str(r[0])
            for r in conn.execute(
                """
                SELECT id FROM raw_records
                WHERE (
                    adapter_id = 'tr_tefas'
                    AND (
                        source_record_id = ?
                        OR source_record_id LIKE ?
                        OR source_record_id LIKE ?
                    )
                ) OR (
                    adapter_id = 'tr_kap'
                    AND source_record_id LIKE ?
                )
                """,
                (f"profile:{code}", f"alloc:{code}:%", f"general:{code}:%", f"pdr:{code}:%"),
            ).fetchall()
        ]
        fund_raw_id_set = set(fund_raw_ids)
        candidate_raw_ids = sorted({*(rid for _, rid in ev_rows), *fund_raw_ids})

        # Remove record_evidence links for removed events, edges, and observations.
        re_deleted = 0
        for rec_type, rec_ids in (
            ("event", target_event_ids),
            ("edge", drop_edge_ids),
            ("observation", drop_obs_ids),
        ):
            for start in range(0, len(rec_ids), 400):
                chunk = rec_ids[start : start + 400]
                ph = ",".join("?" for _ in chunk)
                cur = conn.execute(
                    f"DELETE FROM record_evidence WHERE record_type = ? AND record_id IN ({ph})",
                    [rec_type, *chunk],
                )
                re_deleted += max(0, cur.rowcount)
        summary.deleted_counts["record_evidence"] = re_deleted

        # Delete derived metrics, observations, events, edges, aliases, reviews, and entities.
        summary.deleted_counts["derived_metrics"] = _delete_by_ids(
            conn, "derived_metrics", "entity_id", all_drop_entities
        )
        summary.deleted_counts["observations"] = _delete_by_ids(
            conn, "observations", "id", drop_obs_ids
        )
        for start in range(0, len(target_event_ids), 400):
            chunk = target_event_ids[start : start + 400]
            ph = ",".join("?" for _ in chunk)
            conn.execute(
                f"UPDATE events SET supersedes_id = NULL WHERE supersedes_id IN ({ph})",
                chunk,
            )
        summary.deleted_counts["events"] = _delete_by_ids(
            conn, "events", "id", target_event_ids
        )
        summary.deleted_counts["edges"] = _delete_by_ids(
            conn, "edges", "id", drop_edge_ids
        )

        summary.deleted_counts["entity_aliases"] = _delete_by_ids(
            conn, "entity_aliases", "canonical_entity_id", all_drop_entities
        ) + _delete_by_ids(conn, "entity_aliases", "source_entity_id", all_drop_entities)
        summary.deleted_counts["entity_reviews"] = _delete_by_ids(
            conn, "entity_reviews", "left_entity_id", all_drop_entities
        ) + _delete_by_ids(conn, "entity_reviews", "right_entity_id", all_drop_entities)
        _delete_by_ids(conn, "entities_fts", "entity_id", all_drop_entities)

        # Re-point shared kept companies if they were first created from this fund's PDR raw row.
        for cid in shared_kept_ids:
            row = conn.execute(
                "SELECT created_from_raw_id FROM entities WHERE id = ?",
                (cid,),
            ).fetchone()
            cur_raw_id = (
                str(row["created_from_raw_id"])
                if row and row["created_from_raw_id"]
                else None
            )
            if cur_raw_id is not None and cur_raw_id in fund_raw_id_set:
                alt = conn.execute(
                    "SELECT raw_record_id FROM edges WHERE dst_entity_id = ? LIMIT 1",
                    (cid,),
                ).fetchone()
                alt_raw_id = str(alt["raw_record_id"]) if alt else None
                conn.execute(
                    "UPDATE entities SET created_from_raw_id = ? WHERE id = ?",
                    (alt_raw_id, cid),
                )

        # Also clear created_from_raw_id on dropped entities before deleting rows.
        for start in range(0, len(all_drop_entities), 400):
            chunk = all_drop_entities[start : start + 400]
            ph = ",".join("?" for _ in chunk)
            conn.execute(
                f"UPDATE entities SET created_from_raw_id = NULL WHERE id IN ({ph})",
                chunk,
            )
        summary.deleted_counts["entities"] = _delete_by_ids(
            conn, "entities", "id", all_drop_entities
        )

        # Delete unreferenced TEFAS/KAP/KAP-ODA raw records (never touch tr_spk or tr_evds).
        deletable_raw_ids: list[str] = []
        for rid in candidate_raw_ids:
            still_used = conn.execute(
                """
                SELECT 1 FROM events WHERE raw_record_id = ?
                UNION ALL SELECT 1 FROM edges WHERE raw_record_id = ?
                UNION ALL SELECT 1 FROM observations WHERE raw_record_id = ?
                UNION ALL SELECT 1 FROM entities WHERE created_from_raw_id = ?
                LIMIT 1
                """,
                (rid, rid, rid, rid),
            ).fetchone()
            if still_used is None:
                deletable_raw_ids.append(rid)

        raw_deleted = 0
        for start in range(0, len(deletable_raw_ids), 400):
            chunk = deletable_raw_ids[start : start + 400]
            ph = ",".join("?" for _ in chunk)
            conn.execute(
                f"UPDATE raw_records SET supersedes_id = NULL WHERE supersedes_id IN ({ph})",
                chunk,
            )
        for start in range(0, len(deletable_raw_ids), 400):
            chunk = deletable_raw_ids[start : start + 400]
            ph = ",".join("?" for _ in chunk)
            c_del = conn.execute(
                f"DELETE FROM raw_records WHERE id IN ({ph}) "
                "AND adapter_id IN ('tr_tefas', 'tr_kap', 'tr_kap_oda')",
                chunk,
            )
            raw_deleted += max(0, c_del.rowcount)
        summary.deleted_counts["raw_records"] = raw_deleted

        # Delete unreferenced evidence + FTS rows.
        evd_orphans = [
            str(r[0])
            for r in conn.execute(
                """
                SELECT e.id FROM evidence e
                LEFT JOIN record_evidence re ON re.evidence_id = e.id
                WHERE re.evidence_id IS NULL
                """
            ).fetchall()
        ]
        _delete_by_ids(conn, "evidence_fts", "evidence_id", evd_orphans)
        summary.deleted_counts["evidence"] = _delete_by_ids(
            conn, "evidence", "id", evd_orphans
        )

        conn.execute("COMMIT;")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK;")
        raise
    finally:
        conn.close()

    return summary


def list_funds(paths: WorkspacePaths) -> list[FundOverview]:
    """List synced/parsed funds in the workspace database in read-only mode."""
    if not paths.db_path.exists():
        return []

    conn = open_readonly_connection(paths.db_path)
    try:
        fund_rows = conn.execute(
            """
            SELECT id, primary_code, canonical_name
            FROM entities
            WHERE entity_type = 'fund'
            ORDER BY primary_code ASC, id ASC
            """
        ).fetchall()

        results: list[FundOverview] = []
        for row in fund_rows:
            fund_id = str(row["id"])
            code = str(row["primary_code"] or "-")
            name = str(row["canonical_name"] or code)

            isin_row = conn.execute(
                """
                SELECT alias_text FROM entity_aliases
                WHERE canonical_entity_id = ?
                  AND is_active = 1
                  AND alias_text LIKE 'TR%'
                ORDER BY created_at ASC
                LIMIT 1
                """,
                (fund_id,),
            ).fetchone()
            obs_row = conn.execute(
                """
                SELECT MIN(effective_date) AS min_d,
                       MAX(effective_date) AS max_d,
                       COUNT(*) AS cnt
                FROM observations
                WHERE subject_type = 'entity' AND subject_id = ?
                """,
                (fund_id,),
            ).fetchone()
            pdr_row = conn.execute(
                """
                SELECT COUNT(*) AS cnt FROM events
                WHERE primary_entity_id = ? AND event_type = 'portfolio_report'
                """,
                (fund_id,),
            ).fetchone()
            holds_row = conn.execute(
                """
                SELECT COUNT(DISTINCT dst_entity_id) AS total_cnt,
                       COUNT(DISTINCT CASE WHEN valid_to IS NULL THEN dst_entity_id END)
                           AS active_cnt
                FROM edges
                WHERE src_entity_id = ? AND relation_type = 'HOLDS'
                """,
                (fund_id,),
            ).fetchone()

            results.append(
                FundOverview(
                    code=code,
                    name=name,
                    isin=str(isin_row["alias_text"]) if isin_row else None,
                    first_date=str(obs_row["min_d"]) if obs_row and obs_row["min_d"] else None,
                    last_date=str(obs_row["max_d"]) if obs_row and obs_row["max_d"] else None,
                    observation_count=int(obs_row["cnt"]) if obs_row else 0,
                    pdr_count=int(pdr_row["cnt"]) if pdr_row else 0,
                    active_holdings=int(holds_row["active_cnt"]) if holds_row else 0,
                    total_holdings=int(holds_row["total_cnt"]) if holds_row else 0,
                )
            )
        return results
    finally:
        conn.close()
