"""Pure month-by-month PDR portfolio diff, turnover, top-5 share, and HHI computation."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

DiffStatus = Literal["entered", "exited", "increased", "decreased", "unchanged"]


@dataclass(frozen=True)
class HoldingPosition:
    """Single holding inside a dated monthly PDR snapshot."""

    entity_id: str
    ticker: str
    name: str
    isin: str | None
    weight_pct: float
    value_try: float | None = None


@dataclass(frozen=True)
class PortfolioSnapshot:
    """Point-in-time snapshot of a fund's disclosed holdings."""

    snapshot_date: str
    published_at: str
    holdings: dict[str, HoldingPosition] = field(default_factory=dict)


@dataclass(frozen=True)
class HoldingChange:
    """Weight transition for one holding between two PDR snapshots."""

    entity_id: str
    ticker: str
    name: str
    isin: str | None
    status: DiffStatus
    prev_weight_pct: float | None
    curr_weight_pct: float | None
    delta_pts: float


@dataclass(frozen=True)
class SnapshotDiff:
    """Structured difference between two ordered PDR snapshots."""

    from_date: str
    to_date: str
    changes: tuple[HoldingChange, ...]
    entered: tuple[HoldingChange, ...]
    exited: tuple[HoldingChange, ...]
    increased: tuple[HoldingChange, ...]
    decreased: tuple[HoldingChange, ...]
    top5_weight_pct: float
    hhi_prev: float
    hhi_curr: float
    turnover_pct: float


def compute_hhi(weights_pct: list[float]) -> float:
    """Herfindahl-Hirschman Index normalized to [0, 1] from percentage weights."""
    return sum((w / 100.0) ** 2 for w in weights_pct if w > 0)


def diff_snapshots(
    prev: PortfolioSnapshot,
    curr: PortfolioSnapshot,
    *,
    eps: float = 0.01,
) -> SnapshotDiff:
    """Compare two PDR snapshots and classify entered/exited/increased/decreased positions."""
    all_keys = sorted(set(prev.holdings) | set(curr.holdings))
    changes: list[HoldingChange] = []
    turnover_sum = 0.0

    for key in all_keys:
        p_pos = prev.holdings.get(key)
        c_pos = curr.holdings.get(key)
        w_prev = p_pos.weight_pct if p_pos else None
        w_curr = c_pos.weight_pct if c_pos else None
        meta = c_pos or p_pos
        assert meta is not None

        if w_prev is None and w_curr is not None:
            status: DiffStatus = "entered"
            delta = w_curr
        elif w_prev is not None and w_curr is None:
            status = "exited"
            delta = -w_prev
        else:
            assert w_prev is not None and w_curr is not None
            delta = w_curr - w_prev
            if delta > eps:
                status = "increased"
            elif delta < -eps:
                status = "decreased"
            else:
                status = "unchanged"

        turnover_sum += abs((w_curr or 0.0) - (w_prev or 0.0))
        changes.append(
            HoldingChange(
                entity_id=meta.entity_id,
                ticker=meta.ticker,
                name=meta.name,
                isin=meta.isin,
                status=status,
                prev_weight_pct=w_prev,
                curr_weight_pct=w_curr,
                delta_pts=delta,
            )
        )

    changes.sort(key=lambda c: -abs(c.delta_pts))
    entered = tuple(c for c in changes if c.status == "entered")
    exited = tuple(c for c in changes if c.status == "exited")
    increased = tuple(c for c in changes if c.status == "increased")
    decreased = tuple(c for c in changes if c.status == "decreased")

    prev_weights = [h.weight_pct for h in prev.holdings.values()]
    curr_weights = [h.weight_pct for h in curr.holdings.values()]
    top5 = sum(sorted(curr_weights, reverse=True)[:5])

    return SnapshotDiff(
        from_date=prev.snapshot_date,
        to_date=curr.snapshot_date,
        changes=tuple(changes),
        entered=entered,
        exited=exited,
        increased=increased,
        decreased=decreased,
        top5_weight_pct=top5,
        hhi_prev=compute_hhi(prev_weights),
        hhi_curr=compute_hhi(curr_weights),
        turnover_pct=0.5 * turnover_sum,
    )


def diff_all_snapshots(
    snapshots: list[PortfolioSnapshot],
    *,
    eps: float = 0.01,
) -> tuple[SnapshotDiff | None, list[SnapshotDiff]]:
    """Return `(overall_first_to_last_diff, consecutive_monthly_diffs)`."""
    ordered = sorted(snapshots, key=lambda s: s.snapshot_date)
    if len(ordered) < 2:
        return None, []
    overall = diff_snapshots(ordered[0], ordered[-1], eps=eps)
    steps = [
        diff_snapshots(prev, curr, eps=eps)
        for prev, curr in zip(ordered, ordered[1:], strict=False)
    ]
    return overall, steps
