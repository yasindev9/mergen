"""Optional `[ml]` multivariate anomaly detection (`IsolationForest` + `LocalOutlierFactor`).

Pure computation (zero SQLite access, zero network, zero advice labels).
- Runs ONLY on daily feature vectors with `>= min_days` (default 40) common trading days.
- Gracefully returns `status="skipped"` when `scikit-learn` is not installed or data is short.
- Never writes to `edges`; outputs belong strictly in `derived_metrics` with `lineage_json`.
"""

from __future__ import annotations

import importlib.metadata
from dataclasses import dataclass
from typing import Any, Literal

import numpy as np

from mergen.analysis.fund_metrics import (
    FundProfile,
    MetricStatus,
    TimePoint,
    _clean_sorted,
    _daily_returns,
)
from mergen.analysis.stats_signals import (
    StatsSignalsReport,
    compute_daily_deltas,
    compute_daily_net_flows,
    compute_daily_residuals,
)

ConsensusLevel = Literal["both_models", "single_model"]

_FEATURE_LABELS_TR: dict[str, str] = {
    "nav_return_pct": "getiri",
    "residual_pct": "artık",
    "net_flow_try": "net akış",
    "investor_delta": "yatırımcı",
}


@dataclass(frozen=True)
class DailyMlRow:
    """Feature vector for one common trading day."""

    effective_date: str
    values: dict[str, float]


@dataclass(frozen=True)
class MlAnomalyPoint:
    """Single trading day flagged by IsolationForest and/or LocalOutlierFactor."""

    effective_date: str
    consensus: ConsensusLevel
    iforest_flag: bool
    lof_flag: bool
    iforest_score: float
    lof_score: float
    mad_overlap: bool
    feature_values: dict[str, float]
    drivers: tuple[str, ...]


@dataclass(frozen=True)
class MlAnomalyReport:
    """Deterministic multivariate anomaly detection output (neutral numeric deviation)."""

    status: MetricStatus
    days_analyzed: int
    features_used: tuple[str, ...]
    min_days_required: int
    contamination: float
    random_state: int
    sklearn_version: str | None = None
    both_models_count: int = 0
    single_model_count: int = 0
    flagged_days: tuple[MlAnomalyPoint, ...] = ()
    reason: str | None = None


def _load_sklearn() -> tuple[Any, Any, Any, str] | None:
    """Lazily import optional `scikit-learn`; return None if `[ml]` extra is absent."""
    try:
        from sklearn.ensemble import IsolationForest
        from sklearn.neighbors import LocalOutlierFactor
        from sklearn.preprocessing import RobustScaler

        version = importlib.metadata.version("scikit-learn")
    except (ImportError, importlib.metadata.PackageNotFoundError):
        return None
    return IsolationForest, LocalOutlierFactor, RobustScaler, version


def _fmt_driver(feature_name: str, value: float) -> str:
    label = _FEATURE_LABELS_TR.get(feature_name, feature_name)
    if feature_name in ("nav_return_pct", "residual_pct"):
        return f"{label} {value:+.2f}%"
    if feature_name == "net_flow_try":
        abs_v = abs(value)
        sign = "+" if value > 0 else ("-" if value < 0 else "")
        if abs_v >= 1_000_000_000:
            return f"{label} {sign}{abs_v / 1_000_000_000:.2f} Mr TL"
        if abs_v >= 1_000_000:
            return f"{label} {sign}{abs_v / 1_000_000:.1f}M TL"
        return f"{label} {sign}{abs_v:,.0f} TL"
    if feature_name == "investor_delta":
        return f"{label} {value:+.0f}"
    return f"{label} {value:+.2f}"


def build_daily_feature_matrix(
    *,
    profile: FundProfile,
    nav_points: list[TimePoint],
    aum_points: list[TimePoint],
    investor_points: list[TimePoint],
    index_points: list[TimePoint] | None = None,
    lag_days: int = 1,
    beta_window_days: int = 60,
) -> tuple[list[DailyMlRow], tuple[str, ...]]:
    """Align daily fund features into clean rows suitable for multivariate anomaly models."""
    clean_nav = _clean_sorted(nav_points)
    nav_ret_map = {d: r * 100.0 for d, r in _daily_returns(clean_nav)}
    flow_map = {p.effective_date: p.value for p in compute_daily_net_flows(clean_nav, aum_points)}
    inv_map = {p.effective_date: p.value for p in compute_daily_deltas(investor_points)}

    feature_maps: list[tuple[str, dict[str, float]]] = [
        ("nav_return_pct", nav_ret_map),
        ("net_flow_try", flow_map),
        ("investor_delta", inv_map),
    ]
    if profile.benchmark_eligible and index_points:
        residuals, _ = compute_daily_residuals(
            clean_nav,
            index_points,
            lag_days=lag_days,
            beta_window_days=beta_window_days,
        )
        if residuals:
            feature_maps.append(
                ("residual_pct", {p.effective_date: p.value * 100.0 for p in residuals})
            )

    common_dates = sorted(set.intersection(*(set(m.keys()) for _, m in feature_maps)))
    names = tuple(name for name, _ in feature_maps)
    rows: list[DailyMlRow] = []
    for d in common_dates:
        vals = {name: fmap[d] for name, fmap in feature_maps}
        if all(np.isfinite(v) for v in vals.values()):
            rows.append(DailyMlRow(effective_date=d, values=vals))
    return rows, names


def detect_multivariate_anomalies(
    *,
    profile: FundProfile,
    nav_points: list[TimePoint],
    aum_points: list[TimePoint],
    investor_points: list[TimePoint],
    index_points: list[TimePoint] | None = None,
    stats_report: StatsSignalsReport | None = None,
    lag_days: int = 1,
    beta_window_days: int = 60,
    min_days: int = 40,
    contamination: float = 0.05,
    random_state: int = 42,
    max_flagged: int = 10,
) -> MlAnomalyReport:
    """Run deterministic `IsolationForest` + `LocalOutlierFactor` consensus on daily features."""
    loaded = _load_sklearn()
    if loaded is None:
        return MlAnomalyReport(
            status="skipped",
            days_analyzed=0,
            features_used=(),
            min_days_required=min_days,
            contamination=contamination,
            random_state=random_state,
            reason=(
                "Opsiyonel [ml] (scikit-learn) paketi kurulu değil; "
                "çok değişkenli anomali adımı atlandı."
            ),
        )
    iso_cls, lof_cls, scaler_cls, sk_version = loaded

    rows, feature_names = build_daily_feature_matrix(
        profile=profile,
        nav_points=nav_points,
        aum_points=aum_points,
        investor_points=investor_points,
        index_points=index_points,
        lag_days=lag_days,
        beta_window_days=beta_window_days,
    )
    n_days = len(rows)
    if n_days < min_days:
        return MlAnomalyReport(
            status="skipped",
            days_analyzed=n_days,
            features_used=feature_names,
            min_days_required=min_days,
            contamination=contamination,
            random_state=random_state,
            sklearn_version=sk_version,
            reason=(
                f"Çok değişkenli sapma analizi için en az {min_days} ortak iş günü gerekli "
                f"(mevcut: {n_days})."
            ),
        )

    raw_matrix = np.asarray(
        [[row.values[name] for name in feature_names] for row in rows],
        dtype=float,
    )
    # Guard against fully constant columns before scaling.
    scaled = np.asarray(scaler_cls().fit_transform(raw_matrix), dtype=float)
    if not np.all(np.isfinite(scaled)):
        scaled = np.nan_to_num(scaled, nan=0.0, posinf=0.0, neginf=0.0)

    iforest = iso_cls(
        n_estimators=200,
        contamination=contamination,
        random_state=random_state,
    )
    if_preds = iforest.fit_predict(scaled)
    if_scores = -np.asarray(iforest.decision_function(scaled), dtype=float)

    n_neighbors = min(20, max(5, n_days // 6))
    lof = lof_cls(n_neighbors=n_neighbors, contamination=contamination)
    lof_preds = lof.fit_predict(scaled)
    lof_scores = -np.asarray(lof.negative_outlier_factor_, dtype=float)

    mad_dates: set[str] = set()
    if stats_report is not None:
        for summary in stats_report.daily_anomalies:
            for pt in summary.flagged_points:
                mad_dates.add(pt.effective_date)

    flagged: list[MlAnomalyPoint] = []
    both_cnt = 0
    single_cnt = 0
    for idx, row in enumerate(rows):
        is_if = bool(if_preds[idx] == -1)
        is_lof = bool(lof_preds[idx] == -1)
        if not (is_if or is_lof):
            continue
        consensus: ConsensusLevel = "both_models" if (is_if and is_lof) else "single_model"
        if consensus == "both_models":
            both_cnt += 1
        else:
            single_cnt += 1

        # Highlight top 2 features furthest from the median in robust-IQR units.
        ranked_feats = sorted(
            range(len(feature_names)),
            key=lambda j: -abs(float(scaled[idx, j])),
        )[:2]
        drivers = tuple(
            _fmt_driver(feature_names[j], row.values[feature_names[j]])
            for j in ranked_feats
        )
        flagged.append(
            MlAnomalyPoint(
                effective_date=row.effective_date,
                consensus=consensus,
                iforest_flag=is_if,
                lof_flag=is_lof,
                iforest_score=round(float(if_scores[idx]), 4),
                lof_score=round(float(lof_scores[idx]), 4),
                mad_overlap=row.effective_date in mad_dates,
                feature_values={k: round(float(v), 4) for k, v in row.values.items()},
                drivers=drivers,
            )
        )

    flagged.sort(
        key=lambda p: (
            0 if p.consensus == "both_models" else 1,
            0 if p.mad_overlap else 1,
            -(p.iforest_score + (p.lof_score * 0.1)),
            p.effective_date,
        )
    )
    return MlAnomalyReport(
        status="ok",
        days_analyzed=n_days,
        features_used=feature_names,
        min_days_required=min_days,
        contamination=contamination,
        random_state=random_state,
        sklearn_version=sk_version,
        both_models_count=both_cnt,
        single_model_count=single_cnt,
        flagged_days=tuple(flagged[:max_flagged]),
    )
