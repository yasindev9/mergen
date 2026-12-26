"""Synthetic unit tests for Phase 2C pure analysis layer (windows, metrics, PDR diffs)."""

from __future__ import annotations

from datetime import date

import pytest

from mergen.analysis import (
    HoldingPosition,
    PortfolioSnapshot,
    TimePoint,
    compute_fund_metrics,
    compute_hhi,
    detect_fund_profile,
    diff_all_snapshots,
    estimate_net_flow,
    resolve_window,
)
from mergen.domain.errors import ConfigError


def test_resolve_window_shortcuts_and_validation() -> None:
    earliest = date(2026, 1, 1)
    latest = date(2026, 12, 31)

    assert resolve_window(earliest_date=earliest, latest_date=latest).label == "all"
    w6 = resolve_window(earliest_date=earliest, latest_date=latest, window="6m")
    assert w6.start == date(2026, 6, 30)
    assert w6.end == latest

    w_ytd = resolve_window(
        earliest_date=date(2025, 5, 1),
        latest_date=latest,
        window="ytd",
    )
    assert w_ytd.start == date(2026, 1, 1)

    # `as_of` caps the effective window end so future records cannot leak in.
    w_asof = resolve_window(
        earliest_date=earliest,
        latest_date=latest,
        window="1m",
        as_of="2026-09-15",
    )
    assert w_asof.end == date(2026, 9, 15)
    assert w_asof.start == date(2026, 8, 15)

    with pytest.raises(ConfigError):
        resolve_window(
            earliest_date=earliest,
            latest_date=latest,
            window="6m",
            date_from="2026-06-01",
        )
    with pytest.raises(ConfigError):
        resolve_window(earliest_date=earliest, latest_date=latest, window="9m")


def test_net_flow_isolates_price_effect() -> None:
    # Day 1->2: NAV flat (10->10), AUM jumps 100->130 => +30 real inflow
    # Day 2->3: NAV +10% (10->11), AUM 130->143 => 0 real inflow (pure price gain)
    # Day 3->4: NAV flat (11->11), AUM 143->133 => -10 real outflow
    nav = [
        TimePoint("2026-06-01", 10.0),
        TimePoint("2026-06-02", 10.0),
        TimePoint("2026-06-03", 11.0),
        TimePoint("2026-06-04", 11.0),
    ]
    aum = [
        TimePoint("2026-06-01", 100.0),
        TimePoint("2026-06-02", 130.0),
        TimePoint("2026-06-03", 143.0),
        TimePoint("2026-06-04", 133.0),
    ]
    flow = estimate_net_flow(nav, aum)
    assert flow.status == "ok"
    assert flow.days_counted == 3
    assert flow.total_flow_try is not None
    assert abs(flow.total_flow_try - 20.0) < 1e-6


def test_lag1_benchmark_alignment_and_eligibility_gate() -> None:
    # Synthetic index series moving sharply each day; fund mirrors it 1 trading day later.
    idx_moves = [0.02, -0.03, 0.04, -0.01, 0.025, -0.02, 0.015, -0.035]
    idx_dates = [
        "2026-06-01",
        "2026-06-02",
        "2026-06-03",
        "2026-06-04",
        "2026-06-05",
        "2026-06-08",
        "2026-06-09",
        "2026-06-10",
        "2026-06-11",
    ]
    idx_pts = [TimePoint(idx_dates[0], 100.0)]
    nav_pts = [TimePoint(idx_dates[0], 10.0), TimePoint(idx_dates[1], 10.0)]
    for i, mv in enumerate(idx_moves):
        idx_pts.append(TimePoint(idx_dates[i + 1], idx_pts[-1].value * (1.0 + mv)))
        if i + 2 < len(idx_dates):
            # Fund takes 0.9x beta on the NEXT trading day
            nav_pts.append(TimePoint(idx_dates[i + 2], nav_pts[-1].value * (1.0 + 0.9 * mv)))

    report = compute_fund_metrics(
        fund_name="ÖRNEK KATILIM HİSSE FONU",
        nav_points=nav_pts,
        aum_points=[TimePoint(d, 1000.0) for d in idx_dates],
        investor_points=[TimePoint(d, 100.0) for d in idx_dates],
        latest_asset_mix={"hs": 90.0, "khtl": 10.0},
        benchmark_series=[("TP.MK.G.BILESIK", "total_return", idx_pts)],
        default_lag=1,
        beta_window_days=60,
    )
    assert report.profile.profile_key == "participation_equity"
    assert report.profile.participation_benchmark_status == "not_applicable"
    bm = report.benchmarks[0]
    assert bm.status == "ok"
    assert bm.corr_lag1 is not None and bm.corr_lag1 > 0.999
    assert bm.rolling_beta is not None and abs(bm.rolling_beta - 0.9) < 0.01

    # Money market fund must receive `not_applicable` for equity index comparison.
    mm_profile = detect_fund_profile(
        fund_name="ÖRNEK PARA PİYASASI FONU",
        latest_asset_mix={"tpp": 70.0, "tr": 30.0},
    )
    assert mm_profile.profile_key == "money_market"
    assert not mm_profile.benchmark_eligible

    mm_report = compute_fund_metrics(
        fund_name="ÖRNEK PARA PİYASASI FONU",
        nav_points=nav_pts,
        aum_points=[TimePoint(d, 1000.0) for d in idx_dates],
        investor_points=[TimePoint(d, 100.0) for d in idx_dates],
        latest_asset_mix={"tpp": 70.0, "tr": 30.0},
        benchmark_series=[("TP.MK.G.BILESIK", "total_return", idx_pts)],
    )
    assert mm_report.benchmarks[0].status == "not_applicable"


def test_month_by_month_portfolio_diff_and_hhi() -> None:
    s1 = PortfolioSnapshot(
        snapshot_date="2026-09-30",
        published_at="2026-10-05",
        holdings={
            "AAA": HoldingPosition("e1", "AAA", "Şirket A", "TR1", 60.0),
            "BBB": HoldingPosition("e2", "BBB", "Şirket B", "TR2", 40.0),
        },
    )
    s2 = PortfolioSnapshot(
        snapshot_date="2026-10-31",
        published_at="2026-11-05",
        holdings={
            "AAA": HoldingPosition("e1", "AAA", "Şirket A", "TR1", 50.0),
            "CCC": HoldingPosition("e3", "CCC", "Şirket C", "TR3", 50.0),
        },
    )
    s3 = PortfolioSnapshot(
        snapshot_date="2026-11-30",
        published_at="2026-12-05",
        holdings={
            "AAA": HoldingPosition("e1", "AAA", "Şirket A", "TR1", 40.0),
            "CCC": HoldingPosition("e3", "CCC", "Şirket C", "TR3", 60.0),
        },
    )
    overall, steps = diff_all_snapshots([s3, s1, s2])
    assert overall is not None
    assert len(steps) == 2
    assert (steps[0].from_date, steps[0].to_date) == ("2026-09-30", "2026-10-31")
    assert [c.ticker for c in steps[0].entered] == ["CCC"]
    assert [c.ticker for c in steps[0].exited] == ["BBB"]
    assert [c.ticker for c in steps[0].decreased] == ["AAA"]
    assert abs(steps[0].turnover_pct - 50.0) < 1e-6

    assert (steps[1].from_date, steps[1].to_date) == ("2026-10-31", "2026-11-30")
    assert [c.ticker for c in steps[1].increased] == ["CCC"]
    assert [c.ticker for c in steps[1].decreased] == ["AAA"]

    assert abs(compute_hhi([60.0, 40.0]) - 0.52) < 1e-6
    assert abs(overall.hhi_prev - 0.52) < 1e-6
    assert abs(overall.hhi_curr - 0.52) < 1e-6
    assert abs(overall.top5_weight_pct - 100.0) < 1e-6


def test_pdr_parser_handles_out_of_order_ocr_pages() -> None:
    from mergen.adapters.tr.kap.ocr import OcrCell, OcrRow
    from mergen.adapters.tr.kap.pdr_parser import parse_pdr_rows, validate_pdr_holdings

    def _r(page: int, y: float, *items: tuple[float, str]) -> OcrRow:
        return OcrRow(
            page=page,
            y_ratio=y,
            cells=tuple(OcrCell(x_ratio=x, text=t, score=0.99) for x, t in items),
        )

    # Page 2 arrives BEFORE Page 1 (Section III header sits on page 1, IV-FON on page 2).
    out_of_order = [
        _r(
            2,
            0.10,
            (0.03, "ENJSA ORNEK ENERJI"),
            (0.195, "TREENSA00014"),
            (0.83, "30,000,000.00"),
            (0.962, "40.00"),
        ),
        _r(2, 0.20, (0.03, "A.Grup Toplam"), (0.962, "100.00")),
        _r(2, 0.30, (0.02, "IV-FONTOPLAMDEGERTABLOSU")),
        _r(1, 0.65, (0.02, "III-FONPORTFOYDEGERITABLOSU")),
        _r(1, 0.70, (0.02, "A.Pay")),
        _r(
            1,
            0.78,
            (0.03, "ASELS ORNEK SAVUNMA"),
            (0.195, "TRAASELS91H2"),
            (0.83, "50,000,000.00"),
            (0.962, "60.00"),
        ),
    ]
    holdings, totals = parse_pdr_rows(out_of_order)
    validate_pdr_holdings(holdings, totals)
    assert [h.ticker for h in holdings] == ["ASELS", "ENJSA"]
    assert totals["A_PAY_FTD"] == 100.0
