"""Sixteen strictly read-only MCP tools (`mode=ro` + `PRAGMA query_only = ON`)."""

from __future__ import annotations

import sqlite3
from collections import deque
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

from mergen.analysis.event_chain import (
    ChainTarget,
    RawEventInput,
    _match_prepared,
    _prepare_event_text,
    _prepare_target,
)
from mergen.analysis.fund_metrics import TimePoint, detect_fund_profile
from mergen.analysis.graph_signals import find_single_item_co_occurrences
from mergen.analysis.portfolio_diff import HoldingPosition, PortfolioSnapshot, diff_snapshots
from mergen.analysis.portfolio_sim import (
    AssetPriceSeries,
    SimulatedLotInput,
)
from mergen.analysis.portfolio_sim import simulate_portfolio as _simulate_portfolio
from mergen.analysis.windows import resolve_window
from mergen.config import WorkspacePaths
from mergen.domain.errors import ConfigError
from mergen.mcp_server.envelope import McpMode, build_envelope, error_envelope
from mergen.pipeline import (
    list_aliases,
    list_funds,
    list_reviews,
    report_to_dict,
    run_analyze,
    run_compare,
    run_compare_many,
)
from mergen.pipeline.market_service import get_market_snapshot as _get_market_snapshot
from mergen.storage import EntityRepository, open_readonly_connection

_ISIN_SQL = "LENGTH(a.alias_text) = 12 AND a.alias_text GLOB '[A-Z][A-Z]*[0-9]'"
_NON_EQUITY_ISIN_PREFIXES = ("TRT", "TRF", "TRB", "TRD", "TRN", "TRS", "TRY")

_RO_ANNOTATIONS = ToolAnnotations(
    read_only_hint=True,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=False,
)


def _clamp_limit(limit: int, *, maximum: int = 200) -> int:
    return max(1, min(int(limit), maximum))


def _require_db(paths: WorkspacePaths) -> None:
    if not paths.db_path.exists():
        raise ConfigError(
            f"Workspace database not found: {paths.db_path}. "
            "Run `mergen init`, `mergen sync`, and `mergen parse` first."
        )


def _default_as_of(conn: sqlite3.Connection) -> str | None:
    row = conn.execute(
        """
        SELECT MAX(mp) AS mp FROM (
            SELECT MAX(published_at) AS mp FROM events
            UNION ALL
            SELECT MAX(published_at) AS mp FROM observations
        )
        """
    ).fetchone()
    if row and row["mp"]:
        return str(row["mp"])[:10]
    return None


def _metrics_stale(conn: sqlite3.Connection) -> bool:
    last_ingest = conn.execute(
        """
        SELECT MAX(finished_at) AS ts FROM sync_runs
        WHERE command IN ('sync', 'parse') AND status IN ('ok', 'degraded')
        """
    ).fetchone()
    last_analyze = conn.execute(
        """
        SELECT MAX(finished_at) AS ts FROM sync_runs
        WHERE command = 'analyze' AND status = 'ok'
        """
    ).fetchone()
    if not last_analyze or not last_analyze["ts"]:
        dm_cnt = conn.execute("SELECT COUNT(*) FROM derived_metrics").fetchone()[0]
        return dm_cnt == 0
    if not last_ingest or not last_ingest["ts"]:
        return False
    return str(last_ingest["ts"]) > str(last_analyze["ts"])


def _resolve_entity_row(conn: sqlite3.Connection, query: str) -> dict[str, Any] | None:
    cleaned = query.strip()
    if not cleaned:
        return None
    upper = cleaned.upper()
    row = conn.execute(
        "SELECT * FROM entities WHERE id = ? OR UPPER(primary_code) = ? LIMIT 1",
        (cleaned, upper),
    ).fetchone()
    if row is not None:
        return dict(row)

    alias_row = conn.execute(
        """
        SELECT e.* FROM entity_aliases a
        JOIN entities e ON e.id = a.canonical_entity_id
        WHERE a.is_active = 1 AND UPPER(a.alias_text) = ?
        ORDER BY a.created_at ASC LIMIT 1
        """,
        (upper,),
    ).fetchone()
    if alias_row is not None:
        return dict(alias_row)

    like_row = conn.execute(
        """
        SELECT * FROM entities
        WHERE UPPER(canonical_name) LIKE ? OR UPPER(COALESCE(primary_code, '')) LIKE ?
        ORDER BY id ASC LIMIT 1
        """,
        (f"%{upper}%", f"%{upper}%"),
    ).fetchone()
    return dict(like_row) if like_row is not None else None


def _entity_brief(conn: sqlite3.Connection, entity_id: str) -> dict[str, Any]:
    row = conn.execute(
        "SELECT id, entity_type, canonical_name, primary_code FROM entities WHERE id = ?",
        (entity_id,),
    ).fetchone()
    if row is None:
        return {"entity_id": entity_id}
    return {
        "entity_id": str(row["id"]),
        "entity_type": str(row["entity_type"]),
        "primary_code": str(row["primary_code"]) if row["primary_code"] else None,
        "canonical_name": str(row["canonical_name"]),
    }


def _load_snapshot(
    conn: sqlite3.Connection,
    fund_id: str,
    snap_date: str,
    as_of: str | None,
) -> PortfolioSnapshot:
    params: list[Any] = [fund_id, snap_date]
    as_of_clause = ""
    if as_of:
        as_of_clause = "AND o.published_at <= ?"
        params.append(as_of)
    rows = conn.execute(
        f"""
        SELECT o.published_at, e.id AS eid, e.primary_code, e.canonical_name, o.value_num,
               (SELECT a.alias_text FROM entity_aliases a
                WHERE a.canonical_entity_id = e.id AND a.is_active = 1
                  AND {_ISIN_SQL}
                ORDER BY a.created_at ASC LIMIT 1) AS isin
        FROM edges ed
        JOIN entities e ON e.id = ed.dst_entity_id
        JOIN observations o
          ON o.subject_type = 'edge' AND o.subject_id = ed.id
         AND o.metric_name = 'portfolio_weight_pct'
        WHERE ed.src_entity_id = ? AND ed.relation_type = 'HOLDS'
          AND o.effective_date = ? {as_of_clause}
        ORDER BY o.value_num DESC, e.primary_code ASC
        """,
        params,
    ).fetchall()
    holdings: dict[str, HoldingPosition] = {}
    pub_at = snap_date
    for r in rows:
        eid = str(r["eid"])
        pub_at = str(r["published_at"])
        holdings[eid] = HoldingPosition(
            entity_id=eid,
            ticker=str(r["primary_code"] or eid[:8]),
            name=str(r["canonical_name"] or eid[:8]),
            isin=str(r["isin"]) if r["isin"] else None,
            weight_pct=float(r["value_num"]),
        )
    return PortfolioSnapshot(snapshot_date=snap_date, published_at=pub_at, holdings=holdings)


def _cutoff_upper(cutoff: str) -> str:
    return cutoff + "T23:59:59+99:99" if len(cutoff) == 10 else cutoff


def _collect_referenced_source_ids(payload: dict[str, Any]) -> set[str]:
    """Collect citation `ref_id` keys still referenced inside a pruned `get_metrics` payload."""
    refs: set[str] = set()
    chains = payload.get("event_chains")
    if isinstance(chains, (list, tuple)):
        for ch in chains:
            if not isinstance(ch, dict):
                continue
            nodes = ch.get("nodes") or ()
            for node in nodes:
                if not isinstance(node, dict):
                    continue
                rid = node.get("ref_id")
                if isinstance(rid, str) and rid:
                    refs.add(rid)
                rids = node.get("ref_ids") or ()
                for r in rids:
                    if isinstance(r, str) and r:
                        refs.add(r)
    stats = payload.get("stats")
    if isinstance(stats, dict):
        for win in stats.get("event_windows") or ():
            if isinstance(win, dict):
                rid = win.get("ref_id")
                if isinstance(rid, str) and rid:
                    refs.add(rid)
    return refs


def _run_co_occurrences_fast(
    conn: sqlite3.Connection,
    fund_row: dict[str, Any],
    *,
    window: str | None,
    as_of: str | None,
    limit: int,
) -> tuple[list[Any], str, str]:
    """Compute single-item co-occurrences without running TEFAS/EVDS/MAD/ML pipelines."""
    from datetime import date as _date

    fund_id = str(fund_row["id"])
    fund_code = str(fund_row["primary_code"] or fund_id[:8])
    date_bounds = conn.execute(
        """
        SELECT MIN(effective_date) AS min_d, MAX(effective_date) AS max_d
        FROM observations
        WHERE subject_type = 'entity' AND subject_id = ? AND metric_name = 'nav_price'
        """,
        (fund_id,),
    ).fetchone()
    if date_bounds and date_bounds["min_d"] and date_bounds["max_d"]:
        min_d = _date.fromisoformat(str(date_bounds["min_d"]))
        max_d = _date.fromisoformat(str(date_bounds["max_d"]))
    else:
        fallback_d = _default_as_of(conn) or _date.today().isoformat()
        min_d = _date.fromisoformat(fallback_d)
        max_d = min_d

    resolved_window = resolve_window(
        window=window,
        date_from=None,
        date_to=None,
        as_of=as_of,
        earliest_date=min_d,
        latest_date=max_d,
    )
    cutoff_pub = _cutoff_upper(resolved_window.as_of_iso)

    fund_isin_row = conn.execute(
        f"""
        SELECT a.alias_text FROM entity_aliases a
        WHERE a.canonical_entity_id = ? AND a.is_active = 1 AND {_ISIN_SQL}
        ORDER BY a.created_at ASC LIMIT 1
        """,
        (fund_id,),
    ).fetchone()
    targets: list[ChainTarget] = [
        ChainTarget(
            entity_id=fund_id,
            ticker=fund_code,
            name=str(fund_row["canonical_name"]),
            isin=str(fund_isin_row[0]) if fund_isin_row else None,
        )
    ]
    seen_ids = {fund_id}
    h_rows = conn.execute(
        f"""
        SELECT DISTINCT e.id AS eid, e.primary_code, e.canonical_name,
               (SELECT a.alias_text FROM entity_aliases a
                WHERE a.canonical_entity_id = e.id AND a.is_active = 1
                  AND {_ISIN_SQL}
                ORDER BY a.created_at ASC LIMIT 1) AS isin
        FROM edges ed
        JOIN entities e ON e.id = ed.dst_entity_id
        WHERE ed.src_entity_id = ? AND ed.relation_type = 'HOLDS'
          AND ed.published_at <= ?
        """,
        (fund_id, cutoff_pub),
    ).fetchall()
    for r in h_rows:
        eid = str(r["eid"])
        isin_val = str(r["isin"]) if r["isin"] else None
        if eid in seen_ids or not isin_val or isin_val.startswith(_NON_EQUITY_ISIN_PREFIXES):
            continue
        seen_ids.add(eid)
        targets.append(
            ChainTarget(
                entity_id=eid,
                ticker=str(r["primary_code"] or eid[:8]),
                name=str(r["canonical_name"] or eid[:8]),
                isin=isin_val,
            )
        )

    ev_rows = conn.execute(
        """
        SELECT ev.id, ev.primary_entity_id, ev.event_type, ev.effective_date,
               ev.published_at, ev.fetched_at, ev.title, COALESCE(ev.summary, '') AS summary,
               COALESCE(evi.source_url, '') AS source_url,
               COALESCE(evi.raw_excerpt, '') AS raw_excerpt
        FROM events ev
        LEFT JOIN record_evidence re
          ON re.record_type = 'event' AND re.record_id = ev.id
        LEFT JOIN evidence evi ON evi.id = re.evidence_id
        WHERE ev.event_type IN ('disclosure', 'bulletin_item', 'regulatory_decision')
          AND ev.published_at <= ?
          AND COALESCE(ev.effective_date, SUBSTR(ev.published_at,1,10)) >= ?
          AND COALESCE(ev.effective_date, SUBSTR(ev.published_at,1,10)) <= ?
        ORDER BY ev.published_at ASC, ev.id ASC
        """,
        (cutoff_pub, resolved_window.start_iso, resolved_window.end_iso),
    ).fetchall()
    events = [
        RawEventInput(
            event_id=str(r["id"]),
            event_type=str(r["event_type"]),
            effective_date=str(r["effective_date"] or r["published_at"])[:10],
            published_at=str(r["published_at"]),
            fetched_at=str(r["fetched_at"]),
            title=str(r["title"]),
            summary=str(r["summary"]),
            source_url=str(r["source_url"]),
            raw_excerpt=str(r["raw_excerpt"]),
            entity_id=str(r["primary_entity_id"]) if r["primary_entity_id"] else None,
        )
        for r in ev_rows
    ]
    pairs = find_single_item_co_occurrences(
        events,
        targets,
        as_of=resolved_window.as_of_iso,
        max_pairs=limit + 1,
    )
    return (
        pairs,
        resolved_window.as_of_iso,
        f"{resolved_window.start_iso}..{resolved_window.end_iso}",
    )


def _fetch_incident_edges(
    conn: sqlite3.Connection,
    node_ids: set[str],
    *,
    cutoff: str | None,
    active_only: bool,
) -> list[dict[str, Any]]:
    """Fetch only edges touching `node_ids` instead of loading the entire `edges` table."""
    if not node_ids:
        return []
    ordered_ids = sorted(node_ids)
    placeholders = ",".join("?" for _ in ordered_ids)
    clauses = [f"(src_entity_id IN ({placeholders}) OR dst_entity_id IN ({placeholders}))"]
    params: list[Any] = [*ordered_ids, *ordered_ids]
    if cutoff:
        clauses.append("published_at <= ?")
        params.append(_cutoff_upper(cutoff))
    if active_only:
        clauses.append("valid_to IS NULL")
    rows = conn.execute(
        f"""
        SELECT * FROM edges
        WHERE {' AND '.join(clauses)}
        ORDER BY valid_from DESC, published_at DESC, id ASC
        """,
        params,
    ).fetchall()
    return [dict(r) for r in rows]


def _dedupe_parallel_edges(edges: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep only the most recent edge per `(src_entity_id, dst_entity_id, relation_type)`."""
    seen: set[tuple[str, str, str]] = set()
    kept: list[dict[str, Any]] = []
    for ed in edges:
        key = (
            str(ed["src_entity_id"]),
            str(ed["dst_entity_id"]),
            str(ed["relation_type"]),
        )
        if key in seen:
            continue
        seen.add(key)
        kept.append(ed)
    return kept


def register_read_tools(
    server: MCPServer[Any],
    paths: WorkspacePaths,
    *,
    mode: McpMode,
) -> None:
    """Register all 15 read-only research tools backed by SQLite `mode=ro`."""

    @server.tool(
        name="get_workspace_status",
        description=(
            "Return workspace health, active MCP mode (`read_only` or `allow_write`), "
            "adapter sync status (`sync_state`), record counts per table/adapter, "
            "date coverage, recent runs, pending warnings (such as `unresolved_isin`), "
            "and `metrics_stale`. Call this tool first at the start of a research session "
            "so missing coverage is never mistaken for absence of events."
        ),
        annotations=_RO_ANNOTATIONS,
    )
    def get_workspace_status() -> dict[str, Any]:
        try:
            _require_db(paths)
            ro = open_readonly_connection(paths.db_path)
            try:
                as_of = _default_as_of(ro)
                stale = _metrics_stale(ro)
                adapters = [
                    dict(r)
                    for r in ro.execute(
                        "SELECT * FROM sync_state ORDER BY adapter_id ASC"
                    ).fetchall()
                ]
                raw_counts = {
                    str(r["adapter_id"]): int(r["cnt"])
                    for r in ro.execute(
                        "SELECT adapter_id, COUNT(DISTINCT source_record_id) AS cnt "
                        "FROM raw_records GROUP BY adapter_id"
                    ).fetchall()
                }
                table_counts = {
                    tbl: int(ro.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0])
                    for tbl in (
                        "raw_records",
                        "entities",
                        "entity_aliases",
                        "entity_reviews",
                        "events",
                        "edges",
                        "observations",
                        "evidence",
                        "derived_metrics",
                    )
                }
                recent_runs = [
                    dict(r)
                    for r in ro.execute(
                        "SELECT run_id, command, started_at, finished_at, status "
                        "FROM sync_runs ORDER BY started_at DESC LIMIT 8"
                    ).fetchall()
                ]
                warnings = [
                    f"{a['adapter_id']}: {a['last_error_code']} — {a['last_error_message']}"
                    for a in adapters
                    if a.get("last_error_code") or a.get("health_status") == "degraded"
                ]
                pending_reviews = int(
                    ro.execute(
                        "SELECT COUNT(*) FROM entity_reviews WHERE status = 'pending'"
                    ).fetchone()[0]
                )
            finally:
                ro.close()

            write_hint = (
                None
                if mode == "allow_write"
                else (
                    "Run `mergen sync` / `mergen parse` in CLI, "
                    "or start `mergen mcp --allow-write`."
                )
            )
            return build_envelope(
                "ok",
                {
                    "workspace": str(paths.root),
                    "db_path": str(paths.db_path),
                    "mcp_mode": mode,
                    "write_tools_enabled": mode == "allow_write",
                    "table_counts": table_counts,
                    "raw_distinct_by_adapter": raw_counts,
                    "adapters": adapters,
                    "recent_runs": recent_runs,
                    "pending_reviews": pending_reviews,
                    "warnings": warnings,
                },
                suggested_cli_command=write_hint if warnings else None,
                as_of=as_of,
                method="workspace_status",
                mode=mode,
                metrics_stale=stale,
            )
        except Exception as exc:
            return error_envelope(exc, mode=mode, method="workspace_status")

    @server.tool(
        name="list_funds",
        description=(
            "List all investment funds currently parsed in the local database "
            "(equivalent to `mergen funds`), including fund code, ISIN, official name, "
            "earliest/latest observation date, observation count, disclosed monthly PDR count, "
            "and active/total holding count. No writes or network access occur."
        ),
        annotations=_RO_ANNOTATIONS,
    )
    def list_funds_tool() -> dict[str, Any]:
        try:
            _require_db(paths)
            funds = list_funds(paths)
            ro = open_readonly_connection(paths.db_path)
            try:
                as_of = _default_as_of(ro)
                stale = _metrics_stale(ro)
            finally:
                ro.close()
            if not funds:
                return build_envelope(
                    "not_found",
                    [],
                    reason="No parsed funds exist in workspace.db yet.",
                    suggested_cli_command="mergen sync 2026/06 --fund <FUND> (then mergen parse)",
                    as_of=as_of,
                    method="list_funds",
                    mode=mode,
                    metrics_stale=stale,
                )
            return build_envelope(
                "ok",
                funds,
                as_of=as_of,
                method="list_funds",
                mode=mode,
                limit=len(funds),
                metrics_stale=stale,
            )
        except Exception as exc:
            return error_envelope(exc, mode=mode, method="list_funds")

    @server.tool(
        name="search_entities",
        description=(
            "Search entities (funds, companies, indices, institutions, people) across "
            "`primary_code`, active `entity_aliases` (including ISINs and OCR aliases), "
            "and SQLite FTS5 full-text index. Returns canonical IDs needed by timeline, "
            "connection, snapshot, and evidence tools. Optional `entity_type` filters "
            "one of: fund, company, person, institution, index, security, macro_series."
        ),
        annotations=_RO_ANNOTATIONS,
    )
    def search_entities(
        query: str,
        entity_type: str | None = None,
        limit: int = 20,
    ) -> dict[str, Any]:
        try:
            _require_db(paths)
            cap = _clamp_limit(limit, maximum=100)
            cleaned = query.strip()
            if not cleaned:
                return build_envelope("error", reason="`query` must not be empty.", mode=mode)
            ro = open_readonly_connection(paths.db_path)
            try:
                as_of = _default_as_of(ro)
                ent_repo = EntityRepository(ro)
                upper = cleaned.upper()
                found: dict[str, dict[str, Any]] = {}

                # Exact code / alias match first.
                exact_rows = ro.execute(
                    """
                    SELECT DISTINCT e.* FROM entities e
                    LEFT JOIN entity_aliases a
                      ON a.canonical_entity_id = e.id AND a.is_active = 1
                    WHERE UPPER(COALESCE(e.primary_code, '')) = ?
                       OR UPPER(COALESCE(a.alias_text, '')) = ?
                       OR e.id = ?
                    LIMIT ?
                    """,
                    (upper, upper, cleaned, cap),
                ).fetchall()
                for r in exact_rows:
                    found[str(r["id"])] = dict(r)

                # FTS5 fallback.
                if len(found) < cap:
                    safe_fts = '"' + cleaned.replace('"', '""') + '"'
                    try:
                        for ent in ent_repo.search_fts(safe_fts, limit=cap):
                            found.setdefault(ent.id, ent.model_dump())
                    except Exception:
                        pass

                # Substring fallback.
                if len(found) < cap:
                    like = f"%{upper}%"
                    sub_rows = ro.execute(
                        """
                        SELECT * FROM entities
                        WHERE UPPER(canonical_name) LIKE ?
                           OR UPPER(COALESCE(primary_code, '')) LIKE ?
                        ORDER BY primary_code ASC LIMIT ?
                        """,
                        (like, like, cap),
                    ).fetchall()
                    for r in sub_rows:
                        found.setdefault(str(r["id"]), dict(r))

                items = list(found.values())
                if entity_type:
                    et = entity_type.strip().lower()
                    items = [it for it in items if str(it.get("entity_type")) == et]
                truncated = len(items) > cap
                items = items[:cap]

                enriched: list[dict[str, Any]] = []
                for it in items:
                    aliases = [
                        str(r[0])
                        for r in ro.execute(
                            "SELECT alias_text FROM entity_aliases "
                            "WHERE canonical_entity_id = ? AND is_active = 1",
                            (str(it["id"]),),
                        ).fetchall()
                    ]
                    it["aliases"] = sorted(set(aliases))
                    enriched.append(it)
            finally:
                ro.close()

            if not enriched:
                return build_envelope(
                    "not_found",
                    [],
                    reason=f"No entities matched query {query!r}.",
                    as_of=as_of,
                    method="search_entities",
                    mode=mode,
                    limit=cap,
                )
            return build_envelope(
                "ok",
                enriched,
                as_of=as_of,
                method="search_entities",
                mode=mode,
                limit=cap,
                truncated=truncated,
            )
        except Exception as exc:
            return error_envelope(exc, mode=mode, method="search_entities")

    @server.tool(
        name="get_entity_timeline",
        description=(
            "Fetch the chronological official event timeline (`portfolio_report`, "
            "`disclosure`, `regulatory_decision`, `bulletin_item`) for an entity code, "
            "ISIN, name, or entity ID. Uses bitemporal filtering (`published_at <= as_of`). "
            "Dates use `YYYY-MM-DD`. Every returned event includes linked `evidence_ids` "
            "so callers can verify quotes via `get_evidence`."
        ),
        annotations=_RO_ANNOTATIONS,
    )
    def get_entity_timeline(
        entity: str,
        date_from: str | None = None,
        date_to: str | None = None,
        as_of: str | None = None,
        event_type: str | None = None,
        include_mentioned: bool = False,
        limit: int = 50,
    ) -> dict[str, Any]:
        try:
            _require_db(paths)
            cap = _clamp_limit(limit, maximum=200)
            ro = open_readonly_connection(paths.db_path)
            try:
                resolved = _resolve_entity_row(ro, entity)
                if resolved is None:
                    return build_envelope(
                        "not_found",
                        reason=f"Entity not found: {entity!r}.",
                        suggested_alternative="Call `search_entities` to discover valid codes.",
                        mode=mode,
                        method="get_entity_timeline",
                    )
                cutoff = as_of or _default_as_of(ro)
                ent_id = str(resolved["id"])
                clauses = ["ev.primary_entity_id = ?"]
                params: list[Any] = [ent_id]
                if cutoff:
                    clauses.append("ev.published_at <= ?")
                    params.append(_cutoff_upper(cutoff))
                if date_from:
                    clauses.append("COALESCE(ev.effective_date, SUBSTR(ev.published_at,1,10)) >= ?")
                    params.append(date_from)
                if date_to:
                    clauses.append("COALESCE(ev.effective_date, SUBSTR(ev.published_at,1,10)) <= ?")
                    params.append(date_to)
                if event_type:
                    clauses.append("ev.event_type = ?")
                    params.append(event_type.strip().lower())
                where = " AND ".join(clauses)
                params.append(cap + 1)
                rows = ro.execute(
                    f"""
                    SELECT ev.id, ev.event_type, ev.title, ev.summary, ev.effective_date,
                           ev.published_at, ev.fetched_at
                    FROM events ev
                    WHERE {where}
                    ORDER BY ev.published_at DESC, ev.id ASC
                    LIMIT ?
                    """,
                    params,
                ).fetchall()
                collected: dict[str, dict[str, Any]] = {}
                for r in rows:
                    item = dict(r)
                    item["match_source"] = "primary"
                    collected[str(r["id"])] = item

                if include_mentioned and len(collected) < cap + 1:
                    edge_clauses = [
                        "ed.relation_type IN ('DECISION_ON', 'MENTIONS')",
                        "(ed.src_entity_id = ? OR ed.dst_entity_id = ?)",
                    ]
                    edge_params: list[Any] = [ent_id, ent_id]
                    if cutoff:
                        edge_clauses.append("ev.published_at <= ?")
                        edge_params.append(_cutoff_upper(cutoff))
                    edge_rows = ro.execute(
                        f"""
                        SELECT DISTINCT ev.id, ev.event_type, ev.title, ev.summary,
                               ev.effective_date, ev.published_at, ev.fetched_at
                        FROM edges ed
                        JOIN events ev
                          ON ev.raw_record_id = ed.raw_record_id
                         AND ev.event_type IN ('regulatory_decision', 'bulletin_item', 'disclosure')
                        WHERE {' AND '.join(edge_clauses)}
                        ORDER BY ev.published_at DESC, ev.id ASC
                        LIMIT ?
                        """,
                        [*edge_params, cap + 1],
                    ).fetchall()
                    for r in edge_rows:
                        ev_id = str(r["id"])
                        if ev_id not in collected:
                            item = dict(r)
                            item["match_source"] = "edge"
                            collected[ev_id] = item

                    if len(collected) < cap + 1:
                        isin_row = ro.execute(
                            f"""
                            SELECT a.alias_text FROM entity_aliases a
                            WHERE a.canonical_entity_id = ? AND a.is_active = 1 AND {_ISIN_SQL}
                            ORDER BY a.created_at ASC LIMIT 1
                            """,
                            (ent_id,),
                        ).fetchone()
                        target = _prepare_target(
                            ChainTarget(
                                entity_id=ent_id,
                                ticker=str(resolved["primary_code"] or ent_id[:8]),
                                name=str(resolved["canonical_name"]),
                                isin=str(isin_row[0]) if isin_row else None,
                            )
                        )
                        m_clauses = ["ev.primary_entity_id IS NOT ?"]
                        m_params: list[Any] = [ent_id]
                        if cutoff:
                            m_clauses.append("ev.published_at <= ?")
                            m_params.append(_cutoff_upper(cutoff))
                        if date_from:
                            m_clauses.append(
                                "COALESCE(ev.effective_date, SUBSTR(ev.published_at,1,10)) >= ?"
                            )
                            m_params.append(date_from)
                        if date_to:
                            m_clauses.append(
                                "COALESCE(ev.effective_date, SUBSTR(ev.published_at,1,10)) <= ?"
                            )
                            m_params.append(date_to)
                        if event_type:
                            m_clauses.append("ev.event_type = ?")
                            m_params.append(event_type.strip().lower())
                        cand_rows = ro.execute(
                            f"""
                            SELECT ev.id, ev.event_type, ev.title, ev.summary,
                                   ev.effective_date, ev.published_at, ev.fetched_at,
                                   COALESCE(evi.raw_excerpt, '') AS raw_excerpt
                            FROM events ev
                            LEFT JOIN record_evidence re
                              ON re.record_type = 'event' AND re.record_id = ev.id
                            LEFT JOIN evidence evi ON evi.id = re.evidence_id
                            WHERE {' AND '.join(m_clauses)}
                            ORDER BY ev.published_at DESC, ev.id ASC
                            """,
                            m_params,
                        ).fetchall()
                        for r in cand_rows:
                            ev_id = str(r["id"])
                            if ev_id in collected:
                                continue
                            blob = f"{r['title']}\n{r['summary'] or ''}\n{r['raw_excerpt']}"
                            ev_prep = _prepare_event_text(blob)
                            hit = _match_prepared(ev_prep, target, auto_threshold=88.0)
                            if hit is not None and hit.status == "matched":
                                collected[ev_id] = {
                                    "id": ev_id,
                                    "event_type": r["event_type"],
                                    "title": r["title"],
                                    "summary": r["summary"],
                                    "effective_date": r["effective_date"],
                                    "published_at": r["published_at"],
                                    "fetched_at": r["fetched_at"],
                                    "match_source": "mentioned",
                                }
                                if len(collected) >= cap + 1:
                                    break

                sorted_events = sorted(
                    collected.values(),
                    key=lambda x: (str(x["published_at"]), str(x["id"])),
                    reverse=True,
                )
                truncated = len(sorted_events) > cap
                events_out: list[dict[str, Any]] = []
                for item in sorted_events[:cap]:
                    eid = str(item["id"])
                    evd_ids = [
                        str(er[0])
                        for er in ro.execute(
                            "SELECT evidence_id FROM record_evidence "
                            "WHERE record_type = 'event' AND record_id = ?",
                            (eid,),
                        ).fetchall()
                    ]
                    item["evidence_ids"] = evd_ids
                    events_out.append(item)
            finally:
                ro.close()

            return build_envelope(
                "ok",
                {
                    "entity": {
                        "id": str(resolved["id"]),
                        "entity_type": str(resolved["entity_type"]),
                        "primary_code": resolved["primary_code"],
                        "canonical_name": str(resolved["canonical_name"]),
                    },
                    "events": events_out,
                },
                as_of=cutoff,
                window=f"{date_from or '*'}..{date_to or '*'}",
                method="get_entity_timeline",
                mode=mode,
                limit=cap,
                truncated=truncated,
            )
        except Exception as exc:
            return error_envelope(exc, mode=mode, method="get_entity_timeline")

    @server.tool(
        name="trace_connections",
        description=(
            "Traverse ONLY official structural edges (`HOLDS`, `MANAGED_BY`, `ISSUED_BY`, "
            "`DECISION_ON`, `MENTIONS`) in the graph — statistical or ML similarity is "
            "never stored here. When `target_entity` is supplied, finds the shortest "
            "official path up to `max_depth` (1..3). Otherwise returns the bounded "
            "neighborhood around `entity` with edge validity dates."
        ),
        annotations=_RO_ANNOTATIONS,
    )
    def trace_connections(
        entity: str,
        target_entity: str | None = None,
        max_depth: int = 2,
        as_of: str | None = None,
        active_only: bool = True,
        deduplicate: bool = True,
        limit: int = 100,
    ) -> dict[str, Any]:
        try:
            _require_db(paths)
            depth = max(1, min(int(max_depth), 3))
            cap = _clamp_limit(limit, maximum=250)
            ro = open_readonly_connection(paths.db_path)
            try:
                src = _resolve_entity_row(ro, entity)
                if src is None:
                    return build_envelope(
                        "not_found",
                        reason=f"Source entity not found: {entity!r}.",
                        mode=mode,
                        method="trace_connections",
                    )
                dst = _resolve_entity_row(ro, target_entity) if target_entity else None
                if target_entity and dst is None:
                    return build_envelope(
                        "not_found",
                        reason=f"Target entity not found: {target_entity!r}.",
                        mode=mode,
                        method="trace_connections",
                    )
                cutoff = as_of or _default_as_of(ro)
                src_id = str(src["id"])

                adj: dict[str, list[tuple[str, dict[str, Any]]]] = {}
                seen_edge_ids: set[str] = set()
                expanded: set[str] = set()
                ring: set[str] = {src_id}
                for _ in range(depth):
                    to_query = ring - expanded
                    if not to_query:
                        break
                    expanded.update(to_query)
                    fetched = _fetch_incident_edges(
                        ro, to_query, cutoff=cutoff, active_only=active_only
                    )
                    if active_only and deduplicate:
                        fetched = _dedupe_parallel_edges(fetched)
                    next_ring: set[str] = set()
                    for ed in fetched:
                        ed_id = str(ed["id"])
                        if ed_id in seen_edge_ids:
                            continue
                        seen_edge_ids.add(ed_id)
                        s_id = str(ed["src_entity_id"])
                        t_id = str(ed["dst_entity_id"])
                        adj.setdefault(s_id, []).append((t_id, ed))
                        adj.setdefault(t_id, []).append((s_id, ed))
                        if s_id not in expanded:
                            next_ring.add(s_id)
                        if t_id not in expanded:
                            next_ring.add(t_id)
                    ring = next_ring

                if dst is not None:
                    dst_id = str(dst["id"])
                    queue: deque[tuple[str, list[dict[str, Any]]]] = deque([(src_id, [])])
                    visited = {src_id}
                    found_path: list[dict[str, Any]] | None = None
                    while queue:
                        cur, path_edges = queue.popleft()
                        if cur == dst_id:
                            found_path = path_edges
                            break
                        if len(path_edges) >= depth:
                            continue
                        for nxt, ed in adj.get(cur, []):
                            if nxt not in visited:
                                visited.add(nxt)
                                queue.append((nxt, [*path_edges, ed]))
                    data_out: dict[str, Any] = {
                        "source": _entity_brief(ro, src_id),
                        "target": _entity_brief(ro, dst_id),
                        "path_found": found_path is not None,
                        "path_edges": found_path or [],
                    }
                    truncated = False
                else:
                    seen_nodes = {src_id}
                    frontier: deque[tuple[str, int]] = deque([(src_id, 0)])
                    collected_edges: dict[str, dict[str, Any]] = {}
                    seen_pair_keys: set[tuple[str, str, str]] = set()
                    truncated = False
                    while frontier:
                        cur, d_lvl = frontier.popleft()
                        if d_lvl >= depth:
                            continue
                        for nxt, ed in adj.get(cur, []):
                            pair_key = (
                                str(ed["src_entity_id"]),
                                str(ed["dst_entity_id"]),
                                str(ed["relation_type"]),
                            )
                            if active_only and deduplicate and pair_key in seen_pair_keys:
                                continue
                            if len(collected_edges) >= cap:
                                truncated = True
                                break
                            seen_pair_keys.add(pair_key)
                            collected_edges[str(ed["id"])] = ed
                            if nxt not in seen_nodes:
                                seen_nodes.add(nxt)
                                frontier.append((nxt, d_lvl + 1))
                        if truncated:
                            break
                    data_out = {
                        "source": _entity_brief(ro, src_id),
                        "nodes": [_entity_brief(ro, nid) for nid in sorted(seen_nodes)],
                        "edges": list(collected_edges.values()),
                    }
            finally:
                ro.close()

            return build_envelope(
                "ok",
                data_out,
                as_of=cutoff,
                method="trace_connections",
                mode=mode,
                limit=cap,
                truncated=truncated,
            )
        except Exception as exc:
            return error_envelope(exc, mode=mode, method="trace_connections")

    @server.tool(
        name="diff_snapshots",
        description=(
            "Compare two disclosed monthly KAP PDR portfolio snapshots for a fund. "
            "Returns `entered`, `exited`, `increased`, `decreased` holdings, "
            "`top5_weight_pct`, `hhi_prev`/`hhi_curr`, and `turnover_pct`. "
            "Defaults to comparing the earliest and latest snapshots available as of `as_of`."
        ),
        annotations=_RO_ANNOTATIONS,
    )
    def diff_snapshots_tool(
        fund_code: str,
        from_date: str | None = None,
        to_date: str | None = None,
        as_of: str | None = None,
        limit: int = 60,
    ) -> dict[str, Any]:
        try:
            _require_db(paths)
            cap = _clamp_limit(limit, maximum=200)
            ro = open_readonly_connection(paths.db_path)
            try:
                fund = _resolve_entity_row(ro, fund_code)
                if fund is None or str(fund["entity_type"]) != "fund":
                    return build_envelope(
                        "not_found",
                        reason=f"Fund not found: {fund_code!r}.",
                        suggested_alternative="Call `list_funds` to see available funds.",
                        mode=mode,
                        method="diff_snapshots",
                    )
                cutoff = as_of or _default_as_of(ro)
                pub_clause = "AND o.published_at <= ?" if cutoff else ""
                p_args: list[Any] = [str(fund["id"])]
                if cutoff:
                    p_args.append(cutoff + "T23:59:59+99:99" if len(cutoff) == 10 else cutoff)
                dates = [
                    str(r[0])
                    for r in ro.execute(
                        f"""
                        SELECT DISTINCT o.effective_date
                        FROM edges ed
                        JOIN observations o
                          ON o.subject_type = 'edge' AND o.subject_id = ed.id
                         AND o.metric_name = 'portfolio_weight_pct'
                        WHERE ed.src_entity_id = ? AND ed.relation_type = 'HOLDS' {pub_clause}
                        ORDER BY o.effective_date ASC
                        """,
                        p_args,
                    ).fetchall()
                ]
                if len(dates) < 2:
                    return build_envelope(
                        "not_applicable",
                        {"available_dates": dates},
                        reason="At least two PDR snapshots are required to diff holdings.",
                        as_of=cutoff,
                        mode=mode,
                        method="diff_snapshots",
                    )
                chosen_from = from_date or dates[0]
                chosen_to = to_date or dates[-1]
                if chosen_from not in dates or chosen_to not in dates:
                    return build_envelope(
                        "not_found",
                        {"available_dates": dates},
                        reason=f"Requested snapshot date missing ({chosen_from} -> {chosen_to}).",
                        as_of=cutoff,
                        mode=mode,
                        method="diff_snapshots",
                    )
                snap_prev = _load_snapshot(ro, str(fund["id"]), chosen_from, cutoff)
                snap_curr = _load_snapshot(ro, str(fund["id"]), chosen_to, cutoff)
                diff = diff_snapshots(snap_prev, snap_curr)
            finally:
                ro.close()

            changes = list(diff.changes)
            truncated = len(changes) > cap
            return build_envelope(
                "ok",
                {
                    "fund_code": fund["primary_code"],
                    "available_dates": dates,
                    "from_date": diff.from_date,
                    "to_date": diff.to_date,
                    "turnover_pct": diff.turnover_pct,
                    "top5_weight_pct": diff.top5_weight_pct,
                    "hhi_prev": diff.hhi_prev,
                    "hhi_curr": diff.hhi_curr,
                    "entered_count": len(diff.entered),
                    "exited_count": len(diff.exited),
                    "changes": changes[:cap],
                },
                as_of=cutoff,
                window=f"{chosen_from}..{chosen_to}",
                method="diff_snapshots",
                mode=mode,
                limit=cap,
                truncated=truncated,
            )
        except Exception as exc:
            return error_envelope(exc, mode=mode, method="diff_snapshots")

    @server.tool(
        name="find_co_occurrences",
        description=(
            "Return entity pairs appearing together inside the same single disclosure or "
            "SPK decision item (never across entire weekly bulletins, and skipping flattened "
            "multi-row PDF tables). Useful for exploring factual co-mentions; co-occurrence "
            "does not imply causality or wrongdoing. Optionally filter to one `fund_code`."
        ),
        annotations=_RO_ANNOTATIONS,
    )
    def find_co_occurrences(
        fund_code: str | None = None,
        window: str | None = None,
        as_of: str | None = None,
        limit: int = 20,
    ) -> dict[str, Any]:
        try:
            _require_db(paths)
            cap = _clamp_limit(limit, maximum=100)
            target_fund = fund_code
            if not target_fund:
                funds = list_funds(paths)
                if not funds:
                    return build_envelope(
                        "not_found",
                        reason="No funds available to inspect co-occurrences.",
                        mode=mode,
                        method="find_co_occurrences",
                    )
                target_fund = funds[0].code
            ro = open_readonly_connection(paths.db_path)
            try:
                fund_row = _resolve_entity_row(ro, target_fund)
                if fund_row is None or str(fund_row["entity_type"]) != "fund":
                    return build_envelope(
                        "not_found",
                        reason=f"Fund not found: {target_fund!r}.",
                        suggested_alternative="Call `list_funds` to see available funds.",
                        mode=mode,
                        method="find_co_occurrences",
                    )
                pairs, as_of_iso, win_str = _run_co_occurrences_fast(
                    ro, fund_row, window=window, as_of=as_of, limit=cap
                )
            finally:
                ro.close()
            truncated = len(pairs) > cap
            return build_envelope(
                "ok",
                {
                    "fund_code": str(fund_row["primary_code"] or target_fund.upper()),
                    "pairs": pairs[:cap],
                },
                as_of=as_of_iso,
                window=win_str,
                method="single_item_co_occurrence",
                mode=mode,
                limit=cap,
                truncated=truncated,
            )
        except Exception as exc:
            return error_envelope(exc, mode=mode, method="find_co_occurrences")

    @server.tool(
        name="get_metrics",
        description=(
            "Run the complete read-only `mergen analyze` engine live (`save_metrics=False`, "
            "zero DB writes) for a fund. Returns profile eligibility gate (`not_applicable` "
            "for equity beta on money-market funds), NAV/AUM/investor/net-flow summaries, "
            "`lag=+1` benchmark comparison (`XU100`, `XTUMY`, `TP.APIFON4`), monthly PDR "
            "diffs, MAD z-score anomalies, `±5` trading-day event windows, `networkx` graph "
            "metrics, optional `[ml]` (`IsolationForest` + `LOF` or `skipped`), citation "
            "sources, and warnings. Output is strictly neutral numerical facts — never "
            "investment advice. Set `include_event_chains=true` to include compact timelines."
        ),
        annotations=_RO_ANNOTATIONS,
    )
    def get_metrics(
        fund_code: str,
        window: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        as_of: str | None = None,
        include_event_chains: bool = False,
        include_diffs: bool = True,
        max_chains: int = 6,
    ) -> dict[str, Any]:
        try:
            _require_db(paths)
            report = run_analyze(
                paths,
                fund_code,
                window=window,
                date_from=date_from,
                date_to=date_to,
                as_of=as_of,
                save_metrics=False,
            )
            payload = report_to_dict(report)
            if not include_diffs:
                payload.pop("overall_diff", None)
                payload.pop("monthly_diffs", None)
            if not include_event_chains:
                payload.pop("event_chains", None)
            elif "event_chains" in payload and isinstance(payload["event_chains"], (list, tuple)):
                chain_cap = max(1, min(max_chains, 20))
                payload["event_chains"] = list(payload["event_chains"][:chain_cap])

            all_sources = payload.get("sources")
            if isinstance(all_sources, dict):
                keep_refs = _collect_referenced_source_ids(payload)
                payload["sources"] = {
                    k: v for k, v in all_sources.items() if k in keep_refs
                }

            ro = open_readonly_connection(paths.db_path)
            try:
                stale = _metrics_stale(ro)
            finally:
                ro.close()

            return build_envelope(
                "ok",
                payload,
                as_of=report.window.as_of_iso,
                window=f"{report.window.start_iso}..{report.window.end_iso}",
                method="analyze_live_readonly",
                mode=mode,
                metrics_stale=stale,
            )
        except Exception as exc:
            env = error_envelope(exc, mode=mode, method="get_metrics")
            if env["status"] == "not_found":
                env["suggested_alternative"] = "Call `list_funds` to see available funds."
            return env

    @server.tool(
        name="compare_funds",
        description=(
            "Compare two synced funds side-by-side (equivalent to `mergen compare F1 F2`) "
            "strictly read-only across their overlapping date range. Returns portfolio "
            "cosine similarity (`0.0` disjoint to `1.0` identical), common weight overlap "
            "percentage, shared holdings, largest unique holdings, and aligned daily NAV "
            "return correlation."
        ),
        annotations=_RO_ANNOTATIONS,
    )
    def compare_funds_tool(
        left_fund: str,
        right_fund: str,
        window: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        as_of: str | None = None,
    ) -> dict[str, Any]:
        try:
            _require_db(paths)
            report = run_compare(
                paths,
                left_fund,
                right_fund,
                window=window,
                date_from=date_from,
                date_to=date_to,
                as_of=as_of,
            )
            return build_envelope(
                "ok",
                report,
                as_of=report.window.as_of_iso,
                window=f"{report.window.start_iso}..{report.window.end_iso}",
                method="compare_funds",
                mode=mode,
            )
        except Exception as exc:
            return error_envelope(exc, mode=mode, method="compare_funds")

    @server.tool(
        name="compare_many",
        description=(
            "Compare 2+ synced funds as a neutral matrix (equivalent to "
            "`mergen compare F1 F2 [F3 ...]`) strictly read-only across their intersecting "
            "date range. Returns per-fund nominal/real return (CPI), max drawdown, positive-day %, "
            "daily volatility, BIST 100 beta (lag=+1), net flow, top-5 & max single holding %, "
            "HHI, KAP annual management fee, official SPK match count, and flow-divergence count. "
            "Leaves `compare_funds(left_fund, right_fund)` unchanged for pairwise overlap analysis."
        ),
        annotations=_RO_ANNOTATIONS,
    )
    def compare_many_tool(
        funds: list[str],
        window: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        as_of: str | None = None,
    ) -> dict[str, Any]:
        try:
            _require_db(paths)
            report = run_compare_many(
                paths,
                funds,
                window=window,
                date_from=date_from,
                date_to=date_to,
                as_of=as_of,
            )
            return build_envelope(
                "ok",
                report,
                as_of=report.window.as_of_iso,
                window=f"{report.window.start_iso}..{report.window.end_iso}",
                method="compare_many",
                mode=mode,
            )
        except Exception as exc:
            return error_envelope(exc, mode=mode, method="compare_many")

    @server.tool(
        name="get_market_snapshot",
        description=(
            "Return the latest local EVDS3 market snapshot (strictly read-only, no sync): "
            "BIST 100, XTUMY, sector indices, BIST Gold (TL/kg & USD/oz), USD/TRY, EUR/TRY, "
            "and TCMB AOFM policy rate with daily change."
        ),
        annotations=_RO_ANNOTATIONS,
    )
    def get_market_snapshot_tool() -> dict[str, Any]:
        try:
            _require_db(paths)
            snap = _get_market_snapshot(paths, sync_first=False)
            return build_envelope(
                "ok",
                snap,
                as_of=snap.latest_date,
                method="get_market_snapshot",
                mode=mode,
            )
        except Exception as exc:
            return error_envelope(exc, mode=mode, method="get_market_snapshot")

    @server.tool(
        name="get_holdings",
        description=(
            "Lightweight lookup of a fund's disclosed KAP PDR portfolio weights for a "
            "single `snapshot_date` (or latest `<= as_of`). Much smaller and faster than "
            "`get_metrics` when you only need current or dated holdings."
        ),
        annotations=_RO_ANNOTATIONS,
    )
    def get_holdings(
        fund_code: str,
        snapshot_date: str | None = None,
        as_of: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        try:
            _require_db(paths)
            cap = _clamp_limit(limit, maximum=200)
            ro = open_readonly_connection(paths.db_path)
            try:
                fund = _resolve_entity_row(ro, fund_code)
                if fund is None or str(fund["entity_type"]) != "fund":
                    return build_envelope(
                        "not_found",
                        reason=f"Fund not found: {fund_code!r}.",
                        suggested_alternative="Call `list_funds` to see available funds.",
                        mode=mode,
                        method="get_holdings",
                    )
                cutoff = as_of or _default_as_of(ro)
                pub_clause = "AND o.published_at <= ?" if cutoff else ""
                args: list[Any] = [str(fund["id"])]
                if cutoff:
                    args.append(_cutoff_upper(cutoff))
                dates = [
                    str(r[0])
                    for r in ro.execute(
                        f"""
                        SELECT DISTINCT o.effective_date
                        FROM edges ed
                        JOIN observations o
                          ON o.subject_type = 'edge' AND o.subject_id = ed.id
                         AND o.metric_name = 'portfolio_weight_pct'
                        WHERE ed.src_entity_id = ? AND ed.relation_type = 'HOLDS' {pub_clause}
                        ORDER BY o.effective_date DESC
                        """,
                        args,
                    ).fetchall()
                ]
                if not dates:
                    return build_envelope(
                        "not_found",
                        {"available_dates": []},
                        reason=f"No PDR holdings found for {fund['primary_code']}.",
                        as_of=cutoff,
                        mode=mode,
                        method="get_holdings",
                    )
                chosen = snapshot_date or dates[0]
                if chosen not in dates:
                    return build_envelope(
                        "not_found",
                        {"available_dates": dates},
                        reason=f"Snapshot date not found: {chosen}.",
                        as_of=cutoff,
                        mode=mode,
                        method="get_holdings",
                    )
                h_params: list[Any] = [str(fund["id"]), chosen]
                h_pub = ""
                if cutoff:
                    h_pub = "AND o.published_at <= ?"
                    h_params.append(_cutoff_upper(cutoff))
                rows = ro.execute(
                    f"""
                    SELECT e.id AS entity_id, e.primary_code AS ticker,
                           e.canonical_name AS name, e.country, o.value_num AS weight_pct,
                           o.published_at,
                           (SELECT a.alias_text FROM entity_aliases a
                            WHERE a.canonical_entity_id = e.id AND a.is_active = 1
                              AND {_ISIN_SQL}
                            ORDER BY a.created_at ASC LIMIT 1) AS isin
                    FROM edges ed
                    JOIN entities e ON e.id = ed.dst_entity_id
                    JOIN observations o
                      ON o.subject_type = 'edge' AND o.subject_id = ed.id
                     AND o.metric_name = 'portfolio_weight_pct'
                    WHERE ed.src_entity_id = ? AND ed.relation_type = 'HOLDS'
                      AND o.effective_date = ? {h_pub}
                    ORDER BY o.value_num DESC, e.primary_code ASC
                    LIMIT ?
                    """,
                    [*h_params, cap + 1],
                ).fetchall()
                truncated = len(rows) > cap
                holdings_out = [dict(r) for r in rows[:cap]]
            finally:
                ro.close()
            return build_envelope(
                "ok",
                {
                    "fund_code": fund["primary_code"],
                    "snapshot_date": chosen,
                    "available_dates": dates,
                    "holdings": holdings_out,
                },
                as_of=cutoff,
                window=chosen,
                method="get_holdings",
                mode=mode,
                limit=cap,
                truncated=truncated,
            )
        except Exception as exc:
            return error_envelope(exc, mode=mode, method="get_holdings")

    @server.tool(
        name="get_series",
        description=(
            "Lightweight lookup of raw daily time-series observations for a fund "
            "(`nav_price`, `aum`, `investor_count`, `shares_outstanding`, `alloc_*`) or "
            "EVDS3 index/macro series (`index_close`, `fx_rate`, `policy_rate_pct`). "
            "Respects `published_at <= as_of`."
        ),
        annotations=_RO_ANNOTATIONS,
    )
    def get_series(
        entity: str,
        metric_name: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        as_of: str | None = None,
        limit: int = 180,
    ) -> dict[str, Any]:
        try:
            _require_db(paths)
            cap = _clamp_limit(limit, maximum=500)
            ro = open_readonly_connection(paths.db_path)
            try:
                resolved = _resolve_entity_row(ro, entity)
                if resolved is None:
                    return build_envelope(
                        "not_found",
                        reason=f"Entity not found: {entity!r}.",
                        suggested_alternative="Call `list_funds` or `search_entities`.",
                        mode=mode,
                        method="get_series",
                    )
                ent_id = str(resolved["id"])
                cutoff = as_of or _default_as_of(ro)
                chosen_metric = (
                    metric_name.strip()
                    if metric_name
                    else ("nav_price" if str(resolved["entity_type"]) == "fund" else "index_close")
                )
                clauses = ["subject_type = 'entity'", "subject_id = ?", "metric_name = ?"]
                params: list[Any] = [ent_id, chosen_metric]
                if cutoff:
                    clauses.append("published_at <= ?")
                    params.append(_cutoff_upper(cutoff))
                if date_from:
                    clauses.append("effective_date >= ?")
                    params.append(date_from)
                if date_to:
                    clauses.append("effective_date <= ?")
                    params.append(date_to)
                avail = [
                    str(r[0])
                    for r in ro.execute(
                        "SELECT DISTINCT metric_name FROM observations "
                        "WHERE subject_type = 'entity' AND subject_id = ? "
                        "ORDER BY metric_name ASC",
                        (ent_id,),
                    ).fetchall()
                ]
                rows = ro.execute(
                    f"""
                    SELECT effective_date, published_at, value_num, unit, currency,
                           price_adjustment
                    FROM observations
                    WHERE {' AND '.join(clauses)}
                    ORDER BY effective_date DESC
                    LIMIT ?
                    """,
                    [*params, cap + 1],
                ).fetchall()
                truncated = len(rows) > cap
                points = [dict(r) for r in reversed(rows[:cap])]
            finally:
                ro.close()
            if not points:
                return build_envelope(
                    "not_found",
                    {"available_metrics": avail},
                    reason=f"No points for metric {chosen_metric!r} on {entity!r}.",
                    as_of=cutoff,
                    mode=mode,
                    method="get_series",
                )
            return build_envelope(
                "ok",
                {
                    "entity": resolved["primary_code"] or ent_id,
                    "metric_name": chosen_metric,
                    "available_metrics": avail,
                    "points": points,
                },
                as_of=cutoff,
                window=f"{date_from or '*'}..{date_to or '*'}",
                method="get_series",
                mode=mode,
                limit=cap,
                truncated=truncated,
            )
        except Exception as exc:
            return error_envelope(exc, mode=mode, method="get_series")

    @server.tool(
        name="get_evidence",
        description=(
            "Retrieve verifiable primary provenance (`source_url`, `published_at`, "
            "`fetched_at`, `adapter_id`, and `raw_excerpt`). Always call this tool to cite "
            "exact source excerpts before stating any factual claim about an event, edge, "
            "or regulatory action. Lookup by `evidence_id`, OR `(record_type, record_id)` "
            "(`event`, `edge`, `observation`), OR full-text `query` via `evidence_fts`. "
            "Supports `as_of`, `adapter_id`, `date_from`, and `date_to` filters."
        ),
        annotations=_RO_ANNOTATIONS,
    )
    def get_evidence(
        evidence_id: str | None = None,
        record_type: str | None = None,
        record_id: str | None = None,
        query: str | None = None,
        as_of: str | None = None,
        adapter_id: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        limit: int = 20,
    ) -> dict[str, Any]:
        try:
            _require_db(paths)
            cap = _clamp_limit(limit, maximum=100)
            ro = open_readonly_connection(paths.db_path)
            try:
                cutoff = as_of or _default_as_of(ro)
                extra_clauses: list[str] = []
                extra_params: list[Any] = []
                if cutoff:
                    extra_clauses.append("ev.published_at <= ?")
                    extra_params.append(_cutoff_upper(cutoff))
                if adapter_id:
                    extra_clauses.append("ev.adapter_id = ?")
                    extra_params.append(adapter_id.strip())
                if date_from:
                    extra_clauses.append("SUBSTR(ev.published_at, 1, 10) >= ?")
                    extra_params.append(date_from.strip())
                if date_to:
                    extra_clauses.append("SUBSTR(ev.published_at, 1, 10) <= ?")
                    extra_params.append(date_to.strip())
                extra_sql = (" AND " + " AND ".join(extra_clauses)) if extra_clauses else ""

                if evidence_id:
                    rows = ro.execute(
                        "SELECT ev.* FROM evidence ev WHERE ev.id = ?" + extra_sql,
                        (evidence_id.strip(), *extra_params),
                    ).fetchall()
                elif record_type and record_id:
                    rows = ro.execute(
                        f"""
                        SELECT ev.* FROM record_evidence re
                        JOIN evidence ev ON ev.id = re.evidence_id
                        WHERE re.record_type = ? AND re.record_id = ?{extra_sql}
                        ORDER BY ev.published_at ASC LIMIT ?
                        """,
                        (record_type.strip().lower(), record_id.strip(), *extra_params, cap + 1),
                    ).fetchall()
                elif query:
                    safe_fts = '"' + query.strip().replace('"', '""') + '"'
                    rows = ro.execute(
                        f"""
                        SELECT ev.* FROM evidence_fts f
                        JOIN evidence ev ON ev.id = f.evidence_id
                        WHERE evidence_fts MATCH ?{extra_sql}
                        ORDER BY ev.published_at DESC LIMIT ?
                        """,
                        (safe_fts, *extra_params, cap + 1),
                    ).fetchall()
                else:
                    return build_envelope(
                        "error",
                        reason="Provide `evidence_id`, `(record_type, record_id)`, or `query`.",
                        mode=mode,
                        method="get_evidence",
                    )
                truncated = len(rows) > cap
                items = [dict(r) for r in rows[:cap]]
            finally:
                ro.close()

            if not items:
                return build_envelope(
                    "not_found",
                    [],
                    reason="No matching evidence records found.",
                    as_of=cutoff,
                    mode=mode,
                    method="get_evidence",
                )
            return build_envelope(
                "ok",
                items,
                as_of=cutoff,
                window=f"{date_from or '*'}..{date_to or '*'}",
                method="get_evidence",
                mode=mode,
                limit=cap,
                truncated=truncated,
            )
        except Exception as exc:
            return error_envelope(exc, mode=mode, method="get_evidence")

    @server.tool(
        name="list_review_items",
        description=(
            "Read-only view of ambiguous duplicate entity review candidates "
            "(`pending`, `approved`, `rejected`, or `all`) and optionally active/inactive "
            "`entity_aliases` (equivalent to `mergen review list` / `aliases`). "
            "In `read_only` mode, includes `suggested_cli_command` for any manual fix."
        ),
        annotations=_RO_ANNOTATIONS,
    )
    def list_review_items(
        status: str = "pending",
        include_aliases: bool = False,
        query: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        try:
            _require_db(paths)
            chosen = status.strip().lower()
            if chosen not in ("pending", "approved", "rejected", "all"):
                return build_envelope(
                    "error",
                    reason="Invalid status (pending, approved, rejected, all).",
                    mode=mode,
                    method="list_review_items",
                )
            cap = _clamp_limit(limit, maximum=200)
            reviews = list_reviews(paths, status=chosen, limit=cap)
            aliases = (
                list_aliases(paths, query=query, include_inactive=True, limit=cap)
                if include_aliases
                else []
            )
            hint = (
                None
                if mode == "allow_write"
                else (
                    "Use `mergen review approve|reject|unmerge|alias` "
                    "or restart with `--allow-write`."
                )
            )
            return build_envelope(
                "ok",
                {"reviews": reviews, "aliases": aliases},
                suggested_cli_command=hint if reviews else None,
                method="list_review_items",
                mode=mode,
                limit=cap,
            )
        except Exception as exc:
            return error_envelope(exc, mode=mode, method="list_review_items")

    @server.tool(
        name="simulate_portfolio",
        description=(
            "Pure read-only multi-asset / DCA / bank-spread / reference-stopaj / Fisher "
            "real-return / break-even calculator (zero DB writes, zero personal data stored, "
            "zero investment advice). Pass `lots` as a list of objects: "
            "`{asset, date, amount_try, spread_pct?, is_tefas_traded?}`, where `asset` is a "
            "local fund code (e.g. `FUND1`), `GOLD_GRAM` (`TP.ALTINPIYASA.KAP02 / 1000`), "
            "`USD` (`TP.DK.USD.A.YTL`), or `EUR` (`TP.DK.EUR.A.YTL`)."
        ),
        annotations=_RO_ANNOTATIONS,
    )
    def simulate_portfolio_tool(
        lots: list[dict[str, Any]],
        as_of: str | None = None,
        include_stopaj: bool = True,
    ) -> dict[str, Any]:
        try:
            _require_db(paths)
            if not lots or len(lots) > 100:
                return build_envelope(
                    "error",
                    reason="Provide between 1 and 100 purchase lots.",
                    mode=mode,
                    method="simulate_portfolio",
                )
            parsed_lots: list[SimulatedLotInput] = []
            for raw_lot in lots:
                asset_code = str(raw_lot.get("asset") or "").strip().upper()
                p_date = str(raw_lot.get("date") or raw_lot.get("purchase_date") or "").strip()
                if not asset_code or not p_date:
                    return build_envelope(
                        "error",
                        reason="Each lot requires `asset` and `date` (YYYY-MM-DD).",
                        mode=mode,
                        method="simulate_portfolio",
                    )
                amount = float(raw_lot.get("amount_try") or 0.0)
                spread = float(raw_lot.get("spread_pct") or 0.0)
                tefas_flag = raw_lot.get("is_tefas_traded")
                parsed_lots.append(
                    SimulatedLotInput(
                        asset=asset_code,
                        purchase_date=p_date,
                        amount_try=amount,
                        spread_pct=spread,
                        is_tefas_traded=bool(tefas_flag) if tefas_flag is not None else None,
                    )
                )

            ro = open_readonly_connection(paths.db_path)
            try:
                cutoff = as_of or _default_as_of(ro)
                cut_pub = _cutoff_upper(cutoff) if cutoff else None
                spot_map: dict[str, tuple[str, str, str, str, float]] = {
                    "GOLD_GRAM": (
                        "TP.ALTINPIYASA.KAP02",
                        "index_close",
                        "gold_gram",
                        "BİST Altın (TL/gram)",
                        1000.0,
                    ),
                    "USD": (
                        "TP.DK.USD.A.YTL",
                        "fx_rate",
                        "usd",
                        "TCMB USD/TRY",
                        1.0,
                    ),
                    "EUR": (
                        "TP.DK.EUR.A.YTL",
                        "fx_rate",
                        "eur",
                        "TCMB EUR/TRY",
                        1.0,
                    ),
                }
                series_map: dict[str, AssetPriceSeries] = {}
                for asset_key in {lot.asset for lot in parsed_lots}:
                    if asset_key in spot_map:
                        evds_code, m_name, kind, label, div = spot_map[asset_key]
                        sql_p: list[Any] = [evds_code, m_name]
                        pub_sql = ""
                        if cut_pub:
                            pub_sql = "AND o.published_at <= ?"
                            sql_p.append(cut_pub)
                        rows = ro.execute(
                            f"""
                            SELECT o.effective_date, o.value_num
                            FROM observations o
                            JOIN entities e ON e.id = o.subject_id
                            WHERE o.subject_type = 'entity'
                              AND e.primary_code = ?
                              AND o.metric_name = ? {pub_sql}
                            ORDER BY o.effective_date ASC
                            """,
                            sql_p,
                        ).fetchall()
                        if rows:
                            series_map[asset_key] = AssetPriceSeries(
                                asset=asset_key,
                                asset_kind=kind,
                                display_name=label,
                                profile_key=kind,
                                points=tuple(
                                    TimePoint(str(r[0]), float(r[1])) for r in rows
                                ),
                                price_divisor=div,
                            )
                        continue

                    fund_row = _resolve_entity_row(ro, asset_key)
                    if fund_row is None or str(fund_row["entity_type"]) != "fund":
                        continue
                    f_id = str(fund_row["id"])
                    f_name = str(fund_row["canonical_name"])
                    sql_f: list[Any] = [f_id]
                    pub_sql = ""
                    if cut_pub:
                        pub_sql = "AND published_at <= ?"
                        sql_f.append(cut_pub)
                    p_rows = ro.execute(
                        f"""
                        SELECT effective_date, value_num FROM observations
                        WHERE subject_type = 'entity' AND subject_id = ?
                          AND metric_name = 'nav_price' {pub_sql}
                        ORDER BY effective_date ASC
                        """,
                        sql_f,
                    ).fetchall()
                    alloc_rows = ro.execute(
                        f"""
                        SELECT metric_name, value_num FROM observations
                        WHERE subject_type = 'entity' AND subject_id = ?
                          AND metric_name LIKE 'alloc_%' {pub_sql}
                          AND effective_date = (
                              SELECT MAX(effective_date) FROM observations
                              WHERE subject_type = 'entity' AND subject_id = ?
                                AND metric_name LIKE 'alloc_%' {pub_sql}
                          )
                        """,
                        [*sql_f, *sql_f],
                    ).fetchall()
                    mix = {
                        str(r[0]).removeprefix("alloc_"): float(r[1])
                        for r in alloc_rows
                    }
                    prof = detect_fund_profile(fund_name=f_name, latest_asset_mix=mix)
                    if p_rows:
                        series_map[asset_key] = AssetPriceSeries(
                            asset=asset_key,
                            asset_kind="fund",
                            display_name=f_name,
                            profile_key=prof.profile_key,
                            points=tuple(
                                TimePoint(str(r[0]), float(r[1])) for r in p_rows
                            ),
                        )

                cpi_args: list[Any] = []
                cpi_pub = ""
                if cut_pub:
                    cpi_pub = "AND o.published_at <= ?"
                    cpi_args.append(cut_pub)
                cpi_rows = ro.execute(
                    f"""
                    SELECT o.effective_date, o.value_num
                    FROM observations o
                    JOIN entities e ON e.id = o.subject_id
                    WHERE o.subject_type = 'entity'
                      AND e.primary_code = 'TP.TUKFIY2025.GENEL'
                      AND o.metric_name = 'cpi_index' {cpi_pub}
                    ORDER BY o.effective_date ASC
                    """,
                    cpi_args,
                ).fetchall()
                cpi_pts = [TimePoint(str(r[0]), float(r[1])) for r in cpi_rows]
            finally:
                ro.close()

            sim = _simulate_portfolio(
                parsed_lots,
                series_map,
                cpi_points=cpi_pts,
                include_stopaj=include_stopaj,
                as_of=cutoff,
            )
            return build_envelope(
                "ok" if sim.lots else "not_found",
                sim,
                reason=None if sim.lots else "No matching local price series found for lots.",
                as_of=sim.as_of,
                method="simulate_portfolio",
                mode=mode,
            )
        except Exception as exc:
            return error_envelope(exc, mode=mode, method="simulate_portfolio")
