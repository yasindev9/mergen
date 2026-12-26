"""Pure, read-only analytical computations (zero SQLite access or writes)."""

from mergen.analysis.fund_metrics import (
    BenchmarkComparison,
    FundMetricsReport,
    FundProfile,
    NetFlowSummary,
    PeriodMetricSummary,
    TimePoint,
    compare_benchmark,
    compute_fund_metrics,
    detect_fund_profile,
    estimate_net_flow,
    summarize_series,
)
from mergen.analysis.portfolio_diff import (
    HoldingChange,
    HoldingPosition,
    PortfolioSnapshot,
    SnapshotDiff,
    compute_hhi,
    diff_all_snapshots,
    diff_snapshots,
)
from mergen.analysis.windows import DateWindow, resolve_window

__all__ = [
    "BenchmarkComparison",
    "DateWindow",
    "FundMetricsReport",
    "FundProfile",
    "HoldingChange",
    "HoldingPosition",
    "NetFlowSummary",
    "PeriodMetricSummary",
    "PortfolioSnapshot",
    "SnapshotDiff",
    "TimePoint",
    "compare_benchmark",
    "compute_fund_metrics",
    "compute_hhi",
    "detect_fund_profile",
    "diff_all_snapshots",
    "diff_snapshots",
    "estimate_net_flow",
    "resolve_window",
    "summarize_series",
]
