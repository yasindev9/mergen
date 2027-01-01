"""Pure multi-fund portfolio similarity, overlap, and return-alignment comparison."""

from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np

from mergen.analysis.fund_metrics import (
    FundProfile,
    PeriodMetricSummary,
    TimePoint,
    _months_between,
    summarize_series,
)
from mergen.analysis.portfolio_diff import HoldingPosition, compute_hhi
from mergen.analysis.windows import DateWindow
from mergen.i18n import t

_MIN_CORR_DAYS = 10


@dataclass(frozen=True)
class FundCompareInput:
    """Pure input bundle for one fund inside a side-by-side comparison."""

    fund_code: str
    fund_name: str
    fund_isin: str | None
    profile: FundProfile
    nav_points: list[TimePoint]
    aum_points: list[TimePoint]
    investor_points: list[TimePoint]
    snapshot_date: str | None
    holdings: dict[str, HoldingPosition]


@dataclass(frozen=True)
class FundCompareSummary:
    """Normalized headline figures for one fund in the comparison window."""

    fund_code: str
    fund_name: str
    fund_isin: str | None
    profile_label: str
    eligible_for_equity_index: bool
    nav_summary: PeriodMetricSummary
    aum_summary: PeriodMetricSummary
    investor_summary: PeriodMetricSummary
    snapshot_date: str | None
    holding_count: int
    top5_weight_pct: float
    hhi: float


@dataclass(frozen=True)
class SharedHoldingRow:
    """One holding appearing in both funds' latest disclosed portfolios."""

    entity_id: str
    ticker: str
    name: str
    isin: str | None
    left_weight_pct: float
    right_weight_pct: float
    overlap_weight_pct: float
    diff_pts: float


@dataclass(frozen=True)
class FundComparisonReport:
    """Neutral side-by-side portfolio & return comparison of two funds."""

    window: DateWindow
    left: FundCompareSummary
    right: FundCompareSummary
    shared_count: int
    left_only_count: int
    right_only_count: int
    cosine_similarity: float | None
    weight_overlap_pct: float | None
    return_correlation: float | None
    return_spread_pts: float | None
    aligned_return_days: int
    shared_holdings: tuple[SharedHoldingRow, ...]
    top_left_only: tuple[HoldingPosition, ...]
    top_right_only: tuple[HoldingPosition, ...]
    notes: tuple[str, ...]


@dataclass(frozen=True)
class MultiFundColumn:
    """Neutral metrics column for one fund inside a 3+ fund comparison matrix."""

    fund_code: str
    fund_name: str
    profile_label: str
    own_start_date: str | None = None
    own_end_date: str | None = None
    nominal_return_pct: float | None = None
    real_return_pct: float | None = None
    max_drawdown_pct: float | None = None
    positive_day_pct: float | None = None
    daily_volatility_pct: float | None = None
    bist100_beta: float | None = None
    net_flow_try: float | None = None
    top5_weight_pct: float | None = None
    max_single_holding_code: str | None = None
    max_single_holding_pct: float | None = None
    max_single_holding_isin: str | None = None
    hhi: float | None = None
    holding_count: int = 0
    snapshot_date: str | None = None
    mgmt_fee_annual_pct: float | None = None
    spk_count: int = 0
    spk_sanction_count: int = 0
    zero_value_date: str | None = None
    divergence_count: int = 0


@dataclass(frozen=True)
class MultiFundComparisonReport:
    """Neutral side-by-side comparison matrix for 2+ funds over their overlapping window."""

    window: DateWindow
    funds: tuple[MultiFundColumn, ...]
    cpi_from_date: str | None = None
    cpi_to_date: str | None = None
    cpi_period_pct: float | None = None
    notes: tuple[str, ...] = ()


def _build_summary(inp: FundCompareInput, *, months_span: float) -> FundCompareSummary:
    weights = [pos.weight_pct for pos in inp.holdings.values() if pos.weight_pct > 0]
    top5 = sum(sorted(weights, reverse=True)[:5])
    return FundCompareSummary(
        fund_code=inp.fund_code,
        fund_name=inp.fund_name,
        fund_isin=inp.fund_isin,
        profile_label=inp.profile.label_tr,
        eligible_for_equity_index=inp.profile.benchmark_eligible,
        nav_summary=summarize_series(inp.nav_points, months_span=months_span),
        aum_summary=summarize_series(inp.aum_points, months_span=months_span),
        investor_summary=summarize_series(inp.investor_points, months_span=months_span),
        snapshot_date=inp.snapshot_date,
        holding_count=len(inp.holdings),
        top5_weight_pct=top5,
        hhi=compute_hhi(weights),
    )


def _daily_returns_map(points: list[TimePoint]) -> dict[str, float]:
    ordered = sorted(points, key=lambda p: p.effective_date)
    out: dict[str, float] = {}
    for prev, curr in zip(ordered, ordered[1:], strict=False):
        if prev.value > 0:
            out[curr.effective_date] = (curr.value / prev.value) - 1.0
    return out


def compute_cosine_similarity(
    left_weights: dict[str, float],
    right_weights: dict[str, float],
) -> float | None:
    """Compute cosine similarity in [0, 1] over non-negative portfolio weight vectors."""
    keys = sorted(set(left_weights) | set(right_weights))
    if not keys:
        return None
    vec_l = np.array([max(0.0, left_weights.get(k, 0.0)) for k in keys], dtype=float)
    vec_r = np.array([max(0.0, right_weights.get(k, 0.0)) for k in keys], dtype=float)
    norm_l = float(np.linalg.norm(vec_l))
    norm_r = float(np.linalg.norm(vec_r))
    if norm_l <= 0.0 or norm_r <= 0.0:
        return None
    sim = float(np.dot(vec_l, vec_r) / (norm_l * norm_r))
    return max(0.0, min(1.0, sim))


def compute_return_correlation(
    left_points: list[TimePoint],
    right_points: list[TimePoint],
    *,
    min_days: int = _MIN_CORR_DAYS,
) -> tuple[float | None, int]:
    """Compute Pearson correlation of aligned daily percentage NAV returns."""
    ret_l = _daily_returns_map(left_points)
    ret_r = _daily_returns_map(right_points)
    common_dates = sorted(set(ret_l) & set(ret_r))
    if len(common_dates) < min_days:
        return None, len(common_dates)

    arr_l = np.array([ret_l[d] for d in common_dates], dtype=float)
    arr_r = np.array([ret_r[d] for d in common_dates], dtype=float)
    if float(np.std(arr_l)) <= 0.0 or float(np.std(arr_r)) <= 0.0:
        return None, len(common_dates)
    corr = float(np.corrcoef(arr_l, arr_r)[0, 1])
    if not math.isfinite(corr):
        return None, len(common_dates)
    return max(-1.0, min(1.0, corr)), len(common_dates)


def _holding_match_key(pos: HoldingPosition) -> str:
    """Match across funds by valid ISIN when present, otherwise canonical entity_id."""
    if pos.isin and len(pos.isin.strip()) == 12:
        return pos.isin.strip().upper()
    return pos.entity_id


def compare_funds(
    left_input: FundCompareInput,
    right_input: FundCompareInput,
    *,
    window: DateWindow,
) -> FundComparisonReport:
    """Compare two funds' latest disclosed holdings and aligned daily NAV returns."""
    months_span = _months_between(window.start_iso, window.end_iso)
    left_sum = _build_summary(left_input, months_span=months_span)
    right_sum = _build_summary(right_input, months_span=months_span)

    left_by_key: dict[str, HoldingPosition] = {}
    for pos in left_input.holdings.values():
        key = _holding_match_key(pos)
        if key not in left_by_key or pos.weight_pct > left_by_key[key].weight_pct:
            left_by_key[key] = pos

    right_by_key: dict[str, HoldingPosition] = {}
    for pos in right_input.holdings.values():
        key = _holding_match_key(pos)
        if key not in right_by_key or pos.weight_pct > right_by_key[key].weight_pct:
            right_by_key[key] = pos

    left_weights = {k: p.weight_pct for k, p in left_by_key.items() if p.weight_pct > 0}
    right_weights = {k: p.weight_pct for k, p in right_by_key.items() if p.weight_pct > 0}

    shared_keys = sorted(set(left_by_key) & set(right_by_key))
    left_only_keys = sorted(set(left_by_key) - set(right_by_key))
    right_only_keys = sorted(set(right_by_key) - set(left_by_key))

    shared_rows: list[SharedHoldingRow] = []
    overlap_sum = 0.0
    for key in shared_keys:
        lp = left_by_key[key]
        rp = right_by_key[key]
        overlap_w = min(max(0.0, lp.weight_pct), max(0.0, rp.weight_pct))
        overlap_sum += overlap_w
        shared_rows.append(
            SharedHoldingRow(
                entity_id=lp.entity_id,
                ticker=lp.ticker,
                name=lp.name,
                isin=lp.isin or rp.isin,
                left_weight_pct=lp.weight_pct,
                right_weight_pct=rp.weight_pct,
                overlap_weight_pct=overlap_w,
                diff_pts=lp.weight_pct - rp.weight_pct,
            )
        )
    shared_rows.sort(
        key=lambda r: (-r.overlap_weight_pct, -(r.left_weight_pct + r.right_weight_pct), r.ticker)
    )

    top_left_only = tuple(
        sorted((left_by_key[k] for k in left_only_keys), key=lambda p: (-p.weight_pct, p.ticker))[
            :5
        ]
    )
    top_right_only = tuple(
        sorted((right_by_key[k] for k in right_only_keys), key=lambda p: (-p.weight_pct, p.ticker))[
            :5
        ]
    )

    has_both_snapshots = bool(left_weights) and bool(right_weights)
    cos_sim = compute_cosine_similarity(left_weights, right_weights) if has_both_snapshots else None
    overlap_pct = overlap_sum if has_both_snapshots else None

    corr, aligned_days = compute_return_correlation(
        left_input.nav_points, right_input.nav_points
    )
    spread: float | None = None
    if left_sum.nav_summary.pct_change is not None and right_sum.nav_summary.pct_change is not None:
        spread = left_sum.nav_summary.pct_change - right_sum.nav_summary.pct_change

    notes: list[str] = []
    if left_sum.profile_label != right_sum.profile_label:
        notes.append(
            t(
                "compare.note_diff_profiles",
                left_code=left_sum.fund_code,
                left_profile=left_sum.profile_label,
                right_code=right_sum.fund_code,
                right_profile=right_sum.profile_label,
            )
        )
    if (
        left_sum.snapshot_date
        and right_sum.snapshot_date
        and left_sum.snapshot_date != right_sum.snapshot_date
    ):
        notes.append(
            t(
                "compare.note_diff_snapshots",
                left_code=left_sum.fund_code,
                left_date=left_sum.snapshot_date,
                right_code=right_sum.fund_code,
                right_date=right_sum.snapshot_date,
            )
        )
    if not has_both_snapshots:
        missing = [
            s.fund_code for s, w in ((left_sum, left_weights), (right_sum, right_weights)) if not w
        ]
        notes.append(t("compare.note_missing_pdr", missing=missing))
    if corr is None:
        notes.append(
            t("compare.note_low_corr_days", days=aligned_days, min_days=_MIN_CORR_DAYS)
        )
    elif aligned_days < 20:
        notes.append(t("compare.note_short_corr_window", days=aligned_days))

    return FundComparisonReport(
        window=window,
        left=left_sum,
        right=right_sum,
        shared_count=len(shared_rows),
        left_only_count=len(left_only_keys),
        right_only_count=len(right_only_keys),
        cosine_similarity=cos_sim,
        weight_overlap_pct=overlap_pct,
        return_correlation=corr,
        return_spread_pts=spread,
        aligned_return_days=aligned_days,
        shared_holdings=tuple(shared_rows),
        top_left_only=top_left_only,
        top_right_only=top_right_only,
        notes=tuple(notes),
    )
