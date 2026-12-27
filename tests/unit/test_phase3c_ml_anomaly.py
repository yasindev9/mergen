"""Synthetic unit tests for Phase 3C optional `[ml]` anomaly consensus and DB isolation."""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

import pytest

from mergen.analysis import (
    FundProfile,
    TimePoint,
    compute_stats_signals,
    detect_multivariate_anomalies,
)
from mergen.analysis import ml_anomaly as ml_mod
from mergen.config import WorkspacePaths
from mergen.pipeline import run_analyze
from mergen.storage import init_database, open_readonly_connection, open_write_connection


def _trading_days(start: date, count: int) -> list[str]:
    days: list[str] = []
    cur = start
    while len(days) < count:
        if cur.weekday() < 5:
            days.append(cur.isoformat())
        cur += timedelta(days=1)
    return days


def test_ml_anomaly_detects_outliers_is_deterministic_and_handles_missing_sklearn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    days = _trading_days(date(2026, 2, 2), 65)
    idx_rets = [0.004 if i % 3 else -0.003 for i in range(65)]
    idx_vals = [1000.0]
    for r in idx_rets[1:]:
        idx_vals.append(idx_vals[-1] * (1.0 + r))
    idx_pts = [TimePoint(d, v) for d, v in zip(days, idx_vals, strict=True)]

    nav_vals = [10.0]
    inv_vals = [1000.0]
    aum_vals = [10_000_000.0]
    for i in range(1, 65):
        shock_r = 0.08 if i == 30 else (-0.07 if i == 50 else 0.0)
        flow_shock = -2_500_000.0 if i == 30 else (1_800_000.0 if i == 50 else 0.0)
        inv_shock = -120.0 if i == 30 else (95.0 if i == 50 else float((i % 3) - 1))
        r = idx_rets[i - 1] + shock_r
        nav_vals.append(nav_vals[-1] * (1.0 + r))
        aum_vals.append(aum_vals[-1] * (1.0 + r) + flow_shock)
        inv_vals.append(inv_vals[-1] + inv_shock)

    nav_pts = [TimePoint(d, v) for d, v in zip(days, nav_vals, strict=True)]
    aum_pts = [TimePoint(d, v) for d, v in zip(days, aum_vals, strict=True)]
    inv_pts = [TimePoint(d, v) for d, v in zip(days, inv_vals, strict=True)]

    eq_profile = FundProfile(
        profile_key="participation_equity",
        label_tr="Katılım · Hisse Yoğun",
        equity_weight_pct=85.0,
        is_participation=True,
        benchmark_eligible=True,
    )
    stats = compute_stats_signals(
        profile=eq_profile,
        nav_points=nav_pts,
        aum_points=aum_pts,
        investor_points=inv_pts,
        index_points=idx_pts,
    )
    r1 = detect_multivariate_anomalies(
        profile=eq_profile,
        nav_points=nav_pts,
        aum_points=aum_pts,
        investor_points=inv_pts,
        index_points=idx_pts,
        stats_report=stats,
        min_days=40,
        contamination=0.05,
        random_state=42,
    )
    r2 = detect_multivariate_anomalies(
        profile=eq_profile,
        nav_points=nav_pts,
        aum_points=aum_pts,
        investor_points=inv_pts,
        index_points=idx_pts,
        stats_report=stats,
        min_days=40,
        contamination=0.05,
        random_state=42,
    )
    assert r1 == r2
    assert r1.status == "ok"
    assert r1.sklearn_version is not None
    assert "residual_pct" in r1.features_used
    flagged_dates = {p.effective_date for p in r1.flagged_days}
    assert days[30] in flagged_dates
    assert days[50] in flagged_dates
    assert r1.both_models_count >= 1

    # Money-market profile omits residual feature cleanly.
    mm_profile = FundProfile(
        profile_key="money_market",
        label_tr="Para Piyasası / Kısa Vadeli",
        equity_weight_pct=0.0,
        is_participation=False,
        benchmark_eligible=False,
    )
    mm_res = detect_multivariate_anomalies(
        profile=mm_profile,
        nav_points=nav_pts,
        aum_points=aum_pts,
        investor_points=inv_pts,
        index_points=idx_pts,
        min_days=40,
    )
    assert mm_res.status == "ok"
    assert "residual_pct" not in mm_res.features_used

    # Fewer than min_days skips safely.
    short_res = detect_multivariate_anomalies(
        profile=eq_profile,
        nav_points=nav_pts[:20],
        aum_points=aum_pts[:20],
        investor_points=inv_pts[:20],
        index_points=idx_pts[:20],
        min_days=40,
    )
    assert short_res.status == "skipped"

    # Simulate missing optional `[ml]` dependency -> must skip cleanly without crashing.
    monkeypatch.setattr(ml_mod, "_load_sklearn", lambda: None)
    missing_res = detect_multivariate_anomalies(
        profile=eq_profile,
        nav_points=nav_pts,
        aum_points=aum_pts,
        investor_points=inv_pts,
        index_points=idx_pts,
    )
    assert missing_res.status == "skipped"
    assert missing_res.reason is not None and "scikit-learn" in missing_res.reason


def test_run_analyze_writes_phase3_to_derived_metrics_not_edges(tmp_path: Path) -> None:
    paths = WorkspacePaths(tmp_path / "ws")
    paths.ensure_layout(write_default_config=True)
    init_database(paths.db_path)

    conn = open_write_connection(paths.db_path)
    try:
        conn.execute(
            """
            INSERT INTO raw_records
                (id, adapter_id, slot, source_record_id, content_hash, source_url,
                 effective_date, published_at, fetched_at, payload_format, payload, parse_status)
            VALUES
                ('raw1', 'tr_tefas', 'fund_data', 's1', 'h1', 'https://example/tefas',
                 '2026-06-01', '2026-06-01', '2026-06-01', 'json', '{}', 'parsed')
            """
        )
        conn.execute(
            """
            INSERT INTO entities
                (id, entity_type, canonical_name, normalized_name, primary_code, created_at)
            VALUES ('f_tst', 'fund', 'ÖRNEK FON', 'ORNEK FON', 'TST', '2026-06-01')
            """
        )
        days = _trading_days(date(2026, 6, 1), 15)
        for i, d in enumerate(days):
            for m_name, val, unit in (
                ("nav_price", 10.0 + i * 0.1, "TRY"),
                ("aum", 1_000_000.0 + i * 10_000.0, "TRY"),
                ("investor_count", 100.0 + i, "count"),
            ):
                conn.execute(
                    """
                    INSERT INTO observations
                        (id, subject_type, subject_id, metric_name, value_num, unit,
                         effective_date, published_at, fetched_at, raw_record_id)
                    VALUES (?, 'entity', 'f_tst', ?, ?, ?, ?, ?, '2026-06-30', 'raw1')
                    """,
                    (f"o_{m_name}_{i}", m_name, val, unit, d, d),
                )
        conn.commit()
    finally:
        conn.close()

    report = run_analyze(paths, "TST", save_metrics=True)
    assert report.stats is not None
    assert report.graph is not None
    assert report.ml_anomaly is not None and report.ml_anomaly.status == "skipped"

    ro = open_readonly_connection(paths.db_path)
    try:
        edge_cnt = ro.execute("SELECT COUNT(*) FROM edges").fetchone()[0]
        assert edge_cnt == 0
        metric_names = {
            r[0] for r in ro.execute("SELECT metric_name FROM derived_metrics").fetchall()
        }
        assert "stats_mad_flagged_days" in metric_names
        assert "graph_official_nodes" in metric_names
        assert "graph_co_occurrence_pairs" in metric_names
        assert "ml_anomaly_consensus_days" in metric_names
    finally:
        ro.close()
