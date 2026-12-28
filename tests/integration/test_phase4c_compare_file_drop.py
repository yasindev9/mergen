"""Unit & integration tests for Phase 4C: fund comparison and file_drop import channel."""

from __future__ import annotations

import json
import shutil
from datetime import date, timedelta
from pathlib import Path

import pytest
from typer.testing import CliRunner

from mergen.adapters.file_drop import validate_drop_adapter_id
from mergen.analysis.compare import (
    compute_cosine_similarity,
    compute_return_correlation,
)
from mergen.analysis.fund_metrics import TimePoint
from mergen.cli.app import app
from mergen.config import resolve_workspace_path
from mergen.domain.errors import ConfigError
from mergen.domain.models import (
    Edge,
    Entity,
    EntityAlias,
    Observation,
    RawRecord,
)
from mergen.pipeline import import_file_drop, run_compare
from mergen.storage import (
    EdgeRepository,
    EntityRepository,
    ObservationRepository,
    RawRecordRepository,
    init_database,
    open_readonly_connection,
    open_write_connection,
)

runner = CliRunner()
_NOW = "2026-12-28T08:00:00+00:00"


def test_cosine_similarity_and_return_correlation_math() -> None:
    # Identical portfolios -> 1.0, disjoint -> 0.0, empty -> None.
    sim_same = compute_cosine_similarity({"A": 50.0, "B": 50.0}, {"A": 25.0, "B": 25.0})
    assert sim_same == pytest.approx(1.0)
    assert compute_cosine_similarity({"A": 60.0}, {"B": 40.0}) == pytest.approx(0.0)
    assert compute_cosine_similarity({}, {"A": 40.0}) is None

    # Perfectly aligned rising returns vs short sample.
    dates = [(date(2026, 6, 1) + timedelta(days=i)).isoformat() for i in range(15)]
    vals_a = [100.0 * (1.01**i) for i in range(15)]
    vals_b = [50.0 * (1.02**i) for i in range(15)]
    # Add varying daily moves so std > 0 cleanly.
    vals_a = [v * (1.0 + (0.005 if i % 2 == 0 else -0.004)) for i, v in enumerate(vals_a)]
    vals_b = [v * (1.0 + (0.005 if i % 2 == 0 else -0.004)) for i, v in enumerate(vals_b)]
    pts_a = [TimePoint(d, v) for d, v in zip(dates, vals_a, strict=True)]
    pts_b = [TimePoint(d, v) for d, v in zip(dates, vals_b, strict=True)]
    corr, n_days = compute_return_correlation(pts_a, pts_b)
    assert n_days == 14
    assert corr is not None and corr > 0.99

    corr_short, n_short = compute_return_correlation(pts_a[:5], pts_b[:5])
    assert corr_short is None
    assert n_short == 4


def _seed_compare_workspace(tmp_path: Path) -> Path:
    paths = resolve_workspace_path(tmp_path / "ws_cmp")
    paths.ensure_layout(write_default_config=True)
    init_database(paths.db_path)

    conn = open_write_connection(paths.db_path)
    try:
        raw_repo = RawRecordRepository(conn)
        ent_repo = EntityRepository(conn)
        edge_repo = EdgeRepository(conn)
        obs_repo = ObservationRepository(conn)

        raw = RawRecord.create(
            adapter_id="tr_tefas",
            slot="fund_data",
            source_record_id="seed:cmp",
            source_url="https://example.test/seed",
            payload_format="json",
            payload="{}",
            fetched_at=_NOW,
        )
        raw_repo.upsert(raw)

        f1 = Entity.create(
            entity_type="fund",
            canonical_name="ÖRNEK KATILIM HİSSE FONU",
            primary_code="FA1",
            created_from_raw_id=raw.id,
            created_at=_NOW,
        )
        f2 = Entity.create(
            entity_type="fund",
            canonical_name="ÖRNEK HİSSE YOĞUN FON",
            primary_code="FB2",
            created_from_raw_id=raw.id,
            created_at=_NOW,
        )
        c_shared = Entity.create(
            entity_type="company",
            canonical_name="ORTAK A.Ş.",
            primary_code="ORTK",
            unique_key="TRE000100001",
            created_from_raw_id=raw.id,
            created_at=_NOW,
        )
        c_only1 = Entity.create(
            entity_type="company",
            canonical_name="YALNIZ BİR A.Ş.",
            primary_code="YLN1",
            unique_key="TRE000200001",
            created_from_raw_id=raw.id,
            created_at=_NOW,
        )
        c_only2 = Entity.create(
            entity_type="company",
            canonical_name="YALNIZ İKİ A.Ş.",
            primary_code="YLN2",
            unique_key="TRE000300001",
            created_from_raw_id=raw.id,
            created_at=_NOW,
        )
        for ent in (f1, f2, c_shared, c_only1, c_only2):
            ent_repo.upsert(ent)
        for ent, isin in (
            (c_shared, "TRE000100001"),
            (c_only1, "TRE000200001"),
            (c_only2, "TRE000300001"),
        ):
            ent_repo.add_alias(
                EntityAlias.create(
                    source_entity_id=ent.id,
                    canonical_entity_id=ent.id,
                    alias_text=isin,
                    match_method="exact_code",
                    match_score=1.0,
                    created_at=_NOW,
                )
            )

        # Observations across 15 days.
        obs_list: list[Observation] = []
        for i in range(15):
            d = (date(2026, 11, 1) + timedelta(days=i)).isoformat()
            nav1 = 10.0 + (0.2 if i % 2 == 0 else -0.1) + i * 0.05
            nav2 = 20.0 + (0.4 if i % 2 == 0 else -0.2) + i * 0.08
            for f, nav, aum, inv in (
                (f1, nav1, 100_000_000.0 + i * 1_000_000.0, 1000 + i * 5),
                (f2, nav2, 200_000_000.0 - i * 500_000.0, 2000 - i * 3),
            ):
                obs_list.extend(
                    [
                        Observation.create(
                            subject_type="entity",
                            subject_id=f.id,
                            metric_name="nav_price",
                            value_num=nav,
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
                            value_num=aum,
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
                            value_num=float(inv),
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
            obs_list.append(
                Observation.create(
                    subject_type="entity",
                    subject_id=f.id,
                    metric_name="alloc_hs",
                    value_num=88.0,
                    unit="pct",
                    effective_date="2026-11-15",
                    published_at="2026-11-15",
                    fetched_at=_NOW,
                    raw_record_id=raw.id,
                    source_record_id=f"{f.primary_code}:alloc",
                )
            )

        # Holdings: shared ORTK (30% vs 50%), exclusive YLN1 (60%), YLN2 (40%).
        for f, comp, w in (
            (f1, c_shared, 30.0),
            (f1, c_only1, 60.0),
            (f2, c_shared, 50.0),
            (f2, c_only2, 40.0),
        ):
            edge = Edge.create(
                src_entity_id=f.id,
                dst_entity_id=comp.id,
                relation_type="HOLDS",
                valid_from="2026-11-15",
                published_at="2026-11-20",
                fetched_at=_NOW,
                source_scope="snapshot",
                raw_record_id=raw.id,
            )
            edge_repo.upsert(edge)
            obs_list.append(
                Observation.create(
                    subject_type="edge",
                    subject_id=edge.id,
                    metric_name="portfolio_weight_pct",
                    value_num=w,
                    unit="pct",
                    effective_date="2026-11-15",
                    published_at="2026-11-20",
                    fetched_at=_NOW,
                    raw_record_id=raw.id,
                    source_record_id=f"{f.primary_code}:{comp.primary_code}",
                )
            )

        obs_repo.upsert_many(obs_list)
        conn.commit()
    finally:
        conn.close()
    return paths.root


def test_compare_service_and_cli_formats(tmp_path: Path) -> None:
    ws_root = _seed_compare_workspace(tmp_path)
    paths = resolve_workspace_path(ws_root)

    rep = run_compare(paths, "FA1", "FB2")
    assert rep.shared_count == 1
    assert rep.left_only_count == 1
    assert rep.right_only_count == 1
    assert rep.weight_overlap_pct == pytest.approx(30.0)
    assert rep.cosine_similarity is not None
    # dot(30,50) / (sqrt(30^2+60^2)*sqrt(50^2+40^2)) = 1500 / (67.082*64.031) ~= 0.3492
    assert rep.cosine_similarity == pytest.approx(0.3492, abs=1e-3)
    assert rep.return_correlation is not None and rep.return_correlation > 0.99
    assert rep.aligned_return_days == 14

    with pytest.raises(ConfigError):
        run_compare(paths, "FA1", "FA1")

    res_rich = runner.invoke(app, ["compare", "FA1", "FB2", "--workspace", str(ws_root)])
    assert res_rich.exit_code == 0
    assert "Sepet Benzerliği" in res_rich.stdout
    assert "ORTK" in res_rich.stdout

    res_json = runner.invoke(
        app, ["compare", "FA1", "FB2", "--format", "json", "--workspace", str(ws_root)]
    )
    assert res_json.exit_code == 0
    payload = json.loads(res_json.stdout)
    assert payload["shared_count"] == 1
    assert payload["weight_overlap_pct"] == pytest.approx(30.0)

    res_md = runner.invoke(
        app, ["compare", "FA1", "FB2", "--format", "markdown", "--workspace", str(ws_root)]
    )
    assert res_md.exit_code == 0
    assert "# FA1 ↔ FB2" in res_md.stdout


def test_file_drop_commit_before_move_dedup_and_error_isolation(tmp_path: Path) -> None:
    paths = resolve_workspace_path(tmp_path / "ws_drop")
    paths.ensure_layout(write_default_config=True)
    init_database(paths.db_path)

    with pytest.raises(ConfigError):
        validate_drop_adapter_id("../escape")

    drop_dir = paths.imports_dir / "bist_eod_drop"
    drop_dir.mkdir(parents=True, exist_ok=True)

    # 1) Semicolon CSV with Turkish dates (one out-of-window row).
    csv_file = drop_dir / "prices.csv"
    csv_file.write_text(
        "tarih;kod;kapanis\n"
        "01.10.2026;AKBNK;50.5\n"
        "15.11.2026;AKBNK;52.0\n",
        encoding="utf-8-sig",
    )
    # 2) Valid JSON records list.
    json_file = drop_dir / "extra.json"
    json_file.write_text(
        json.dumps(
            {
                "records": [
                    {"effective_date": "2026-11-16", "code": "THYAO", "close": 280.0},
                ]
            }
        ),
        encoding="utf-8",
    )
    # 3) Corrupted JSON -> must land in failed/ without blocking valid files.
    bad_file = drop_dir / "broken.json"
    bad_file.write_text("{not valid json", encoding="utf-8")

    summary = import_file_drop(
        paths,
        "bist_eod_drop",
        slot="eod_market",
        since=date(2026, 11, 1),
        until=date(2026, 11, 30),
    )
    assert summary.imported_files == 2
    assert summary.failed_files == 1
    assert summary.skipped_duplicates == 0
    assert summary.records_inserted == 2  # 1 CSV row in window + 1 JSON row
    assert summary.records_filtered == 1  # 01.10.2026 excluded by record date

    assert (drop_dir / "processed" / "prices.csv").exists()
    assert (drop_dir / "processed" / "extra.json").exists()
    assert (drop_dir / "failed" / "broken.json").exists()

    # Copy exact same CSV back -> must be detected via SHA-256 and skipped without moving.
    shutil.copy2(drop_dir / "processed" / "prices.csv", csv_file)
    second = import_file_drop(paths, "bist_eod_drop", slot="eod_market")
    assert second.skipped_duplicates == 1
    assert second.imported_files == 0

    ro = open_readonly_connection(paths.db_path)
    try:
        raw_cnt = ro.execute(
            "SELECT COUNT(*) FROM raw_records WHERE adapter_id = 'bist_eod_drop'"
        ).fetchone()[0]
        log_cnt = ro.execute("SELECT COUNT(*) FROM file_drop_log").fetchone()[0]
        assert raw_cnt == 2
        assert log_cnt == 3
    finally:
        ro.close()

    # CLI check on empty folder.
    cli_res = runner.invoke(
        app, ["import", "empty_drop", "--workspace", str(paths.root)]
    )
    assert cli_res.exit_code == 0
