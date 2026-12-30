"""Pure fund metrics: eligibility gate, monthly averages, net flow, lag=+1 benchmark."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Literal

import numpy as np

MetricStatus = Literal["ok", "not_applicable", "incomplete_benchmark", "skipped"]


@dataclass(frozen=True)
class TimePoint:
    """Single dated numeric point already filtered by `published_at <= as_of`."""

    effective_date: str
    value: float


@dataclass(frozen=True)
class FundProfile:
    """Deterministic profile derived from latest reported asset mix as of query date."""

    profile_key: str  # participation_equity | equity | money_market | mixed | non_fund
    label_tr: str
    equity_weight_pct: float | None
    is_participation: bool
    benchmark_eligible: bool
    participation_benchmark_status: MetricStatus = "not_applicable"
    participation_benchmark_reason: str = (
        "EVDS3'te Katılım Endeksi serisi bulunmadığı için şimdilik uygulanamaz."
    )


@dataclass(frozen=True)
class MonthlyReturn:
    """Single calendar-month percentage return derived from daily NAV observations."""

    month: str  # YYYY-MM
    return_pct: float


@dataclass(frozen=True)
class PeriodMetricSummary:
    """Period delta and monthly averages for a single TEFAS fund series."""

    start_value: float | None
    end_value: float | None
    pct_change: float | None
    monthly_avg_pct: float | None
    monthly_avg_abs: float | None
    sparkline_values: tuple[float, ...] = ()
    peak_value: float | None = None
    peak_date: str | None = None
    trough_value: float | None = None
    trough_date: str | None = None
    max_drawdown_pct: float | None = None
    monthly_returns: tuple[MonthlyReturn, ...] = ()
    zero_value_date: str | None = None
    pre_zero_end_value: float | None = None
    pre_zero_pct_change: float | None = None


@dataclass(frozen=True)
class NetFlowSummary:
    """Estimated investor cash flow isolated from price return."""

    status: MetricStatus
    total_flow_try: float | None
    monthly_avg_flow_try: float | None
    days_counted: int
    reason: str | None = None


@dataclass(frozen=True)
class BenchmarkComparison:
    """Lag-aware correlation, rolling beta, and period spread versus a market index."""

    index_code: str
    price_adjustment: str  # raw | total_return
    status: MetricStatus
    lag_days: int
    aligned_days: int
    fund_return_pct: float | None = None
    index_return_pct: float | None = None
    spread_pts: float | None = None
    corr_lag0: float | None = None
    corr_lag1: float | None = None
    rolling_beta: float | None = None
    beta_window_days: int = 60
    reason: str | None = None
    suggested_alt: str | None = None
    zero_value_date: str | None = None
    pre_zero_fund_return_pct: float | None = None


@dataclass(frozen=True)
class FundMetricsReport:
    """Combined pure analytics output for a fund over a resolved window."""

    profile: FundProfile
    months_span: float
    nav: PeriodMetricSummary
    aum: PeriodMetricSummary
    investors: PeriodMetricSummary
    net_flow: NetFlowSummary
    latest_asset_mix: dict[str, float] = field(default_factory=dict)
    benchmarks: tuple[BenchmarkComparison, ...] = ()


def detect_fund_profile(
    *,
    fund_name: str,
    latest_asset_mix: dict[str, float],
    equity_min_pct: float = 40.0,
) -> FundProfile:
    """Classify a fund from its observed asset mix rather than hardcoded codes."""
    upper_name = fund_name.upper()
    is_participation = "KATILIM" in upper_name
    hs_pct = latest_asset_mix.get("hs")
    if hs_pct is not None and hs_pct >= equity_min_pct:
        if is_participation:
            return FundProfile(
                profile_key="participation_equity",
                label_tr="Katılım · Hisse Yoğun",
                equity_weight_pct=hs_pct,
                is_participation=True,
                benchmark_eligible=True,
            )
        return FundProfile(
            profile_key="equity",
            label_tr="Hisse Yoğun",
            equity_weight_pct=hs_pct,
            is_participation=False,
            benchmark_eligible=True,
        )

    money_pct = sum(
        latest_asset_mix.get(k, 0.0) for k in ("tr", "vm", "vmtl", "tpp", "khtl", "kh", "fb")
    )
    if money_pct >= 60.0 and (hs_pct or 0.0) < 10.0:
        return FundProfile(
            profile_key="money_market",
            label_tr="Para Piyasası / Kısa Vadeli",
            equity_weight_pct=hs_pct,
            is_participation=is_participation,
            benchmark_eligible=False,
        )

    foreign_eq_pct = latest_asset_mix.get("yhs", 0.0)
    if foreign_eq_pct >= equity_min_pct:
        return FundProfile(
            profile_key="foreign_equity",
            label_tr="Katılım · Yabancı Hisse" if is_participation else "Yabancı Hisse Yoğun",
            equity_weight_pct=foreign_eq_pct,
            is_participation=is_participation,
            benchmark_eligible=False,
        )

    metal_pct = sum(
        latest_asset_mix.get(k, 0.0) for k in ("km", "kmkks", "kmbyf", "kmks", "kmd")
    )
    if metal_pct >= 40.0:
        return FundProfile(
            profile_key="precious_metals",
            label_tr=(
                "Katılım · Kıymetli Maden / Altın"
                if is_participation
                else "Kıymetli Maden / Altın"
            ),
            equity_weight_pct=hs_pct,
            is_participation=is_participation,
            benchmark_eligible=False,
        )

    return FundProfile(
        profile_key="mixed",
        label_tr="Değişken / Karma",
        equity_weight_pct=hs_pct,
        is_participation=is_participation,
        benchmark_eligible=(hs_pct or 0.0) >= equity_min_pct,
    )


def _clean_sorted(points: list[TimePoint]) -> list[TimePoint]:
    dedup: dict[str, float] = {}
    for pt in points:
        dedup[pt.effective_date] = pt.value
    return [TimePoint(effective_date=d, value=dedup[d]) for d in sorted(dedup)]


def _months_between(start_iso: str, end_iso: str) -> float:
    d0 = date.fromisoformat(start_iso)
    d1 = date.fromisoformat(end_iso)
    days = max(0, (d1 - d0).days)
    return max(days / 30.4375, 1.0 / 30.4375)


def _downsample(values: list[float], max_points: int = 14) -> tuple[float, ...]:
    if len(values) <= max_points:
        return tuple(values)
    indices = np.linspace(0, len(values) - 1, num=max_points)
    return tuple(values[int(round(i))] for i in indices)


def _compute_drawdown_and_monthly(
    ordered: list[TimePoint],
) -> tuple[
    float | None,
    str | None,
    float | None,
    str | None,
    float | None,
    tuple[MonthlyReturn, ...],
    str | None,
]:
    positives = [p for p in ordered if p.value > 0]
    if not positives:
        return None, None, None, None, None, (), None
    peak_pt = max(positives, key=lambda p: p.value)
    trough_pt = min(positives, key=lambda p: p.value)
    zero_after_peak = next(
        (
            p.effective_date
            for p in ordered
            if p.effective_date > peak_pt.effective_date and p.value <= 0
        ),
        None,
    )

    running_peak = positives[0].value
    max_dd = 0.0
    for pt in positives:
        if pt.value > running_peak:
            running_peak = pt.value
        dd = ((pt.value - running_peak) / running_peak) * 100.0
        if dd < max_dd:
            max_dd = dd

    # Month-over-month returns using each month's closing positive NAV against prior close.
    month_last: dict[str, float] = {}
    for pt in positives:
        month_last[pt.effective_date[:7]] = pt.value
    months_sorted = sorted(month_last.keys())
    monthly: list[MonthlyReturn] = []
    prev_close = positives[0].value
    for idx, m_key in enumerate(months_sorted):
        close = month_last[m_key]
        base = prev_close if idx > 0 else positives[0].value
        if base > 0:
            monthly.append(MonthlyReturn(month=m_key, return_pct=((close / base) - 1.0) * 100.0))
        prev_close = close

    return (
        peak_pt.value,
        peak_pt.effective_date,
        trough_pt.value,
        trough_pt.effective_date,
        max_dd,
        tuple(monthly),
        zero_after_peak,
    )


def summarize_series(points: list[TimePoint], *, months_span: float) -> PeriodMetricSummary:
    """Compute start/end, total % change, monthly averages, drawdown, and sparkline samples."""
    ordered = _clean_sorted(points)
    if not ordered:
        return PeriodMetricSummary(None, None, None, None, None, ())
    start_val = ordered[0].value
    end_val = ordered[-1].value
    pct = ((end_val - start_val) / start_val * 100.0) if start_val > 0 else None
    monthly_avg_pct = (pct / months_span) if (pct is not None and months_span >= 0.2) else None
    monthly_avg_abs = ((end_val - start_val) / months_span) if months_span >= 0.2 else None
    peak_v, peak_d, trough_v, trough_d, max_dd, monthly_rets, zero_dt = (
        _compute_drawdown_and_monthly(ordered)
    )
    pre_zero_end: float | None = None
    pre_zero_pct: float | None = None
    if zero_dt is not None:
        positives = [p for p in ordered if p.value > 0]
        if positives:
            pre_zero_end = positives[-1].value
            if start_val > 0:
                pre_zero_pct = ((pre_zero_end - start_val) / start_val) * 100.0
        # Avoid presenting a post-halt/liquidation `0.0` print as a definitive -100% loss.
        pct = None
        monthly_avg_pct = None
    return (
        PeriodMetricSummary(
            start_value=start_val,
            end_value=end_val,
            pct_change=pct,
            monthly_avg_pct=monthly_avg_pct,
            monthly_avg_abs=monthly_avg_abs,
            sparkline_values=_downsample([p.value for p in ordered]),
            peak_value=peak_v,
            peak_date=peak_d,
            trough_value=trough_v,
            trough_date=trough_d,
            max_drawdown_pct=max_dd,
            monthly_returns=monthly_rets,
            zero_value_date=zero_dt,
            pre_zero_end_value=pre_zero_end,
            pre_zero_pct_change=pre_zero_pct,
        )
    )


def estimate_net_flow(
    nav_points: list[TimePoint],
    aum_points: list[TimePoint],
) -> NetFlowSummary:
    """Estimate net cash inflow/outflow: `AUM_t - AUM_{t-1} * (NAV_t / NAV_{t-1})`."""
    nav_map = {p.effective_date: p.value for p in _clean_sorted(nav_points)}
    aum_map = {p.effective_date: p.value for p in _clean_sorted(aum_points)}
    common_dates = sorted(set(nav_map) & set(aum_map))
    if len(common_dates) < 2:
        return NetFlowSummary(
            status="skipped",
            total_flow_try=None,
            monthly_avg_flow_try=None,
            days_counted=0,
            reason="Net para akışı için en az 2 ortak işlem günü gerekli.",
        )

    total_flow = 0.0
    counted = 0
    for prev_d, curr_d in zip(common_dates, common_dates[1:], strict=False):
        prev_nav = nav_map[prev_d]
        curr_nav = nav_map[curr_d]
        prev_aum = aum_map[prev_d]
        curr_aum = aum_map[curr_d]
        if prev_nav <= 0 or curr_nav <= 0:
            continue
        price_factor = curr_nav / prev_nav
        total_flow += curr_aum - (prev_aum * price_factor)
        counted += 1

    if counted == 0:
        return NetFlowSummary(
            status="skipped",
            total_flow_try=None,
            monthly_avg_flow_try=None,
            days_counted=0,
            reason="Geçerli fiyat/AUM çifti bulunamadı.",
        )
    months = _months_between(common_dates[0], common_dates[-1])
    return NetFlowSummary(
        status="ok",
        total_flow_try=total_flow,
        monthly_avg_flow_try=total_flow / months if months >= 0.2 else total_flow,
        days_counted=counted,
    )


def _daily_returns(points: list[TimePoint]) -> list[tuple[str, float]]:
    ordered = _clean_sorted(points)
    out: list[tuple[str, float]] = []
    for prev_p, curr_p in zip(ordered, ordered[1:], strict=False):
        if prev_p.value > 0 and curr_p.value > 0:
            out.append((curr_p.effective_date, (curr_p.value / prev_p.value) - 1.0))
    return out


def _align_returns(
    fund_rets: list[tuple[str, float]],
    idx_rets: list[tuple[str, float]],
    *,
    lag_days: int,
) -> tuple[np.ndarray, np.ndarray]:
    if not fund_rets or not idx_rets:
        return np.array([]), np.array([])
    idx_map = dict(idx_rets)
    idx_dates = [d for d, _ in idx_rets]
    xs: list[float] = []
    ys: list[float] = []

    if lag_days == 0:
        for d, r_f in fund_rets:
            if d in idx_map:
                xs.append(idx_map[d])
                ys.append(r_f)
    else:
        # Pair fund return on day `d_f` with the k-th prior index trading day (< d_f)
        # so weekends and official holidays align cleanly.
        idx_pos = 0
        n_idx = len(idx_dates)
        for d_f, r_f in fund_rets:
            while idx_pos < n_idx and idx_dates[idx_pos] < d_f:
                idx_pos += 1
            target = idx_pos - lag_days
            if 0 <= target < n_idx:
                xs.append(idx_map[idx_dates[target]])
                ys.append(r_f)

    return np.asarray(xs, dtype=float), np.asarray(ys, dtype=float)


def _safe_corr(x: np.ndarray, y: np.ndarray) -> float | None:
    if len(x) < 3 or np.std(x) == 0.0 or np.std(y) == 0.0:
        return None
    val = float(np.corrcoef(x, y)[0, 1])
    return val if np.isfinite(val) else None


def _safe_beta(x: np.ndarray, y: np.ndarray, *, window_days: int) -> float | None:
    if len(x) < 5:
        return None
    xw = x[-window_days:] if len(x) > window_days else x
    yw = y[-window_days:] if len(y) > window_days else y
    var_x = float(np.var(xw, ddof=1))
    if var_x <= 0.0:
        return None
    cov = float(np.cov(yw, xw, ddof=1)[0, 1])
    beta = cov / var_x
    return beta if np.isfinite(beta) else None


_ASSET_BENCHMARK_CODES = frozenset(
    {"TP.ALTINPIYASA.KAP02", "TP.ALTINPIYASA.KAP03", "TP.DK.USD.A.YTL", "TP.DK.EUR.A.YTL"}
)


def compare_benchmark(
    *,
    profile: FundProfile,
    nav_points: list[TimePoint],
    index_code: str,
    price_adjustment: str,
    index_points: list[TimePoint],
    default_lag: int = 1,
    beta_window_days: int = 60,
) -> BenchmarkComparison:
    """Compare fund NAV series with an equity, gold, or FX reference using lag alignment."""
    is_asset_ref = index_code in _ASSET_BENCHMARK_CODES
    if not profile.benchmark_eligible and not is_asset_ref:
        return BenchmarkComparison(
            index_code=index_code,
            price_adjustment=price_adjustment,
            status="not_applicable",
            lag_days=default_lag,
            aligned_days=0,
            beta_window_days=beta_window_days,
            reason=f"{profile.label_tr} profili için hisse endeksi beta/korelasyon uygulanmaz.",
            suggested_alt="Altın/döviz veya faiz referansı ve AUM/yatırımcı akışı incelenebilir.",
        )

    clean_nav = _clean_sorted(nav_points)
    clean_idx = _clean_sorted(index_points)
    if len(clean_nav) < 3 or len(clean_idx) < 3:
        return BenchmarkComparison(
            index_code=index_code,
            price_adjustment=price_adjustment,
            status="incomplete_benchmark",
            lag_days=default_lag,
            aligned_days=0,
            beta_window_days=beta_window_days,
            reason="Endeks kıyası için yeterli gün sayısı bulunamadı.",
        )

    fund_rets = _daily_returns(clean_nav)
    idx_rets = _daily_returns(clean_idx)
    x0, y0 = _align_returns(fund_rets, idx_rets, lag_days=0)
    x1, y1 = _align_returns(fund_rets, idx_rets, lag_days=default_lag)

    positives_nav = [p for p in clean_nav if p.value > 0]
    zero_after_peak: str | None = None
    if positives_nav:
        peak_nav = max(positives_nav, key=lambda p: p.value)
        zero_after_peak = next(
            (
                p.effective_date
                for p in clean_nav
                if p.effective_date > peak_nav.effective_date and p.value <= 0
            ),
            None,
        )

    pre_zero_fund_pct: float | None = None
    if zero_after_peak is not None:
        if clean_nav[0].value > 0 and positives_nav:
            pre_zero_fund_pct = (
                (positives_nav[-1].value - clean_nav[0].value) / clean_nav[0].value
            ) * 100.0
        fund_pct = None
    else:
        fund_pct = (
            ((clean_nav[-1].value - clean_nav[0].value) / clean_nav[0].value) * 100.0
            if clean_nav[0].value > 0
            else None
        )
    idx_pct = (
        ((clean_idx[-1].value - clean_idx[0].value) / clean_idx[0].value) * 100.0
        if clean_idx[0].value > 0
        else None
    )
    spread = (fund_pct - idx_pct) if (fund_pct is not None and idx_pct is not None) else None

    return BenchmarkComparison(
        index_code=index_code,
        price_adjustment=price_adjustment,
        status="ok",
        lag_days=default_lag,
        aligned_days=len(x1),
        fund_return_pct=fund_pct,
        index_return_pct=idx_pct,
        spread_pts=spread,
        corr_lag0=_safe_corr(x0, y0),
        corr_lag1=_safe_corr(x1, y1),
        rolling_beta=_safe_beta(x1, y1, window_days=beta_window_days),
        beta_window_days=min(beta_window_days, len(x1)),
        zero_value_date=zero_after_peak,
        pre_zero_fund_return_pct=pre_zero_fund_pct,
    )


def compute_fund_metrics(
    *,
    fund_name: str,
    nav_points: list[TimePoint],
    aum_points: list[TimePoint],
    investor_points: list[TimePoint],
    latest_asset_mix: dict[str, float],
    benchmark_series: list[tuple[str, str, list[TimePoint]]],
    default_lag: int = 1,
    equity_min_pct: float = 40.0,
    beta_window_days: int = 60,
) -> FundMetricsReport:
    """Compute the full pure metrics bundle for a fund over the filtered window."""
    clean_nav = _clean_sorted(nav_points)
    all_dates = [
        p.effective_date
        for p in (*clean_nav, *_clean_sorted(aum_points), *_clean_sorted(investor_points))
    ]
    months_span = (
        _months_between(min(all_dates), max(all_dates)) if len(all_dates) >= 2 else 1.0
    )

    profile = detect_fund_profile(
        fund_name=fund_name,
        latest_asset_mix=latest_asset_mix,
        equity_min_pct=equity_min_pct,
    )
    benchmarks = tuple(
        compare_benchmark(
            profile=profile,
            nav_points=clean_nav,
            index_code=idx_code,
            price_adjustment=adjustment,
            index_points=points,
            default_lag=default_lag,
            beta_window_days=beta_window_days,
        )
        for idx_code, adjustment, points in benchmark_series
    )

    return FundMetricsReport(
        profile=profile,
        months_span=months_span,
        nav=summarize_series(nav_points, months_span=months_span),
        aum=summarize_series(aum_points, months_span=months_span),
        investors=summarize_series(investor_points, months_span=months_span),
        net_flow=estimate_net_flow(nav_points, aum_points),
        latest_asset_mix=dict(sorted(latest_asset_mix.items(), key=lambda kv: -kv[1])),
        benchmarks=benchmarks,
    )
