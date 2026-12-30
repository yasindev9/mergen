"""Unit tests for Phase 5D investor UX redesign, drawdown, SPK priority, and MCP TTY guard."""

from __future__ import annotations

import io
from datetime import date
from unittest.mock import patch

from rich.console import Console

from mergen.analysis import ChainNode, TimePoint, summarize_series
from mergen.analysis.event_chain import classify_spk_badge, is_critical_chain_node
from mergen.analysis.fund_metrics import (
    FundMetricsReport,
    FundProfile,
    NetFlowSummary,
    PeriodMetricSummary,
)
from mergen.analysis.ml_anomaly import MlAnomalyPoint, MlAnomalyReport
from mergen.analysis.windows import DateWindow
from mergen.cli import app as cli_mod
from mergen.cli.render_analyze import _format_holding_label, _short_ticker_chip, render_rich
from mergen.pipeline.analyze_service import (
    AnalyzeReport,
    HoldingSnapshotItem,
)


def test_drawdown_peak_trough_and_monthly_returns() -> None:
    pts = [
        TimePoint("2026-06-01", 100.0),
        TimePoint("2026-06-30", 110.0),
        TimePoint("2026-07-15", 120.0),
        TimePoint("2026-07-31", 96.0),  # -20% from 120 peak
        TimePoint("2026-08-31", 105.6),  # +10% vs July close
    ]
    s = summarize_series(pts, months_span=3.0)
    assert s.peak_value == 120.0
    assert s.peak_date == "2026-07-15"
    assert s.trough_value == 96.0
    assert s.max_drawdown_pct == -20.0
    assert len(s.monthly_returns) == 3
    assert round(s.monthly_returns[0].return_pct, 1) == 10.0
    assert round(s.monthly_returns[1].return_pct, 1) == -12.7
    assert round(s.monthly_returns[2].return_pct, 1) == 10.0
    assert s.zero_value_date is None

    halted = summarize_series(
        [
            TimePoint("2026-09-15", 100.0),
            TimePoint("2026-09-16", 98.4),
            TimePoint("2026-09-17", 0.0),
        ],
        months_span=1.0,
    )
    assert halted.peak_date == "2026-09-15"
    assert halted.zero_value_date == "2026-09-17"
    assert halted.pct_change is None
    assert halted.pre_zero_end_value == 98.4
    assert halted.pre_zero_pct_change is not None and round(halted.pre_zero_pct_change, 2) == -1.6


def test_spk_badge_and_critical_vs_routine_filtering() -> None:
    routine_conv = ChainNode(
        node_type="spk_matched",
        date="2026-08-13",
        published_at="2026-08-13",
        title="SPK 2026/51 · D.2 Aşağıda ünvanlarına yer verilen fonların dönüşüm işlemlerine izin",
        summary="Dönüşüm",
        snippet="Dönüşüm Sonrası Fonun Ünvanı: Örnek Portföy İkinci Fon",
    )
    assert classify_spk_badge(routine_conv.title, routine_conv.snippet or "") == "DÖNÜŞÜM"
    assert is_critical_chain_node(routine_conv) is False

    routine_debt = ChainNode(
        node_type="spk_matched",
        date="2026-08-05",
        published_at="2026-08-05",
        title="SPK 2026/49 · Borçlanma Aracı İhracı · Örnek Faktoring AŞ",
        summary="Tahvil",
        snippet="Tavan: 10 Mr TL",
    )
    assert is_critical_chain_node(routine_debt) is False

    ipc_node = ChainNode(
        node_type="spk_matched",
        date="2026-06-17",
        published_at="2026-06-17",
        title="SPK 2026/39 · İdari Para Cezası · Örnek Portföy AŞ",
        summary="İPC",
        snippet="İPC: 4.435.027,79 TL",
    )
    assert classify_spk_badge(ipc_node.title, ipc_node.snippet or "") == "İPC"
    assert is_critical_chain_node(ipc_node) is True

    direct_fund_node = ChainNode(
        node_type="spk_matched",
        date="2026-09-17",
        published_at="2026-09-17",
        title="SPK 2026/61 · A.1 Tasfiye Usul ve Esasları",
        summary="Liste",
        snippet="126 ALFA PORTFÖY BİRİNCİ SERBEST FON",
        portfolio_context="Doğrudan AAA fonu bu maddede yer alıyor.",
        scope_label=None,
    )
    assert is_critical_chain_node(direct_fund_node, is_fund_chain=True) is True


def test_holding_labels_translate_opaque_codes() -> None:
    c1, d1 = _format_holding_label("03073", "TRT030730T12", "TRT030730T12")
    assert c1 == "DİBS" and "03.07.2030" in d1
    c2, d2 = _format_holding_label("18082", "HAZİNE", "TRD180827T17")
    assert c2 == "Kira S." and "18.08.2027" in d2
    c3, d3 = _format_holding_label("SGOLD995", "SGOLD995", "SGOLD995")
    assert c3 == "Altın" and "Fiziki Altın" in d3
    c4, d4 = _format_holding_label("3AYAKADARVD-", "ORNEK KATILIM BANKASI A.Ş.", "3AYAKADARVD-")
    assert c4 == "Katılma" and "Katılma Hesabı" in d4
    c5, d5 = _format_holding_label("MSFT", "MICROSOFT CORP", "US5949181045")
    assert c5 == "MSFT" and "MICROSOFT" in d5
    assert _short_ticker_chip("03073", "TRT030730T12") == "DİBS 07/30"
    assert _short_ticker_chip("18082", "TRD180827T17") == "Kira 08/27"
    assert _short_ticker_chip("SGOLD995", "SGOLD995") == "Altın"


def test_render_rich_hides_ml_jargon_and_keeps_sources_and_info_points() -> None:
    empty_p = PeriodMetricSummary(10.0, 12.0, 20.0, 10.0, 1.0, (10.0, 11.0, 12.0))
    metrics = FundMetricsReport(
        profile=FundProfile("equity", "Hisse Yoğun", 90.0, False, True),
        months_span=2.0,
        nav=empty_p,
        aum=PeriodMetricSummary(1e9, 1.2e9, 20.0, 10.0, 1e8, (1e9, 1.2e9)),
        investors=PeriodMetricSummary(1000.0, 1100.0, 10.0, 5.0, 50.0, (1000.0, 1100.0)),
        net_flow=NetFlowSummary("ok", 5e7, 2.5e7, 20),
        latest_asset_mix={"hs": 90.0, "tr": 10.0},
    )
    ml = MlAnomalyReport(
        status="ok",
        reason=None,
        days_analyzed=50,
        features_used=("net_flow_try", "investor_delta"),
        min_days_required=40,
        contamination=0.05,
        random_state=42,
        flagged_days=(
            MlAnomalyPoint(
                effective_date="2026-07-10",
                iforest_score=-0.2,
                iforest_flag=True,
                lof_score=-1.8,
                lof_flag=True,
                mad_overlap=True,
                consensus="both_models",
                feature_values={"net_flow_try": -10_000_000.0, "investor_delta": -50.0},
                drivers=("net akış -10.0M TL", "yatırımcı -50"),
            ),
        ),
    )
    report = AnalyzeReport(
        fund_code="AAA",
        fund_name="ÖRNEK HİSSE FONU",
        fund_isin="TRAAA0000001",
        fund_entity_id="ent_aaa",
        window=DateWindow(date(2026, 6, 1), date(2026, 8, 1), "tüm aralık", date(2026, 8, 1)),
        adapter_health=(),
        metrics=metrics,
        overall_diff=None,
        monthly_diffs=(),
        event_chains=(),
        highlights=("Birim pay fiyatı %+20.00 değişti.",),
        ml_anomaly=ml,
        top_holdings=(
            HoldingSnapshotItem("e1", "MSFT", "MICROSOFT CORP", "US5949181045", 12.5, False),
        ),
        latest_pdr_date="2026-07-31",
    )
    buf = io.StringIO()
    cons = Console(file=buf, width=100, force_terminal=False)
    render_rich(cons, report, verbose=False)
    out = buf.getvalue()
    assert "3 yöntem" not in out
    assert "IsolationForest" not in out
    assert "LOF" not in out
    assert "MAD" not in out
    assert "analyze AAA --verbose" in out
    assert "olağan dışı para çıkışı" in out
    assert "Güncel En Büyük 1 Varlık" in out


def test_mcp_command_shows_friendly_guide_when_tty() -> None:
    buf = io.StringIO()
    cons = Console(file=buf, width=100, force_terminal=False)
    with (
        patch("sys.stdin.isatty", return_value=True),
        patch("sys.stdout.isatty", return_value=True),
        patch.object(cli_mod, "console", cons),
    ):
        cli_mod.mcp_command(allow_write=False, force_stdio=False, workspace=None)
    out = buf.getvalue()
    assert "MCP Bilgi" in out
    assert "mcp_config.json" in out
