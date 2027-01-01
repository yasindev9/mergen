"""Read-only orchestration service for `mergen compare` (2-fund and multi-fund matrix)."""

# Author: Yasin Durak | https://github.com/yasindev9/mergen

from __future__ import annotations

from datetime import date
from typing import Any

from mergen.analysis.compare import (
    FundCompareInput,
    FundComparisonReport,
    MultiFundColumn,
    MultiFundComparisonReport,
    compare_funds,
)
from mergen.analysis.event_chain import ChainTarget, RawEventInput, build_event_chains
from mergen.analysis.fund_metrics import TimePoint, compute_fund_metrics, detect_fund_profile
from mergen.analysis.portfolio_diff import HoldingPosition, compute_hhi
from mergen.analysis.windows import resolve_window
from mergen.config import WorkspacePaths
from mergen.domain.errors import ConfigError, NotFoundError
from mergen.domain.models import Entity
from mergen.i18n import t
from mergen.pipeline.analyze_service import (
    _NON_EQUITY_ISIN_PREFIXES,
    _REAL_ISIN_RE,
    _build_cost_context,
    _load_analysis_config,
    _resolve_target_fund,
)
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


def run_compare_many(
    paths: WorkspacePaths,
    fund_queries: list[str],
    *,
    window: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    as_of: str | None = None,
) -> MultiFundComparisonReport:
    """Compare 2+ synced funds read-only as a matrix across their intersecting date range."""
    if not paths.db_path.exists():
        raise ConfigError(t("common.db_not_found", path=paths.db_path))
    if len(fund_queries) < 2:
        raise ConfigError(t("compare.need_two_funds"))

    cfg = _load_analysis_config(paths.config_path)
    ro = open_readonly_connection(paths.db_path)
    try:
        ent_repo = EntityRepository(ro)
        obs_repo = ObservationRepository(ro)

        resolved_funds: list[tuple[Entity, str]] = []
        seen_ids: set[str] = set()
        for q in fund_queries:
            fund = _resolve_target_fund(ent_repo, ro, q)
            code = fund.primary_code or q.strip().upper()
            if fund.id in seen_ids:
                raise ConfigError(f"Aynı fon birden fazla kez karşılaştırılamaz: {code}")
            seen_ids.add(fund.id)
            resolved_funds.append((fund, code))

        spans: list[tuple[str, date, date]] = []
        for fund, code in resolved_funds:
            f_min, f_max = _fund_span(ro, fund.id, code)
            spans.append((code, f_min, f_max))

        overlap_start = max(s for _, s, _ in spans)
        overlap_end = min(e for _, _, e in spans)
        if overlap_start > overlap_end:
            span_txt = ", ".join(f"{c} ({s}→{e})" for c, s, e in spans)
            raise ConfigError(f"Fonların ortak tarih aralığı yok: {span_txt}.")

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

        notes: list[str] = []
        win_start_d = date.fromisoformat(resolved_window.start_iso)
        win_end_d = date.fromisoformat(resolved_window.end_iso)
        as_of_d = date.fromisoformat(resolved_window.as_of_iso)
        win_days = (win_end_d - win_start_d).days
        for code, f_min, f_max in spans:
            eff_max = min(f_max, as_of_d)
            if eff_max < f_min:
                continue
            own_days = max(1, (eff_max - f_min).days)
            trimmed = own_days - win_days
            if trimmed > 30 and (trimmed / own_days) > 0.30:
                notes.append(
                    t(
                        "compare.note_trimmed",
                        start=resolved_window.start_iso,
                        end=resolved_window.end_iso,
                        code=code,
                        own_start=f_min,
                        own_end=eff_max,
                    )
                )

        bist_ent = ent_repo.find_by_code("TP.MK.G.BILESIK")
        bist_pts: list[TimePoint] = []
        if bist_ent is not None:
            bist_pts = [
                TimePoint(o.effective_date, o.value_num)
                for o in obs_repo.list_series(
                    "entity",
                    bist_ent.id,
                    "index_close",
                    start_date=resolved_window.start_iso,
                    end_date=resolved_window.end_iso,
                    as_of=resolved_window.as_of_iso,
                )
            ]

        spk_rows = ro.execute(
            """
            SELECT ev.id, ev.primary_entity_id, ev.event_type, ev.effective_date,
                   ev.published_at, ev.fetched_at, ev.title, COALESCE(ev.summary, '') AS summary,
                   COALESCE(evi.source_url, '') AS source_url,
                   COALESCE(evi.raw_excerpt, '') AS raw_excerpt
            FROM events ev
            LEFT JOIN record_evidence re
              ON re.record_type = 'event' AND re.record_id = ev.id
            LEFT JOIN evidence evi ON evi.id = re.evidence_id
            WHERE ev.event_type IN ('bulletin_item', 'regulatory_decision')
              AND ev.published_at <= ?
            ORDER BY ev.published_at ASC, ev.id ASC
            """,
            (resolved_window.as_of_iso,),
        ).fetchall()
        spk_events = [
            RawEventInput(
                event_id=str(r["id"]),
                entity_id=str(r["primary_entity_id"]) if r["primary_entity_id"] else None,
                event_type=str(r["event_type"]),
                effective_date=str(r["effective_date"] or r["published_at"]),
                published_at=str(r["published_at"]),
                fetched_at=str(r["fetched_at"]),
                title=str(r["title"]),
                summary=str(r["summary"]),
                source_url=str(r["source_url"]),
                raw_excerpt=str(r["raw_excerpt"]),
            )
            for r in spk_rows
        ]

        eq_min = float(cfg["equity_fund_min_weight_pct"])
        default_lag = int(cfg["default_benchmark_lag"])
        beta_win = int(cfg["rolling_beta_window_days"])
        auto_thr = float(cfg["auto_merge_threshold"])
        rev_thr = float(cfg["review_threshold"])
        bm_series = [("TP.MK.G.BILESIK", "total_return", bist_pts)] if bist_pts else []

        columns: list[MultiFundColumn] = []
        profiles_seen: set[str] = set()
        cpi_from: str | None = None
        cpi_to: str | None = None
        cpi_pct: float | None = None

        for (fund, code), (_, f_min, f_max) in zip(resolved_funds, spans, strict=True):
            bundle = _load_fund_bundle(
                ro,
                ent_repo,
                obs_repo,
                fund,
                start_iso=resolved_window.start_iso,
                end_iso=resolved_window.end_iso,
                as_of_iso=resolved_window.as_of_iso,
                equity_min_pct=eq_min,
            )
            ordered_holdings = sorted(
                bundle.holdings.values(),
                key=lambda p: (-p.weight_pct, p.ticker),
            )
            top_h = ordered_holdings[0] if ordered_holdings else None
            weights = [p.weight_pct for p in ordered_holdings if p.weight_pct > 0]
            top5 = sum(weights[:5]) if weights else None
            hhi_val = compute_hhi(weights) if weights else None

            alloc_mix = (
                {"hs": bundle.profile.equity_weight_pct}
                if bundle.profile.equity_weight_pct is not None
                else {}
            )
            metrics = compute_fund_metrics(
                fund_name=fund.canonical_name,
                nav_points=bundle.nav_points,
                aum_points=bundle.aum_points,
                investor_points=bundle.investor_points,
                latest_asset_mix=alloc_mix,
                benchmark_series=bm_series,
                default_lag=default_lag,
                equity_min_pct=eq_min,
                beta_window_days=beta_win,
                max_single_holding=(top_h.ticker, top_h.weight_pct) if top_h else None,
            )
            profiles_seen.add(bundle.profile.label_tr)

            cost_start = (
                min(p.effective_date for p in bundle.nav_points)
                if bundle.nav_points
                else resolved_window.start_iso
            )
            cost_end = (
                max(p.effective_date for p in bundle.nav_points)
                if bundle.nav_points
                else resolved_window.end_iso
            )
            cost_ctx = _build_cost_context(
                ro,
                fund_id=fund.id,
                fund_name=fund.canonical_name,
                profile_key=bundle.profile.profile_key,
                nav_pct_change=metrics.nav.pct_change,
                window_start=cost_start,
                window_end=cost_end,
                as_of_iso=resolved_window.as_of_iso,
            )
            if cpi_pct is None and cost_ctx.cpi_period_pct is not None:
                cpi_from = cost_ctx.cpi_from_date
                cpi_to = cost_ctx.cpi_to_date
                cpi_pct = cost_ctx.cpi_period_pct

            equity_targets: list[ChainTarget] = []
            for p in ordered_holdings:
                isin_up = p.isin.strip().upper() if p.isin else ""
                is_non_eq = (
                    not isin_up
                    or not _REAL_ISIN_RE.match(isin_up)
                    or isin_up.startswith(_NON_EQUITY_ISIN_PREFIXES)
                    or p.ticker.strip().upper().startswith("3AYAKADARVD")
                )
                if not is_non_eq:
                    equity_targets.append(
                        ChainTarget(
                            entity_id=p.entity_id,
                            ticker=p.ticker,
                            name=p.name,
                            isin=p.isin,
                        )
                    )
            fund_target = ChainTarget(
                entity_id=fund.id,
                ticker=code,
                name=fund.canonical_name,
                isin=bundle.fund_isin,
                is_fund=True,
            )
            chains, _ = build_event_chains(
                fund_target=fund_target,
                companies=equity_targets,
                snapshot_diffs=[],
                latest_holdings={p.entity_id: p.weight_pct for p in ordered_holdings},
                disclosures=[],
                spk_events=spk_events,
                holding_history={},
                window_start=resolved_window.start_iso,
                window_end=resolved_window.end_iso,
                as_of=resolved_window.as_of_iso,
                auto_threshold=auto_thr,
                review_threshold=rev_thr,
            )
            spk_count = sum(ch.spk_matched_count for ch in chains)
            spk_sanction_count = sum(
                1
                for ch in chains
                for n in ch.nodes
                if n.node_type == "spk_matched" and n.is_sanction
            )
            bist_bm = next(
                (bm for bm in metrics.benchmarks if bm.index_code == "TP.MK.G.BILESIK"),
                None,
            )
            sprof = metrics.structural_profile
            columns.append(
                MultiFundColumn(
                    fund_code=code,
                    fund_name=fund.canonical_name,
                    profile_label=bundle.profile.label_tr,
                    own_start_date=f_min.isoformat(),
                    own_end_date=f_max.isoformat(),
                    nominal_return_pct=metrics.nav.pct_change,
                    real_return_pct=cost_ctx.real_return_pct,
                    max_drawdown_pct=metrics.nav.max_drawdown_pct,
                    positive_day_pct=sprof.positive_day_pct if sprof else None,
                    daily_volatility_pct=sprof.daily_volatility_pct if sprof else None,
                    bist100_beta=(
                        bist_bm.rolling_beta if (bist_bm and bist_bm.status == "ok") else None
                    ),
                    net_flow_try=(
                        metrics.net_flow.total_flow_try
                        if metrics.net_flow.status == "ok"
                        else None
                    ),
                    top5_weight_pct=top5,
                    max_single_holding_code=top_h.ticker if top_h else None,
                    max_single_holding_pct=top_h.weight_pct if top_h else None,
                    max_single_holding_isin=top_h.isin if top_h else None,
                    hhi=hhi_val,
                    holding_count=len(ordered_holdings),
                    snapshot_date=bundle.snapshot_date,
                    mgmt_fee_annual_pct=cost_ctx.mgmt_fee_annual_pct,
                    spk_count=spk_count,
                    spk_sanction_count=spk_sanction_count,
                    zero_value_date=metrics.nav.zero_value_date,
                    divergence_count=sprof.divergence_count if sprof else 0,
                )
            )

        if len(profiles_seen) > 1:
            notes.append(t("compare.note_mixed_profiles"))

        return MultiFundComparisonReport(
            window=resolved_window,
            funds=tuple(columns),
            cpi_from_date=cpi_from,
            cpi_to_date=cpi_to,
            cpi_period_pct=cpi_pct,
            notes=tuple(notes),
        )
    finally:
        ro.close()
