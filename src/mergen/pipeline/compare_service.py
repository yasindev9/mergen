"""Read-only orchestration service for `mergen compare F1 F2`."""

from __future__ import annotations

from datetime import date
from typing import Any

from mergen.analysis.compare import FundCompareInput, FundComparisonReport, compare_funds
from mergen.analysis.fund_metrics import TimePoint, detect_fund_profile
from mergen.analysis.portfolio_diff import HoldingPosition
from mergen.analysis.windows import resolve_window
from mergen.config import WorkspacePaths
from mergen.domain.errors import ConfigError, NotFoundError
from mergen.domain.models import Entity
from mergen.pipeline.analyze_service import _load_analysis_config, _resolve_target_fund
from mergen.storage import EntityRepository, ObservationRepository, open_readonly_connection


def _load_fund_bundle(
    conn: Any,
    ent_repo: EntityRepository,
    obs_repo: ObservationRepository,
    fund: Entity,
    *,
    start_iso: str,
    end_iso: str,
    as_of_iso: str,
    equity_min_pct: float,
) -> FundCompareInput:
    fund_code = fund.primary_code or fund.id[:8]
    isin_row = conn.execute(
        """
        SELECT alias_text FROM entity_aliases
        WHERE canonical_entity_id = ? AND is_active = 1
          AND LENGTH(alias_text) = 12 AND alias_text GLOB '[A-Z][A-Z]*[0-9]'
        ORDER BY created_at ASC LIMIT 1
        """,
        (fund.id,),
    ).fetchone()
    fund_isin = str(isin_row["alias_text"]) if isin_row else None

    nav_pts = [
        TimePoint(o.effective_date, o.value_num)
        for o in obs_repo.list_series(
            "entity", fund.id, "nav_price", start_date=start_iso, end_date=end_iso, as_of=as_of_iso
        )
    ]
    aum_pts = [
        TimePoint(o.effective_date, o.value_num)
        for o in obs_repo.list_series(
            "entity", fund.id, "aum", start_date=start_iso, end_date=end_iso, as_of=as_of_iso
        )
    ]
    inv_pts = [
        TimePoint(o.effective_date, o.value_num)
        for o in obs_repo.list_series(
            "entity",
            fund.id,
            "investor_count",
            start_date=start_iso,
            end_date=end_iso,
            as_of=as_of_iso,
        )
    ]

    alloc_date_row = conn.execute(
        """
        SELECT MAX(effective_date) AS max_d FROM observations
        WHERE subject_type = 'entity' AND subject_id = ? AND metric_name LIKE 'alloc_%'
          AND effective_date <= ? AND published_at <= ?
        """,
        (fund.id, end_iso, as_of_iso),
    ).fetchone()
    asset_mix: dict[str, float] = {}
    if alloc_date_row and alloc_date_row["max_d"]:
        alloc_rows = conn.execute(
            """
            SELECT metric_name, value_num FROM observations
            WHERE subject_type = 'entity' AND subject_id = ? AND metric_name LIKE 'alloc_%'
              AND effective_date = ? AND published_at <= ?
            """,
            (fund.id, str(alloc_date_row["max_d"]), as_of_iso),
        ).fetchall()
        for r in alloc_rows:
            asset_mix[str(r["metric_name"]).removeprefix("alloc_")] = float(r["value_num"])

    profile = detect_fund_profile(
        fund_name=fund.canonical_name,
        latest_asset_mix=asset_mix,
        equity_min_pct=equity_min_pct,
    )

    # Latest disclosed PDR snapshot on or before end_iso / as_of_iso.
    snap_date_row = conn.execute(
        """
        SELECT MAX(o.effective_date) AS max_d
        FROM edges ed
        JOIN observations o
          ON o.subject_type = 'edge' AND o.subject_id = ed.id
         AND o.metric_name = 'portfolio_weight_pct'
        WHERE ed.src_entity_id = ? AND ed.relation_type = 'HOLDS'
          AND o.effective_date <= ? AND o.published_at <= ?
        """,
        (fund.id, end_iso, as_of_iso),
    ).fetchone()
    snapshot_date: str | None = (
        str(snap_date_row["max_d"]) if snap_date_row and snap_date_row["max_d"] else None
    )
    holdings: dict[str, HoldingPosition] = {}
    if snapshot_date is not None:
        h_rows = conn.execute(
            """
            SELECT e.id AS eid, e.primary_code, e.canonical_name, o.value_num,
                   (SELECT a.alias_text FROM entity_aliases a
                    WHERE a.canonical_entity_id = e.id AND a.is_active = 1
                      AND LENGTH(a.alias_text) = 12 AND a.alias_text GLOB '[A-Z][A-Z]*[0-9]'
                    ORDER BY a.created_at ASC LIMIT 1) AS isin
            FROM edges ed
            JOIN entities e ON e.id = ed.dst_entity_id
            JOIN observations o
              ON o.subject_type = 'edge' AND o.subject_id = ed.id
             AND o.metric_name = 'portfolio_weight_pct'
            WHERE ed.src_entity_id = ? AND ed.relation_type = 'HOLDS'
              AND o.effective_date = ? AND o.published_at <= ?
            ORDER BY o.value_num DESC, e.primary_code ASC
            """,
            (fund.id, snapshot_date, as_of_iso),
        ).fetchall()
        for r in h_rows:
            eid = str(r["eid"])
            holdings[eid] = HoldingPosition(
                entity_id=eid,
                ticker=str(r["primary_code"] or eid[:8]),
                name=str(r["canonical_name"] or eid[:8]),
                isin=str(r["isin"]) if r["isin"] else None,
                weight_pct=float(r["value_num"]),
            )

    return FundCompareInput(
        fund_code=fund_code,
        fund_name=fund.canonical_name,
        fund_isin=fund_isin,
        profile=profile,
        nav_points=nav_pts,
        aum_points=aum_pts,
        investor_points=inv_pts,
        snapshot_date=snapshot_date,
        holdings=holdings,
    )


def _fund_span(conn: Any, fund_id: str, code: str) -> tuple[date, date]:
    row = conn.execute(
        """
        SELECT MIN(effective_date) AS min_d, MAX(effective_date) AS max_d
        FROM observations
        WHERE subject_type = 'entity' AND subject_id = ?
        """,
        (fund_id,),
    ).fetchone()
    if not row or not row["min_d"] or not row["max_d"]:
        raise NotFoundError(f"{code} için işlenmiş gözlem verisi bulunamadı.")
    return date.fromisoformat(str(row["min_d"])), date.fromisoformat(str(row["max_d"]))


def run_compare(
    paths: WorkspacePaths,
    left_query: str,
    right_query: str,
    *,
    window: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    as_of: str | None = None,
) -> FundComparisonReport:
    """Compare two synced funds read-only across their overlapping date range."""
    if not paths.db_path.exists():
        raise ConfigError(
            f"Veritabanı bulunamadı: {paths.db_path}. "
            "Önce `mergen init`, `mergen sync` ve `mergen parse` çalıştırın."
        )

    cfg = _load_analysis_config(paths.config_path)
    ro = open_readonly_connection(paths.db_path)
    try:
        ent_repo = EntityRepository(ro)
        obs_repo = ObservationRepository(ro)
        left_fund = _resolve_target_fund(ent_repo, ro, left_query)
        right_fund = _resolve_target_fund(ent_repo, ro, right_query)
        if left_fund.id == right_fund.id:
            code = left_fund.primary_code or left_query.upper()
            raise ConfigError(f"Aynı fon kendisiyle karşılaştırılamaz: {code}")

        l_code = left_fund.primary_code or left_query.strip().upper()
        r_code = right_fund.primary_code or right_query.strip().upper()
        l_min, l_max = _fund_span(ro, left_fund.id, l_code)
        r_min, r_max = _fund_span(ro, right_fund.id, r_code)

        overlap_start = max(l_min, r_min)
        overlap_end = min(l_max, r_max)
        if overlap_start > overlap_end:
            raise ConfigError(
                f"Fonların ortak tarih aralığı yok: {l_code} ({l_min}→{l_max}) vs "
                f"{r_code} ({r_min}→{r_max})."
            )

        max_pub_row = ro.execute(
            """
            SELECT MAX(mp) AS mp FROM (
                SELECT MAX(published_at) AS mp FROM events
                UNION ALL
                SELECT MAX(published_at) AS mp FROM observations
            )
            """
        ).fetchone()
        max_pub_iso = (
            str(max_pub_row["mp"])[:10]
            if max_pub_row and max_pub_row["mp"]
            else overlap_end.isoformat()
        )
        default_as_of = max(overlap_end.isoformat(), max_pub_iso)

        resolved_window = resolve_window(
            earliest_date=overlap_start,
            latest_date=overlap_end,
            window=window,
            date_from=date_from,
            date_to=date_to,
            as_of=as_of or default_as_of,
        )

        eq_min = float(cfg["equity_fund_min_weight_pct"])
        left_bundle = _load_fund_bundle(
            ro,
            ent_repo,
            obs_repo,
            left_fund,
            start_iso=resolved_window.start_iso,
            end_iso=resolved_window.end_iso,
            as_of_iso=resolved_window.as_of_iso,
            equity_min_pct=eq_min,
        )
        right_bundle = _load_fund_bundle(
            ro,
            ent_repo,
            obs_repo,
            right_fund,
            start_iso=resolved_window.start_iso,
            end_iso=resolved_window.end_iso,
            as_of_iso=resolved_window.as_of_iso,
            equity_min_pct=eq_min,
        )
        return compare_funds(left_bundle, right_bundle, window=resolved_window)
    finally:
        ro.close()
