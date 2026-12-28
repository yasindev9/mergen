"""Eleven strictly read-only MCP tools (`mode=ro` + `PRAGMA query_only = ON`)."""

from __future__ import annotations

import sqlite3
from collections import deque
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

from mergen.analysis.portfolio_diff import HoldingPosition, PortfolioSnapshot, diff_snapshots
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
)
from mergen.storage import EntityRepository, open_readonly_connection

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
                  AND a.alias_text LIKE 'TR%'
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


def register_read_tools(
    server: MCPServer[Any],
    paths: WorkspacePaths,
    *,
    mode: McpMode,
) -> None:
    """Register all 11 read-only research tools backed by SQLite `mode=ro`."""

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
                    suggested_cli_command="mergen sync 2026/06 --fund RBH && mergen parse",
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
                clauses = ["ev.primary_entity_id = ?"]
                params: list[Any] = [str(resolved["id"])]
                if cutoff:
                    clauses.append("ev.published_at <= ?")
                    params.append(cutoff + "T23:59:59+99:99" if len(cutoff) == 10 else cutoff)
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
                truncated = len(rows) > cap
                events_out: list[dict[str, Any]] = []
                for r in rows[:cap]:
                    eid = str(r["id"])
                    evd_ids = [
                        str(er[0])
                        for er in ro.execute(
                            "SELECT evidence_id FROM record_evidence "
                            "WHERE record_type = 'event' AND record_id = ?",
                            (eid,),
                        ).fetchall()
                    ]
                    item = dict(r)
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
                clauses = ["1=1"]
                params: list[Any] = []
                if cutoff:
                    clauses.append("published_at <= ?")
                    params.append(cutoff + "T23:59:59+99:99" if len(cutoff) == 10 else cutoff)
                if active_only:
                    clauses.append("valid_to IS NULL")
                all_edges = [
                    dict(r)
                    for r in ro.execute(
                        f"SELECT * FROM edges WHERE {' AND '.join(clauses)}",
                        params,
                    ).fetchall()
                ]
                adj: dict[str, list[tuple[str, dict[str, Any]]]] = {}
                for ed in all_edges:
                    s_id = str(ed["src_entity_id"])
                    t_id = str(ed["dst_entity_id"])
                    adj.setdefault(s_id, []).append((t_id, ed))
                    adj.setdefault(t_id, []).append((s_id, ed))

                src_id = str(src["id"])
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
                    frontier = [(src_id, 0)]
                    collected_edges: dict[str, dict[str, Any]] = {}
                    while frontier and len(collected_edges) < cap:
                        cur, d_lvl = frontier.pop(0)
                        if d_lvl >= depth:
                            continue
                        for nxt, ed in adj.get(cur, []):
                            collected_edges[str(ed["id"])] = ed
                            if nxt not in seen_nodes:
                                seen_nodes.add(nxt)
                                frontier.append((nxt, d_lvl + 1))
                            if len(collected_edges) >= cap:
                                break
                    truncated = len(collected_edges) >= cap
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
            report = run_analyze(
                paths,
                target_fund,
                window=window,
                as_of=as_of,
                save_metrics=False,
            )
            pairs = list(report.graph.co_occurrences) if report.graph else []
            truncated = len(pairs) > cap
            return build_envelope(
                "ok",
                {
                    "fund_code": report.fund_code,
                    "pairs": pairs[:cap],
                },
                as_of=report.window.as_of_iso,
                window=f"{report.window.start_iso}..{report.window.end_iso}",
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
            if not include_event_chains:
                payload.pop("event_chains", None)
            elif "event_chains" in payload and isinstance(payload["event_chains"], list):
                payload["event_chains"] = payload["event_chains"][: max(1, min(max_chains, 20))]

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
            return error_envelope(exc, mode=mode, method="get_metrics")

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
        name="get_evidence",
        description=(
            "Retrieve verifiable primary provenance (`source_url`, `published_at`, "
            "`fetched_at`, `adapter_id`, and `raw_excerpt`). Always call this tool to cite "
            "exact source excerpts before stating any factual claim about an event, edge, "
            "or regulatory action. Lookup by `evidence_id`, OR `(record_type, record_id)` "
            "(`event`, `edge`, `observation`), OR full-text `query` via `evidence_fts`."
        ),
        annotations=_RO_ANNOTATIONS,
    )
    def get_evidence(
        evidence_id: str | None = None,
        record_type: str | None = None,
        record_id: str | None = None,
        query: str | None = None,
        limit: int = 20,
    ) -> dict[str, Any]:
        try:
            _require_db(paths)
            cap = _clamp_limit(limit, maximum=100)
            ro = open_readonly_connection(paths.db_path)
            try:
                as_of = _default_as_of(ro)
                if evidence_id:
                    rows = ro.execute(
                        "SELECT * FROM evidence WHERE id = ?",
                        (evidence_id.strip(),),
                    ).fetchall()
                elif record_type and record_id:
                    rows = ro.execute(
                        """
                        SELECT ev.* FROM record_evidence re
                        JOIN evidence ev ON ev.id = re.evidence_id
                        WHERE re.record_type = ? AND re.record_id = ?
                        ORDER BY ev.published_at ASC LIMIT ?
                        """,
                        (record_type.strip().lower(), record_id.strip(), cap),
                    ).fetchall()
                elif query:
                    safe_fts = '"' + query.strip().replace('"', '""') + '"'
                    rows = ro.execute(
                        """
                        SELECT ev.* FROM evidence_fts f
                        JOIN evidence ev ON ev.id = f.evidence_id
                        WHERE evidence_fts MATCH ?
                        ORDER BY ev.published_at DESC LIMIT ?
                        """,
                        (safe_fts, cap),
                    ).fetchall()
                else:
                    return build_envelope(
                        "error",
                        reason="Provide `evidence_id`, `(record_type, record_id)`, or `query`.",
                        mode=mode,
                        method="get_evidence",
                    )
                items = [dict(r) for r in rows]
            finally:
                ro.close()

            if not items:
                return build_envelope(
                    "not_found",
                    [],
                    reason="No matching evidence records found.",
                    as_of=as_of,
                    mode=mode,
                    method="get_evidence",
                )
            return build_envelope(
                "ok",
                items,
                as_of=as_of,
                method="get_evidence",
                mode=mode,
                limit=cap,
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
            reviews = list_reviews(paths, status=chosen, limit=cap)  # type: ignore[arg-type]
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
