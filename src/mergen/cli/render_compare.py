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

from mergen.analysis.compare import FundComparisonReport, MultiFundComparisonReport
from mergen.cli.render_analyze import (
    _clip_label,
    _fmt_money,
    _fmt_money_plain,
    _hbar,
    _pct_style,
    _short_ticker_chip,
)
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
        tag = t("compare.hhi_low")
    elif val < 0.12:
        tag = t("compare.hhi_mid")
    else:
        tag = t("compare.hhi_high")
    return f"{val:.3f} ({tag})"


def _fmt_spk_cell(total: int, sanctions: int) -> str:
    if sanctions > 0:
        return t("compare.spk_sanc_fmt", total=total, sanc=sanctions)
    return str(total)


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
    s_tbl.add_column(t("compare.col_metric"), no_wrap=True)
    s_tbl.add_column(lf.fund_code, justify="right")
    s_tbl.add_column(rt.fund_code, justify="right")

    s_tbl.add_row(t("compare.row_profile"), escape(lf.profile_label), escape(rt.profile_label))
    s_tbl.add_row(
        t("compare.row_period_return"),
        _pct_style(lf.nav_summary.pct_change),
        _pct_style(rt.nav_summary.pct_change),
    )
    l_aum_val = _fmt_money_plain(lf.aum_summary.end_value)
    l_aum_pct = _fmt_pct_plain(lf.aum_summary.pct_change)
    r_aum_val = _fmt_money_plain(rt.aum_summary.end_value)
    r_aum_pct = _fmt_pct_plain(rt.aum_summary.pct_change)
    s_tbl.add_row(
        t("compare.row_fund_size"), f"{l_aum_val} ({l_aum_pct})", f"{r_aum_val} ({r_aum_pct})"
    )
    s_tbl.add_row(
        t("compare.row_investors"),
        _fmt_inv(lf.investor_summary.start_value, lf.investor_summary.end_value),
        _fmt_inv(rt.investor_summary.start_value, rt.investor_summary.end_value),
    )
    s_tbl.add_row(
        t("compare.row_last_report"),
        lf.snapshot_date or "-",
        rt.snapshot_date or "-",
    )
    s_tbl.add_row(
        t("compare.row_holding_count"),
        str(lf.holding_count) if lf.holding_count else "-",
        str(rt.holding_count) if rt.holding_count else "-",
    )
    s_tbl.add_row(
        t("compare.row_top5_sum"),
        f"%{lf.top5_weight_pct:.1f}" if lf.holding_count else "-",
        f"%{rt.top5_weight_pct:.1f}" if rt.holding_count else "-",
    )
    s_tbl.add_row(
        t("compare.row_hhi_label"),
        _fmt_hhi_plain(lf.hhi, lf.holding_count),
        _fmt_hhi_plain(rt.hhi, rt.holding_count),
    )
    console.print(s_tbl)
    if report.return_spread_pts is not None:
        spread_txt = t(
            "compare.spread_fmt",
            left=lf.fund_code,
            right=rt.fund_code,
            spread=report.return_spread_pts,
        )
        console.print(f"[dim]{escape(spread_txt)}[/dim]")

    # 2) Similarity & movement alignment panel
    sim_lines: list[str] = []
    if report.cosine_similarity is not None:
        bar = _hbar(report.cosine_similarity, 1.0, width=10)
        sim_lines.append(
            f"[bold]{t('compare.sim_basket')}:[/bold] {bar} "
            f"[bold]{report.cosine_similarity:.2f}[/bold] / 1.00  "
            f"[dim]{t('compare.sim_basket_note')}[/dim]"
        )
    else:
        sim_lines.append(
            f"[bold]{t('compare.sim_basket')}:[/bold] - "
            f"[dim]{t('compare.sim_missing_report')}[/dim]"
        )

    if report.weight_overlap_pct is not None:
        sim_lines.append(
            f"[bold]{t('compare.sim_overlap')}:[/bold] %{report.weight_overlap_pct:.1f}  "
            f"[dim]{t('compare.sim_overlap_note', pct=report.weight_overlap_pct)}[/dim]"
        )
    sim_lines.append(
        f"[bold]{t('compare.sim_dist')}:[/bold] "
        + escape(
            t(
                "compare.sim_dist_fmt",
                shared=report.shared_count,
                left=lf.fund_code,
                lcnt=report.left_only_count,
                right=rt.fund_code,
                rcnt=report.right_only_count,
            )
        )
    )
    if report.return_correlation is not None:
        sim_lines.append(
            f"[bold]{t('compare.sim_corr')}:[/bold] "
            f"[bold]{report.return_correlation:+.2f}[/bold] "
            f"({t('compare.sim_days', days=report.aligned_return_days)})  "
            f"[dim]{t('compare.sim_corr_note')}[/dim]"
        )
    else:
        sim_lines.append(
            f"[bold]{t('compare.sim_corr')}:[/bold] - "
            f"[dim]({t('compare.sim_days', days=report.aligned_return_days)})[/dim]"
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
        sh_tbl.add_column(t("compare.col_code"), style="cyan", no_wrap=True)
        sh_tbl.add_column(t("compare.col_asset"))
        sh_tbl.add_column(f"{lf.fund_code} %", justify="right", no_wrap=True)
        sh_tbl.add_column(f"{rt.fund_code} %", justify="right", no_wrap=True)
        sh_tbl.add_column(t("compare.col_common_pct"), justify="right", no_wrap=True)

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
            console.print(f"[dim]{t('compare.more_shared', count=extra)}[/dim]")

    # Top unique holdings per fund (numbered sequentially with no gaps)
    if report.top_left_only or report.top_right_only:
        console.print(f"\n[bold]{next_sec}) {t('compare.sec_unique')}[/bold]")
        u_tbl = Table(box=box.SIMPLE, pad_edge=False, show_header=True, header_style="bold")
        u_tbl.add_column(t("compare.only_left", code=lf.fund_code), no_wrap=True)
        u_tbl.add_column("%", justify="right", no_wrap=True)
        u_tbl.add_column(t("compare.only_right", code=rt.fund_code), no_wrap=True)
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
        console.print(f"[yellow]{t('compare.note_prefix')}:[/yellow] {escape(note)}")
    console.print(f"\n[dim]{t('analyze.neutral_disclaimer')}[/dim]")


def render_compare_markdown(report: FundComparisonReport) -> str:
    """Render comparison report as concise Markdown."""
    lf = report.left
    rt = report.right
    w = report.window
    lines = [
        f"# {lf.fund_code} ↔ {rt.fund_code} — {t('compare.title')}",
        "",
        f"- **{t('compare.md_common_period')}:** `{w.start_iso}` → `{w.end_iso}` (`{w.label}`)",
        f"- **{t('compare.md_cutoff')} (`as_of`):** `{w.as_of_iso}`",
        f"- **{lf.fund_code}:** {lf.fund_name} ({lf.profile_label})",
        f"- **{rt.fund_code}:** {rt.fund_name} ({rt.profile_label})",
        "",
        f"## {t('compare.sec_summary')}",
        "",
        f"| {t('compare.col_metric')} | {lf.fund_code} | {rt.fund_code} |",
        "| :--- | ---: | ---: |",
        f"| {t('compare.row_profile')} | {lf.profile_label} | {rt.profile_label} |",
        f"| {t('compare.row_period_return')} | {_fmt_pct_plain(lf.nav_summary.pct_change)} | "
        f"{_fmt_pct_plain(rt.nav_summary.pct_change)} |",
        f"| {t('compare.row_fund_size')} | {_fmt_money_plain(lf.aum_summary.end_value)} "
        f"({_fmt_pct_plain(lf.aum_summary.pct_change)}) | "
        f"{_fmt_money_plain(rt.aum_summary.end_value)} "
        f"({_fmt_pct_plain(rt.aum_summary.pct_change)}) |",
    ]
    l_inv = _fmt_inv(lf.investor_summary.start_value, lf.investor_summary.end_value)
    r_inv = _fmt_inv(rt.investor_summary.start_value, rt.investor_summary.end_value)
    lines.extend([
        f"| {t('compare.row_investors')} | {l_inv} | {r_inv} |",
        f"| {t('compare.row_last_report')} | {lf.snapshot_date or '-'} | "
        f"{rt.snapshot_date or '-'} |",
        f"| {t('compare.row_holding_count')} | {lf.holding_count} | {rt.holding_count} |",
        f"| {t('compare.row_top5_sum')} | %{lf.top5_weight_pct:.1f} | %{rt.top5_weight_pct:.1f} |",
        f"| {t('compare.row_hhi_label')} | {_fmt_hhi_plain(lf.hhi, lf.holding_count)} | "
        f"{_fmt_hhi_plain(rt.hhi, rt.holding_count)} |",
        "",
        f"## {t('compare.sec_similarity')}",
        "",
        f"- **{t('compare.sim_basket')}:** "
        f"{f'{report.cosine_similarity:.3f}' if report.cosine_similarity is not None else '-'}",
        f"- **{t('compare.sim_overlap')}:** "
        f"{f'%{report.weight_overlap_pct:.2f}' if report.weight_overlap_pct is not None else '-'}",
        f"- **{t('compare.sim_dist')}:** "
        + t(
            "compare.sim_dist_fmt",
            shared=report.shared_count,
            left=lf.fund_code,
            lcnt=report.left_only_count,
            right=rt.fund_code,
            rcnt=report.right_only_count,
        ),
        f"- **{t('compare.sim_corr')}:** "
        f"{f'{report.return_correlation:+.3f}' if report.return_correlation is not None else '-'} "
        f"({t('compare.sim_days', days=report.aligned_return_days)})",
    ])
    if report.shared_holdings:
        lines.extend(
            [
                "",
                f"## 3) {t('compare.sec_shared')}",
                "",
                f"| {t('compare.col_code')} | {t('compare.col_asset')} | {lf.fund_code} % | "
                f"{rt.fund_code} % | {t('compare.col_common_pct')} |",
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
            lines.append(f"> {t('compare.note_prefix')}: {note}")
    lines.extend(["", f"_{t('analyze.neutral_disclaimer')}_", ""])
    return "\n".join(lines)


def multi_compare_report_to_dict(report: MultiFundComparisonReport) -> dict[str, Any]:
    """Serialize `MultiFundComparisonReport` to a JSON-safe dictionary."""
    return asdict(report)


def render_multi_compare_json(report: MultiFundComparisonReport) -> str:
    """Render multi-fund comparison matrix as formatted JSON."""
    return json.dumps(
        multi_compare_report_to_dict(report), ensure_ascii=False, indent=2, default=str
    )


def _short_profile_label(label: str) -> str:
    low = label.lower()
    if "katılım" in low and "hisse" in low:
        return t("profile.short_participation_equity")
    if "katılım" in low and ("maden" in low or "altın" in low):
        return t("profile.short_participation_gold")
    if "maden" in low or "altın" in low:
        return t("profile.short_gold")
    if "yabancı" in low:
        return t("profile.short_foreign_equity")
    if "para piyasası" in low:
        return t("profile.short_money_market")
    if "hisse" in low:
        return t("profile.short_equity")
    return _clip_label(label, 14)


def _fmt_max_holding(
    code: str | None,
    pct: float | None,
    isin: str | None,
) -> str:
    if not code or pct is None:
        return "-"
    chip = _short_ticker_chip(code, isin)
    return f"{chip} %{pct:.1f}"


def render_multi_compare_rich(console: Console, report: MultiFundComparisonReport) -> None:
    """Render 80-col transpose comparison matrix (metrics as rows, funds as columns)."""
    w = report.window
    codes = " · ".join(f.fund_code for f in report.funds)
    header_lines = [
        f"[bold cyan]{escape(codes)}[/bold cyan]  ·  {t('compare.multi_title')}",
        f"{t('analyze.period')}: {w.start_iso} → {w.end_iso} ({w.label})  ·  "
        f"{t('analyze.cutoff')}: {w.as_of_iso}",
    ]
    if report.cpi_period_pct is not None and report.cpi_from_date and report.cpi_to_date:
        header_lines.append(
            f"{t('compare.cpi_ref')}: {report.cpi_period_pct:+.1f}% "
            f"({report.cpi_from_date[:7]}→{report.cpi_to_date[:7]})"
        )
    for f in report.funds:
        header_lines.append(
            f"[bold]{escape(f.fund_code)}:[/bold] {escape(_clip_label(f.fund_name, 56))}"
        )
    console.print(Panel("\n".join(header_lines), border_style="cyan", box=box.ROUNDED))

    # Chunk at 4 funds per table when >5 funds so columns stay crisp inside 80-col terminals.
    chunk_size = 5 if len(report.funds) <= 5 else 4
    halt_txt = t("compare.halt_label")
    for start_idx in range(0, len(report.funds), chunk_size):
        chunk = report.funds[start_idx : start_idx + chunk_size]
        tbl = Table(box=box.SIMPLE, pad_edge=False, show_header=True, header_style="bold")
        tbl.add_column(t("compare.col_metric"), style="bold", no_wrap=True)
        for f in chunk:
            tbl.add_column(f.fund_code, justify="right", no_wrap=True)

        tbl.add_row(
            t("compare.row_profile"),
            *(escape(_short_profile_label(f.profile_label)) for f in chunk),
        )
        tbl.add_row(
            t("compare.row_nominal_return"),
            *(
                f"[yellow]{halt_txt}[/yellow]"
                if (f.nominal_return_pct is None and f.zero_value_date is not None)
                else _pct_style(f.nominal_return_pct)
                for f in chunk
            ),
        )
        tbl.add_row(t("compare.row_real_return"), *(_pct_style(f.real_return_pct) for f in chunk))
        tbl.add_row(
            t("compare.row_max_dd"),
            *(
                f"{f.max_drawdown_pct:.1f}%" if f.max_drawdown_pct is not None else "-"
                for f in chunk
            ),
        )
        tbl.add_row(
            t("compare.row_pos_days"),
            *(
                f"%{f.positive_day_pct:.1f}" if f.positive_day_pct is not None else "-"
                for f in chunk
            ),
        )
        tbl.add_row(
            t("compare.row_daily_vol"),
            *(
                f"%{f.daily_volatility_pct:.2f}" if f.daily_volatility_pct is not None else "-"
                for f in chunk
            ),
        )
        tbl.add_row(
            t("compare.row_bist_beta"),
            *(f"{f.bist100_beta:.2f}" if f.bist100_beta is not None else "-" for f in chunk),
        )
        tbl.add_row(
            t("compare.row_net_flow"),
            *(_fmt_money(f.net_flow_try) if f.net_flow_try is not None else "-" for f in chunk),
        )
        tbl.add_row(
            t("compare.row_top5_pct"),
            *(
                f"%{f.top5_weight_pct:.1f}" if f.top5_weight_pct is not None else "-"
                for f in chunk
            ),
        )
        tbl.add_row(
            t("compare.row_max_single"),
            *(
                escape(
                    _fmt_max_holding(
                        f.max_single_holding_code,
                        f.max_single_holding_pct,
                        f.max_single_holding_isin,
                    )
                )
                for f in chunk
            ),
        )
        tbl.add_row(
            "HHI",
            *(f"{f.hhi:.3f}" if f.hhi is not None else "-" for f in chunk),
        )
        tbl.add_row(
            t("compare.row_mgmt_fee"),
            *(
                f"%{f.mgmt_fee_annual_pct:.2f}" if f.mgmt_fee_annual_pct is not None else "-"
                for f in chunk
            ),
        )
        tbl.add_row(
            t("compare.row_spk_bulletin"),
            *(_fmt_spk_cell(f.spk_count, f.spk_sanction_count) for f in chunk),
        )
        tbl.add_row(
            t("compare.row_flow_div"),
            *(t("compare.div_days_fmt", count=f.divergence_count) for f in chunk),
        )
        console.print(tbl)

    for note in report.notes:
        console.print(f"[yellow]{t('compare.note_prefix')}:[/yellow] {escape(note)}")
    console.print(f"\n[dim]{t('analyze.neutral_disclaimer')}[/dim]")


def render_multi_compare_markdown(report: MultiFundComparisonReport) -> str:
    """Render multi-fund comparison matrix as Markdown."""
    w = report.window
    header_codes = " · ".join(f.fund_code for f in report.funds)
    cols_hdr = " | ".join(f.fund_code for f in report.funds)
    cols_sep = " | ".join("---:" for _ in report.funds)
    halt_txt = t("compare.halt_label")
    lines = [
        f"# {header_codes} — {t('compare.multi_title')}",
        "",
        f"- **{t('compare.md_common_period')}:** `{w.start_iso}` → `{w.end_iso}` (`{w.label}`)",
        f"- **{t('compare.md_cutoff')} (`as_of`):** `{w.as_of_iso}`",
        "",
        f"| {t('compare.col_metric')} | {cols_hdr} |",
        f"| :--- | {cols_sep} |",
        f"| {t('compare.row_profile')} | "
        + " | ".join(f.profile_label for f in report.funds)
        + " |",
        f"| {t('compare.row_nominal_return')} | "
        + " | ".join(
            halt_txt
            if (f.nominal_return_pct is None and f.zero_value_date is not None)
            else _fmt_pct_plain(f.nominal_return_pct)
            for f in report.funds
        )
        + " |",
        f"| {t('compare.row_real_return_cpi')} | "
        + " | ".join(_fmt_pct_plain(f.real_return_pct) for f in report.funds)
        + " |",
        f"| {t('compare.row_max_dd')} | "
        + " | ".join(
            f"{f.max_drawdown_pct:.1f}%" if f.max_drawdown_pct is not None else "-"
            for f in report.funds
        )
        + " |",
        f"| {t('compare.row_pos_days')} | "
        + " | ".join(
            f"%{f.positive_day_pct:.1f}" if f.positive_day_pct is not None else "-"
            for f in report.funds
        )
        + " |",
        f"| {t('compare.row_daily_vol')} | "
        + " | ".join(
            f"%{f.daily_volatility_pct:.2f}" if f.daily_volatility_pct is not None else "-"
            for f in report.funds
        )
        + " |",
        f"| {t('compare.row_bist_beta')} | "
        + " | ".join(
            f"{f.bist100_beta:.2f}" if f.bist100_beta is not None else "-"
            for f in report.funds
        )
        + " |",
        f"| {t('compare.row_net_flow')} | "
        + " | ".join(
            _fmt_money(f.net_flow_try) if f.net_flow_try is not None else "-"
            for f in report.funds
        )
        + " |",
        f"| {t('compare.row_top5_pct')} | "
        + " | ".join(
            f"%{f.top5_weight_pct:.1f}" if f.top5_weight_pct is not None else "-"
            for f in report.funds
        )
        + " |",
        f"| {t('compare.row_max_single')} | "
        + " | ".join(
            _fmt_max_holding(
                f.max_single_holding_code,
                f.max_single_holding_pct,
                f.max_single_holding_isin,
            )
            for f in report.funds
        )
        + " |",
        f"| {t('compare.row_hhi_label')} | "
        + " | ".join(f"{f.hhi:.3f}" if f.hhi is not None else "-" for f in report.funds)
        + " |",
        f"| {t('compare.row_mgmt_fee')} | "
        + " | ".join(
            f"%{f.mgmt_fee_annual_pct:.2f}" if f.mgmt_fee_annual_pct is not None else "-"
            for f in report.funds
        )
        + " |",
        f"| {t('compare.row_spk_bulletin')} | "
        + " | ".join(_fmt_spk_cell(f.spk_count, f.spk_sanction_count) for f in report.funds)
        + " |",
        f"| {t('compare.row_flow_div')} | "
        + " | ".join(t("compare.div_days_fmt", count=f.divergence_count) for f in report.funds)
        + " |",
    ]
    if report.notes:
        lines.append("")
        for note in report.notes:
            lines.append(f"> {t('compare.note_prefix')}: {note}")
    lines.extend(["", f"_{t('analyze.neutral_disclaimer')}_", ""])
    return "\n".join(lines)
