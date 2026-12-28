"""Rich 80-col, Markdown, and JSON renderers for `mergen compare`."""

from __future__ import annotations

import json
from dataclasses import asdict
from typing import Any

from rich import box
from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich.table import Table

from mergen.analysis.compare import FundComparisonReport
from mergen.cli.render_analyze import _clip_label, _fmt_money_plain, _hbar, _pct_style
from mergen.i18n import t


def _fmt_inv(start: float | None, end: float | None) -> str:
    if end is None:
        return "-"
    end_s = f"{int(round(end)):,}".replace(",", ".")
    if start is None:
        return end_s
    diff = int(round(end - start))
    diff_s = f"{diff:+,}".replace(",", ".")
    return f"{end_s} ({diff_s})"


def _fmt_pct_plain(val: float | None) -> str:
    if val is None:
        return "-"
    if abs(val) >= 1000.0:
        mult = 1.0 + (val / 100.0)
        return f"{mult:.1f}x"
    return f"{val:+.2f}%"


def _fmt_hhi_plain(val: float, count: int) -> str:
    if count == 0:
        return "-"
    if val < 0.05:
        tag = "dengeli"
    elif val < 0.12:
        tag = "orta"
    else:
        tag = "yoğun"
    return f"{val:.3f} ({tag})"


def compare_report_to_dict(report: FundComparisonReport) -> dict[str, Any]:
    """Serialize `FundComparisonReport` to a JSON-safe dictionary."""
    return asdict(report)


def render_compare_json(report: FundComparisonReport) -> str:
    """Render comparison report as formatted JSON."""
    return json.dumps(compare_report_to_dict(report), ensure_ascii=False, indent=2, default=str)


def render_compare_rich(console: Console, report: FundComparisonReport) -> None:
    """Render a clean, jargon-free 80-column comparison report."""
    lf = report.left
    rt = report.right
    w = report.window

    header_lines = [
        f"[bold cyan]{escape(lf.fund_code)} ↔ {escape(rt.fund_code)}[/bold cyan]  ·  "
        f"{t('compare.title')}",
        f"{t('analyze.period')}: {w.start_iso} → {w.end_iso} ({w.label})  ·  "
        f"{t('analyze.cutoff')}: {w.as_of_iso}",
        f"{escape(lf.fund_code)}: {escape(_clip_label(lf.fund_name, 58))}",
        f"{escape(rt.fund_code)}: {escape(_clip_label(rt.fund_name, 58))}",
    ]
    console.print(Panel("\n".join(header_lines), border_style="cyan", box=box.ROUNDED))

    # 1) Headline summary table (80-col safe)
    console.print(f"\n[bold]{t('compare.sec_summary')}[/bold]")
    s_tbl = Table(box=box.SIMPLE, pad_edge=False, show_header=True, header_style="bold")
    s_tbl.add_column("Gösterge", no_wrap=True)
    s_tbl.add_column(lf.fund_code, justify="right")
    s_tbl.add_column(rt.fund_code, justify="right")

    s_tbl.add_row("Profil", escape(lf.profile_label), escape(rt.profile_label))
    s_tbl.add_row(
        "Dönem Getirisi",
        _pct_style(lf.nav_summary.pct_change),
        _pct_style(rt.nav_summary.pct_change),
    )
    l_aum_val = _fmt_money_plain(lf.aum_summary.end_value)
    l_aum_pct = _fmt_pct_plain(lf.aum_summary.pct_change)
    r_aum_val = _fmt_money_plain(rt.aum_summary.end_value)
    r_aum_pct = _fmt_pct_plain(rt.aum_summary.pct_change)
    s_tbl.add_row("Fon Büyüklüğü", f"{l_aum_val} ({l_aum_pct})", f"{r_aum_val} ({r_aum_pct})")
    s_tbl.add_row(
        "Yatırımcı Sayısı",
        _fmt_inv(lf.investor_summary.start_value, lf.investor_summary.end_value),
        _fmt_inv(rt.investor_summary.start_value, rt.investor_summary.end_value),
    )
    s_tbl.add_row(
        "Son Rapor Tarihi",
        lf.snapshot_date or "-",
        rt.snapshot_date or "-",
    )
    s_tbl.add_row(
        "Kıymet Sayısı",
        str(lf.holding_count) if lf.holding_count else "-",
        str(rt.holding_count) if rt.holding_count else "-",
    )
    s_tbl.add_row(
        "İlk 5 Pay Toplamı",
        f"%{lf.top5_weight_pct:.1f}" if lf.holding_count else "-",
        f"%{rt.top5_weight_pct:.1f}" if rt.holding_count else "-",
    )
    s_tbl.add_row(
        "Yoğunlaşma (HHI)",
        _fmt_hhi_plain(lf.hhi, lf.holding_count),
        _fmt_hhi_plain(rt.hhi, rt.holding_count),
    )
    console.print(s_tbl)
    if report.return_spread_pts is not None:
        console.print(
            f"[dim]Dönem getirisi farkı ({escape(lf.fund_code)} - {escape(rt.fund_code)}): "
            f"{report.return_spread_pts:+.2f} puan[/dim]"
        )

    # 2) Similarity & movement alignment panel (plain Turkish)
    sim_lines: list[str] = []
    if report.cosine_similarity is not None:
        bar = _hbar(report.cosine_similarity, 1.0, width=10)
        sim_lines.append(
            f"[bold]Sepet Benzerliği:[/bold] {bar} [bold]{report.cosine_similarity:.2f}[/bold]"
            " / 1.00  [dim](0=ayrı, 1=aynı sepet)[/dim]"
        )
    else:
        sim_lines.append("[bold]Sepet Benzerliği:[/bold] - [dim](eksik rapor)[/dim]")

    if report.weight_overlap_pct is not None:
        sim_lines.append(
            f"[bold]Ortak Ağırlık:[/bold] %{report.weight_overlap_pct:.1f}  "
            f"[dim](her 100 TL'nin ~{report.weight_overlap_pct:.1f} TL'si ortak kıymette)[/dim]"
        )
    sim_lines.append(
        f"[bold]Kıymet Dağılımı:[/bold] {report.shared_count} ortak · "
        f"yalnızca {escape(lf.fund_code)}: {report.left_only_count} · "
        f"yalnızca {escape(rt.fund_code)}: {report.right_only_count}"
    )
    if report.return_correlation is not None:
        sim_lines.append(
            f"[bold]Getiri Uyumu:[/bold] [bold]{report.return_correlation:+.2f}[/bold] "
            f"({report.aligned_return_days} ortak gün)  "
            "[dim](-1=ters, 0=bağımsız, +1=birlikte)[/dim]"
        )
    else:
        sim_lines.append(
            f"[bold]Getiri Uyumu:[/bold] - [dim]({report.aligned_return_days} ortak gün)[/dim]"
        )

    console.print(
        Panel(
            "\n".join(sim_lines),
            title=t("compare.sec_similarity"),
            border_style="blue",
            box=box.ROUNDED,
        )
    )

    # 3) Shared holdings table (capped at top 12 for crisp console readability)
    next_sec = 3
    if report.shared_holdings:
        console.print(f"\n[bold]{next_sec}) {t('compare.sec_shared')}[/bold]")
        next_sec += 1
        sh_tbl = Table(box=box.SIMPLE, pad_edge=False, show_header=True, header_style="bold")
        sh_tbl.add_column("Kod", style="cyan", no_wrap=True)
        sh_tbl.add_column("Kıymet")
        sh_tbl.add_column(f"{lf.fund_code} %", justify="right", no_wrap=True)
        sh_tbl.add_column(f"{rt.fund_code} %", justify="right", no_wrap=True)
        sh_tbl.add_column("Ortak %", justify="right", no_wrap=True)

        shown = report.shared_holdings[:12]
        for row in shown:
            sh_tbl.add_row(
                escape(row.ticker),
                escape(_clip_label(row.name, 26)),
                f"{row.left_weight_pct:.2f}",
                f"{row.right_weight_pct:.2f}",
                f"{row.overlap_weight_pct:.2f}",
            )
        console.print(sh_tbl)
        extra = len(report.shared_holdings) - len(shown)
        if extra > 0:
            console.print(f"[dim]...ve {extra} ortak kıymet daha (--format json/markdown).[/dim]")

    # Top unique holdings per fund (numbered sequentially with no gaps)
    if report.top_left_only or report.top_right_only:
        console.print(f"\n[bold]{next_sec}) {t('compare.sec_unique')}[/bold]")
        u_tbl = Table(box=box.SIMPLE, pad_edge=False, show_header=True, header_style="bold")
        u_tbl.add_column(f"Yalnızca {lf.fund_code}", no_wrap=True)
        u_tbl.add_column("%", justify="right", no_wrap=True)
        u_tbl.add_column(f"Yalnızca {rt.fund_code}", no_wrap=True)
        u_tbl.add_column("%", justify="right", no_wrap=True)
        rows_n = max(len(report.top_left_only), len(report.top_right_only))
        for idx in range(rows_n):
            l_item = report.top_left_only[idx] if idx < len(report.top_left_only) else None
            r_item = report.top_right_only[idx] if idx < len(report.top_right_only) else None
            u_tbl.add_row(
                escape(_clip_label(f"{l_item.ticker} · {l_item.name}", 28)) if l_item else "-",
                f"{l_item.weight_pct:.2f}" if l_item else "-",
                escape(_clip_label(f"{r_item.ticker} · {r_item.name}", 28)) if r_item else "-",
                f"{r_item.weight_pct:.2f}" if r_item else "-",
            )
        console.print(u_tbl)

    for note in report.notes:
        console.print(f"[yellow]Not:[/yellow] {escape(note)}")
    console.print(f"\n[dim]{t('analyze.neutral_disclaimer')}[/dim]")


def render_compare_markdown(report: FundComparisonReport) -> str:
    """Render comparison report as concise Markdown."""
    lf = report.left
    rt = report.right
    w = report.window
    lines = [
        f"# {lf.fund_code} ↔ {rt.fund_code} — Fon Karşılaştırması",
        "",
        f"- **Ortak dönem:** `{w.start_iso}` → `{w.end_iso}` (`{w.label}`)",
        f"- **Veri kesiti (`as_of`):** `{w.as_of_iso}`",
        f"- **{lf.fund_code}:** {lf.fund_name} ({lf.profile_label})",
        f"- **{rt.fund_code}:** {rt.fund_name} ({rt.profile_label})",
        "",
        "## 1) Özet Karşılaştırma",
        "",
        f"| Gösterge | {lf.fund_code} | {rt.fund_code} |",
        "| :--- | ---: | ---: |",
        f"| Profil | {lf.profile_label} | {rt.profile_label} |",
        f"| Dönem Getirisi | {_fmt_pct_plain(lf.nav_summary.pct_change)} | "
        f"{_fmt_pct_plain(rt.nav_summary.pct_change)} |",
        f"| Fon Büyüklüğü | {_fmt_money_plain(lf.aum_summary.end_value)} "
        f"({_fmt_pct_plain(lf.aum_summary.pct_change)}) | "
        f"{_fmt_money_plain(rt.aum_summary.end_value)} "
        f"({_fmt_pct_plain(rt.aum_summary.pct_change)}) |",
    ]
    l_inv = _fmt_inv(lf.investor_summary.start_value, lf.investor_summary.end_value)
    r_inv = _fmt_inv(rt.investor_summary.start_value, rt.investor_summary.end_value)
    lines.extend([
        f"| Yatırımcı Sayısı | {l_inv} | {r_inv} |",
        f"| Son Rapor Tarihi | {lf.snapshot_date or '-'} | {rt.snapshot_date or '-'} |",
        f"| Kıymet Sayısı | {lf.holding_count} | {rt.holding_count} |",
        f"| İlk 5 Pay Toplamı | %{lf.top5_weight_pct:.1f} | %{rt.top5_weight_pct:.1f} |",
        f"| Yoğunlaşma (HHI) | {_fmt_hhi_plain(lf.hhi, lf.holding_count)} | "
        f"{_fmt_hhi_plain(rt.hhi, rt.holding_count)} |",
        "",
        "## 2) Benzerlik ve Hareket Uyumu",
        "",
        f"- **Sepet Benzerliği (kosinüs):** "
        f"{f'{report.cosine_similarity:.3f}' if report.cosine_similarity is not None else '-'}",
        f"- **Ortak Ağırlık:** "
        f"{f'%{report.weight_overlap_pct:.2f}' if report.weight_overlap_pct is not None else '-'}",
        f"- **Kıymet Dağılımı:** {report.shared_count} ortak, "
        f"yalnızca {lf.fund_code}: {report.left_only_count}, "
        f"yalnızca {rt.fund_code}: {report.right_only_count}",
        f"- **Günlük Getiri Uyumu:** "
        f"{f'{report.return_correlation:+.3f}' if report.return_correlation is not None else '-'} "
        f"({report.aligned_return_days} ortak iş günü)",
    ])
    if report.shared_holdings:
        lines.extend(
            [
                "",
                "## 3) Ortak Kıymetler",
                "",
                f"| Kod | Kıymet | {lf.fund_code} % | {rt.fund_code} % | Ortak % |",
                "| :--- | :--- | ---: | ---: | ---: |",
            ]
        )
        for row in report.shared_holdings:
            lines.append(
                f"| {row.ticker} | {row.name} | {row.left_weight_pct:.2f} | "
                f"{row.right_weight_pct:.2f} | {row.overlap_weight_pct:.2f} |"
            )
    if report.notes:
        lines.append("")
        for note in report.notes:
            lines.append(f"> Not: {note}")
    lines.extend(["", f"_{t('analyze.neutral_disclaimer')}_", ""])
    return "\n".join(lines)
