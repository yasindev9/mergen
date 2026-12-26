"""Analyze orchestration: gathers DB facts read-only, runs pure analysis, saves metrics."""

from __future__ import annotations

import json
import time
import tomllib
from dataclasses import asdict, dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

from mergen.analysis import (
    ChainTarget,
    CitationSource,
    DateWindow,
    EntityEventChain,
    FundMetricsReport,
    HoldingPosition,
    PortfolioSnapshot,
    RawEventInput,
    SnapshotDiff,
    TimePoint,
    build_event_chains,
    compute_fund_metrics,
    diff_all_snapshots,
    resolve_window,
)
from mergen.config import WorkspacePaths
from mergen.domain.errors import ConfigError
from mergen.domain.ids import deterministic_id
from mergen.domain.models import DerivedMetric, Entity, RunStatus, SyncRun, utc_now_iso
from mergen.storage import (
    DerivedMetricsRepository,
    EntityRepository,
    ObservationRepository,
    SyncStateRepository,
    open_readonly_connection,
    open_write_connection,
)

# Turkish equity ISINs start with TRE/TRA; exclude debt/sukuk (TRD) and RE certificates (TRN).
_NON_EQUITY_ISIN_PREFIXES = ("TRD", "TRN")


@dataclass(frozen=True)
class AdapterHealthInfo:
    adapter_id: str
    health_status: str
    last_record_date: str | None
    last_error_code: str | None
    last_error_message: str | None


@dataclass(frozen=True)
class AnalyzeReport:
    """Complete read-only bundle consumed by Rich, Markdown, and JSON renderers."""

    fund_code: str
    fund_name: str
    fund_isin: str | None
    fund_entity_id: str
    window: DateWindow
    adapter_health: tuple[AdapterHealthInfo, ...]
    metrics: FundMetricsReport
    overall_diff: SnapshotDiff | None
    monthly_diffs: tuple[SnapshotDiff, ...]
    event_chains: tuple[EntityEventChain, ...]
    sources: dict[str, CitationSource] = field(default_factory=dict)
    warnings: tuple[str, ...] = ()
    metrics_saved: int = 0


def _load_analysis_config(config_path: Path) -> dict[str, float]:
    defaults = {
        "default_benchmark_lag": 1.0,
        "equity_fund_min_weight_pct": 40.0,
        "rolling_beta_window_days": 60.0,
        "auto_merge_threshold": 88.0,
        "review_threshold": 78.0,
    }
    if not config_path.exists():
        return defaults
    try:
        parsed = tomllib.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return defaults
    a_cfg = parsed.get("analysis") or {}
    if isinstance(a_cfg, dict):
        if "default_benchmark_lag" in a_cfg:
            defaults["default_benchmark_lag"] = float(a_cfg["default_benchmark_lag"])
        if "equity_fund_min_weight_pct" in a_cfg:
            defaults["equity_fund_min_weight_pct"] = float(a_cfg["equity_fund_min_weight_pct"])
        if "rolling_beta_window_days" in a_cfg:
            defaults["rolling_beta_window_days"] = float(a_cfg["rolling_beta_window_days"])
    return defaults


def _resolve_target_fund(ent_repo: EntityRepository, conn: Any, query: str) -> Entity:
    cleaned = query.strip()
    by_code = ent_repo.find_by_code(cleaned)
    if by_code and by_code.entity_type == "fund":
        return by_code

    row = conn.execute(
        """
        SELECT * FROM entities
        WHERE entity_type = 'fund'
          AND (UPPER(primary_code) = ? OR UPPER(canonical_name) LIKE ?)
        ORDER BY id ASC
        LIMIT 1
        """,
        (cleaned.upper(), f"%{cleaned.upper()}%"),
    ).fetchone()
    if row:
        return Entity(**dict(row))
    raise ConfigError(
        f"Fon bulunamadı: {query!r}. Hazır fonları görmek için `mergen funds` çalıştırın."
    )


def _persist_derived_metrics(
    paths: WorkspacePaths,
    report: AnalyzeReport,
) -> int:
    conn = open_write_connection(paths.db_path)
    try:
        repo = DerivedMetricsRepository(conn)
        state_repo = SyncStateRepository(conn)
        now = utc_now_iso()
        run_id = deterministic_id(
            "run",
            "analyze",
            time.time_ns(),
            report.fund_code,
            report.window.start_iso,
            report.window.end_iso,
        )
        state_repo.start_run(
            SyncRun(
                run_id=run_id,
                command="analyze",
                started_at=now,
                status="running",
                params_json=json.dumps(
                    {
                        "fund": report.fund_code,
                        "window": report.window.label,
                        "start": report.window.start_iso,
                        "end": report.window.end_iso,
                        "as_of": report.window.as_of_iso,
                    },
                    ensure_ascii=False,
                ),
            )
        )

        params_json = json.dumps(
            {"window": report.window.label, "lag": 1},
            ensure_ascii=False,
            sort_keys=True,
        )
        lineage_json = json.dumps(
            {
                "nav_points": len(report.metrics.nav.sparkline_values),
                "monthly_diffs": len(report.monthly_diffs),
                "source_refs": sorted(report.sources.keys())[:30],
            },
            ensure_ascii=False,
            sort_keys=True,
        )

        items: list[tuple[str, str, float | None, str | None, str | None, str]] = [
            ("nav_return_pct", "ok", report.metrics.nav.pct_change, None, None, "period_return"),
            ("aum_return_pct", "ok", report.metrics.aum.pct_change, None, None, "period_return"),
            (
                "investor_growth_pct",
                "ok",
                report.metrics.investors.pct_change,
                None,
                None,
                "period_return",
            ),
            (
                "estimated_net_flow_try",
                report.metrics.net_flow.status,
                report.metrics.net_flow.total_flow_try,
                report.metrics.net_flow.reason,
                None,
                "aum_delta_minus_price_effect",
            ),
        ]
        for bm in report.metrics.benchmarks:
            suffix = "total_return" if bm.price_adjustment == "total_return" else "raw"
            items.append(
                (
                    f"benchmark_corr_lag1_{suffix}",
                    bm.status,
                    bm.corr_lag1,
                    bm.reason,
                    bm.suggested_alt,
                    f"pearson_lag{bm.lag_days}",
                )
            )
            items.append(
                (
                    f"benchmark_beta_lag1_{suffix}",
                    bm.status,
                    bm.rolling_beta,
                    bm.reason,
                    bm.suggested_alt,
                    f"rolling_beta_{bm.beta_window_days}d_lag{bm.lag_days}",
                )
            )
        if report.overall_diff is not None:
            items.append(
                (
                    "portfolio_hhi_curr",
                    "ok",
                    report.overall_diff.hhi_curr,
                    None,
                    None,
                    "hhi_normalized",
                )
            )
            items.append(
                (
                    "portfolio_top5_pct",
                    "ok",
                    report.overall_diff.top5_weight_pct,
                    None,
                    None,
                    "top5_sum_pct",
                )
            )

        conn.execute("BEGIN IMMEDIATE;")
        saved = 0
        for name, status, value_num, reason, suggested_alt, method in items:
            metric_id = deterministic_id(
                "met",
                report.fund_entity_id,
                name,
                method,
                report.window.start_iso,
                report.window.end_iso,
                report.window.as_of_iso,
            )
            metric = DerivedMetric(
                id=metric_id,
                entity_id=report.fund_entity_id,
                metric_name=name,
                status=status,  # type: ignore[arg-type]
                value_num=value_num,
                value_json=None,
                reason=reason,
                suggested_alt=suggested_alt,
                method=method,
                window_start=report.window.start_iso,
                window_end=report.window.end_iso,
                as_of=report.window.as_of_iso,
                params_json=params_json,
                lineage_json=lineage_json,
                computed_at=now,
                sync_run_id=run_id,
            )
            repo.upsert(metric)
            saved += 1
        conn.execute("COMMIT;")

        final_status: RunStatus = "ok"
        state_repo.finish_run(
            run_id,
            status=final_status,
            finished_at=utc_now_iso(),
            summary_json=json.dumps({"metrics_saved": saved}, ensure_ascii=False),
        )
        return saved
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK;")
        raise
    finally:
        conn.close()


def run_analyze(
    paths: WorkspacePaths,
    query: str,
    *,
    window: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    as_of: str | None = None,
    save_metrics: bool = True,
) -> AnalyzeReport:
    """Gather data read-only, compute pure analytics + event chains, optionally save metrics."""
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
        fund = _resolve_target_fund(ent_repo, ro, query)
        fund_code = fund.primary_code or query.strip().upper()

        isin_row = ro.execute(
            """
            SELECT alias_text FROM entity_aliases
            WHERE canonical_entity_id = ? AND is_active = 1 AND alias_text LIKE 'TR%'
            ORDER BY created_at ASC LIMIT 1
            """,
            (fund.id,),
        ).fetchone()
        fund_isin = str(isin_row["alias_text"]) if isin_row else None

        span_row = ro.execute(
            """
            SELECT MIN(effective_date) AS min_d, MAX(effective_date) AS max_d
            FROM observations
            WHERE subject_type = 'entity' AND subject_id = ?
            """,
            (fund.id,),
        ).fetchone()
        if not span_row or not span_row["min_d"] or not span_row["max_d"]:
            raise ConfigError(f"{fund_code} için işlenmiş gözlem verisi bulunamadı.")

        max_obs_date = str(span_row["max_d"])
        max_pub_row = ro.execute(
            """
            SELECT MAX(mp) AS mp FROM (
                SELECT MAX(published_at) AS mp FROM events
                UNION ALL
                SELECT MAX(published_at) AS mp FROM observations
            )
            """
        ).fetchone()
        max_pub_date = (
            str(max_pub_row["mp"])[:10] if max_pub_row and max_pub_row["mp"] else max_obs_date
        )
        default_as_of = max(max_obs_date, max_pub_date)

        resolved_window = resolve_window(
            earliest_date=date.fromisoformat(str(span_row["min_d"])),
            latest_date=date.fromisoformat(max_obs_date),
            window=window,
            date_from=date_from,
            date_to=date_to,
            as_of=as_of or default_as_of,
        )

        # Adapter health & warnings
        health_rows = ro.execute(
            """
            SELECT adapter_id, health_status, last_record_date, last_error_code, last_error_message
            FROM sync_state
            ORDER BY adapter_id ASC
            """
        ).fetchall()
        adapter_health = tuple(
            AdapterHealthInfo(
                adapter_id=str(r["adapter_id"]),
                health_status=str(r["health_status"]),
                last_record_date=str(r["last_record_date"]) if r["last_record_date"] else None,
                last_error_code=str(r["last_error_code"]) if r["last_error_code"] else None,
                last_error_message=(
                    str(r["last_error_message"]) if r["last_error_message"] else None
                ),
            )
            for r in health_rows
        )
        warnings: list[str] = []
        for h in adapter_health:
            if h.last_error_code == "unresolved_isin" and h.last_error_message:
                warnings.append(f"{h.adapter_id}: {h.last_error_message}")
            elif h.health_status == "degraded":
                warnings.append(
                    f"{h.adapter_id}: degraded ({h.last_error_code or '-'} "
                    f"{h.last_error_message or ''})".strip()
                )

        # Fund TEFAS time series
        nav_pts = [
            TimePoint(o.effective_date, o.value_num)
            for o in obs_repo.list_series(
                "entity",
                fund.id,
                "nav_price",
                start_date=resolved_window.start_iso,
                end_date=resolved_window.end_iso,
                as_of=resolved_window.as_of_iso,
            )
        ]
        aum_pts = [
            TimePoint(o.effective_date, o.value_num)
            for o in obs_repo.list_series(
                "entity",
                fund.id,
                "aum",
                start_date=resolved_window.start_iso,
                end_date=resolved_window.end_iso,
                as_of=resolved_window.as_of_iso,
            )
        ]
        inv_pts = [
            TimePoint(o.effective_date, o.value_num)
            for o in obs_repo.list_series(
                "entity",
                fund.id,
                "investor_count",
                start_date=resolved_window.start_iso,
                end_date=resolved_window.end_iso,
                as_of=resolved_window.as_of_iso,
            )
        ]

        # Latest asset allocation as of window end / as_of
        alloc_date_row = ro.execute(
            """
            SELECT MAX(effective_date) AS max_d FROM observations
            WHERE subject_type = 'entity' AND subject_id = ? AND metric_name LIKE 'alloc_%'
              AND effective_date <= ? AND published_at <= ?
            """,
            (fund.id, resolved_window.end_iso, resolved_window.as_of_iso),
        ).fetchone()
        asset_mix: dict[str, float] = {}
        if alloc_date_row and alloc_date_row["max_d"]:
            alloc_rows = ro.execute(
                """
                SELECT metric_name, value_num FROM observations
                WHERE subject_type = 'entity' AND subject_id = ? AND metric_name LIKE 'alloc_%'
                  AND effective_date = ? AND published_at <= ?
                """,
                (fund.id, str(alloc_date_row["max_d"]), resolved_window.as_of_iso),
            ).fetchall()
            for r in alloc_rows:
                asset_mix[str(r["metric_name"]).removeprefix("alloc_")] = float(r["value_num"])

        # EVDS3 benchmark series (Total Return primary, Price reference)
        benchmark_series: list[tuple[str, str, list[TimePoint]]] = []
        for idx_code, adjustment in (
            ("TP.MK.G.BILESIK", "total_return"),
            ("TP.MK.F.BILESIK", "raw"),
        ):
            idx_ent = ent_repo.find_by_code(idx_code)
            if idx_ent is None:
                continue
            pts = [
                TimePoint(o.effective_date, o.value_num)
                for o in obs_repo.list_series(
                    "entity",
                    idx_ent.id,
                    "index_close",
                    start_date=resolved_window.start_iso,
                    end_date=resolved_window.end_iso,
                    as_of=resolved_window.as_of_iso,
                )
            ]
            benchmark_series.append((idx_code, adjustment, pts))

        metrics = compute_fund_metrics(
            fund_name=fund.canonical_name,
            nav_points=nav_pts,
            aum_points=aum_pts,
            investor_points=inv_pts,
            latest_asset_mix=asset_mix,
            benchmark_series=benchmark_series,
            default_lag=int(cfg["default_benchmark_lag"]),
            equity_min_pct=float(cfg["equity_fund_min_weight_pct"]),
            beta_window_days=int(cfg["rolling_beta_window_days"]),
        )

        # Monthly PDR snapshots up to window end & as_of (include 1 snapshot just before start)
        snap_rows = ro.execute(
            """
            SELECT o.effective_date, o.published_at,
                   e.id AS eid, e.primary_code, e.canonical_name, o.value_num,
                   (SELECT a.alias_text FROM entity_aliases a
                    WHERE a.canonical_entity_id = e.id AND a.is_active = 1
                      AND a.alias_text LIKE 'TR%'
                    ORDER BY a.created_at ASC LIMIT 1) AS isin
            FROM edges ed
            JOIN entities e ON e.id = ed.dst_entity_id
            JOIN observations o
              ON o.subject_type = 'edge' AND o.subject_id = ed.id
             AND o.metric_name = 'portfolio_weight_pct'
            WHERE ed.src_entity_id = ? AND ed.relation_type = 'HOLDS'
              AND o.effective_date <= ? AND o.published_at <= ?
            ORDER BY o.effective_date ASC, e.primary_code ASC
            """,
            (fund.id, resolved_window.end_iso, resolved_window.as_of_iso),
        ).fetchall()

        by_date: dict[str, dict[str, HoldingPosition]] = {}
        pub_by_date: dict[str, str] = {}
        company_meta: dict[str, ChainTarget] = {}
        for r in snap_rows:
            d = str(r["effective_date"])
            pub_by_date[d] = str(r["published_at"])
            eid = str(r["eid"])
            ticker = str(r["primary_code"] or eid[:8])
            name = str(r["canonical_name"] or ticker)
            isin = str(r["isin"]) if r["isin"] else None
            by_date.setdefault(d, {})[eid] = HoldingPosition(
                entity_id=eid,
                ticker=ticker,
                name=name,
                isin=isin,
                weight_pct=float(r["value_num"]),
            )
            is_non_equity = bool(isin and isin.startswith(_NON_EQUITY_ISIN_PREFIXES))
            if not is_non_equity and eid not in company_meta:
                company_meta[eid] = ChainTarget(
                    entity_id=eid,
                    ticker=ticker,
                    name=name,
                    isin=isin,
                )

        all_snap_dates = sorted(by_date.keys())
        prior_dates = [d for d in all_snap_dates if d < resolved_window.start_iso]
        window_snap_dates = [d for d in all_snap_dates if d >= resolved_window.start_iso]
        selected_snap_dates = (
            ([prior_dates[-1]] if prior_dates else []) + window_snap_dates
        )
        snapshots = [
            PortfolioSnapshot(d, pub_by_date[d], by_date[d]) for d in selected_snap_dates
        ]
        overall_diff, monthly_diffs = diff_all_snapshots(snapshots)
        latest_holdings: dict[str, float] = (
            {eid: pos.weight_pct for eid, pos in snapshots[-1].holdings.items()}
            if snapshots
            else {}
        )

        # Load KAP ODA disclosures and SPK bulletin items with provenance
        oda_rows = ro.execute(
            """
            SELECT ev.id, ev.primary_entity_id, ev.event_type, ev.effective_date,
                   ev.published_at, ev.fetched_at, ev.title, COALESCE(ev.summary, '') AS summary,
                   COALESCE(evi.source_url, '') AS source_url,
                   COALESCE(evi.raw_excerpt, '') AS raw_excerpt
            FROM events ev
            LEFT JOIN record_evidence re
              ON re.record_type = 'event' AND re.record_id = ev.id
            LEFT JOIN evidence evi ON evi.id = re.evidence_id
            WHERE ev.event_type = 'disclosure'
              AND ev.published_at <= ?
            ORDER BY ev.published_at ASC, ev.id ASC
            """,
            (resolved_window.as_of_iso,),
        ).fetchall()
        disclosures = [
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
            for r in oda_rows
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

        fund_target = ChainTarget(
            entity_id=fund.id,
            ticker=fund_code,
            name=fund.canonical_name,
            isin=fund_isin,
            is_fund=True,
        )
        chains, sources = build_event_chains(
            fund_target=fund_target,
            companies=list(company_meta.values()),
            snapshot_diffs=monthly_diffs,
            latest_holdings=latest_holdings,
            disclosures=disclosures,
            spk_events=spk_events,
            window_start=resolved_window.start_iso,
            window_end=resolved_window.end_iso,
            as_of=resolved_window.as_of_iso,
            auto_threshold=float(cfg["auto_merge_threshold"]),
            review_threshold=float(cfg["review_threshold"]),
        )
    finally:
        ro.close()

    report = AnalyzeReport(
        fund_code=fund_code,
        fund_name=fund.canonical_name,
        fund_isin=fund_isin,
        fund_entity_id=fund.id,
        window=resolved_window,
        adapter_health=adapter_health,
        metrics=metrics,
        overall_diff=overall_diff,
        monthly_diffs=tuple(monthly_diffs),
        event_chains=tuple(chains),
        sources=sources,
        warnings=tuple(warnings),
        metrics_saved=0,
    )
    if save_metrics:
        saved = _persist_derived_metrics(paths, report)
        report = AnalyzeReport(**{**report.__dict__, "metrics_saved": saved})
    return report


def report_to_dict(report: AnalyzeReport) -> dict[str, Any]:
    """Serialize `AnalyzeReport` into a JSON-safe dictionary."""
    return asdict(report)
