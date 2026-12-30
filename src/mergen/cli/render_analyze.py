"""Rich console, Markdown, and JSON renderers for `mergen analyze` (jargon-free UX)."""

from __future__ import annotations

import json

from rich import box
from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich.table import Table
from rich.tree import Tree

from mergen.analysis import compact_chain_nodes
from mergen.analysis.portfolio_diff import HoldingChange
from mergen.i18n import t
from mergen.pipeline.analyze_service import AnalyzeReport, report_to_dict

_SPARK_CHARS = "▁▂▃▄▅▆▇█"
_ALLOC_LABELS: dict[str, str] = {
    "hs": "Hisse (Pay)",
    "yhs": "Yabancı Hisse",
    "km": "Kıymetli Maden (Altın)",
    "kmkks": "Kıymetli Maden Kira Sert.",
    "kmbyf": "Kıymetli Maden BYF",
    "yyf": "Yatırım Fonu",
    "vmtl": "Vadeli Mevduat (TL)",
    "khtl": "Katılma Hesabı (TL)",
    "khd": "Katılma Hesabı (Döviz)",
    "gsykb": "GSYF Katılma Payı",
    "gykb": "GYF Katılma Payı",
    "osks": "Özel Sektör Kira Sert.",
    "kks": "Kamu Kira Sertifikası",
    "tpp": "Takasbank Para Piyasası",
    "tr": "Ters Repo",
    "vm": "Vadeli Mevduat",
    "fb": "Finansman Bonosu",
    "d": "Diğer",
}
_SOURCE_LABELS: dict[str, str] = {
    "tr_tefas": "TEFAS",
    "tr_evds": "EVDS",
    "tr_kap": "KAP PDR",
    "tr_kap_oda": "KAP ÖDA",
    "tr_spk": "SPK",
}
_INDEX_LABELS: dict[str, str] = {
    "TP.MK.G.BILESIK": "BIST 100 Getiri",
    "TP.MK.F.BILESIK": "BIST 100 Fiyat",
    "TP.MK.F.BILESIK.TUM": "BIST Tüm-100",
    "TP.MK.G.BILESIK.TUM": "BIST Tüm-100 Getiri",
    "TP.ALTINPIYASA.KAP02": "BİST Altın (TL/kg)",
    "TP.ALTINPIYASA.KAP03": "BİST Altın (USD/ons)",
    "TP.DK.USD.A.YTL": "TCMB USD/TRY",
    "TP.DK.EUR.A.YTL": "TCMB EUR/TRY",
}


def _sparkline(values: tuple[float, ...]) -> str:
    if not values:
        return "-"
    lo = min(values)
    hi = max(values)
    span = hi - lo
    if span <= 0:
        return _SPARK_CHARS[3] * min(len(values), 14)
    chars: list[str] = []
    for val in values:
        idx = int(round(((val - lo) / span) * (len(_SPARK_CHARS) - 1)))
        chars.append(_SPARK_CHARS[max(0, min(len(_SPARK_CHARS) - 1, idx))])
    return "".join(chars)


def _hbar(value: float, max_value: float, *, width: int = 10, fill: str = "█") -> str:
    if max_value <= 0 or value <= 0:
        return "░" * width
    filled = int(round(min(1.0, value / max_value) * width))
    return (fill * filled) + ("░" * (width - filled))


def _fmt_num(val: float | None, *, decimals: int = 2, suffix: str = "") -> str:
    if val is None:
        return "-"
    return f"{val:,.{decimals}f}{suffix}"


def _fmt_money(val: float | None) -> str:
    if val is None:
        return "-"
    abs_val = abs(val)
    sign = "+" if val > 0 else ("-" if val < 0 else "")
    if abs_val >= 1_000_000_000:
        return f"{sign}{abs_val / 1_000_000_000:.2f} Mr TL"
    if abs_val >= 1_000_000:
        return f"{sign}{abs_val / 1_000_000:.1f}M TL"
    if abs_val >= 1_000:
        return f"{sign}{abs_val / 1_000:.0f} bin TL"
    return f"{sign}{abs_val:.0f} TL"


def _fmt_money_compact(val: float | None) -> str:
    if val is None:
        return "-"
    abs_val = abs(val)
    sign = "+" if val > 0 else ("-" if val < 0 else "")
    if abs_val >= 1_000_000_000:
        return f"{sign}{abs_val / 1_000_000_000:.1f}Mr"
    if abs_val >= 1_000_000:
        return f"{sign}{abs_val / 1_000_000:.1f}M"
    if abs_val >= 100_000:
        return f"{sign}{abs_val / 1_000_000:.1f}M"
    if abs_val >= 1_000:
        return f"{sign}{abs_val / 1_000:.0f}k"
    return f"{sign}{abs_val:.0f}"


def _clip_label(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    cut = text.rfind(" ", 0, limit)
    if cut < limit // 2:
        cut = limit
    return text[:cut].rstrip(" ,;:-.") + "…"


def _clean_co_title(title: str) -> str:
    """Shorten raw SPK/KAP event titles into crisp plain-Turkish labels."""
    clean = " ".join(title.split())
    if " · " in clean:
        parts = [p.strip() for p in clean.split(" · ")]
        if parts[0].startswith("SPK ") and len(parts) >= 3:
            return f"{parts[2]} ({parts[0]})"
        if len(parts) == 2 and parts[0].isupper() and len(parts[0]) <= 6:
            return f"{parts[1]} (KAP)"
    return clean


def _window_holding_tag(report: AnalyzeReport, entity_code: str, event_date: str) -> str:
    for ch in report.event_chains:
        if ch.ticker != entity_code:
            continue
        for n in ch.nodes:
            if n.node_type == "spk_matched" and n.date == event_date and n.portfolio_context:
                ctx = n.portfolio_context
                if "çıkmıştı" in ctx:
                    return "çıkmıştı"
                if "portföyündeydi" in ctx:
                    return "portföyde"
                if "ekledi" in ctx:
                    return "sonradan"
                if "bilinmiyor" in ctx:
                    return "bilinmiyor"
    return "-"


def _fmt_money_plain(val: float | None) -> str:
    if val is None:
        return "-"
    abs_val = abs(val)
    if abs_val >= 1_000_000_000:
        return f"{val / 1_000_000_000:.2f} Mr TL"
    if abs_val >= 1_000_000:
        return f"{val / 1_000_000:.1f}M TL"
    return f"{val:,.0f} TL"


def _pct_style(val: float | None) -> str:
    if val is None:
        return "-"
    color = "green" if val > 0 else ("red" if val < 0 else "white")
    return f"[{color}]{val:+.2f}%[/{color}]"


def _hhi_label(val: float) -> str:
    if val < 0.10:
        return "dağınık"
    if val < 0.20:
        return "orta"
    return "yoğun"


def _fmt_tickers(changes: tuple[HoldingChange, ...], *, prefix: str, color: str) -> str:
    if not changes:
        return "[dim]-[/dim]"
    shown = [f"[{color}]{prefix}{escape(c.ticker)}[/{color}]" for c in changes[:4]]
    if len(changes) > 4:
        shown.append(f"[dim]+{len(changes) - 4}[/dim]")
    return ", ".join(shown)


def _friendly_source(adapter_id: str) -> str:
    return _SOURCE_LABELS.get(adapter_id, adapter_id)


def _friendly_index(index_code: str, adjustment: str) -> str:
    if index_code in _INDEX_LABELS:
        return _INDEX_LABELS[index_code]
    return f"{index_code} ({'Getiri' if adjustment == 'total_return' else 'Fiyat'})"


def _window_display(label: str) -> str:
    mapping = {
        "all": "tüm aralık",
        "1m": "son 1 ay",
        "3m": "son 3 ay",
        "6m": "son 6 ay",
        "1y": "son 1 yıl",
        "ytd": "yıl başından beri",
        "custom": "özel aralık",
    }
    return mapping.get(label, label)


def render_rich(
    console: Console,
    report: AnalyzeReport,
    *,
    max_chains: int = 8,
    max_oda_per_entity: int = 4,
    verbose: bool = False,
) -> None:
    """Render clean, plain-Turkish visual analysis report."""
    health_parts: list[str] = []
    for h in report.adapter_health:
        label = _friendly_source(h.adapter_id)
        if h.last_error_code == "unresolved_isin":
            health_parts.append(f"[yellow]{escape(label)} (eksik var)[/yellow]")
        elif h.health_status == "rejected":
            health_parts.append(f"[red]{escape(label)} ✗[/red]")
        elif h.health_status == "ok":
            health_parts.append(f"[green]{escape(label)} ✓[/green]")
        else:
            health_parts.append(
                f"[red]{escape(label)} ({escape(h.health_status)})[/red]"
            )
    health_line = " · ".join(health_parts) if health_parts else "-"

    header_lines = [
        f"[bold cyan]{escape(report.fund_code)}[/bold cyan] · {escape(report.fund_name)}",
        f"{t('analyze.period')}: {report.window.start_iso} → {report.window.end_iso} "
        f"({_window_display(report.window.label)})   |   "
        f"{t('analyze.cutoff')}: {report.window.as_of_iso}",
        f"{t('analyze.profile')}: [bold]{escape(report.metrics.profile.label_tr)}[/bold]   |   "
        f"ISIN: {escape(report.fund_isin or '-')}",
        f"{t('analyze.coverage')}: {health_line}",
    ]
    if report.warnings:
        header_lines.append("")
        for warn in report.warnings:
            header_lines.append(f"[yellow]⚠ {escape(warn)}[/yellow]")

    console.print(
        Panel.fit(
            "\n".join(header_lines),
            title=f"mergen · {escape(report.fund_code)}",
            border_style="yellow" if report.warnings else "cyan",
        )
    )

    # 0) Plain-Turkish Highlights Box
    if report.highlights:
        hl_lines = [f"• {escape(bullet)}" for bullet in report.highlights]
        console.print(
            Panel.fit(
                "\n".join(hl_lines),
                title=t("analyze.sec_highlights"),
                border_style="green",
            )
        )

    # 1) Period summary & monthly averages + sparklines
    sum_tbl = Table(
        title=t("analyze.sec_summary"),
        show_header=True,
        header_style="bold",
    )
    sum_tbl.add_column(t("analyze.col_metric"), style="bold", min_width=14)
    sum_tbl.add_column(t("analyze.col_start"), justify="right", no_wrap=True)
    sum_tbl.add_column(t("analyze.col_end"), justify="right", no_wrap=True)
    sum_tbl.add_column(t("analyze.col_change"), justify="right")
    sum_tbl.add_column(t("analyze.col_trend"), no_wrap=True)

    nav = report.metrics.nav
    aum = report.metrics.aum
    inv = report.metrics.investors
    flow = report.metrics.net_flow
    nav_delta = (
        f"{_pct_style(nav.pct_change)}\n({nav.monthly_avg_pct:+.2f}%/ay)"
        if nav.monthly_avg_pct is not None
        else _pct_style(nav.pct_change)
    )
    aum_delta = (
        f"{_pct_style(aum.pct_change)}\n({_fmt_money(aum.monthly_avg_abs)}/ay)"
        if aum.monthly_avg_abs is not None
        else _pct_style(aum.pct_change)
    )
    inv_delta = (
        f"{_pct_style(inv.pct_change)}\n({inv.monthly_avg_abs:+.0f}/ay)"
        if inv.monthly_avg_abs is not None
        else _pct_style(inv.pct_change)
    )
    sum_tbl.add_row(
        t("analyze.metric_nav"),
        _fmt_num(nav.start_value, decimals=4, suffix=" TL"),
        _fmt_num(nav.end_value, decimals=4, suffix=" TL"),
        nav_delta,
        f"[cyan]{_sparkline(nav.sparkline_values)}[/cyan]",
    )
    sum_tbl.add_row(
        t("analyze.metric_aum"),
        _fmt_money_plain(aum.start_value),
        _fmt_money_plain(aum.end_value),
        aum_delta,
        f"[cyan]{_sparkline(aum.sparkline_values)}[/cyan]",
    )
    sum_tbl.add_row(
        t("analyze.metric_investors"),
        _fmt_num(inv.start_value, decimals=0),
        _fmt_num(inv.end_value, decimals=0),
        inv_delta,
        f"[cyan]{_sparkline(inv.sparkline_values)}[/cyan]",
    )
    if flow.status == "ok":
        flow_color = "green" if (flow.total_flow_try or 0) >= 0 else "red"
        sum_tbl.add_row(
            t("analyze.metric_flow"),
            "-",
            "-",
            f"[{flow_color}]{_fmt_money(flow.total_flow_try)}[/{flow_color}]\n"
            f"({_fmt_money(flow.monthly_avg_flow_try)}/ay)",
            f"[dim]{flow.days_counted} iş günü[/dim]",
        )
    else:
        sum_tbl.add_row(
            t("analyze.metric_flow"),
            "-",
            "-",
            f"[dim]{escape(flow.reason or '-')}[/dim]",
            "-",
        )
    console.print(sum_tbl)

    if report.metrics.latest_asset_mix:
        mix_parts = [
            f"{_ALLOC_LABELS.get(k, k.upper())} %{v:.1f} [cyan]{_hbar(v, 100.0, width=8)}[/cyan]"
            for k, v in list(report.metrics.latest_asset_mix.items())[:4]
        ]
        console.print(f"  [dim]{t('analyze.asset_mix')}:[/dim] " + "  ·  ".join(mix_parts))
        console.print()

    # 2) Benchmark comparison (plain labels; next-day alignment explained clearly)
    bm_tbl = Table(title=t("analyze.sec_benchmark"), show_header=True, header_style="bold")
    bm_tbl.add_column(t("analyze.col_index"), style="cyan", no_wrap=True)
    bm_tbl.add_column(t("analyze.col_return"), justify="right", no_wrap=True)
    bm_tbl.add_column(t("analyze.col_spread"), justify="right", no_wrap=True)
    bm_tbl.add_column(t("analyze.col_same_day"), justify="right", no_wrap=True)
    bm_tbl.add_column(t("analyze.col_next_day"), justify="right", no_wrap=True)
    bm_tbl.add_column("Beta", justify="right", no_wrap=True)
    bm_tbl.add_column(t("analyze.col_days"), justify="right", no_wrap=True)

    for bm in report.metrics.benchmarks:
        idx_label = _friendly_index(bm.index_code, bm.price_adjustment)
        if bm.status != "ok":
            bm_tbl.add_row(idx_label, f"[dim]{bm.status}[/dim]", "-", "-", "-", "-", "0")
            continue
        spread_str = (
            f"[green]{bm.spread_pts:+.2f}p[/green]"
            if (bm.spread_pts or 0) > 0
            else f"[red]{bm.spread_pts:+.2f}p[/red]"
        )
        bm_tbl.add_row(
            idx_label,
            _pct_style(bm.index_return_pct),
            spread_str if bm.spread_pts is not None else "-",
            _fmt_num(bm.corr_lag0, decimals=3),
            f"[bold]{_fmt_num(bm.corr_lag1, decimals=3)}[/bold]",
            _fmt_num(bm.rolling_beta, decimals=2),
            str(bm.aligned_days),
        )
    console.print(bm_tbl)
    console.print(f"  [dim]{t('analyze.benchmark_note')}[/dim]")
    if report.metrics.profile.is_participation:
        console.print(
            f"  [dim]{t('analyze.katilim_note')}: "
            f"{escape(report.metrics.profile.participation_benchmark_reason)}[/dim]"
        )
    console.print()

    # 3) Month-by-month PDR portfolio turnover & top weight changes
    if report.monthly_diffs:
        max_turn = max((d.turnover_pct for d in report.monthly_diffs), default=1.0) or 1.0
        pdr_tbl = Table(title=t("analyze.sec_portfolio"), show_header=True, header_style="bold")
        pdr_tbl.add_column(t("analyze.col_step"), no_wrap=True)
        pdr_tbl.add_column(t("analyze.col_turnover"), no_wrap=True)
        pdr_tbl.add_column(t("analyze.col_concentration"), justify="right", no_wrap=True)
        pdr_tbl.add_column(t("analyze.col_entered"))
        pdr_tbl.add_column(t("analyze.col_exited"))
        for st in report.monthly_diffs:
            step_label = f"{st.from_date[5:7]} → {st.to_date[5:7]}"
            bar = _hbar(st.turnover_pct, max_turn, width=8)
            turn_cell = f"{st.turnover_pct:4.1f}% [cyan]{bar}[/cyan]"
            pdr_tbl.add_row(
                step_label,
                turn_cell,
                f"{st.hhi_curr:.3f} ({_hhi_label(st.hhi_curr)})",
                _fmt_tickers(st.entered, prefix="+", color="green"),
                _fmt_tickers(st.exited, prefix="-", color="red"),
            )
        console.print(pdr_tbl)

    if report.overall_diff is not None:
        ov = report.overall_diff
        movers = [c for c in ov.changes if c.status != "unchanged"][:8]
        if movers:
            max_abs = max((abs(c.delta_pts) for c in movers), default=1.0) or 1.0
            mv_tbl = Table(
                title=(
                    f"{t('analyze.top_movers')} ({ov.from_date} → {ov.to_date} · "
                    f"İlk 5: %{ov.top5_weight_pct:.1f} · "
                    f"Yoğunlaşma: {ov.hhi_prev:.3f} → {ov.hhi_curr:.3f})"
                ),
                show_header=True,
                header_style="bold",
            )
            mv_tbl.add_column(t("analyze.col_ticker"), style="cyan", no_wrap=True)
            mv_tbl.add_column(t("analyze.col_state"), no_wrap=True)
            mv_tbl.add_column(t("analyze.col_prev_curr"), justify="right", no_wrap=True)
            mv_tbl.add_column(t("analyze.col_delta"), no_wrap=True)
            status_map = {
                "entered": "[green]GİRDİ[/green]",
                "exited": "[red]ÇIKTI[/red]",
                "increased": "[cyan]ARTTI[/cyan]",
                "decreased": "[yellow]AZALDI[/yellow]",
            }
            for c in movers:
                p_str = f"%{c.prev_weight_pct:.2f}" if c.prev_weight_pct is not None else "—"
                c_str = f"%{c.curr_weight_pct:.2f}" if c.curr_weight_pct is not None else "—"
                color = "green" if c.delta_pts > 0 else "red"
                bar = _hbar(abs(c.delta_pts), max_abs, width=10)
                mv_tbl.add_row(
                    c.ticker,
                    status_map.get(c.status, c.status),
                    f"{p_str} → {c_str}",
                    f"[{color}]{c.delta_pts:+.2f} p  {bar}[/{color}]",
                )
            console.print(mv_tbl)
    console.print()

    # 4) Chronological Event Chains (safe snippets + exit->SPK context + collapsed ODA repeats)
    shown_refs: set[str] = set()
    active_chains = [
        ch
        for ch in report.event_chains
        if ch.nodes and (ch.is_fund or ch.spk_matched_count > 0 or ch.pdr_changes_count > 0)
    ][:max_chains]

    if active_chains:
        tree = Tree(f"[bold cyan]{t('analyze.sec_chains')}[/bold cyan]")
        for ch in active_chains:
            heading_name = ch.scope_label or ch.name[:44]
            weight_tag = (
                f" [dim](güncel %{ch.latest_weight_pct:.2f})[/dim]"
                if ch.latest_weight_pct is not None and not ch.is_fund
                else ""
            )
            stats_parts: list[str] = []
            if ch.pdr_changes_count:
                stats_parts.append(f"{ch.pdr_changes_count} rapor")
            if ch.disclosure_count:
                stats_parts.append(f"{ch.disclosure_count} bildirim")
            if ch.spk_matched_count:
                stats_parts.append(f"{ch.spk_matched_count} SPK")
            stats_tag = f" [dim]· {' · '.join(stats_parts)}[/dim]" if stats_parts else ""
            branch = tree.add(
                f"[bold]{escape(ch.ticker)}[/bold] {escape(heading_name)}{weight_tag}{stats_tag}"
            )
            if ch.is_fund and ch.scope_label:
                branch.add(
                    f"[dim]↳ Doğrudan {escape(ch.ticker)} fonu değil; "
                    "yönetim şirketinin başka bir fon/işlemi.[/dim]"
                )

            collapsed = compact_chain_nodes(ch.nodes)
            oda_nodes = [n for n in collapsed if n.node_type == "kap_oda"]
            rev_nodes = [n for n in collapsed if n.node_type == "spk_review"]
            keep_oda = set(id(n) for n in oda_nodes[-max_oda_per_entity:])
            keep_rev = set(id(n) for n in rev_nodes[:2]) if verbose else set()

            hidden_oda = len(oda_nodes) - len(keep_oda)
            if hidden_oda > 0:
                branch.add(f"[dim]... {hidden_oda} önceki bildirim grubu daha[/dim]")

            last_ctx: str | None = None
            for n in collapsed:
                if n.node_type == "kap_oda" and id(n) not in keep_oda:
                    continue
                if n.node_type == "spk_review" and id(n) not in keep_rev:
                    continue
                all_refs = n.ref_ids or ((n.ref_id,) if n.ref_id else ())
                ref_tag = f" [dim][{escape(', '.join(all_refs))}][/dim]" if all_refs else ""
                for r in all_refs:
                    if r in report.sources:
                        shown_refs.add(r)
                if n.node_type == "pdr_entered":
                    badge = "[green]+ Girdi[/green]"
                elif n.node_type == "pdr_exited":
                    badge = "[red]- Çıktı[/red]"
                elif n.node_type == "pdr_increased":
                    badge = "[cyan]▲ Arttı[/cyan]"
                elif n.node_type == "pdr_decreased":
                    badge = "[yellow]▼ Azaldı[/yellow]"
                elif n.node_type == "kap_oda":
                    badge = "[white]● KAP[/white]"
                elif n.node_type == "spk_matched":
                    badge = "[magenta]★ SPK[/magenta]"
                else:
                    badge = "[dim]? SPK aday[/dim]"

                title_limit = 160 if n.repeat_count > 1 else (120 if n.is_table_row else 96)
                item_node = branch.add(
                    f"{n.date}  {badge}  {escape(n.title[:title_limit])}{ref_tag}"
                )
                if n.node_type in ("spk_matched", "spk_review"):
                    if (
                        not (ch.is_fund and ch.scope_label)
                        and n.portfolio_context
                        and n.portfolio_context != last_ctx
                    ):
                        if "çıkmıştı" in n.portfolio_context:
                            ctx_style = "yellow"
                        elif ch.is_fund and n.portfolio_context.startswith("Doğrudan ") and (
                            "yer alıyor" in n.portfolio_context
                        ):
                            ctx_style = "cyan"
                        else:
                            ctx_style = "dim"
                        item_node.add(f"[{ctx_style}]↳ {escape(n.portfolio_context)}[/{ctx_style}]")
                        last_ctx = n.portfolio_context
                    if n.snippet:
                        item_node.add(f"[dim]\"{escape(n.snippet)}\"[/dim]")
        console.print(tree)
        console.print()

    # 5) Plain-Turkish Deviations, Event Windows & Relations (80-col safe!)
    has_phase3 = (
        report.stats is not None
        or report.graph is not None
        or report.ml_anomaly is not None
    )
    if has_phase3:
        panel_blocks: list[str] = []

        # 5a) Unusual trading days (consensus ML + MAD + daily baseline!)
        if report.ml_anomaly is not None:
            ml = report.ml_anomaly
            if ml.status == "ok" and ml.flagged_days:
                # Include median daily baselines so readers immediately know what is "normal".
                baseline_bits: list[str] = []
                if report.stats is not None:
                    for a in report.stats.daily_anomalies:
                        if a.status == "ok" and a.median is not None:
                            if a.metric_name == "daily_net_flow_try":
                                baseline_bits.append(f"günlük akış {_fmt_money(a.median)}")
                            elif a.metric_name == "daily_investor_delta":
                                baseline_bits.append(f"yatırımcı {a.median:+.0f}/gün")
                            elif a.metric_name == "daily_nav_return_pct":
                                baseline_bits.append(f"getiri {a.median:+.2f}%/gün")
                base_line = (
                    f" ({', '.join(baseline_bits)})" if baseline_bits else ""
                )
                panel_blocks.append(
                    f"[bold]{t('analyze.signals_anomalies')}[/bold] "
                    f"[dim]· {ml.days_analyzed} gün · olağan medyan{escape(base_line)}[/dim]"
                )
                panel_blocks.append(
                    "[dim]  (3 istatistik/ML yöntemi — IsolationForest, LOF, MAD — "
                    "aynı günü sıra dışı bulursa '3 yöntem' yazar.)[/dim]"
                )
                top_days = [
                    pt for pt in ml.flagged_days if pt.consensus == "both_models"
                ][:5] or list(ml.flagged_days[:5])
                for pt in top_days:
                    votes = int(pt.iforest_flag) + int(pt.lof_flag) + int(pt.mad_overlap)
                    label = f"{votes} yöntem"
                    tag = f"[yellow]{label}[/yellow]" if votes == 3 else f"[dim]{label}[/dim]"
                    drivers_clean = " · ".join(pt.drivers).replace("B TL", " bin TL")
                    panel_blocks.append(
                        f"  {pt.effective_date}  [{tag}]  {escape(drivers_clean)}"
                    )
            elif ml.status != "ok" and ml.reason:
                panel_blocks.append(f"[dim]• {escape(ml.reason)}[/dim]")

        # 5b) Official graph & single-item co-occurrences (crisp 1-line summary)
        if report.graph is not None:
            gr = report.graph
            if panel_blocks:
                panel_blocks.append("")
            co_cnt = len(gr.co_occurrences)
            panel_blocks.append(
                f"[bold]{t('analyze.signals_graph')}[/bold] "
                f"[dim]· {gr.edge_count} güncel bağ · {co_cnt} ortak kayıt[/dim]"
            )
            if gr.co_occurrences:
                for pair in gr.co_occurrences[:5]:
                    smp = pair.samples[0] if pair.samples else None
                    desc = (
                        f"{smp.event_date} · {_clip_label(_clean_co_title(smp.title), 43)}"
                        if smp
                        else ""
                    )
                    panel_blocks.append(
                        f"  • [bold]{escape(pair.left_code)} ↔ {escape(pair.right_code)}[/bold] "
                        f"[dim]{escape(desc)}[/dim]"
                    )
            else:
                panel_blocks.append("  [dim]Aynı tekil maddede birlikte geçen çift yok.[/dim]")

        console.print(
            Panel(
                "\n".join(panel_blocks),
                title=t("analyze.sec_signals"),
                border_style="cyan",
            )
        )

        # 5c) Event windows (±N trading days) — designed to fit 80 cols with ZERO truncation!
        if report.stats is not None:
            ok_windows = [w for w in report.stats.event_windows if w.status == "ok"]
            if ok_windows:
                win_tbl = Table(
                    title=t("analyze.signals_windows", days=report.stats.window_days_used),
                    show_header=True,
                    header_style="bold",
                    box=box.SIMPLE,
                    pad_edge=False,
                    padding=(0, 1),
                )
                win_tbl.add_column("Kod", style="cyan", no_wrap=True)
                win_tbl.add_column("Tarih", no_wrap=True)
                win_tbl.add_column("Durum", no_wrap=True)
                win_tbl.add_column("Fon Ö→S", justify="right", no_wrap=True)
                win_tbl.add_column("Fark", justify="right", no_wrap=True)
                win_tbl.add_column("Akış", justify="right", no_wrap=True)
                win_tbl.add_column("Yat.", justify="right", no_wrap=True, min_width=7)
                for w in ok_windows[:6]:
                    hold_tag = _window_holding_tag(report, w.entity_code, w.event_date)
                    hold_cell = (
                        f"[yellow]{hold_tag}[/yellow]"
                        if hold_tag == "çıkmıştı"
                        else f"[dim]{hold_tag}[/dim]"
                    )
                    pre_p = (
                        f"{w.pre_nav_return_pct:+.1f}"
                        if w.pre_nav_return_pct is not None
                        else "-"
                    )
                    post_p = (
                        f"{w.post_nav_return_pct:+.1f}"
                        if w.post_nav_return_pct is not None
                        else "-"
                    )
                    pre_e_val = (
                        0.0
                        if (w.pre_excess_pct is not None and abs(w.pre_excess_pct) < 0.05)
                        else w.pre_excess_pct
                    )
                    post_e_val = (
                        0.0
                        if (w.post_excess_pct is not None and abs(w.post_excess_pct) < 0.05)
                        else w.post_excess_pct
                    )
                    pre_e = f"{pre_e_val:+.1f}" if pre_e_val is not None else "-"
                    post_e = f"{post_e_val:+.1f}" if post_e_val is not None else "-"
                    flow_txt = (
                        f"{_fmt_money_compact(w.pre_net_flow_try)}→"
                        f"{_fmt_money_compact(w.post_net_flow_try)}"
                    )
                    inv_pre = (
                        f"{w.pre_investor_delta:+.0f}"
                        if w.pre_investor_delta is not None
                        else "-"
                    )
                    inv_post = (
                        f"{w.post_investor_delta:+.0f}"
                        if w.post_investor_delta is not None
                        else "-"
                    )
                    win_tbl.add_row(
                        escape(w.entity_code),
                        w.event_date[5:],
                        hold_cell,
                        f"{pre_p}→{post_p}%",
                        f"{pre_e}→{post_e}p",
                        flow_txt,
                        f"{inv_pre}→{inv_post}",
                    )
                console.print(win_tbl)
                console.print(f"  [dim]{t('analyze.signals_note')}[/dim]")
        console.print()

    # 6) Sources & neutral disclaimer
    if shown_refs:
        src_tbl = Table(title=t("analyze.sec_sources"), show_header=True, header_style="bold")
        src_tbl.add_column("Ref", style="dim", no_wrap=True)
        src_tbl.add_column(t("analyze.col_published"), no_wrap=True)
        src_tbl.add_column("URL")
        ordered_refs = sorted(
            shown_refs,
            key=lambda r: (0 if r.startswith("SPK-") else 1, r),
        )
        for ref in ordered_refs[:20]:
            src = report.sources[ref]
            src_tbl.add_row(ref, src.published_at, escape(src.source_url))
        console.print(src_tbl)

    saved_note = (
        f" · {t('analyze.saved_note', count=report.metrics_saved)}"
        if (verbose and report.metrics_saved > 0)
        else ""
    )
    console.print(f"[dim]{t('analyze.neutral_disclaimer')}{saved_note}[/dim]")


def render_markdown(
    report: AnalyzeReport,
    *,
    max_chains: int = 8,
    verbose: bool = False,
) -> str:
    """Render a clean, jargon-free shareable Markdown report."""
    lines: list[str] = [
        f"# mergen · {report.fund_code} ({report.fund_name})",
        "",
        f"- **Dönem:** `{report.window.start_iso}` → `{report.window.end_iso}` "
        f"({_window_display(report.window.label)})",
        f"- **Veri kesiti:** `{report.window.as_of_iso}`",
        f"- **Profil:** {report.metrics.profile.label_tr}",
        f"- **ISIN:** `{report.fund_isin or '-'}`",
    ]
    if report.warnings:
        lines.extend(["", "> **Uyarılar:**"])
        for w in report.warnings:
            lines.append(f"> - {w}")

    if report.highlights:
        lines.extend(["", "## Öne Çıkanlar", ""])
        for bullet in report.highlights:
            lines.append(f"- {bullet}")

    nav, aum, inv, flow = (
        report.metrics.nav,
        report.metrics.aum,
        report.metrics.investors,
        report.metrics.net_flow,
    )
    lines.extend(
        [
            "",
            "## 1. Dönem Özeti (TEFAS)",
            "",
            "| Gösterge | Başlangıç | Bitiş | Değişim |",
            "| :--- | ---: | ---: | ---: |",
            f"| Birim Pay Fiyatı | {_fmt_num(nav.start_value, decimals=4)} TL | "
            f"{_fmt_num(nav.end_value, decimals=4)} TL | {_fmt_num(nav.pct_change)}% |",
            f"| Fon Büyüklüğü (AUM) | {_fmt_money_plain(aum.start_value)} | "
            f"{_fmt_money_plain(aum.end_value)} | {_fmt_num(aum.pct_change)}% |",
            f"| Yatırımcı Sayısı | {_fmt_num(inv.start_value, decimals=0)} | "
            f"{_fmt_num(inv.end_value, decimals=0)} | {_fmt_num(inv.pct_change)}% |",
            f"| Tahmini Net Para Akışı | - | - | {_fmt_money(flow.total_flow_try)} |",
            "",
            "## 2. Piyasa Kıyası (EVDS · Ertesi Gün Uyumu)",
            "",
            "| Endeks | Getiri | Fark | Aynı gün | Ertesi gün | Beta | İş Günü |",
            "| :--- | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    for bm in report.metrics.benchmarks:
        idx_label = _friendly_index(bm.index_code, bm.price_adjustment)
        lines.append(
            f"| {idx_label} | {_fmt_num(bm.index_return_pct)}% | "
            f"{_fmt_num(bm.spread_pts)} p | {_fmt_num(bm.corr_lag0, decimals=3)} | "
            f"{_fmt_num(bm.corr_lag1, decimals=3)} | {_fmt_num(bm.rolling_beta, decimals=2)} | "
            f"{bm.aligned_days} |"
        )
    lines.extend(["", f"*{t('analyze.benchmark_note')}*"])

    if report.monthly_diffs:
        lines.extend(
            [
                "",
                "## 3. Ay Ay Portföy Değişimi (KAP PDR)",
                "",
                "| Geçiş | Aylık Değişim | Yoğunlaşma | Giren | Çıkan |",
                "| :--- | ---: | :--- | :--- | :--- |",
            ]
        )
        for st in report.monthly_diffs:
            ent_txt = ", ".join(f"+{c.ticker}" for c in st.entered) or "-"
            ext_txt = ", ".join(f"-{c.ticker}" for c in st.exited) or "-"
            lines.append(
                f"| `{st.from_date}` → `{st.to_date}` | {st.turnover_pct:.1f}% | "
                f"{st.hhi_curr:.3f} ({_hhi_label(st.hhi_curr)}) | {ent_txt} | {ext_txt} |"
            )

    lines.extend(["", "## 4. Olaylar ve Portföy Bağlantısı"])
    active_chains = [
        ch
        for ch in report.event_chains
        if ch.nodes and (ch.is_fund or ch.spk_matched_count > 0 or ch.pdr_changes_count > 0)
    ][:max_chains]
    shown_refs: set[str] = set()
    for ch in active_chains:
        heading_name = ch.scope_label or ch.name
        w_txt = (
            f" (güncel %{ch.latest_weight_pct:.2f})"
            if ch.latest_weight_pct is not None and not ch.is_fund
            else ""
        )
        lines.append(f"\n### {ch.ticker} · {heading_name}{w_txt}")
        if ch.is_fund and ch.scope_label:
            lines.append(
                f"> Doğrudan {ch.ticker} fonu değil; yönetim şirketinin başka bir fon/işlemi."
            )
        collapsed = compact_chain_nodes(ch.nodes)
        last_ctx_md: str | None = None
        for n in collapsed:
            if n.node_type == "spk_review" and not verbose:
                continue
            all_refs = n.ref_ids or ((n.ref_id,) if n.ref_id else ())
            ref = f" `[{', '.join(all_refs)}]`" if all_refs else ""
            for r in all_refs:
                if r in report.sources:
                    shown_refs.add(r)
            lines.append(f"- `{n.date}` **{n.title}**{ref}")
            if n.node_type in ("spk_matched", "spk_review"):
                if (
                    not (ch.is_fund and ch.scope_label)
                    and n.portfolio_context
                    and n.portfolio_context != last_ctx_md
                ):
                    lines.append(f"  - *Bağlam:* {n.portfolio_context}")
                    last_ctx_md = n.portfolio_context
                if n.snippet:
                    lines.append(f"  - *Alıntı:* \"{n.snippet}\"")

    if report.stats is not None or report.graph is not None or report.ml_anomaly is not None:
        lines.extend(["", f"## 5. {t('analyze.sec_signals').removeprefix('5) ')}"])
        if report.ml_anomaly is not None:
            ml = report.ml_anomaly
            if ml.status == "ok" and ml.flagged_days:
                lines.extend(
                    [
                        "",
                        f"### {t('analyze.signals_anomalies')}",
                        "",
                        "| Tarih | Yöntem | Öne Çıkan Sayısal Fark |",
                        "| :--- | :--- | :--- |",
                    ]
                )
                for pt in ml.flagged_days[:6]:
                    ms = [
                        *(["IF"] if pt.iforest_flag else []),
                        *(["LOF"] if pt.lof_flag else []),
                        *(["MAD"] if pt.mad_overlap else []),
                    ]
                    lines.append(
                        f"| `{pt.effective_date}` | {' + '.join(ms)} | {' · '.join(pt.drivers)} |"
                    )
            elif ml.status != "ok" and ml.reason:
                lines.extend(["", f"- *ML:* {ml.reason}"])
        if report.stats is not None:
            ok_windows = [w for w in report.stats.event_windows if w.status == "ok"]
            if ok_windows:
                lines.extend(
                    [
                        "",
                        f"### {t('analyze.signals_windows', days=report.stats.window_days_used)}",
                        "",
                        "| Kod | Tarih | Durum | Fon Ö→S | BIST Fark Ö→S | Net Akış | Yatırımcı |",
                        "| :--- | :--- | :--- | ---: | ---: | ---: | ---: |",
                    ]
                )
                for ev_w in ok_windows[:6]:
                    hold_tag = _window_holding_tag(report, ev_w.entity_code, ev_w.event_date)
                    pre_p = (
                        f"{ev_w.pre_nav_return_pct:+.1f}"
                        if ev_w.pre_nav_return_pct is not None
                        else "-"
                    )
                    post_p = (
                        f"{ev_w.post_nav_return_pct:+.1f}"
                        if ev_w.post_nav_return_pct is not None
                        else "-"
                    )
                    pre_e = (
                        f"{ev_w.pre_excess_pct:+.1f}"
                        if ev_w.pre_excess_pct is not None
                        else "-"
                    )
                    post_e = (
                        f"{ev_w.post_excess_pct:+.1f}"
                        if ev_w.post_excess_pct is not None
                        else "-"
                    )
                    inv_pre = (
                        f"{ev_w.pre_investor_delta:+.0f}"
                        if ev_w.pre_investor_delta is not None
                        else "-"
                    )
                    inv_post = (
                        f"{ev_w.post_investor_delta:+.0f}"
                        if ev_w.post_investor_delta is not None
                        else "-"
                    )
                    lines.append(
                        f"| {ev_w.entity_code} | `{ev_w.event_date}` | {hold_tag} | "
                        f"{pre_p}→{post_p}% | {pre_e}→{post_e}p | "
                        f"{_fmt_money_compact(ev_w.pre_net_flow_try)}→"
                        f"{_fmt_money_compact(ev_w.post_net_flow_try)} | "
                        f"{inv_pre}→{inv_post} |"
                    )
        if report.graph is not None:
            gr = report.graph
            lines.extend(
                [
                    "",
                    f"### {t('analyze.signals_graph')}",
                    "",
                    f"- Güncel resmî bağ: **{gr.edge_count}** · ortak kayıt: "
                    f"**{len(gr.co_occurrences)}**",
                ]
            )
            for pair in gr.co_occurrences[:6]:
                smp = pair.samples[0] if pair.samples else None
                tail = (
                    f" (`{smp.event_date}` · {_clean_co_title(smp.title)})" if smp else ""
                )
                lines.append(f"- **{pair.left_code} ↔ {pair.right_code}**{tail}")
        lines.extend(["", f"*{t('analyze.signals_note')}*"])

    lines.extend(["", "## 6. Kaynaklar", ""])
    ordered_refs = sorted(shown_refs, key=lambda r: (0 if r.startswith("SPK-") else 1, r))
    for ref in ordered_refs[:25]:
        src = report.sources[ref]
        lines.append(
            f"- `[{ref}]` {src.source_url} "
            f"(yayın: {src.published_at}, alım: {src.fetched_at})"
        )
    lines.extend(["", f"*{t('analyze.neutral_disclaimer')}*"])
    return "\n".join(lines) + "\n"


def render_json(report: AnalyzeReport) -> str:
    """Serialize `AnalyzeReport` as formatted UTF-8 JSON."""
    return json.dumps(report_to_dict(report), ensure_ascii=False, indent=2, default=str)
