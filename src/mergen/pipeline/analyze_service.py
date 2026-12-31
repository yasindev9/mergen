"""Analyze orchestration: gathers DB facts read-only, runs pure analysis, saves metrics."""

# Author: Yasin Durak | https://github.com/yasindev9/mergen

from __future__ import annotations

import json
import re
import time
import tomllib
from dataclasses import asdict, dataclass, field, replace
from datetime import date
from pathlib import Path
from typing import Any

from mergen.analysis import (
    ChainTarget,
    CitationSource,
    DateWindow,
    EntityEventChain,
    EntityLabel,
    EventWindowRequest,
    FundMetricsReport,
    GraphEdgeInput,
    GraphSignalsReport,
    HoldingPosition,
    MlAnomalyReport,
    PortfolioSnapshot,
    RawEventInput,
    SnapshotDiff,
    StatsSignalsReport,
    TimePoint,
    build_event_chains,
    compute_fund_metrics,
    compute_graph_signals,
    compute_stats_signals,
    detect_multivariate_anomalies,
    diff_all_snapshots,
    resolve_window,
)
from mergen.analysis.cost_tax import (
    FundCostContext,
    compute_cpi_period_return,
    compute_real_return_pct,
    resolve_stopaj_reference,
)
from mergen.config import WorkspacePaths
from mergen.domain.errors import ConfigError, NotFoundError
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

# Turkish equity ISINs start with TRE/TRA; exclude debt/sukuk (TRD/TRS), gov/fin bonds
# (TRT/TRF/TRB), RE certificates (TRN), and investment funds (TRY).
_NON_EQUITY_ISIN_PREFIXES = ("TRT", "TRF", "TRB", "TRD", "TRN", "TRS", "TRY")
_REAL_ISIN_RE = re.compile(r"^[A-Z]{2}[A-Z0-9]{9}[0-9O]$")


@dataclass(frozen=True)
class AdapterHealthInfo:
    adapter_id: str
    health_status: str
    last_record_date: str | None
    last_error_code: str | None
    last_error_message: str | None


@dataclass(frozen=True)
class FundReadiness:
    """Read-only coverage check used by interactive CLI prompts before `analyze`."""

    fund_code: str
    has_processed_data: bool
    pending_raw_count: int
    pdr_count: int
    equity_holdings_count: int
    held_oda_count: int


def inspect_fund_readiness(paths: WorkspacePaths, query: str) -> FundReadiness:
    """Inspect whether a fund has parsed series, pending raws, and KAP ÖDA disclosures."""
    code = query.strip().upper()
    if not paths.db_path.exists():
        return FundReadiness(
            fund_code=code,
            has_processed_data=False,
            pending_raw_count=0,
            pdr_count=0,
            equity_holdings_count=0,
            held_oda_count=0,
        )

    ro = open_readonly_connection(paths.db_path)
    try:
        fund_row = ro.execute(
            """
            SELECT id, primary_code FROM entities
            WHERE entity_type = 'fund'
              AND (UPPER(primary_code) = ? OR UPPER(canonical_name) LIKE ?)
            ORDER BY id ASC LIMIT 1
            """,
            (code, f"%{code}%"),
        ).fetchone()

        pending_cnt = int(
            ro.execute(
                """
                SELECT COUNT(*) FROM raw_records
                WHERE parse_status = 'pending'
                  AND (
                    source_record_id = ?
                    OR source_record_id LIKE ?
                    OR source_record_id LIKE ?
                    OR source_record_id LIKE ?
                  )
                """,
                (f"profile:{code}", f"general:{code}:%", f"alloc:{code}:%", f"pdr:{code}:%"),
            ).fetchone()[0]
        )

        if fund_row is None:
            return FundReadiness(
                fund_code=code,
                has_processed_data=False,
                pending_raw_count=pending_cnt,
                pdr_count=0,
                equity_holdings_count=0,
                held_oda_count=0,
            )

        fund_id = str(fund_row["id"])
        actual_code = str(fund_row["primary_code"] or code)
        obs_cnt = int(
            ro.execute(
                "SELECT COUNT(*) FROM observations "
                "WHERE subject_type = 'entity' AND subject_id = ?",
                (fund_id,),
            ).fetchone()[0]
        )
        pdr_cnt = int(
            ro.execute(
                "SELECT COUNT(*) FROM events "
                "WHERE primary_entity_id = ? AND event_type = 'portfolio_report'",
                (fund_id,),
            ).fetchone()[0]
        )
        eq_rows = ro.execute(
            """
            SELECT DISTINCT e.id,
                   (SELECT a.alias_text FROM entity_aliases a
                    WHERE a.canonical_entity_id = e.id AND a.is_active = 1
                      AND LENGTH(a.alias_text) = 12
                      AND a.alias_text GLOB '[A-Z][A-Z]*[0-9]'
                    ORDER BY a.created_at ASC LIMIT 1) AS isin
            FROM edges ed
            JOIN entities e ON e.id = ed.dst_entity_id
            WHERE ed.src_entity_id = ? AND ed.relation_type = 'HOLDS'
            """,
            (fund_id,),
        ).fetchall()
        eq_ids = [
            str(r["id"])
            for r in eq_rows
            if not (r["isin"] and str(r["isin"]).startswith(_NON_EQUITY_ISIN_PREFIXES))
        ]
        oda_cnt = 0
        if eq_ids:
            ph = ",".join("?" for _ in eq_ids)
            oda_cnt = int(
                ro.execute(
                    f"SELECT COUNT(*) FROM events "
                    f"WHERE event_type = 'disclosure' AND primary_entity_id IN ({ph})",
                    eq_ids,
                ).fetchone()[0]
            )

        return FundReadiness(
            fund_code=actual_code,
            has_processed_data=obs_cnt > 0,
            pending_raw_count=pending_cnt,
            pdr_count=pdr_cnt,
            equity_holdings_count=len(eq_ids),
            held_oda_count=oda_cnt,
        )
    finally:
        ro.close()


@dataclass(frozen=True)
class HoldingSnapshotItem:
    """Single holding position inside the fund's latest PDR snapshot."""

    entity_id: str
    ticker: str
    name: str
    isin: str | None
    weight_pct: float
    is_non_equity: bool = False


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
    highlights: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    metrics_saved: int = 0
    stats: StatsSignalsReport | None = None
    graph: GraphSignalsReport | None = None
    ml_anomaly: MlAnomalyReport | None = None
    top_holdings: tuple[HoldingSnapshotItem, ...] = ()
    latest_pdr_date: str | None = None
    cost_context: FundCostContext | None = None


def _load_analysis_config(config_path: Path) -> dict[str, float]:
    defaults = {
        "default_benchmark_lag": 1.0,
        "equity_fund_min_weight_pct": 40.0,
        "rolling_beta_window_days": 60.0,
        "zscore_mad_threshold": 2.5,
        "event_window_days": 5.0,
        "ml_min_days": 40.0,
        "ml_contamination": 0.05,
        "ml_random_state": 42.0,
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
        for key in (
            "default_benchmark_lag",
            "equity_fund_min_weight_pct",
            "rolling_beta_window_days",
            "zscore_mad_threshold",
            "event_window_days",
            "ml_min_days",
            "ml_contamination",
            "ml_random_state",
        ):
            if key in a_cfg:
                defaults[key] = float(a_cfg[key])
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
    raise NotFoundError(f"Fon bulunamadı: {query!r}.")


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

        items: list[
            tuple[str, str, float | None, str | None, str | None, str | None, str, str | None]
        ] = [
            (
                "nav_return_pct",
                "ok",
                report.metrics.nav.pct_change,
                None,
                None,
                None,
                "period_return",
                None,
            ),
            (
                "aum_return_pct",
                "ok",
                report.metrics.aum.pct_change,
                None,
                None,
                None,
                "period_return",
                None,
            ),
            (
                "investor_growth_pct",
                "ok",
                report.metrics.investors.pct_change,
                None,
                None,
                None,
                "period_return",
                None,
            ),
            (
                "estimated_net_flow_try",
                report.metrics.net_flow.status,
                report.metrics.net_flow.total_flow_try,
                None,
                report.metrics.net_flow.reason,
                None,
                "aum_delta_minus_price_effect",
                None,
            ),
        ]
        for bm in report.metrics.benchmarks:
            suffix = "total_return" if bm.price_adjustment == "total_return" else "raw"
            if bm.index_code.endswith(".TUM"):
                suffix = f"{suffix}_xtumy"
            items.append(
                (
                    f"benchmark_corr_lag1_{suffix}",
                    bm.status,
                    bm.corr_lag1,
                    None,
                    bm.reason,
                    bm.suggested_alt,
                    f"pearson_lag{bm.lag_days}",
                    None,
                )
            )
            items.append(
                (
                    f"benchmark_beta_lag1_{suffix}",
                    bm.status,
                    bm.rolling_beta,
                    None,
                    bm.reason,
                    bm.suggested_alt,
                    f"rolling_beta_{bm.beta_window_days}d_lag{bm.lag_days}",
                    None,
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
                    None,
                    "hhi_normalized",
                    None,
                )
            )
            items.append(
                (
                    "portfolio_top5_pct",
                    "ok",
                    report.overall_diff.top5_weight_pct,
                    None,
                    None,
                    None,
                    "top5_sum_pct",
                    None,
                )
            )
        if report.stats is not None:
            unique_mad_dates = {
                pt.effective_date
                for s in report.stats.daily_anomalies
                for pt in s.flagged_points
            }
            items.append(
                (
                    "stats_mad_flagged_days",
                    "ok",
                    float(len(unique_mad_dates)),
                    json.dumps(sorted(unique_mad_dates)[:20], ensure_ascii=False),
                    None,
                    None,
                    f"modified_zscore_mad_t{report.stats.threshold_used}",
                    None,
                )
            )
            items.append(
                (
                    "stats_event_windows_count",
                    "ok",
                    float(sum(1 for w in report.stats.event_windows if w.status == "ok")),
                    json.dumps(
                        [
                            {
                                "entity": w.entity_code,
                                "date": w.event_date,
                                "pre_pct": w.pre_nav_return_pct,
                                "post_pct": w.post_nav_return_pct,
                            }
                            for w in report.stats.event_windows
                            if w.status == "ok"
                        ],
                        ensure_ascii=False,
                    ),
                    None,
                    None,
                    f"event_window_pm{report.stats.window_days_used}d",
                    None,
                )
            )
        if report.graph is not None:
            items.append(
                (
                    "graph_official_nodes",
                    "ok",
                    float(report.graph.node_count),
                    None,
                    None,
                    None,
                    "networkx_official_edges",
                    None,
                )
            )
            items.append(
                (
                    "graph_official_edges",
                    "ok",
                    float(report.graph.edge_count),
                    None,
                    None,
                    None,
                    "networkx_official_edges",
                    None,
                )
            )
            items.append(
                (
                    "graph_co_occurrence_pairs",
                    "ok",
                    float(len(report.graph.co_occurrences)),
                    json.dumps(
                        [
                            {
                                "left": p.left_code,
                                "right": p.right_code,
                                "count": p.event_count,
                            }
                            for p in report.graph.co_occurrences[:15]
                        ],
                        ensure_ascii=False,
                    ),
                    None,
                    None,
                    "single_item_co_occurrence",
                    None,
                )
            )
        if report.ml_anomaly is not None:
            ml_params = json.dumps(
                {
                    "features": list(report.ml_anomaly.features_used),
                    "contamination": report.ml_anomaly.contamination,
                    "random_state": report.ml_anomaly.random_state,
                    "sklearn_version": report.ml_anomaly.sklearn_version,
                },
                ensure_ascii=False,
                sort_keys=True,
            )
            items.append(
                (
                    "ml_anomaly_consensus_days",
                    report.ml_anomaly.status,
                    (
                        float(report.ml_anomaly.both_models_count)
                        if report.ml_anomaly.status == "ok"
                        else None
                    ),
                    json.dumps(
                        {
                            "sklearn_version": report.ml_anomaly.sklearn_version,
                            "random_state": report.ml_anomaly.random_state,
                            "features": list(report.ml_anomaly.features_used),
                            "flagged": [
                                {
                                    "date": d.effective_date,
                                    "consensus": d.consensus,
                                    "mad_overlap": d.mad_overlap,
                                    "drivers": list(d.drivers),
                                }
                                for d in report.ml_anomaly.flagged_days
                            ],
                        },
                        ensure_ascii=False,
                    ),
                    report.ml_anomaly.reason,
                    None,
                    "isolation_forest+lof",
                    ml_params,
                )
            )

        conn.execute("BEGIN IMMEDIATE;")
        saved = 0
        for (
            name,
            status,
            value_num,
            value_json,
            reason,
            suggested_alt,
            method,
            custom_params,
        ) in items:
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
                value_json=value_json,
                reason=reason,
                suggested_alt=suggested_alt,
                method=method,
                window_start=report.window.start_iso,
                window_end=report.window.end_iso,
                as_of=report.window.as_of_iso,
                params_json=custom_params or params_json,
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
        # Check per-fund KAP PDR parse outcomes so rejected PDFs never show a false `KAP PDR ✓`.
        pdr_stat_rows = ro.execute(
            """
            SELECT parse_status, COUNT(*) AS cnt, MIN(parse_error_msg) AS sample_err
            FROM raw_records
            WHERE adapter_id = 'tr_kap' AND source_record_id LIKE ?
            GROUP BY parse_status
            """,
            (f"pdr:{fund_code}:%",),
        ).fetchall()
        pdr_counts = {str(r["parse_status"]): int(r["cnt"]) for r in pdr_stat_rows}
        pdr_sample_err = next(
            (
                str(r["sample_err"])
                for r in pdr_stat_rows
                if r["parse_status"] == "rejected" and r["sample_err"]
            ),
            "",
        )
        if pdr_counts.get("rejected", 0) > 0:
            adj_health: list[AdapterHealthInfo] = []
            for h in adapter_health:
                if h.adapter_id == "tr_kap":
                    parsed_n = pdr_counts.get("parsed", 0)
                    rej_n = pdr_counts["rejected"]
                    if parsed_n == 0:
                        adj_health.append(
                            AdapterHealthInfo(
                                adapter_id=h.adapter_id,
                                health_status="rejected",
                                last_record_date=h.last_record_date,
                                last_error_code="pdr_rejected",
                                last_error_message=pdr_sample_err or f"{rej_n} PDR reddedildi",
                            )
                        )
                        warnings.append(
                            f"tr_kap: {fund_code} için {rej_n} PDR reddedildi"
                            + (f" ({pdr_sample_err})" if pdr_sample_err else "")
                        )
                    else:
                        adj_health.append(
                            AdapterHealthInfo(
                                adapter_id=h.adapter_id,
                                health_status="degraded",
                                last_record_date=h.last_record_date,
                                last_error_code="pdr_partial",
                                last_error_message=f"{parsed_n} işlendi, {rej_n} reddedildi",
                            )
                        )
                        warnings.append(
                            f"tr_kap: {fund_code} için {parsed_n} PDR işlendi, {rej_n} reddedildi."
                        )
                else:
                    adj_health.append(h)
            adapter_health = tuple(adj_health)

        for h in adapter_health:
            if h.last_error_code in ("pdr_rejected", "pdr_partial"):
                continue
            if h.last_error_code == "unresolved_isin" and h.last_error_message:
                warnings.append(
                    f"{h.adapter_id} (son genel sync): {h.last_error_message}"
                )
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

        # Pick benchmark/reference series appropriate to the fund's observed asset mix.
        from mergen.analysis.fund_metrics import detect_fund_profile

        prelim_profile = detect_fund_profile(
            fund_name=fund.canonical_name,
            latest_asset_mix=asset_mix,
            equity_min_pct=float(cfg["equity_fund_min_weight_pct"]),
        )
        if prelim_profile.profile_key == "precious_metals":
            ref_specs: tuple[tuple[str, str, str], ...] = (
                ("TP.ALTINPIYASA.KAP02", "raw", "index_close"),
                ("TP.ALTINPIYASA.KAP03", "raw", "index_close"),
                ("TP.DK.USD.A.YTL", "not_applicable", "fx_rate"),
            )
        elif prelim_profile.profile_key == "foreign_equity":
            ref_specs = (
                ("TP.DK.USD.A.YTL", "not_applicable", "fx_rate"),
                ("TP.DK.EUR.A.YTL", "not_applicable", "fx_rate"),
            )
        else:
            ref_specs = (
                ("TP.MK.G.BILESIK", "total_return", "index_close"),
                ("TP.MK.F.BILESIK", "raw", "index_close"),
                ("TP.MK.G.BILESIK.TUM", "total_return", "index_close"),
            )

        benchmark_series: list[tuple[str, str, list[TimePoint]]] = []
        for idx_code, adjustment, metric_key in ref_specs:
            idx_ent = ent_repo.find_by_code(idx_code)
            if idx_ent is None:
                continue
            pts = [
                TimePoint(o.effective_date, o.value_num)
                for o in obs_repo.list_series(
                    "entity",
                    idx_ent.id,
                    metric_key,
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
                      AND LENGTH(a.alias_text) = 12
                      AND a.alias_text GLOB '[A-Z][A-Z]*[0-9]'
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
            isin_up = isin.strip().upper() if isin else ""
            # Exclude synthetic deposit/metal codes (e.g. `3AYAKADARVD-`, `SGOLD995`, `ALTIN.S1`)
            # and non-equity ISINs so they never trigger unrelated bank/issuer SPK matches.
            is_non_equity = (
                not isin_up
                or not _REAL_ISIN_RE.match(isin_up)
                or isin_up.startswith(_NON_EQUITY_ISIN_PREFIXES)
                or ticker.strip().upper().startswith("3AYAKADARVD")
            )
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
        latest_pdr_date = snapshots[-1].snapshot_date if snapshots else None
        top_holdings: tuple[HoldingSnapshotItem, ...] = ()
        if snapshots:
            ordered_pos = sorted(
                snapshots[-1].holdings.values(),
                key=lambda p: (-p.weight_pct, p.ticker),
            )
            top_holdings = tuple(
                HoldingSnapshotItem(
                    entity_id=p.entity_id,
                    ticker=p.ticker,
                    name=p.name,
                    isin=p.isin,
                    weight_pct=p.weight_pct,
                    is_non_equity=(
                        p.entity_id not in company_meta
                    ),
                )
                for p in ordered_pos
            )
            if top_holdings and metrics.structural_profile is not None:
                top_h = top_holdings[0]
                metrics = replace(
                    metrics,
                    structural_profile=replace(
                        metrics.structural_profile,
                        max_single_holding_code=top_h.ticker,
                        max_single_holding_pct=top_h.weight_pct,
                    ),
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
        # Build complete per-company holding weight history across all snapshots <= as_of
        # so SPK items can state clearly whether the fund held, exited, or later added the stock.
        holding_history: dict[str, list[tuple[str, float | None]]] = {}
        for eid in company_meta:
            holding_history[eid] = [
                (
                    d,
                    by_date[d][eid].weight_pct if eid in by_date[d] else None,
                )
                for d in all_snap_dates
            ]

        chains, sources = build_event_chains(
            fund_target=fund_target,
            companies=list(company_meta.values()),
            snapshot_diffs=monthly_diffs,
            latest_holdings=latest_holdings,
            disclosures=disclosures,
            spk_events=spk_events,
            holding_history=holding_history,
            window_start=resolved_window.start_iso,
            window_end=resolved_window.end_iso,
            as_of=resolved_window.as_of_iso,
            auto_threshold=float(cfg["auto_merge_threshold"]),
            review_threshold=float(cfg["review_threshold"]),
        )

        # Robust MAD z-score & ±N trading-day event windows (pure)
        primary_idx_pts = next(
            (pts for _, adj, pts in benchmark_series if adj == "total_return"),
            benchmark_series[0][2] if benchmark_series else None,
        )
        win_requests: list[EventWindowRequest] = []
        seen_win_keys: set[tuple[str, str]] = set()
        for ch in chains:
            for node in ch.nodes:
                if node.node_type != "spk_matched" or not node.is_sanction:
                    continue
                key = (ch.ticker, node.date)
                if key in seen_win_keys:
                    continue
                seen_win_keys.add(key)
                win_requests.append(
                    EventWindowRequest(
                        event_id=node.ref_id or f"{ch.ticker}:{node.date}",
                        entity_code=ch.ticker,
                        event_date=node.date,
                        title=node.title,
                        category="spk_sanction",
                        ref_id=node.ref_id,
                    )
                )
        win_requests.sort(key=lambda r: (r.event_date, r.entity_code))
        stats_report = compute_stats_signals(
            profile=metrics.profile,
            nav_points=nav_pts,
            aum_points=aum_pts,
            investor_points=inv_pts,
            index_points=primary_idx_pts,
            events=win_requests[:6],
            lag_days=int(cfg["default_benchmark_lag"]),
            beta_window_days=int(cfg["rolling_beta_window_days"]),
            z_threshold=float(cfg["zscore_mad_threshold"]),
            window_days=int(cfg["event_window_days"]),
        )

        # Official-graph centrality (`networkx`) & single-item co-occurrence (pure)
        label_rows = ro.execute(
            "SELECT id, primary_code, canonical_name, entity_type FROM entities"
        ).fetchall()
        entity_labels = {
            str(r["id"]): EntityLabel(
                entity_id=str(r["id"]),
                code=str(r["primary_code"] or str(r["id"])[:8]),
                name=str(r["canonical_name"]),
                entity_type=str(r["entity_type"]),
            )
            for r in label_rows
        }
        edge_rows = ro.execute(
            """
            SELECT id, src_entity_id, dst_entity_id, relation_type,
                   valid_from, valid_to, published_at
            FROM edges
            WHERE published_at <= ?
            """,
            (resolved_window.as_of_iso,),
        ).fetchall()
        official_edges = [
            GraphEdgeInput(
                edge_id=str(r["id"]),
                src_entity_id=str(r["src_entity_id"]),
                dst_entity_id=str(r["dst_entity_id"]),
                relation_type=str(r["relation_type"]),
                valid_from=str(r["valid_from"]),
                valid_to=str(r["valid_to"]) if r["valid_to"] else None,
                published_at=str(r["published_at"]),
            )
            for r in edge_rows
        ]
        # Scope single-item co-occurrences strictly to THIS fund and its own holdings
        # so unrelated funds in the same SQLite database never leak into Section 5.
        graph_targets = [fund_target, *company_meta.values()]
        graph_report = compute_graph_signals(
            edges=official_edges,
            entity_labels=entity_labels,
            events=[*disclosures, *spk_events],
            targets=graph_targets,
            as_of=resolved_window.as_of_iso,
            active_only=True,
            auto_threshold=float(cfg["auto_merge_threshold"]),
            top_k=5,
            max_pairs=10,
        )

        # Optional `[ml]` multivariate anomaly consensus (pure, graceful skip)
        ml_report = detect_multivariate_anomalies(
            profile=metrics.profile,
            nav_points=nav_pts,
            aum_points=aum_pts,
            investor_points=inv_pts,
            index_points=primary_idx_pts,
            stats_report=stats_report,
            lag_days=int(cfg["default_benchmark_lag"]),
            beta_window_days=int(cfg["rolling_beta_window_days"]),
            min_days=int(cfg["ml_min_days"]),
            contamination=float(cfg["ml_contamination"]),
            random_state=int(cfg["ml_random_state"]),
        )

        cost_start = (
            min(p.effective_date for p in nav_pts) if nav_pts else resolved_window.start_iso
        )
        cost_end = (
            max(p.effective_date for p in nav_pts) if nav_pts else resolved_window.end_iso
        )
        cost_context = _build_cost_context(
            ro,
            fund_id=fund.id,
            fund_name=fund.canonical_name,
            profile_key=metrics.profile.profile_key,
            nav_pct_change=metrics.nav.pct_change,
            window_start=cost_start,
            window_end=cost_end,
            as_of_iso=resolved_window.as_of_iso,
        )
        highlights = _build_highlights(
            fund_code=fund_code,
            metrics=metrics,
            overall_diff=overall_diff,
            monthly_diffs=monthly_diffs,
            chains=chains,
            policy_rate_ref=_latest_policy_rate_ref(
                ent_repo, obs_repo, resolved_window.end_iso, resolved_window.as_of_iso
            ),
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
        highlights=tuple(highlights),
        warnings=tuple(warnings),
        metrics_saved=0,
        stats=stats_report,
        graph=graph_report,
        ml_anomaly=ml_report,
        top_holdings=top_holdings,
        latest_pdr_date=latest_pdr_date,
        cost_context=cost_context,
    )
    if save_metrics:
        saved = _persist_derived_metrics(paths, report)
        report = AnalyzeReport(**{**report.__dict__, "metrics_saved": saved})
    return report


def _build_cost_context(
    conn: Any,
    *,
    fund_id: str,
    fund_name: str,
    profile_key: str,
    nav_pct_change: float | None,
    window_start: str,
    window_end: str,
    as_of_iso: str,
) -> FundCostContext:
    fee_annual: float | None = None
    fee_daily: float | None = None
    fee_url: str | None = None
    official_bm: str | None = None

    fee_rows = conn.execute(
        """
        SELECT o.metric_name, o.value_num, evi.source_url, evi.raw_excerpt
        FROM observations o
        LEFT JOIN record_evidence re
          ON re.record_type = 'observation' AND re.record_id = o.id
        LEFT JOIN evidence evi ON evi.id = re.evidence_id
        WHERE o.subject_type = 'entity' AND o.subject_id = ?
          AND o.metric_name IN ('mgmt_fee_annual_pct', 'mgmt_fee_daily_pct')
          AND o.published_at <= ?
        ORDER BY o.effective_date DESC, o.published_at DESC
        """,
        (fund_id, as_of_iso),
    ).fetchall()
    for r in fee_rows:
        mname = str(r["metric_name"])
        if mname == "mgmt_fee_annual_pct" and fee_annual is None:
            fee_annual = float(r["value_num"])
        elif mname == "mgmt_fee_daily_pct" and fee_daily is None:
            fee_daily = float(r["value_num"])
        if fee_url is None and r["source_url"]:
            fee_url = str(r["source_url"])
        if official_bm is None and r["raw_excerpt"]:
            ex = str(r["raw_excerpt"])
            if "resmi ölçüt:" in ex:
                bm_txt = ex.split("resmi ölçüt:", 1)[1].strip()
                official_bm = re.sub(
                    r"(?<=[A-Za-zÇĞİÖŞÜçğıöşü])\?(?=[A-Za-zÇĞİÖŞÜçğıöşü])", "'", bm_txt
                )

    cpi_code = "TP.TUKFIY2025.GENEL"
    cpi_rows = conn.execute(
        """
        SELECT o.effective_date, o.value_num
        FROM observations o
        JOIN entities e ON e.id = o.subject_id
        WHERE o.subject_type = 'entity'
          AND e.primary_code = ?
          AND o.metric_name = 'cpi_index'
          AND o.published_at <= ?
        ORDER BY o.effective_date ASC
        """,
        (cpi_code, as_of_iso),
    ).fetchall()
    cpi_pts = [TimePoint(str(r["effective_date"]), float(r["value_num"])) for r in cpi_rows]
    cpi_from, cpi_to, cpi_pct = compute_cpi_period_return(
        cpi_pts, start_date=window_start, end_date=window_end
    )
    real_pct = (
        compute_real_return_pct(nav_pct_change, cpi_pct)
        if (nav_pct_change is not None and cpi_pct is not None)
        else None
    )
    stopaj = resolve_stopaj_reference(
        fund_name=fund_name,
        profile_key=profile_key,
    )
    cost_note = stopaj.note_tr
    if fee_annual is None:
        # Never leak future fee rows into `mgmt_fee_annual_pct` for historical `as_of` queries;
        # surface the latest known record purely as a clearly labeled text reference note.
        latest_fee_row = conn.execute(
            """
            SELECT effective_date, value_num
            FROM observations
            WHERE subject_type = 'entity' AND subject_id = ?
              AND metric_name = 'mgmt_fee_annual_pct'
            ORDER BY effective_date DESC, published_at DESC
            LIMIT 1
            """,
            (fund_id,),
        ).fetchone()
        if latest_fee_row is not None and latest_fee_row["value_num"] is not None:
            ref_date = str(latest_fee_row["effective_date"])
            ref_val = float(latest_fee_row["value_num"])
            cost_note = (
                f"Bu as_of tarihi ({as_of_iso}) öncesinde kayıtlı yönetim ücreti yok; "
                f"en güncel bilinen kayıt ({ref_date}): %{ref_val:.2f}. "
                + stopaj.note_tr
            )
    return FundCostContext(
        mgmt_fee_annual_pct=fee_annual,
        mgmt_fee_daily_pct=fee_daily,
        official_benchmark=official_bm,
        fee_source_url=fee_url,
        stopaj=stopaj,
        cpi_series_code=cpi_code if cpi_pct is not None else None,
        cpi_from_date=cpi_from,
        cpi_to_date=cpi_to,
        cpi_period_pct=cpi_pct,
        real_return_pct=real_pct,
        cost_note=cost_note,
    )


def _fmt_short_tl(val: float) -> str:
    abs_val = abs(val)
    sign = "+" if val > 0 else ("-" if val < 0 else "")
    if abs_val >= 1_000_000_000:
        return f"{sign}{abs_val / 1_000_000_000:.2f} Mr TL"
    if abs_val >= 1_000_000:
        return f"{sign}{abs_val / 1_000_000:.1f}M TL"
    return f"{sign}{abs_val:,.0f} TL"


def _latest_policy_rate_ref(
    ent_repo: EntityRepository,
    obs_repo: ObservationRepository,
    end_iso: str,
    as_of_iso: str,
) -> tuple[str, float] | None:
    rate_ent = ent_repo.find_by_code("TP.APIFON4")
    if rate_ent is None:
        return None
    pts = obs_repo.list_series(
        "entity",
        rate_ent.id,
        "policy_rate_pct",
        end_date=end_iso,
        as_of=as_of_iso,
    )
    if not pts:
        return None
    return pts[-1].effective_date, pts[-1].value_num


def _build_highlights(
    *,
    fund_code: str,
    metrics: FundMetricsReport,
    overall_diff: SnapshotDiff | None,
    monthly_diffs: list[SnapshotDiff],
    chains: list[EntityEventChain],
    policy_rate_ref: tuple[str, float] | None = None,
) -> list[str]:
    """Build deterministic, strictly neutral Turkish bullet highlights (no LLM/advice)."""
    bullets: list[str] = []

    # 1) Return vs primary benchmark / asset reference
    primary_bm = next(
        (
            b
            for b in metrics.benchmarks
            if b.price_adjustment == "total_return" and b.status == "ok"
        ),
        None,
    )
    asset_ref_bm = next(
        (
            b
            for b in metrics.benchmarks
            if b.index_code in ("TP.ALTINPIYASA.KAP02", "TP.DK.USD.A.YTL")
            and b.status == "ok"
        ),
        None,
    )
    if metrics.nav.pct_change is not None:
        if primary_bm is not None and primary_bm.index_return_pct is not None:
            diff_word = "üstünde" if (primary_bm.spread_pts or 0) >= 0 else "altında"
            beta_txt = ""
            if primary_bm.rolling_beta is not None:
                beta_txt = (
                    f"; piyasa %1 oynarken fon ort. ~%{abs(primary_bm.rolling_beta):.2f} oynadı"
                )
            bullets.append(
                f"Birim pay fiyatı %{metrics.nav.pct_change:+.2f} değişti; "
                f"BIST 100 Getiri (%{primary_bm.index_return_pct:+.2f}) karşısında "
                f"{abs(primary_bm.spread_pts or 0):.2f} puan {diff_word}{beta_txt}."
            )
        elif asset_ref_bm is not None and asset_ref_bm.index_return_pct is not None:
            ref_name = (
                "BİST Altın (TL/kg)"
                if asset_ref_bm.index_code == "TP.ALTINPIYASA.KAP02"
                else "TCMB USD/TRY"
            )
            corr_txt = (
                f" · birlikte hareket {asset_ref_bm.corr_lag1:.2f}"
                if asset_ref_bm.corr_lag1 is not None
                else ""
            )
            bullets.append(
                f"Birim pay fiyatı %{metrics.nav.pct_change:+.2f} değişti "
                f"(referans {ref_name}: %{asset_ref_bm.index_return_pct:+.2f}{corr_txt})."
            )
        else:
            extra = ""
            if metrics.profile.profile_key == "money_market" and policy_rate_ref is not None:
                r_date, r_val = policy_rate_ref
                extra = f" (referans TCMB AOFM {r_date}: %{r_val:.2f}/yıl)"
            elif metrics.profile.profile_key == "foreign_equity":
                extra = " (USD/TRY kıyası için: market --sync)"
            elif metrics.profile.profile_key == "precious_metals":
                extra = " (altın kıyası için: market --sync)"
            bullets.append(
                f"Birim pay fiyatı dönemde %{metrics.nav.pct_change:+.2f} değişti{extra}."
            )
    elif metrics.nav.zero_value_date is not None and metrics.nav.pre_zero_pct_change is not None:
        bm_txt = ""
        if primary_bm is not None and primary_bm.index_return_pct is not None:
            bm_txt = f"; aynı dönemde BIST 100 Getiri %{primary_bm.index_return_pct:+.2f}"
        bullets.append(
            f"{metrics.nav.zero_value_date} öncesi son pozitif kapanışa kadar birim pay fiyatı "
            f"%{metrics.nav.pre_zero_pct_change:+.2f} değişti{bm_txt}."
        )

    # 1b) Peak-to-trough drawdown (plain investor risk context + explicit post-peak 0 TL note)
    if metrics.nav.peak_value is not None and metrics.nav.peak_date is not None:
        if metrics.nav.zero_value_date is not None:
            dd_txt = (
                f"sıfır öncesi en sert düşüş %{metrics.nav.max_drawdown_pct:.2f}; "
                if metrics.nav.max_drawdown_pct is not None
                else ""
            )
            bullets.append(
                f"Dönem zirvesi {metrics.nav.peak_value:,.4f} TL ({metrics.nav.peak_date}); "
                f"{metrics.nav.zero_value_date} itibarıyla birim fiyat 0 TL görünüyor "
                f"({dd_txt}işlem durdurma, tasfiye veya eksik veri olabilir)."
            )
        elif metrics.nav.max_drawdown_pct is not None and metrics.nav.max_drawdown_pct <= -1.0:
            bullets.append(
                f"Dönem zirvesi {metrics.nav.peak_value:,.4f} TL ({metrics.nav.peak_date}); "
                f"zirveden görülen en sert düşüş %{metrics.nav.max_drawdown_pct:.2f}."
            )

    # 2) Fund size vs net cash flow
    if metrics.aum.pct_change is not None and metrics.net_flow.status == "ok":
        inv_txt = (
            f" · yatırımcı sayısı %{metrics.investors.pct_change:+.2f}"
            if metrics.investors.pct_change is not None
            else ""
        )
        bullets.append(
            f"Fon büyüklüğü %{metrics.aum.pct_change:+.2f} değişti; "
            f"fiyat etkisinden arındırılmış tahmini net para akışı "
            f"{_fmt_short_tl(metrics.net_flow.total_flow_try or 0.0)}{inv_txt}."
        )

    # 3) Portfolio stability & concentration
    if overall_diff is not None and monthly_diffs:
        turns = [d.turnover_pct for d in monthly_diffs]
        pos_label = (
            "kıymet"
            if metrics.profile.profile_key in ("money_market", "precious_metals")
            else "hisse"
        )
        top5_label = "dağınık" if overall_diff.hhi_curr < 0.10 else (
            "orta yoğun" if overall_diff.hhi_curr < 0.20 else "yoğun"
        )
        bullets.append(
            f"En büyük 5 {pos_label} portföyün %{overall_diff.top5_weight_pct:.1f} oranını "
            f"oluşturuyor ({top5_label}; aylık değişim %{min(turns):.1f}–%{max(turns):.1f})."
        )

    # 4) Notable exit -> SPK sanction sequence (equity funds only; factual calendar dates)
    seq_items: list[str] = []
    if metrics.profile.benchmark_eligible:
        for ch in chains:
            if ch.is_fund:
                continue
            sanction_nodes = [
                n for n in ch.nodes if n.node_type == "spk_matched" and n.is_sanction
            ]
            if not sanction_nodes:
                continue
            first_ctx = next(
                (n.portfolio_context for n in sanction_nodes if n.portfolio_context), None
            )
            if first_ctx and "çıkmıştı" in first_ctx:
                seq_items.append(f"{ch.ticker}: {first_ctx}")
    if seq_items:
        bullets.append(
            "Tarih sırasıyla dikkat çeken çıkış → SPK yaptırım/tedbir kayıtları: "
            + " | ".join(seq_items[:4])
            + " (yalnızca tarih sırasıdır, neden-sonuç yorumu değildir)."
        )

    # 5) Asset manager vs direct fund-name SPK mention note
    for ch in chains:
        if not ch.is_fund:
            continue
        if ch.scope_label:
            bullets.append(
                f"{fund_code} altındaki SPK maddesi doğrudan bu fonu değil, "
                f"{ch.scope_label} kapsamındaki diğer fon/işlemleri ilgilendirebilir."
            )
        else:
            direct_cnt = sum(
                1 for n in ch.nodes if n.node_type == "spk_matched" and n.scope_label is None
            )
            if direct_cnt > 0:
                bullets.append(
                    f"{fund_code} fonunun adı {direct_cnt} SPK karar/duyuru maddesinde "
                    "doğrudan geçiyor."
                )
        break

    return bullets


def report_to_dict(report: AnalyzeReport) -> dict[str, Any]:
    """Serialize `AnalyzeReport` into a JSON-safe dictionary."""
    return asdict(report)
