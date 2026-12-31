"""Unit & integration tests for Faz 2 Step 2 (`compare` 3+ matrix & MCP `compare_many`)."""

from __future__ import annotations

import asyncio
import json
from datetime import date, timedelta
from pathlib import Path

import pytest
from typer.testing import CliRunner

from mergen.cli.app import app
from mergen.config import resolve_workspace_path
from mergen.domain.errors import ConfigError
from mergen.domain.models import Edge, Entity, EntityAlias, Evidence, Observation, RawRecord
from mergen.mcp_server.server import build_mcp_server
from mergen.pipeline import run_compare_many
from mergen.storage import (
    EdgeRepository,
    EntityRepository,
    EvidenceRepository,
    ObservationRepository,
    RawRecordRepository,
    init_database,
    open_write_connection,
)

runner = CliRunner()
_NOW = "2026-12-30T10:00:00+00:00"


def _seed_three_funds(tmp_path: Path) -> Path:
    paths = resolve_workspace_path(tmp_path / "ws_multi")
    paths.ensure_layout(write_default_config=True)
    init_database(paths.db_path)

    with open_write_connection(paths.db_path) as conn:
        raw_repo = RawRecordRepository(conn)
        ent_repo = EntityRepository(conn)
        edge_repo = EdgeRepository(conn)
        obs_repo = ObservationRepository(conn)
        evi_repo = EvidenceRepository(conn)

        raw = RawRecord.create(
            adapter_id="tr_tefas",
            slot="fund_data",
            source_record_id="seed:multi",
            source_url="https://example.test/multi",
            payload_format="json",
            payload="{}",
            fetched_at=_NOW,
        )
        raw_repo.upsert(raw)

        # AAA: 180 days, BBB: 120 days, CCC: 60 days -> overlap is CCC's 60 days (trims AAA >30%)
        funds_spec = [
            ("AAA", "ALFA HİSSE SENEDİ YOĞUN FON", 180, 100.0, 0.004, 1.95),
            ("BBB", "BETA HİSSE SENEDİ YOĞUN FON", 120, 50.0, 0.002, 1.50),
            ("CCC", "CEYHAN PARA PİYASASI FONU", 60, 10.0, 0.001, 1.10),
        ]
        end_d = date(2026, 9, 1)

        stock = Entity.create(entity_type="company", primary_code="XYZ", canonical_name="XYZ A.Ş.")
        ent_repo.upsert(stock)
        conn.execute(
            """
            INSERT INTO entity_aliases (
                id, source_entity_id, canonical_entity_id, alias_text,
                match_method, match_score, is_active, created_at
            ) VALUES (?, ?, ?, ?, 'exact_code', 1.0, 1, ?)
            """,
            (
                EntityAlias.create(
                    source_entity_id=stock.id,
                    canonical_entity_id=stock.id,
                    alias_text="TREXYZ000011",
                    match_method="exact_code",
                ).id,
                stock.id,
                stock.id,
                "TREXYZ000011",
                _NOW,
            ),
        )

        obs_list: list[Observation] = []
        for code, name, n_days, start_nav, step, fee in funds_spec:
            ent = Entity.create(entity_type="fund", primary_code=code, canonical_name=name)
            ent_repo.upsert(ent)

            for i in range(n_days):
                d_iso = (end_d - timedelta(days=n_days - 1 - i)).isoformat()
                nav = start_nav * ((1.0 + step) ** i)
                obs_list.append(
                    Observation.create(
                        subject_type="entity",
                        subject_id=ent.id,
                        metric_name="nav_price",
                        value_num=nav,
                        unit="try",
                        effective_date=d_iso,
                        published_at=d_iso,
                        fetched_at=_NOW,
                        raw_record_id=raw.id,
                        source_record_id=f"{code}:nav:{d_iso}",
                    )
                )
                obs_list.append(
                    Observation.create(
                        subject_type="entity",
                        subject_id=ent.id,
                        metric_name="aum",
                        value_num=1_000_000_000.0 + (i * 5_000_000.0),
                        unit="try",
                        effective_date=d_iso,
                        published_at=d_iso,
                        fetched_at=_NOW,
                        raw_record_id=raw.id,
                        source_record_id=f"{code}:aum:{d_iso}",
                    )
                )
                obs_list.append(
                    Observation.create(
                        subject_type="entity",
                        subject_id=ent.id,
                        metric_name="investor_count",
                        value_num=1000.0 + i,
                        unit="count",
                        effective_date=d_iso,
                        published_at=d_iso,
                        fetched_at=_NOW,
                        raw_record_id=raw.id,
                        source_record_id=f"{code}:inv:{d_iso}",
                    )
                )
            obs_list.append(
                Observation.create(
                    subject_type="entity",
                    subject_id=ent.id,
                    metric_name="alloc_tpp" if code == "CCC" else "alloc_hs",
                    value_num=90.0,
                    unit="pct",
                    effective_date="2026-08-31",
                    published_at="2026-08-31",
                    fetched_at=_NOW,
                    raw_record_id=raw.id,
                    source_record_id=f"{code}:alloc",
                )
            )
            fee_obs = Observation.create(
                subject_type="entity",
                subject_id=ent.id,
                metric_name="mgmt_fee_annual_pct",
                value_num=fee,
                unit="pct",
                effective_date="2026-08-15",
                published_at="2026-08-15",
                fetched_at=_NOW,
                raw_record_id=raw.id,
                source_record_id=f"{code}:fee",
            )
            obs_list.append(fee_obs)
            evi = Evidence.create(
                adapter_id="tr_kap",
                source_url=f"https://www.kap.org.tr/tr/fon-bilgileri/genel/{code.lower()}",
                published_at="2026-08-15",
                fetched_at=_NOW,
                raw_excerpt=f"yönetim ücreti: %{fee:.2f}",
            )
            evi_repo.upsert(evi)
            evi_repo.link_record("observation", fee_obs.id, evi.id)

            if code != "CCC":
                ed = Edge.create(
                    src_entity_id=ent.id,
                    dst_entity_id=stock.id,
                    relation_type="HOLDS",
                    valid_from="2026-08-31",
                    published_at="2026-08-31",
                    fetched_at=_NOW,
                    source_scope="snapshot",
                    raw_record_id=raw.id,
                )
                edge_repo.upsert(ed)
                obs_list.append(
                    Observation.create(
                        subject_type="edge",
                        subject_id=ed.id,
                        metric_name="portfolio_weight_pct",
                        value_num=40.0 if code == "AAA" else 25.0,
                        unit="pct",
                        effective_date="2026-08-31",
                        published_at="2026-08-31",
                        fetched_at=_NOW,
                        raw_record_id=raw.id,
                        source_record_id=f"{code}:hold:XYZ",
                    )
                )
        obs_repo.upsert_many(obs_list)

    return paths.root


def test_run_compare_many_intersection_and_validation(tmp_path: Path) -> None:
    ws = _seed_three_funds(tmp_path)
    paths = resolve_workspace_path(ws)

    report = run_compare_many(paths, ["AAA", "BBB", "CCC"])
    assert len(report.funds) == 3
    assert report.window.start_iso == (date(2026, 9, 1) - timedelta(days=59)).isoformat()
    assert report.window.end_iso == "2026-09-01"
    assert any("AAA" in n and "kısalttı" in n for n in report.notes)
    assert any("Farklı fon türleri" in n for n in report.notes)
    by_code = {f.fund_code: f for f in report.funds}
    assert by_code["AAA"].mgmt_fee_annual_pct == pytest.approx(1.95)
    assert by_code["AAA"].max_single_holding_code == "XYZ"
    assert by_code["BBB"].max_single_holding_pct == pytest.approx(25.0)
    assert by_code["CCC"].max_single_holding_code is None

    with pytest.raises(ConfigError):
        run_compare_many(paths, ["AAA", "AAA", "BBB"])
    with pytest.raises(ConfigError):
        run_compare_many(paths, ["AAA"])


def test_cli_compare_pairwise_backward_compat_and_multi_matrix(tmp_path: Path) -> None:
    ws = _seed_three_funds(tmp_path)

    # 2 funds + trailing window token preserves pairwise format
    res_pair = runner.invoke(
        app, ["compare", "AAA", "BBB", "1m", "--format", "json", "--workspace", str(ws)]
    )
    assert res_pair.exit_code == 0, res_pair.output
    data_pair = json.loads(res_pair.output)
    assert "cosine_similarity" in data_pair
    assert data_pair["left"]["fund_code"] == "AAA"
    assert data_pair["right"]["fund_code"] == "BBB"

    # 3 funds renders transpose Markdown & Rich & JSON matrix
    res_md = runner.invoke(
        app, ["compare", "AAA", "BBB", "CCC", "--format", "markdown", "--workspace", str(ws)]
    )
    assert res_md.exit_code == 0, res_md.output
    assert "Çoklu Fon Kıyas Matrisi" in res_md.output
    assert "| Gösterge | AAA | BBB | CCC |" in res_md.output
    assert "Nominal Getiri" in res_md.output
    assert "Tek Kıymet Max" in res_md.output

    res_rich = runner.invoke(
        app, ["compare", "AAA", "BBB", "CCC", "--workspace", str(ws)]
    )
    assert res_rich.exit_code == 0, res_rich.output
    assert "AAA · BBB · CCC" in res_rich.output
    assert "SPK Kayıt" in res_rich.output


def test_mcp_registers_compare_many_alongside_compare_funds(tmp_path: Path) -> None:
    ws = _seed_three_funds(tmp_path)
    paths = resolve_workspace_path(ws)
    server = build_mcp_server(paths, allow_write=False)

    tools = asyncio.run(server.list_tools())
    names = {t.name for t in tools}
    assert "compare_funds" in names
    assert "compare_many" in names
    assert len(names) == 16

    res = asyncio.run(server.call_tool("compare_many", {"funds": ["AAA", "BBB", "CCC"]}))
    raw_text = res.content[0].text
    payload = json.loads(raw_text)
    assert payload["status"] == "ok"
    assert len(payload["data"]["funds"]) == 3
