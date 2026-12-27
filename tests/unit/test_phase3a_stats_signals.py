"""Synthetic unit tests for Phase 3A robust MAD z-scores and `[-N, +N]` event windows."""

from __future__ import annotations

from datetime import date, timedelta

from mergen.analysis import (
    EventWindowRequest,
    FundProfile,
    TimePoint,
    compute_daily_deltas,
    compute_daily_net_flows,
    compute_daily_residuals,
    compute_event_window,
    compute_mad_zscores,
    compute_stats_signals,
)


def _trading_days(start: date, count: int) -> list[str]:
    days: list[str] = []
    cur = start
    while len(days) < count:
        if cur.weekday() < 5:
            days.append(cur.isoformat())
        cur += timedelta(days=1)
    return days


def test_mad_zscore_detects_spikes_and_guards_edge_cases() -> None:
    days = _trading_days(date(2026, 1, 5), 30)
    # Tight normal oscillation around 10 with 2 extreme synthetic spikes.
    values = [10.0 + ((i % 3) - 1) * 0.5 for i in range(30)]
    values[12] = 28.0
    values[24] = -6.0
    pts = [TimePoint(d, v) for d, v in zip(days, values, strict=True)]

    summary = compute_mad_zscores("synthetic_metric", pts, threshold=3.0, min_points=20)
    assert summary.status == "ok"
    assert summary.observations_count == 30
    flagged_dates = {p.effective_date for p in summary.flagged_points}
    assert days[12] in flagged_dates
    assert days[24] in flagged_dates
    assert summary.flagged_points[0].effective_date == days[12]
    assert summary.flagged_points[0].direction == "high"
    assert summary.flagged_points[1].direction == "low"

    # MAD == 0 (more than half constant) must skip safely instead of dividing by zero.
    flat_pts = [TimePoint(d, 0.0 if i < 20 else float(i)) for i, d in enumerate(days)]
    flat_res = compute_mad_zscores("flat_metric", flat_pts, min_points=10)
    assert flat_res.status == "skipped"
    assert flat_res.mad == 0.0
    assert flat_res.flagged_points == ()

    # Too few observations must skip safely.
    short_res = compute_mad_zscores("short_metric", pts[:10], min_points=20)
    assert short_res.status == "skipped"


def test_daily_net_flow_deltas_and_lag1_residuals() -> None:
    days = _trading_days(date(2026, 3, 2), 40)
    # Build an index with varying daily returns; fund follows `lag=+1` exactly except 1 shock day.
    idx_rets = [0.01 if i % 2 == 0 else -0.008 for i in range(40)]
    idx_vals = [1000.0]
    for r in idx_rets[1:]:
        idx_vals.append(idx_vals[-1] * (1.0 + r))
    idx_pts = [TimePoint(d, v) for d, v in zip(days, idx_vals, strict=True)]

    nav_vals = [10.0]
    for i in range(1, 40):
        lag_r = idx_rets[i - 1]
        shock = 0.06 if i == 25 else 0.0
        nav_vals.append(nav_vals[-1] * (1.0 + lag_r + shock))
    nav_pts = [TimePoint(d, v) for d, v in zip(days, nav_vals, strict=True)]

    # Constant unit count = 1000 -> price move produces zero net cash flow except day 20 (+5000).
    aum_pts = [
        TimePoint(d, nav_vals[i] * (1000.0 if i < 20 else 1000.0 + 5000.0 / nav_vals[20]))
        for i, d in enumerate(days)
    ]
    flows = compute_daily_net_flows(nav_pts, aum_pts)
    assert len(flows) == 39
    day20_flow = next(p.value for p in flows if p.effective_date == days[20])
    assert abs(day20_flow - 5000.0) < 1e-6

    inv_pts = [TimePoint(d, 100.0 + (2.0 * i)) for i, d in enumerate(days)]
    deltas = compute_daily_deltas(inv_pts)
    assert len(deltas) == 39
    assert all(p.value == 2.0 for p in deltas)

    residuals, beta = compute_daily_residuals(nav_pts, idx_pts, lag_days=1, beta_window_days=40)
    assert beta is not None and 0.8 <= beta <= 1.2
    shock_res = next(p.value for p in residuals if p.effective_date == days[25])
    assert abs(shock_res) > 0.04


def test_event_window_non_overlapping_and_weekend_anchor() -> None:
    days = _trading_days(date(2026, 5, 4), 25)
    # Find a Friday so Saturday event anchors cleanly to Monday.
    event_friday = days[9]
    saturday_event = (date.fromisoformat(event_friday) + timedelta(days=1)).isoformat()
    monday_anchor = days[10]

    nav_vals = [100.0 * (1.01**i) for i in range(25)]
    nav_pts = [TimePoint(d, v) for d, v in zip(days, nav_vals, strict=True)]
    idx_pts = [TimePoint(d, 500.0 * (1.005**i)) for i, d in enumerate(days)]
    flow_map = {d: 100_000.0 for d in days}
    inv_map = {d: 10.0 for d in days}

    req = EventWindowRequest(
        event_id="ev_1",
        entity_code="TST",
        event_date=saturday_event,
        title="Örnek SPK Kararı",
        category="spk_sanction",
        ref_id="SPK-001",
    )
    res = compute_event_window(
        req,
        nav_points=nav_pts,
        index_points=idx_pts,
        net_flow_map=flow_map,
        investor_delta_map=inv_map,
        benchmark_eligible=True,
        lag_days=1,
        window_days=5,
    )
    assert res.status == "ok"
    assert res.anchor_trading_date == monday_anchor
    assert res.pre_days == 5
    assert res.post_days == 5
    assert res.pre_nav_return_pct is not None and res.post_nav_return_pct is not None
    assert res.pre_excess_pct is not None and res.post_excess_pct is not None
    assert abs(res.pre_nav_return_pct - ((1.01**5 - 1.0) * 100.0)) < 1e-6
    assert abs(res.post_nav_return_pct - ((1.01**5 - 1.0) * 100.0)) < 1e-6
    assert res.pre_net_flow_try == 500_000.0
    assert res.post_net_flow_try == 500_000.0
    assert res.pre_investor_delta == 50.0
    assert res.post_investor_delta == 50.0

    # Event outside dataset range skips cleanly.
    out_req = EventWindowRequest(
        event_id="ev_out",
        entity_code="TST",
        event_date="2029-01-01",
        title="Gelecek",
        category="spk_bulletin",
    )
    out_res = compute_event_window(out_req, nav_points=nav_pts)
    assert out_res.status == "skipped"


def test_stats_signals_profile_gate_and_determinism() -> None:
    days = _trading_days(date(2026, 4, 1), 35)
    nav_pts = [TimePoint(d, 50.0 + i * 0.2 + (2.5 if i == 20 else 0.0)) for i, d in enumerate(days)]
    aum_pts = [TimePoint(d, 1_000_000.0 + i * 10_000.0) for i, d in enumerate(days)]
    inv_pts = [TimePoint(d, 200.0 + i * (1.0 if i % 2 == 0 else 2.0)) for i, d in enumerate(days)]

    mm_profile = FundProfile(
        profile_key="money_market",
        label_tr="Para Piyasası / Kısa Vadeli",
        equity_weight_pct=0.0,
        is_participation=False,
        benchmark_eligible=False,
    )
    r1 = compute_stats_signals(
        profile=mm_profile,
        nav_points=nav_pts,
        aum_points=aum_pts,
        investor_points=inv_pts,
        index_points=None,
        events=[],
    )
    r2 = compute_stats_signals(
        profile=mm_profile,
        nav_points=nav_pts,
        aum_points=aum_pts,
        investor_points=inv_pts,
        index_points=None,
        events=[],
    )
    assert r1 == r2
    residual_summary = next(a for a in r1.daily_anomalies if a.metric_name == "daily_residual_pct")
    assert residual_summary.status == "not_applicable"
