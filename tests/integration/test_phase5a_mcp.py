"""Integration tests for Phase 5A: two-mode MCP server (16 read-only + 5 opt-in write tools)."""

from __future__ import annotations

import asyncio
import json
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from mergen.config import resolve_workspace_path
from mergen.domain.models import (
    Edge,
    Entity,
    EntityAlias,
    Event,
    Evidence,
    Observation,
    RawRecord,
)
from mergen.mcp_server import build_mcp_server
from mergen.storage import (
    EdgeRepository,
    EntityRepository,
    EventRepository,
    EvidenceRepository,
    ObservationRepository,
    RawRecordRepository,
    init_database,
    open_write_connection,
)

_NOW = "2026-12-28T09:00:00+00:00"
_EXPECTED_READ_TOOLS = {
    "get_workspace_status",
    "list_funds",
    "search_entities",
    "get_entity_timeline",
    "trace_connections",
    "diff_snapshots",
    "find_co_occurrences",
    "get_metrics",
    "compare_funds",
    "compare_many",
    "get_market_snapshot",
    "get_holdings",
    "get_series",
    "get_evidence",
    "list_review_items",
    "simulate_portfolio",
}
_EXPECTED_WRITE_TOOLS = {
    "sync_fund",
    "sync_market",
    "parse_workspace",
    "import_file_drop",
    "manage_review",
}


def _call(server: Any, name: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
    res = asyncio.run(server.call_tool(name, args or {}))
    # mcp 2.4.1 returns CallToolResult with `.content` containing TextContent JSON.
    if hasattr(res, "structured_content") and res.structured_content is not None:
        return dict(res.structured_content)
    if hasattr(res, "content") and res.content:
        return dict(json.loads(res.content[0].text))
    raise AssertionError(f"Unexpected MCP tool result for {name}: {res!r}")


def _seed_mcp_workspace(tmp_path: Path) -> tuple[Path, str]:
    paths = resolve_workspace_path(tmp_path / "ws_mcp")
    paths.ensure_layout(write_default_config=True)
    init_database(paths.db_path)

    conn = open_write_connection(paths.db_path)
    try:
        raw_repo = RawRecordRepository(conn)
        ent_repo = EntityRepository(conn)
        edge_repo = EdgeRepository(conn)
        ev_repo = EventRepository(conn)
        obs_repo = ObservationRepository(conn)
        evd_repo = EvidenceRepository(conn)

        raw = RawRecord.create(
            adapter_id="tr_tefas",
            slot="fund_data",
            source_record_id="seed:mcp",
            source_url="https://example.test/seed",
            payload_format="json",
            payload="{}",
            fetched_at=_NOW,
        )
        raw_repo.upsert(raw)

        f1 = Entity.create(
            entity_type="fund",
            canonical_name="ÖRNEK KATILIM HİSSE FONU",
            primary_code="MF1",
            created_from_raw_id=raw.id,
            created_at=_NOW,
        )
        f2 = Entity.create(
            entity_type="fund",
            canonical_name="ÖRNEK HİSSE FONU",
            primary_code="MF2",
            created_from_raw_id=raw.id,
            created_at=_NOW,
        )
        c1 = Entity.create(
            entity_type="company",
            canonical_name="ÖRNEK TEKNOLOJİ A.Ş.",
            primary_code="ORNT",
            unique_key="TRE000100001",
            created_from_raw_id=raw.id,
            created_at=_NOW,
        )
        c_us = Entity.create(
            entity_type="company",
            canonical_name="EXAMPLE GLOBAL CORP",
            primary_code="EXGL",
            unique_key="US0000000019",
            country="US",
            created_from_raw_id=raw.id,
            created_at=_NOW,
        )
        c1_dup = Entity.create(
            entity_type="company",
            canonical_name="ÖRNEK TEKNOLOJİ ANONİM ŞİRKETİ",
            primary_code="ORNT",
            unique_key="DUP_OCR",
            created_from_raw_id=raw.id,
            created_at=_NOW,
        )
        for ent in (f1, f2, c1, c_us, c1_dup):
            ent_repo.upsert(ent)
        for owner, code in ((c1, "TRE000100001"), (c_us, "US0000000019")):
            ent_repo.add_alias(
                EntityAlias.create(
                    source_entity_id=owner.id,
                    canonical_entity_id=owner.id,
                    alias_text=code,
                    match_method="exact_code",
                    match_score=1.0,
                    created_at=_NOW,
                )
            )

        # Two snapshots (2026-10-31 and 2026-11-30) so diff_snapshots works.
        obs_items: list[Observation] = []
        for snap_d, w1, w2 in (("2026-10-31", 40.0, 20.0), ("2026-11-30", 55.0, 25.0)):
            for f, comp, w in ((f1, c1, w1), (f2, c1, w2), (f1, c_us, 10.0)):
                ed = Edge.create(
                    src_entity_id=f.id,
                    dst_entity_id=comp.id,
                    relation_type="HOLDS",
                    valid_from=snap_d,
                    published_at=snap_d,
                    fetched_at=_NOW,
                    source_scope="snapshot",
                    raw_record_id=raw.id,
                    evidence_scope=f"{f.primary_code}:{snap_d}",
                )
                edge_repo.upsert(ed)
                obs_items.append(
                    Observation.create(
                        subject_type="edge",
                        subject_id=ed.id,
                        metric_name="portfolio_weight_pct",
                        value_num=w,
                        unit="pct",
                        effective_date=snap_d,
                        published_at=snap_d,
                        fetched_at=_NOW,
                        raw_record_id=raw.id,
                        source_record_id=f"{f.primary_code}:{comp.primary_code}:w:{snap_d}",
                    )
                )

        # 15 days of NAV/AUM/investors/alloc so get_metrics & compare_funds work.
        for i in range(15):
            d = (date(2026, 11, 1) + timedelta(days=i)).isoformat()
            for f, base in ((f1, 10.0), (f2, 20.0)):
                obs_items.extend(
                    [
                        Observation.create(
                            subject_type="entity",
                            subject_id=f.id,
                            metric_name="nav_price",
                            value_num=base + i * 0.1 + (0.05 if i % 2 == 0 else -0.04),
                            unit="try",
                            effective_date=d,
                            published_at=d,
                            fetched_at=_NOW,
                            raw_record_id=raw.id,
                            source_record_id=f"{f.primary_code}:nav:{d}",
                        ),
                        Observation.create(
                            subject_type="entity",
                            subject_id=f.id,
                            metric_name="aum",
                            value_num=100_000_000.0 + i * 500_000.0,
                            unit="try",
                            effective_date=d,
                            published_at=d,
                            fetched_at=_NOW,
                            raw_record_id=raw.id,
                            source_record_id=f"{f.primary_code}:aum:{d}",
                        ),
                        Observation.create(
                            subject_type="entity",
                            subject_id=f.id,
                            metric_name="investor_count",
                            value_num=1000.0 + i * 4.0,
                            unit="count",
                            effective_date=d,
                            published_at=d,
                            fetched_at=_NOW,
                            raw_record_id=raw.id,
                            source_record_id=f"{f.primary_code}:inv:{d}",
                        ),
                    ]
                )
        for f in (f1, f2):
            obs_items.append(
                Observation.create(
                    subject_type="entity",
                    subject_id=f.id,
                    metric_name="alloc_hs",
                    value_num=85.0,
                    unit="pct",
                    effective_date="2026-11-15",
                    published_at="2026-11-15",
                    fetched_at=_NOW,
                    raw_record_id=raw.id,
                    source_record_id=f"{f.primary_code}:alloc",
                )
            )
        obs_repo.upsert_many(obs_items)

        evt = Event.create(
            event_type="disclosure",
            title="ORNT · Sermaye Artırımı Duyurusu",
            published_at="2026-11-10T09:00:00+00:00",
            fetched_at=_NOW,
            raw_record_id=raw.id,
            adapter_id="tr_kap_oda",
            source_record_id="oda:999",
            content_hash=raw.content_hash,
            primary_entity_id=c1.id,
        )
        ev_repo.upsert(evt)
        evd = Evidence.create(
            adapter_id="tr_kap_oda",
            source_url="https://example.test/oda/999",
            published_at=evt.published_at,
            fetched_at=_NOW,
            raw_excerpt="Örnek Teknoloji sermaye artırımı kararı yayımlandı.",
        )
        evd_repo.upsert(evd)
        evd_repo.link_record("event", evt.id, evd.id)
        conn.commit()
    finally:
        conn.close()
    return paths.root, evd.id


def test_default_read_only_mcp_registers_11_tools_and_answers_all(tmp_path: Path) -> None:
    ws_root, evd_id = _seed_mcp_workspace(tmp_path)
    paths = resolve_workspace_path(ws_root)
    server = build_mcp_server(paths, allow_write=False)

    tools = asyncio.run(server.list_tools())
    names = {tool.name for tool in tools}
    assert names == _EXPECTED_READ_TOOLS
    assert not (names & _EXPECTED_WRITE_TOOLS)

    # All 14 tools return standardized envelopes with mode == "read_only".
    ws_st = _call(server, "get_workspace_status")
    assert ws_st["status"] == "ok"
    assert ws_st["meta"]["mode"] == "read_only"
    assert ws_st["data"]["write_tools_enabled"] is False

    lf = _call(server, "list_funds")
    assert lf["status"] == "ok"
    assert len(lf["data"]) == 2

    srch = _call(server, "search_entities", {"query": "TRE000100001"})
    assert srch["status"] == "ok"
    assert srch["data"][0]["primary_code"] == "ORNT"

    tl = _call(server, "get_entity_timeline", {"entity": "ORNT"})
    assert tl["status"] == "ok"
    assert len(tl["data"]["events"]) == 1
    assert evd_id in tl["data"]["events"][0]["evidence_ids"]

    tl_m = _call(server, "get_entity_timeline", {"entity": "ORNT", "include_mentioned": True})
    assert tl_m["status"] == "ok"
    assert tl_m["data"]["events"][0]["match_source"] == "primary"

    conn_res = _call(server, "trace_connections", {"entity": "MF1", "target_entity": "ORNT"})
    assert conn_res["status"] == "ok"
    assert conn_res["data"]["path_found"] is True

    # Two monthly active HOLDS edges per holding collapse to 2 deduplicated edges by default.
    nbr_dedup = _call(server, "trace_connections", {"entity": "MF1", "max_depth": 1})
    assert nbr_dedup["status"] == "ok"
    assert len(nbr_dedup["data"]["edges"]) == 2
    nbr_raw = _call(
        server, "trace_connections", {"entity": "MF1", "max_depth": 1, "deduplicate": False}
    )
    assert len(nbr_raw["data"]["edges"]) == 4

    diff = _call(server, "diff_snapshots", {"fund_code": "MF1"})
    assert diff["status"] == "ok"
    assert diff["data"]["from_date"] == "2026-10-31"
    assert diff["data"]["to_date"] == "2026-11-30"
    isins = {ch["ticker"]: ch["isin"] for ch in diff["data"]["changes"]}
    assert isins["ORNT"] == "TRE000100001"
    assert isins["EXGL"] == "US0000000019"

    co = _call(server, "find_co_occurrences", {"fund_code": "MF1"})
    assert co["status"] == "ok"

    met_no_chain = _call(
        server,
        "get_metrics",
        {"fund_code": "MF1", "include_event_chains": False, "include_diffs": False},
    )
    assert met_no_chain["status"] == "ok"
    assert "event_chains" not in met_no_chain["data"]
    assert "monthly_diffs" not in met_no_chain["data"]
    assert met_no_chain["data"]["sources"] == {}

    met = _call(
        server, "get_metrics", {"fund_code": "MF1", "include_event_chains": True, "max_chains": 1}
    )
    assert met["status"] == "ok"
    assert met["data"]["fund_code"] == "MF1"
    assert met["data"]["metrics_saved"] == 0  # strictly read-only!
    assert len(met["data"]["event_chains"]) == 1

    met_missing = _call(server, "get_metrics", {"fund_code": "NOPE"})
    assert met_missing["status"] == "not_found"
    assert "list_funds" in str(met_missing["suggested_alternative"])

    mkt = _call(server, "get_market_snapshot")
    assert mkt["status"] == "ok"

    hld = _call(server, "get_holdings", {"fund_code": "MF1"})
    assert hld["status"] == "ok"
    assert hld["data"]["snapshot_date"] == "2026-11-30"
    assert hld["data"]["holdings"][0]["isin"] == "TRE000100001"

    ser = _call(server, "get_series", {"entity": "MF1", "metric_name": "nav_price", "limit": 5})
    assert ser["status"] == "ok"
    assert len(ser["data"]["points"]) == 5

    cmp_res = _call(server, "compare_funds", {"left_fund": "MF1", "right_fund": "MF2"})
    assert cmp_res["status"] == "ok"
    assert cmp_res["data"]["shared_count"] == 1

    evd_res = _call(
        server,
        "get_evidence",
        {"query": "sermaye artırımı", "as_of": "2026-11-15", "adapter_id": "tr_kap_oda"},
    )
    assert evd_res["status"] == "ok"
    assert evd_res["data"][0]["id"] == evd_id
    evd_old = _call(
        server, "get_evidence", {"query": "sermaye artırımı", "as_of": "2026-11-01"}
    )
    assert evd_old["status"] == "not_found"

    rev = _call(server, "list_review_items", {"status": "all", "include_aliases": True})
    assert rev["status"] == "ok"

    sim = _call(
        server,
        "simulate_portfolio",
        {"lots": [{"asset": "MF1", "date": "2026-11-01", "amount_try": 10000}]},
    )
    assert sim["status"] == "ok"
    assert sim["data"]["total_cost_try"] == 10000.0
    assert len(sim["data"]["lots"]) == 1


def test_opt_in_allow_write_mcp_enforces_bounds_and_never_exposes_clear(tmp_path: Path) -> None:
    ws_root, _ = _seed_mcp_workspace(tmp_path)
    paths = resolve_workspace_path(ws_root)
    server = build_mcp_server(paths, allow_write=True)

    tools = asyncio.run(server.list_tools())
    names = {tool.name for tool in tools}
    assert names == _EXPECTED_READ_TOOLS | _EXPECTED_WRITE_TOOLS
    assert not any("clear" in n for n in names)

    # sync_fund rejects > 366 days and unsupported adapters.
    too_long = _call(
        server,
        "sync_fund",
        {"fund_code": "MF1", "since": "2024-01-01", "until": "2026-12-01"},
    )
    assert too_long["status"] == "error"
    assert "366" in str(too_long["reason"])

    bad_adapter = _call(
        server,
        "sync_fund",
        {"fund_code": "MF1", "adapters": ["evil_scraper"]},
    )
    assert bad_adapter["status"] == "error"

    # sync_market enforces <= 366 days and rejects fund-specific adapters.
    mkt_too_long = _call(
        server,
        "sync_market",
        {"since": "2024-01-01", "until": "2026-12-01"},
    )
    assert mkt_too_long["status"] == "error"
    assert "366" in str(mkt_too_long["reason"])
    mkt_bad_adapter = _call(
        server,
        "sync_market",
        {"adapters": ["tr_tefas"]},
    )
    assert mkt_bad_adapter["status"] == "error"

    # import_file_drop blocks path traversal.
    bad_drop = _call(server, "import_file_drop", {"adapter_id": "../escape"})
    assert bad_drop["status"] == "error"

    # Valid import_file_drop + offline parse_workspace.
    drop_dir = paths.imports_dir / "custom_drop"
    drop_dir.mkdir(parents=True, exist_ok=True)
    (drop_dir / "sample.json").write_text(
        json.dumps([{"effective_date": "2026-11-20", "code": "X", "v": 1}]),
        encoding="utf-8",
    )
    imp = _call(server, "import_file_drop", {"adapter_id": "custom_drop"})
    assert imp["status"] == "ok"
    assert imp["data"]["records_inserted"] == 1

    pw = _call(server, "parse_workspace", {"adapters": ["tr_tefas"]})
    assert pw["status"] == "ok"

    # manage_review: scan -> approve -> unmerge -> alias.
    sc = _call(server, "manage_review", {"action": "scan"})
    assert sc["status"] == "ok"
    assert sc["data"]["candidates_added"] == 1

    pending = _call(server, "list_review_items", {"status": "pending"})
    rev_id = pending["data"]["reviews"][0]["id"]
    ap = _call(server, "manage_review", {"action": "approve", "target_id": rev_id})
    assert ap["status"] == "ok"
    assert ap["data"]["status"] == "approved"

    un = _call(server, "manage_review", {"action": "unmerge", "target_id": rev_id})
    assert un["status"] == "ok"
    assert un["data"]["is_active"] is False

    al = _call(
        server,
        "manage_review",
        {"action": "alias", "target_id": "TRE000100001", "ticker": "ORNX"},
    )
    assert al["status"] == "ok"
    assert al["data"]["canonical_code"] == "ORNX"
