"""Rich console, Markdown, and JSON renderers for `mergen analyze`."""

from __future__ import annotations

import json

from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich.table import Table
from rich.tree import Tree

from mergen.analysis.portfolio_diff import HoldingChange
from mergen.i18n import t
from mergen.pipeline.analyze_service import AnalyzeReport, report_to_dict

_SPARK_CHARS = "▁▂▃▄▅▆▇█"
_ALLOC_LABELS: dict[str, str] = {
    "hs": "Hisse (Pay)",
    "khtl": "Katılma Hesabı (TL)",
    "osks": "Özel Sektör Kira Sert.",
    "kks": "Kamu Kira Sertifikası",
    "tpp": "Takasbank Para Piyasası",
    "tr": "Ters Repo",
    "vm": "Vadeli Mevduat",
    "fb": "Finansman Bonosu",
}


def _sparkline(values: tuple[float, ...]) -> str:
    if not values:
        return "-"
    lo = min(values)
    hi = max(values)
    span = hi - lo
    if span <= 0:
        return _SPARK_CHARS[3] * min(len(values), 16)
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
        return f"{sign}{abs_val / 1_000:.1f}B TL"
    return f"{sign}{abs_val:.0f} TL"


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


def _fmt_tickers(changes: tuple[HoldingChange, ...], *, prefix: str, color: str) -> str:
    if not changes:
        return "[dim]-[/dim]"
    shown = [f"[{color}]{prefix}{escape(c.ticker)}[/{color}]" for c in changes[:4]]
    if len(changes) > 4:
        shown.append(f"[dim]+{len(changes) - 4}[/dim]")
    return ", ".join(shown)


def render_rich(
    console: Console,
    report: AnalyzeReport,
    *,
    max_chains: int = 8,
    max_oda_per_entity: int = 4,
) -> None:
    """Render visual analysis report with sparklines, monthly PDR table, and event tree."""
    health_parts: list[str] = []
    for h in report.adapter_health:
        if h.last_error_code == "unresolved_isin":
            health_parts.append(f"[yellow]{escape(h.adapter_id)}: eksik[/yellow]")
        elif h.health_status == "ok":
            health_parts.append(f"[green]{escape(h.adapter_id)}: ok[/green]")
        else:
            health_parts.append(
                f"[red]{escape(h.adapter_id)}: {escape(h.health_status)}[/red]"
            )
    health_line = " · ".join(health_parts) if health_parts else "-"

    header_lines = [
        f"[bold cyan]{escape(report.fund_code)}[/bold cyan] · {escape(report.fund_name)}",
        f"{t('analyze.period')}: {report.window.start_iso} → {report.window.end_iso} "
        f"({report.window.label})   |   as_of: {report.window.as_of_iso}",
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
            title=f"mergen analyze · {escape(report.fund_code)}",
            border_style="yellow" if report.warnings else "cyan",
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
        f"{_pct_style(nav.pct_change)} ({nav.monthly_avg_pct:+.2f}%/ay)"
        if nav.monthly_avg_pct is not None
        else _pct_style(nav.pct_change)
    )
    aum_delta = (
        f"{_pct_style(aum.pct_change)} ({_fmt_money(aum.monthly_avg_abs)}/ay)"
        if aum.monthly_avg_abs is not None
        else _pct_style(aum.pct_change)
    )
    inv_delta = (
        f"{_pct_style(inv.pct_change)} ({inv.monthly_avg_abs:+.0f}/ay)"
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
            f"[{flow_color}]{_fmt_money(flow.total_flow_try)}[/{flow_color}] "
            f"({_fmt_money(flow.monthly_avg_flow_try)}/ay)",
            f"[dim]{flow.days_counted}g[/dim]",
        )
    else:
        sum_tbl.add_row(
            t("analyze.metric_flow"),
            "-",
            "-",
            f"[dim][{flow.status}] {escape(flow.reason or '')}[/dim]",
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

    # 2) Benchmark comparison (`lag=+1` aware)
    bm_tbl = Table(title=t("analyze.sec_benchmark"), show_header=True, header_style="bold")
    bm_tbl.add_column(t("analyze.col_index"), style="cyan", no_wrap=True)
    bm_tbl.add_column(t("analyze.col_type"), no_wrap=True)
    bm_tbl.add_column(t("analyze.col_return"), justify="right", no_wrap=True)
    bm_tbl.add_column(t("analyze.col_spread"), justify="right", no_wrap=True)
    bm_tbl.add_column("lag=0", justify="right", no_wrap=True)
    bm_tbl.add_column("lag=1", justify="right", no_wrap=True)
    bm_tbl.add_column("Beta", justify="right", no_wrap=True)
    bm_tbl.add_column(t("analyze.col_days"), justify="right", no_wrap=True)

    for bm in report.metrics.benchmarks:
        if bm.status != "ok":
            bm_tbl.add_row(
                bm.index_code,
                bm.price_adjustment,
                f"[dim]{bm.status}[/dim]",
                "-",
                "-",
                "-",
                "-",
                "0",
            )
            continue
        type_label = "Getiri" if bm.price_adjustment == "total_return" else "Fiyat"
        spread_str = (
            f"[green]{bm.spread_pts:+.2f}p[/green]"
            if (bm.spread_pts or 0) > 0
            else f"[red]{bm.spread_pts:+.2f}p[/red]"
        )
        bm_tbl.add_row(
            bm.index_code.removeprefix("TP.MK."),
            type_label,
            _pct_style(bm.index_return_pct),
            spread_str if bm.spread_pts is not None else "-",
            _fmt_num(bm.corr_lag0, decimals=3),
            f"[bold]{_fmt_num(bm.corr_lag1, decimals=3)}[/bold]",
            _fmt_num(bm.rolling_beta, decimals=2),
            str(bm.aligned_days),
        )
    console.print(bm_tbl)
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
        pdr_tbl.add_column("Turnover", no_wrap=True)
        pdr_tbl.add_column("HHI", justify="right", no_wrap=True)
        pdr_tbl.add_column(t("analyze.col_entered"))
        pdr_tbl.add_column(t("analyze.col_exited"))
        for st in report.monthly_diffs:
            step_label = f"{st.from_date[5:7]} → {st.to_date[5:7]}"
            bar = _hbar(st.turnover_pct, max_turn, width=8)
            turn_cell = f"{st.turnover_pct:4.1f}% [cyan]{bar}[/cyan]"
            pdr_tbl.add_row(
                step_label,
                turn_cell,
                f"{st.hhi_prev:.4f} → {st.hhi_curr:.4f}",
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
                    f"Top-5: %{ov.top5_weight_pct:.1f} · "
                    f"HHI: {ov.hhi_prev:.4f} → {ov.hhi_curr:.4f})"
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

    # 4) Chronological Event Chains (rich.tree)
    shown_refs: set[str] = set()
    active_chains = [
        ch
        for ch in report.event_chains
        if ch.nodes and (ch.is_fund or ch.spk_matched_count > 0 or ch.pdr_changes_count > 0)
    ][:max_chains]

    if active_chains:
        tree = Tree(f"[bold cyan]{t('analyze.sec_chains')}[/bold cyan]")
        for ch in active_chains:
            weight_tag = (
                f" [dim](%{ch.latest_weight_pct:.2f})[/dim]"
                if ch.latest_weight_pct is not None
                else ""
            )
            stats_tag = (
                f" [dim]· PDR:{ch.pdr_changes_count} KAP:{ch.disclosure_count} "
                f"SPK:{ch.spk_matched_count}[/dim]"
            )
            branch = tree.add(
                f"[bold]{escape(ch.ticker)}[/bold] {escape(ch.name[:42])}{weight_tag}{stats_tag}"
            )
            # Keep ALL PDR changes & ALL matched SPK items; cap noisy KAP ODA & review items.
            oda_nodes = [n for n in ch.nodes if n.node_type == "kap_oda"]
            rev_nodes = [n for n in ch.nodes if n.node_type == "spk_review"]
            keep_oda = set(id(n) for n in oda_nodes[-max_oda_per_entity:])
            keep_rev = set(id(n) for n in rev_nodes[:2])

            hidden_oda = len(oda_nodes) - len(keep_oda)
            if hidden_oda > 0:
                branch.add(f"[dim]... {hidden_oda} önceki KAP ÖDA bildirimi daha[/dim]")

            for n in ch.nodes:
                if n.node_type == "kap_oda" and id(n) not in keep_oda:
                    continue
                if n.node_type == "spk_review" and id(n) not in keep_rev:
                    continue
                ref_tag = f" [dim][{escape(n.ref_id)}][/dim]" if n.ref_id else ""
                if n.ref_id and n.ref_id in report.sources:
                    shown_refs.add(n.ref_id)
                if n.node_type == "pdr_entered":
                    badge = "[green]+ PDR[/green]"
                elif n.node_type == "pdr_exited":
                    badge = "[red]- PDR[/red]"
                elif n.node_type == "pdr_increased":
                    badge = "[cyan]▲ PDR[/cyan]"
                elif n.node_type == "pdr_decreased":
                    badge = "[yellow]▼ PDR[/yellow]"
                elif n.node_type == "kap_oda":
                    badge = "[white]● KAP[/white]"
                elif n.node_type == "spk_matched":
                    badge = "[magenta]★ SPK[/magenta]"
                else:
                    badge = "[dim]? SPK aday[/dim]"
                branch.add(f"{n.date}  {badge}  {escape(n.title[:92])}{ref_tag}")
        console.print(tree)
        console.print()

    # 5) Sources & neutral disclaimer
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
        if report.metrics_saved > 0
        else ""
    )
    console.print(f"[dim]{t('analyze.neutral_disclaimer')}{saved_note}[/dim]")


def render_markdown(report: AnalyzeReport, *, max_chains: int = 8) -> str:
    """Render a clean shareable Markdown report."""
    lines: list[str] = [
        f"# mergen · {report.fund_code} ({report.fund_name})",
        "",
        f"- **Dönem:** `{report.window.start_iso}` → `{report.window.end_iso}` "
        f"(`{report.window.label}`)",
        f"- **`as_of`:** `{report.window.as_of_iso}`",
        f"- **Profil:** {report.metrics.profile.label_tr}",
        f"- **ISIN:** `{report.fund_isin or '-'}`",
    ]
    if report.warnings:
        lines.extend(["", "> **Uyarılar:**"])
        for w in report.warnings:
            lines.append(f"> - {w}")

    nav, aum, inv, flow = (
        report.metrics.nav,
        report.metrics.aum,
        report.metrics.investors,
        report.metrics.net_flow,
    )
    lines.extend(
        [
            "",
            "## 1. Dönem Özeti",
            "",
            "| Gösterge | Başlangıç | Bitiş | Değişim |",
            "| :--- | ---: | ---: | ---: |",
            f"| Birim Pay Fiyatı | {_fmt_num(nav.start_value, decimals=4)} TL | "
            f"{_fmt_num(nav.end_value, decimals=4)} TL | {_fmt_num(nav.pct_change)}% |",
            f"| AUM | {_fmt_money_plain(aum.start_value)} | "
            f"{_fmt_money_plain(aum.end_value)} | {_fmt_num(aum.pct_change)}% |",
            f"| Yatırımcı | {_fmt_num(inv.start_value, decimals=0)} | "
            f"{_fmt_num(inv.end_value, decimals=0)} | {_fmt_num(inv.pct_change)}% |",
            f"| Net Para Akışı | - | - | {_fmt_money(flow.total_flow_try)} |",
            "",
            "## 2. Endeks Kıyası (`lag=+1`)",
            "",
            "| Endeks | Tip | Getiri | Fark | lag=0 | lag=+1 | Beta | Gün |",
            "| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    for bm in report.metrics.benchmarks:
        lines.append(
            f"| `{bm.index_code}` | {bm.price_adjustment} | {_fmt_num(bm.index_return_pct)}% | "
            f"{_fmt_num(bm.spread_pts)} p | {_fmt_num(bm.corr_lag0, decimals=4)} | "
            f"{_fmt_num(bm.corr_lag1, decimals=4)} | {_fmt_num(bm.rolling_beta, decimals=3)} | "
            f"{bm.aligned_days} |"
        )

    if report.monthly_diffs:
        lines.extend(
            [
                "",
                "## 3. Ay Ay Portföy Değişimi",
                "",
                "| Geçiş | Turnover | HHI | Giren | Çıkan |",
                "| :--- | ---: | :--- | :--- | :--- |",
            ]
        )
        for st in report.monthly_diffs:
            ent_txt = ", ".join(f"+{c.ticker}" for c in st.entered) or "-"
            ext_txt = ", ".join(f"-{c.ticker}" for c in st.exited) or "-"
            lines.append(
                f"| `{st.from_date}` → `{st.to_date}` | {st.turnover_pct:.1f}% | "
                f"{st.hhi_prev:.4f} → {st.hhi_curr:.4f} | {ent_txt} | {ext_txt} |"
            )

    lines.extend(["", "## 4. Olaylar Zinciri"])
    for ch in report.event_chains[:max_chains]:
        if not ch.nodes:
            continue
        lines.append(f"\n### {ch.ticker} · {ch.name}")
        for n in ch.nodes[:12]:
            ref = f" `[{n.ref_id}]`" if n.ref_id else ""
            lines.append(f"- `{n.date}` **{n.node_type}** — {n.title}{ref}")

    lines.extend(["", "## 5. Kaynaklar", ""])
    for ref, src in list(sorted(report.sources.items()))[:25]:
        lines.append(
            f"- `[{ref}]` {src.source_url} "
            f"(yayın: {src.published_at}, alım: {src.fetched_at})"
        )
    lines.extend(["", f"*{t('analyze.neutral_disclaimer')}*"])
    return "\n".join(lines) + "\n"


def render_json(report: AnalyzeReport) -> str:
    """Serialize `AnalyzeReport` as formatted UTF-8 JSON."""
    return json.dumps(report_to_dict(report), ensure_ascii=False, indent=2, default=str)
