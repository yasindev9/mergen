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
