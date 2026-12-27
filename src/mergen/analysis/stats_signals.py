"""Pure robust statistics & event-window calculations (zero SQLite access, zero LLM)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

import numpy as np

from mergen.analysis.fund_metrics import (
    FundProfile,
    MetricStatus,
    TimePoint,
    _clean_sorted,
    _daily_returns,
)

_MAD_NORMAL_SCALE = 1.4826  # 1 / Phi^-1(0.75) consistency factor for normal data
DeviationDirection = Literal["high", "low"]
EventCategory = Literal["spk_sanction", "spk_bulletin", "fund_event", "disclosure"]


@dataclass(frozen=True)
class DailySignalPoint:
    """Single trading day flagged by Modified (MAD-based) Z-Score."""

    effective_date: str
    value: float
    mad_zscore: float
    direction: DeviationDirection


@dataclass(frozen=True)
class SeriesAnomalySummary:
    """Robust MAD z-score results for one daily series (neutral numeric deviation)."""

    metric_name: str
    status: MetricStatus
    observations_count: int
    median: float | None
    mad: float | None
    threshold: float
    flagged_points: tuple[DailySignalPoint, ...] = ()
    reason: str | None = None
    beta_used: float | None = None


@dataclass(frozen=True)
class EventWindowRequest:
    """Single dated official event around which pre/post trading days are summarized."""

    event_id: str
    entity_code: str
    event_date: str
    title: str
    category: EventCategory
    ref_id: str | None = None


@dataclass(frozen=True)
class EventWindowResult:
    """Numeric snapshot of `[-N, +N]` trading days around an official event date.

    Strictly calendar proximity — never a causal claim or investment recommendation.
    """

    event_id: str
    entity_code: str
    event_date: str
    anchor_trading_date: str | None
    title: str
    category: EventCategory
    window_days: int
    pre_days: int
    post_days: int
    pre_nav_return_pct: float | None
    post_nav_return_pct: float | None
    pre_excess_pct: float | None
    post_excess_pct: float | None
    pre_net_flow_try: float | None
    post_net_flow_try: float | None
    pre_investor_delta: float | None
    post_investor_delta: float | None
    ref_id: str | None = None
    status: MetricStatus = "ok"
    reason: str | None = None


@dataclass(frozen=True)
class StatsSignalsReport:
    """Combined Phase 3A pure statistical output for a fund over the active window."""

    daily_anomalies: tuple[SeriesAnomalySummary, ...]
    event_windows: tuple[EventWindowResult, ...]
    threshold_used: float
    window_days_used: int
    total_trading_days: int
    residual_beta: float | None = None


def compute_daily_net_flows(
    nav_points: list[TimePoint],
    aum_points: list[TimePoint],
) -> list[TimePoint]:
    """Return daily estimated net flow series: `AUM_t - AUM_{t-1} * (NAV_t / NAV_{t-1})`."""
    nav_map = {p.effective_date: p.value for p in _clean_sorted(nav_points)}
    aum_map = {p.effective_date: p.value for p in _clean_sorted(aum_points)}
    common_dates = sorted(set(nav_map) & set(aum_map))
    out: list[TimePoint] = []
    for prev_d, curr_d in zip(common_dates, common_dates[1:], strict=False):
        prev_nav = nav_map[prev_d]
        curr_nav = nav_map[curr_d]
        if prev_nav <= 0.0 or curr_nav <= 0.0:
            continue
        flow = aum_map[curr_d] - (aum_map[prev_d] * (curr_nav / prev_nav))
        out.append(TimePoint(effective_date=curr_d, value=flow))
    return out


def compute_daily_deltas(points: list[TimePoint]) -> list[TimePoint]:
    """Return daily absolute differences `x_t - x_{t-1}` (e.g. investor count change)."""
    ordered = _clean_sorted(points)
    return [
        TimePoint(effective_date=curr_p.effective_date, value=curr_p.value - prev_p.value)
        for prev_p, curr_p in zip(ordered, ordered[1:], strict=False)
    ]


def _align_return_pairs(
    fund_rets: list[tuple[str, float]],
    idx_rets: list[tuple[str, float]],
    *,
    lag_days: int,
) -> list[tuple[str, float, float]]:
    """Pair `(fund_date, idx_return_{t-lag}, fund_return_t)` honoring market holidays."""
    if not fund_rets or not idx_rets:
        return []
    idx_map = dict(idx_rets)
    idx_dates = [d for d, _ in idx_rets]
    pairs: list[tuple[str, float, float]] = []

    if lag_days == 0:
        for d, r_f in fund_rets:
            if d in idx_map:
                pairs.append((d, idx_map[d], r_f))
        return pairs

    idx_pos = 0
    n_idx = len(idx_dates)
    for d_f, r_f in fund_rets:
        while idx_pos < n_idx and idx_dates[idx_pos] < d_f:
            idx_pos += 1
        target = idx_pos - lag_days
        if 0 <= target < n_idx:
            pairs.append((d_f, idx_map[idx_dates[target]], r_f))
    return pairs


def compute_daily_residuals(
    nav_points: list[TimePoint],
    index_points: list[TimePoint],
    *,
    lag_days: int = 1,
    beta_window_days: int = 60,
) -> tuple[list[TimePoint], float | None]:
    """Compute daily fund return residual: `r_fund_t - beta * r_index_{t - lag}`."""
    fund_rets = _daily_returns(nav_points)
    idx_rets = _daily_returns(index_points)
    pairs = _align_return_pairs(fund_rets, idx_rets, lag_days=lag_days)
    if len(pairs) < 5:
        return [], None

    xs = np.asarray([p[1] for p in pairs], dtype=float)
    ys = np.asarray([p[2] for p in pairs], dtype=float)
    xw = xs[-beta_window_days:] if len(xs) > beta_window_days else xs
    yw = ys[-beta_window_days:] if len(ys) > beta_window_days else ys
    var_x = float(np.var(xw, ddof=1))
    if var_x <= 0.0:
        return [], None
    cov = float(np.cov(yw, xw, ddof=1)[0, 1])
    beta = cov / var_x
    if not np.isfinite(beta):
        return [], None

    residuals = [
        TimePoint(effective_date=d, value=r_f - (beta * r_i))
        for d, r_i, r_f in pairs
    ]
    return residuals, beta


def compute_mad_zscores(
    metric_name: str,
    points: list[TimePoint],
    *,
    threshold: float = 2.5,
    min_points: int = 20,
    max_flagged: int = 10,
    beta_used: float | None = None,
) -> SeriesAnomalySummary:
    """Detect numeric deviations using Iglewicz–Hoaglin Modified Z-Score (MAD-based)."""
    ordered = _clean_sorted(points)
    n = len(ordered)
    if n < min_points:
        return SeriesAnomalySummary(
            metric_name=metric_name,
            status="skipped",
            observations_count=n,
            median=None,
            mad=None,
            threshold=threshold,
            reason=f"Sağlam sapma hesabı için en az {min_points} gün gerekli (mevcut: {n}).",
            beta_used=beta_used,
        )

    values = np.asarray([p.value for p in ordered], dtype=float)
    median = float(np.median(values))
    abs_dev = np.abs(values - median)
    mad = float(np.median(abs_dev))
    if mad <= 0.0 or not np.isfinite(mad):
        return SeriesAnomalySummary(
            metric_name=metric_name,
            status="skipped",
            observations_count=n,
            median=median,
            mad=0.0,
            threshold=threshold,
            reason="Değerlerin yarısından fazlası sabit olduğu için (MAD=0) sapma ölçülemedi.",
            beta_used=beta_used,
        )

    scale = _MAD_NORMAL_SCALE * mad
    flagged: list[DailySignalPoint] = []
    for pt, val in zip(ordered, values, strict=True):
        z = float((val - median) / scale)
        if np.isfinite(z) and abs(z) >= threshold:
            direction: DeviationDirection = "high" if z > 0 else "low"
            flagged.append(
                DailySignalPoint(
                    effective_date=pt.effective_date,
                    value=float(val),
                    mad_zscore=round(z, 3),
                    direction=direction,
                )
            )

    flagged.sort(key=lambda item: (-abs(item.mad_zscore), item.effective_date))
    return SeriesAnomalySummary(
        metric_name=metric_name,
        status="ok",
        observations_count=n,
        median=median,
        mad=mad,
        threshold=threshold,
        flagged_points=tuple(flagged[:max_flagged]),
        beta_used=beta_used,
    )


def _index_price_before_or_on(
    idx_dates: list[str],
    idx_map: dict[str, float],
    fund_date: str,
    *,
    lag_days: int,
) -> float | None:
    if not idx_dates:
        return None
    if lag_days == 0:
        if fund_date in idx_map:
            return idx_map[fund_date]
        prior = [d for d in idx_dates if d <= fund_date]
        return idx_map[prior[-1]] if prior else None
    prior = [d for d in idx_dates if d < fund_date]
    target = len(prior) - lag_days
    if 0 <= target < len(idx_dates):
        return idx_map[idx_dates[target]]
    return None


def _sum_range(date_map: dict[str, float], start_d: str, end_d: str) -> float | None:
    vals = [v for d, v in date_map.items() if start_d <= d <= end_d]
    return float(sum(vals)) if vals else None


def compute_event_window(
    request: EventWindowRequest,
    *,
    nav_points: list[TimePoint],
    index_points: list[TimePoint] | None = None,
    net_flow_map: dict[str, float] | None = None,
    investor_delta_map: dict[str, float] | None = None,
    benchmark_eligible: bool = True,
    lag_days: int = 1,
    window_days: int = 5,
) -> EventWindowResult:
    """Summarize non-overlapping `[-N, +N]` trading days around an official event."""
    ordered_nav = _clean_sorted(nav_points)
    nav_dates = [p.effective_date for p in ordered_nav]
    nav_vals = [p.value for p in ordered_nav]
    if len(nav_dates) < 2:
        return EventWindowResult(
            event_id=request.event_id,
            entity_code=request.entity_code,
            event_date=request.event_date,
            anchor_trading_date=None,
            title=request.title,
            category=request.category,
            window_days=window_days,
            pre_days=0,
            post_days=0,
            pre_nav_return_pct=None,
            post_nav_return_pct=None,
            pre_excess_pct=None,
            post_excess_pct=None,
            pre_net_flow_try=None,
            post_net_flow_try=None,
            pre_investor_delta=None,
            post_investor_delta=None,
            ref_id=request.ref_id,
            status="skipped",
            reason="Olay penceresi için yeterli fon fiyat serisi yok.",
        )

    anchor_idx: int | None = None
    for i, d in enumerate(nav_dates):
        if d >= request.event_date:
            anchor_idx = i
            break
    if anchor_idx is None:
        return EventWindowResult(
            event_id=request.event_id,
            entity_code=request.entity_code,
            event_date=request.event_date,
            anchor_trading_date=None,
            title=request.title,
            category=request.category,
            window_days=window_days,
            pre_days=0,
            post_days=0,
            pre_nav_return_pct=None,
            post_nav_return_pct=None,
            pre_excess_pct=None,
            post_excess_pct=None,
            pre_net_flow_try=None,
            post_net_flow_try=None,
            pre_investor_delta=None,
            post_investor_delta=None,
            ref_id=request.ref_id,
            status="skipped",
            reason="Olay tarihi mevcut fiyat aralığının dışında kalıyor.",
        )

    idx_clean = _clean_sorted(index_points) if (benchmark_eligible and index_points) else []
    idx_dates = [p.effective_date for p in idx_clean]
    idx_map = {p.effective_date: p.value for p in idx_clean}

    def _window_return(start_i: int, end_i: int) -> tuple[float | None, float | None]:
        if start_i >= end_i or nav_vals[start_i] <= 0.0:
            return None, None
        fund_ret = ((nav_vals[end_i] / nav_vals[start_i]) - 1.0) * 100.0
        excess: float | None = None
        if idx_dates:
            i0 = _index_price_before_or_on(
                idx_dates, idx_map, nav_dates[start_i], lag_days=lag_days
            )
            i1 = _index_price_before_or_on(
                idx_dates, idx_map, nav_dates[end_i], lag_days=lag_days
            )
            if i0 is not None and i1 is not None and i0 > 0.0:
                idx_ret = ((i1 / i0) - 1.0) * 100.0
                excess = fund_ret - idx_ret
        return fund_ret, excess

    # Pre-window ends on the last trading day strictly BEFORE anchor_idx (non-overlapping).
    pre_end_i = anchor_idx - 1
    pre_start_i = max(0, pre_end_i - window_days) if pre_end_i >= 0 else 0
    pre_days = max(0, pre_end_i - pre_start_i)
    pre_nav_ret, pre_exc = (
        _window_return(pre_start_i, pre_end_i) if pre_end_i > pre_start_i else (None, None)
    )

    # Post-window starts from pre_end_i (baseline close before event) through anchor + N - 1.
    post_base_i = pre_end_i if pre_end_i >= 0 else anchor_idx
    post_end_i = min(len(nav_dates) - 1, anchor_idx + window_days - 1)
    post_days = max(0, post_end_i - post_base_i)
    post_nav_ret, post_exc = (
        _window_return(post_base_i, post_end_i) if post_end_i > post_base_i else (None, None)
    )

    flow_map = net_flow_map or {}
    inv_map = investor_delta_map or {}
    pre_flow = (
        _sum_range(flow_map, nav_dates[pre_start_i + 1], nav_dates[pre_end_i])
        if pre_end_i > pre_start_i
        else None
    )
    post_flow = (
        _sum_range(flow_map, nav_dates[anchor_idx], nav_dates[post_end_i])
        if post_end_i >= anchor_idx
        else None
    )
    pre_inv = (
        _sum_range(inv_map, nav_dates[pre_start_i + 1], nav_dates[pre_end_i])
        if pre_end_i > pre_start_i
        else None
    )
    post_inv = (
        _sum_range(inv_map, nav_dates[anchor_idx], nav_dates[post_end_i])
        if post_end_i >= anchor_idx
        else None
    )

    return EventWindowResult(
        event_id=request.event_id,
        entity_code=request.entity_code,
        event_date=request.event_date,
        anchor_trading_date=nav_dates[anchor_idx],
        title=request.title,
        category=request.category,
        window_days=window_days,
        pre_days=pre_days,
        post_days=post_days,
        pre_nav_return_pct=pre_nav_ret,
        post_nav_return_pct=post_nav_ret,
        pre_excess_pct=pre_exc,
        post_excess_pct=post_exc,
        pre_net_flow_try=pre_flow,
        post_net_flow_try=post_flow,
        pre_investor_delta=pre_inv,
        post_investor_delta=post_inv,
        ref_id=request.ref_id,
        status="ok",
    )


def compute_stats_signals(
    *,
    profile: FundProfile,
    nav_points: list[TimePoint],
    aum_points: list[TimePoint],
    investor_points: list[TimePoint],
    index_points: list[TimePoint] | None = None,
    events: list[EventWindowRequest] | None = None,
    lag_days: int = 1,
    beta_window_days: int = 60,
    z_threshold: float = 2.5,
    window_days: int = 5,
    min_points: int = 20,
) -> StatsSignalsReport:
    """Compute Phase 3A robust MAD z-scores and `[-N, +N]` event windows."""
    clean_nav = _clean_sorted(nav_points)
    nav_rets = [TimePoint(d, r * 100.0) for d, r in _daily_returns(clean_nav)]
    daily_flows = compute_daily_net_flows(clean_nav, aum_points)
    daily_inv_deltas = compute_daily_deltas(investor_points)

    anomalies: list[SeriesAnomalySummary] = [
        compute_mad_zscores(
            "daily_nav_return_pct",
            nav_rets,
            threshold=z_threshold,
            min_points=min_points,
        ),
        compute_mad_zscores(
            "daily_net_flow_try",
            daily_flows,
            threshold=z_threshold,
            min_points=min_points,
        ),
        compute_mad_zscores(
            "daily_investor_delta",
            daily_inv_deltas,
            threshold=z_threshold,
            min_points=min_points,
        ),
    ]

    residual_beta: float | None = None
    if not profile.benchmark_eligible:
        anomalies.append(
            SeriesAnomalySummary(
                metric_name="daily_residual_pct",
                status="not_applicable",
                observations_count=0,
                median=None,
                mad=None,
                threshold=z_threshold,
                reason=f"{profile.label_tr} profili için hisse endeksi artığı uygulanmaz.",
            )
        )
    elif not index_points:
        anomalies.append(
            SeriesAnomalySummary(
                metric_name="daily_residual_pct",
                status="incomplete_benchmark",
                observations_count=0,
                median=None,
                mad=None,
                threshold=z_threshold,
                reason="Günlük artık değer hesabı için endeks serisi bulunamadı.",
            )
        )
    else:
        residuals, residual_beta = compute_daily_residuals(
            clean_nav,
            index_points,
            lag_days=lag_days,
            beta_window_days=beta_window_days,
        )
        res_pct = [TimePoint(p.effective_date, p.value * 100.0) for p in residuals]
        anomalies.append(
            compute_mad_zscores(
                "daily_residual_pct",
                res_pct,
                threshold=z_threshold,
                min_points=min_points,
                beta_used=residual_beta,
            )
        )

    flow_map = {p.effective_date: p.value for p in daily_flows}
    inv_map = {p.effective_date: p.value for p in daily_inv_deltas}
    event_windows = tuple(
        compute_event_window(
            req,
            nav_points=clean_nav,
            index_points=index_points,
            net_flow_map=flow_map,
            investor_delta_map=inv_map,
            benchmark_eligible=profile.benchmark_eligible,
            lag_days=lag_days,
            window_days=window_days,
        )
        for req in (events or [])
    )

    return StatsSignalsReport(
        daily_anomalies=tuple(anomalies),
        event_windows=event_windows,
        threshold_used=z_threshold,
        window_days_used=window_days,
        total_trading_days=len(clean_nav),
        residual_beta=residual_beta,
    )
