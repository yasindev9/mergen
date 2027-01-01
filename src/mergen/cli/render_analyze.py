"""Investor-friendly Rich console, Markdown, and JSON renderers for `mergen analyze`."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass

from rich import box
from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich.table import Table

from mergen.analysis import compact_chain_nodes
from mergen.analysis.event_chain import (
    classify_spk_badge,
    is_critical_chain_node,
)
from mergen.analysis.portfolio_diff import HoldingChange
from mergen.i18n import get_active_language, t
from mergen.pipeline.analyze_service import AnalyzeReport, report_to_dict

_SPARK_CHARS = "▁▂▃▄▅▆▇█"
_MONTH_SHORT_TR: dict[str, str] = {
    "01": "Oca",
    "02": "Şub",
    "03": "Mar",
    "04": "Nis",
    "05": "May",
    "06": "Haz",
    "07": "Tem",
    "08": "Ağu",
    "09": "Eyl",
    "10": "Eki",
    "11": "Kas",
    "12": "Ara",
}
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
    "tr_tcmb_ppk": "TCMB PPK",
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
_TR_MATURITY_RE = re.compile(r"^TR[TDFSB](\d{2})(\d{2})(\d{2})")
_BULLETIN_PREFIX_RE = re.compile(r"^(SPK\s+\d{4}/\d+)\s*·\s*")
_ROUTINE_BOILERPLATE_RE = re.compile(
    r"^[A-ZÇĞİÖŞÜ]\.\d+\s+Aşağıda\s+ünvanlarına\s+yer\s+verilen\s+",
    re.IGNORECASE,
)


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


def _clip_label(text: str, limit: int) -> str:
    clean = " ".join(text.split())
    if len(clean) <= limit:
        return clean
    cut = clean.rfind(" ", 0, limit)
    if cut < limit // 2:
        cut = limit
    return clean[:cut].rstrip(" ,;:-.") + "…"


def _format_holding_label(ticker: str, name: str, isin: str | None) -> tuple[str, str]:
    """Turn opaque bond/deposit/gold codes into readable investor labels `(code, desc)`."""
    t_up = ticker.strip().upper()
    code_key = (isin or t_up).strip().upper()
    if t_up == "SGOLD995":
        return "Altın", "Fiziki Altın (995/1000)"
    if t_up == "ALTIN.S1":
        return "ALTIN.S1", "Darphane Altın Sertifikası"
    if t_up.startswith("3AYAKADARVD"):
        short_bank = _clip_label(name.replace("KATILIM BANKASI A.Ş.", "Katılım").title(), 26)
        return "Katılma", f"Katılma Hesabı ({short_bank})" if short_bank else "Katılma Hesabı"
    if t_up in ("ZGOLD.F", "GLDTR.F", "ISGLK.F"):
        desc = f"Altın BYF · {_clip_label(name, 22)}" if name and name != t_up else "Altın BYF"
        return t_up, desc

    m = _TR_MATURITY_RE.match(code_key)
    if m:
        dd, mm, yy = m.group(1), m.group(2), m.group(3)
        mat = f"{dd}.{mm}.20{yy}" if 1 <= int(dd) <= 31 and 1 <= int(mm) <= 12 else ""
        if code_key.startswith("TRT"):
            return "DİBS", f"Devlet Tahvili / Bono ({mat})" if mat else "Devlet Tahvili / Bono"
        if code_key.startswith("TRD"):
            return "Kira S.", f"Kamu Kira Sertifikası ({mat})" if mat else "Kamu Kira Sertifikası"
        if code_key.startswith("TRF"):
            return "F.Bono", f"Finansman Bonosu ({mat})" if mat else "Finansman Bonosu"
        if code_key.startswith("TRS"):
            return "Ö.Tahvil", f"Özel Sektör Tahvili ({mat})" if mat else "Özel Sektör Tahvili"
        if code_key.startswith("TRB"):
            return "Bono", f"Hazine Bonosu ({mat})" if mat else "Hazine Bonosu"

    clean_name = re.sub(r"^(GY|GYS)\s+US\s+", "", name.strip())
    clean_name = re.sub(r"\s+", " ", clean_name).strip()
    return t_up, _clip_label(clean_name, 34) if clean_name and clean_name != t_up else "-"


def _short_ticker_chip(ticker: str, isin: str | None) -> str:
    """Short readable token for monthly `Giren (+)` / `Çıkan (-)` and mover lists."""
    t_up = ticker.strip().upper()
    code_key = (isin or t_up).strip().upper()
    m = _TR_MATURITY_RE.match(code_key)
    if m:
        dd, mm, yy = m.group(1), m.group(2), m.group(3)
        suffix = f" {mm}/{yy}" if 1 <= int(dd) <= 31 and 1 <= int(mm) <= 12 else ""
        if code_key.startswith("TRT"):
            return f"DİBS{suffix}"
        if code_key.startswith("TRD"):
            return f"Kira{suffix}"
        if code_key.startswith("TRF"):
            return f"F.Bono{suffix}"
        if code_key.startswith("TRS"):
            return f"Ö.Tahvil{suffix}"
        if code_key.startswith("TRB"):
            return f"Bono{suffix}"
    code, _ = _format_holding_label(ticker, ticker, isin)
    return code


def _clean_event_title(title: str, snippet: str | None) -> str:
    """Replace truncated SPK boilerplate titles with a clear short summary."""
    clean = " ".join(title.split())
    b_match = _BULLETIN_PREFIX_RE.match(clean)
    bulletin = b_match.group(1) if b_match else ""
    body = clean[b_match.end() :] if b_match else clean
    body = _ROUTINE_BOILERPLATE_RE.sub("", body).strip()
    if not body and snippet:
        body = _clip_label(snippet, 72)
    return f"{bulletin} · {body}" if bulletin else body


def _clean_co_title(title: str) -> str:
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
    return ""


def _friendly_source(adapter_id: str) -> str:
    return _SOURCE_LABELS.get(adapter_id, adapter_id)


_MONTH_SHORT_EN: dict[str, str] = {
    "01": "Jan",
    "02": "Feb",
    "03": "Mar",
    "04": "Apr",
    "05": "May",
    "06": "Jun",
    "07": "Jul",
    "08": "Aug",
    "09": "Sep",
    "10": "Oct",
    "11": "Nov",
    "12": "Dec",
}
_ALLOC_LABELS_EN: dict[str, str] = {
    "hs": "Equity",
    "yhs": "Foreign Equity",
    "km": "Precious Metals (Gold)",
    "kmkks": "Gold Lease Cert.",
    "kmbyf": "Gold ETF",
    "yyf": "Investment Fund",
    "vmtl": "Term Deposit (TRY)",
    "khtl": "Participation Acct (TRY)",
    "khd": "Participation Acct (FX)",
    "gsykb": "VC Fund Share",
    "gykb": "RE Fund Share",
    "osks": "Corporate Lease Cert.",
    "kks": "Sovereign Lease Cert.",
    "tpp": "Takasbank Money Market",
    "tr": "Reverse Repo",
    "vm": "Term Deposit",
    "fb": "Commercial Paper",
    "d": "Other",
}
_INDEX_LABELS_EN: dict[str, str] = {
    "TP.MK.G.BILESIK": "BIST 100 Total Return",
    "TP.MK.F.BILESIK": "BIST 100 Price",
    "TP.MK.F.BILESIK.TUM": "BIST All-100 Price",
    "TP.MK.G.BILESIK.TUM": "BIST All-100 Total Return",
    "TP.ALTINPIYASA.KAP02": "BIST Gold (TRY/kg)",
    "TP.ALTINPIYASA.KAP03": "BIST Gold (USD/oz)",
    "TP.DK.USD.A.YTL": "TCMB USD/TRY",
    "TP.DK.EUR.A.YTL": "TCMB EUR/TRY",
}


def _month_short(mm: str) -> str:
    table = _MONTH_SHORT_TR if get_active_language() == "tr" else _MONTH_SHORT_EN
    return table.get(mm, mm)


def _alloc_label(code: str) -> str:
    table = _ALLOC_LABELS if get_active_language() == "tr" else _ALLOC_LABELS_EN
    return table.get(code, code.upper())


def _friendly_index(index_code: str, adjustment: str) -> str:
    is_tr = get_active_language() == "tr"
    table = _INDEX_LABELS if is_tr else _INDEX_LABELS_EN
    if index_code in table:
        return table[index_code]
    if is_tr:
        return f"{index_code} ({'Getiri' if adjustment == 'total_return' else 'Fiyat'})"
    return f"{index_code} ({'Total Return' if adjustment == 'total_return' else 'Price'})"


def _window_display(label: str) -> str:
    key = f"analyze.win_{label}"
    val = t(key)
    return val if val != key else label


@dataclass(frozen=True)
class _DisplayEvent:
    date: str
    ticker: str
    is_fund: bool
    badge: str
    is_critical: bool
    title: str
    context: str | None
    snippet: str | None
    ref_ids: tuple[str, ...]
    node_type: str


def _collect_display_events(
    report: AnalyzeReport,
    *,
    max_chains: int,
) -> tuple[list[_DisplayEvent], int, int]:
    """Flatten chains into priority-sorted investor events + counts of hidden routine items."""
    items: list[_DisplayEvent] = []
    hidden_spk = 0
    hidden_oda = 0
    seen_spk_bullets: set[tuple[str, str, str]] = set()

    active_chains = [
        ch
        for ch in report.event_chains
        if ch.nodes and (ch.is_fund or ch.spk_matched_count > 0 or ch.disclosure_count > 0)
    ][: max(max_chains, 12)]

    for ch in active_chains:
        collapsed = compact_chain_nodes(ch.nodes)
        for node in collapsed:
            if node.node_type.startswith("pdr_"):
                continue
            if node.node_type == "spk_review":
                continue
            all_refs = node.ref_ids or ((node.ref_id,) if node.ref_id else ())
            crit = is_critical_chain_node(node, is_fund_chain=ch.is_fund)
            if node.node_type == "kap_oda":
                if not crit:
                    hidden_oda += node.repeat_count
                    continue
                badge = classify_spk_badge(node.title, node.snippet or "")
                items.append(
                    _DisplayEvent(
                        date=node.date,
                        ticker=ch.ticker,
                        is_fund=ch.is_fund,
                        badge=badge if badge != "KARAR" else "KAP",
                        is_critical=True,
                        title=_clip_label(node.title, 108),
                        context=None,
                        snippet=None,
                        ref_ids=all_refs,
                        node_type="kap_oda",
                    )
                )
                continue

            if not crit:
                hidden_spk += node.repeat_count
                continue

            # Deduplicate identical bulletin date+ticker+badge rows (prose vs table).
            badge = classify_spk_badge(node.title, node.snippet or "")
            dedup_key = (ch.ticker, node.date, badge)
            if dedup_key in seen_spk_bullets and badge in (
                "DÖNÜŞÜM",
                "FON TASFİYE İZNİ",
                "BORÇLANMA",
            ):
                hidden_spk += 1
                continue
            seen_spk_bullets.add(dedup_key)

            items.append(
                _DisplayEvent(
                    date=node.date,
                    ticker=ch.ticker,
                    is_fund=ch.is_fund,
                    badge=badge,
                    is_critical=crit,
                    title=_clean_event_title(node.title, node.snippet),
                    context=node.portfolio_context,
                    snippet=node.snippet,
                    ref_ids=all_refs,
                    node_type="spk_matched",
                )
            )

    # Sort: direct fund events first when sanction/liquidation, then newest critical events first.
    items.sort(
        key=lambda e: (
            0 if (e.is_fund and e.context and "yer alıyor" in e.context) else 1,
            0 if (e.context and "çıkmıştı" in e.context) else 1,
            e.date,
            e.ticker,
        )
    )
    return items, hidden_spk, hidden_oda


def _fmt_tickers(changes: tuple[HoldingChange, ...], *, prefix: str, color: str) -> str:
    if not changes:
        return "[dim]-[/dim]"
    seen: list[str] = []
    for c in changes:
        chip = _short_ticker_chip(c.ticker, c.isin)
        if chip not in seen:
            seen.append(chip)
    shown = [f"[{color}]{prefix}{escape(tok)}[/{color}]" for tok in seen[:4]]
    if len(seen) > 4:
        shown.append(f"[dim]+{len(seen) - 4}[/dim]")
    return ", ".join(shown)


def _human_anomaly_line(date_str: str, drivers: tuple[str, ...], median_flow: float | None) -> str:
    clean_parts: list[str] = []
    for drv in drivers:
        fixed = drv.replace("B TL", " bin TL")
        if fixed.startswith("net akış -"):
            val_txt = fixed.removeprefix("net akış ")
            base = f" (tipik: {_fmt_money(median_flow)})" if median_flow is not None else ""
            clean_parts.append(f"olağan dışı para çıkışı {val_txt}{base}")
        elif fixed.startswith("net akış +"):
            val_txt = fixed.removeprefix("net akış ")
            base = f" (tipik: {_fmt_money(median_flow)})" if median_flow is not None else ""
            clean_parts.append(f"olağan dışı para girişi {val_txt}{base}")
        elif fixed.startswith("yatırımcı "):
            clean_parts.append(f"yatırımcı {fixed.removeprefix('yatırımcı ')} kişi")
        elif fixed.startswith("getiri "):
            clean_parts.append(f"günlük fiyat {fixed.removeprefix('getiri ')}")
        elif fixed.startswith("artık "):
            clean_parts.append(f"piyasadan ayrışma {fixed.removeprefix('artık ')}")
        else:
            clean_parts.append(fixed)
    return f"  • {date_str} · " + " · ".join(clean_parts)


def render_rich(
    console: Console,
    report: AnalyzeReport,
    *,
    max_chains: int = 8,
    max_oda_per_entity: int = 4,
    verbose: bool = False,
) -> None:
    """Render clean, jargon-free 5-section investor report with dim navigation hints."""
    del max_oda_per_entity
    code = report.fund_code

    # ── Header card ──────────────────────────────────────────────────────────
    health_parts: list[str] = []
    for h in report.adapter_health:
        label = _friendly_source(h.adapter_id)
        if h.last_error_code == "unresolved_isin":
            health_parts.append(f"[yellow]{escape(label)} (eksik)[/yellow]")
        elif h.health_status == "rejected":
            health_parts.append(f"[red]{escape(label)} ✗[/red]")
        elif h.health_status == "ok":
            health_parts.append(f"[green]{escape(label)} ✓[/green]")
        else:
            health_parts.append(f"[red]{escape(label)} ({escape(h.health_status)})[/red]")
    health_line = " · ".join(health_parts) if health_parts else "-"

    header_lines = [
        f"[bold cyan]{escape(code)}[/bold cyan] · {escape(report.fund_name)}",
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
            title=f"mergen · {escape(code)}",
            border_style="yellow" if report.warnings else "cyan",
        )
    )

    # ── Öne Çıkanlar / Highlights ────────────────────────────────────────────
    if report.highlights:
        hl_lines = [f"• {escape(bullet)}" for bullet in report.highlights]
        console.print(
            Panel.fit(
                "\n".join(hl_lines),
                title=t("analyze.sec_highlights"),
                border_style="green",
            )
        )

    # ── 1) Period Summary, Monthly Returns, and Benchmark Comparison ─────────
    sum_tbl = Table(
        title=t("analyze.sec_summary_v2"),
        show_header=True,
        header_style="bold",
        box=box.SIMPLE,
        pad_edge=False,
    )
    sum_tbl.add_column(t("analyze.col_metric"), style="bold", min_width=15)
    sum_tbl.add_column(t("analyze.col_start"), justify="right", no_wrap=True)
    sum_tbl.add_column(t("analyze.col_end"), justify="right", no_wrap=True)
    sum_tbl.add_column(t("analyze.col_change"), justify="right")
    sum_tbl.add_column(t("analyze.col_trend"), no_wrap=True)

    nav = report.metrics.nav
    aum = report.metrics.aum
    inv = report.metrics.investors
    flow = report.metrics.net_flow
    halt_lbl = t("analyze.halt_label")
    nav_chg = (
        f"[yellow]{halt_lbl}[/yellow]"
        if (nav.pct_change is None and nav.zero_value_date is not None)
        else _pct_style(nav.pct_change)
    )
    aum_chg = (
        f"[yellow]{halt_lbl}[/yellow]"
        if (aum.pct_change is None and aum.zero_value_date is not None)
        else _pct_style(aum.pct_change)
    )
    sum_tbl.add_row(
        t("analyze.metric_nav"),
        _fmt_num(nav.start_value, decimals=4, suffix=" TL"),
        _fmt_num(nav.end_value, decimals=4, suffix=" TL"),
        nav_chg,
        f"[cyan]{_sparkline(nav.sparkline_values)}[/cyan]",
    )
    sum_tbl.add_row(
        t("analyze.metric_aum"),
        _fmt_money_plain(aum.start_value),
        _fmt_money_plain(aum.end_value),
        aum_chg,
        f"[cyan]{_sparkline(aum.sparkline_values)}[/cyan]",
    )
    sum_tbl.add_row(
        t("analyze.metric_investors"),
        _fmt_num(inv.start_value, decimals=0),
        _fmt_num(inv.end_value, decimals=0),
        _pct_style(inv.pct_change),
        f"[cyan]{_sparkline(inv.sparkline_values)}[/cyan]",
    )
    if flow.status == "ok":
        flow_color = "green" if (flow.total_flow_try or 0) >= 0 else "red"
        sum_tbl.add_row(
            t("analyze.metric_flow"),
            "-",
            "-",
            f"[{flow_color}]{_fmt_money(flow.total_flow_try)}[/{flow_color}]",
            f"[dim]{t('analyze.workdays_fmt', days=flow.days_counted)}[/dim]",
        )
    console.print(sum_tbl)

    if nav.monthly_returns:
        m_parts: list[str] = []
        for mr in nav.monthly_returns:
            m_lbl = _month_short(mr.month[5:7])
            col = "green" if mr.return_pct > 0 else ("red" if mr.return_pct < 0 else "white")
            m_parts.append(f"{m_lbl} [{col}]{mr.return_pct:+.1f}%[/{col}]")
        console.print(f"  [bold]{t('analyze.monthly_return')}:[/bold] " + " · ".join(m_parts))

    if report.metrics.latest_asset_mix:
        shown_mix = [
            (k, v) for k, v in report.metrics.latest_asset_mix.items() if abs(v) >= 0.5
        ][:4]
        if shown_mix:
            mix_parts = [
                (
                    f"{_alloc_label(k)} %{v:.1f} "
                    f"[cyan]{_hbar(v, 100.0, width=7)}[/cyan]"
                )
                for k, v in shown_mix
            ]
            console.print(f"  [bold]{t('analyze.asset_mix')}:[/bold] " + "  ·  ".join(mix_parts))
    cc = report.cost_context
    if cc is not None:
        cost_parts: list[str] = []
        if cc.mgmt_fee_annual_pct is not None:
            cost_parts.append(t("analyze.mgmt_fee_fmt", fee=cc.mgmt_fee_annual_pct))
        if cc.stopaj is not None:
            cost_parts.append(
                t("analyze.stopaj_fmt", rate=cc.stopaj.rate_pct, ref=cc.stopaj.decree_ref)
            )
        if cc.cpi_period_pct is not None and cc.real_return_pct is not None:
            r_col = "green" if cc.real_return_pct >= 0 else "red"
            f_m = cc.cpi_from_date[:7] if cc.cpi_from_date else ""
            t_m = cc.cpi_to_date[:7] if cc.cpi_to_date else ""
            cost_parts.append(
                f"{t('analyze.cpi_real_fmt', cpi=cc.cpi_period_pct, span=f'{f_m}→{t_m}')} "
                f"[{r_col}]{cc.real_return_pct:+.2f}%[/{r_col}]"
            )
        if cost_parts:
            console.print(f"  [bold]{t('analyze.cost_real')}:[/bold] " + "  ·  ".join(cost_parts))
        if cc.official_benchmark:
            console.print(
                f"  [dim]{t('analyze.official_bm')}: {escape(cc.official_benchmark)}[/dim]"
            )
        if cc.mgmt_fee_annual_pct is None and cc.cost_note and cc.cost_note.startswith("Bu as_of"):
            ref_sentence = cc.cost_note.split(". ", 1)[0]
            console.print(f"  [dim]{escape(ref_sentence)}.[/dim]")
    sprof = report.metrics.structural_profile
    if sprof is not None:
        sp_parts: list[str] = []
        if sprof.positive_day_pct is not None:
            sp_parts.append(
                t(
                    "analyze.pos_day_fmt",
                    pct=sprof.positive_day_pct,
                    pos=sprof.positive_days,
                    tot=sprof.total_return_days,
                )
            )
        if sprof.daily_volatility_pct is not None:
            sp_parts.append(t("analyze.daily_vol_fmt", vol=sprof.daily_volatility_pct))
        if sprof.max_single_holding_code and sprof.max_single_holding_pct is not None:
            max_isin = report.top_holdings[0].isin if report.top_holdings else None
            chip = _short_ticker_chip(sprof.max_single_holding_code, max_isin)
            sp_parts.append(
                t("analyze.max_single_fmt", chip=chip, pct=sprof.max_single_holding_pct)
            )
        if sp_parts:
            console.print(
                f"  [bold]{t('analyze.struct_profile')}:[/bold] " + "  ·  ".join(sp_parts)
            )
        if sprof.divergence_count == 0:
            console.print(
                f"  [bold]{t('analyze.flow_div_label')}:[/bold] {t('analyze.flow_div_zero')} "
                f"[dim]{t('analyze.flow_div_rule')}[/dim]"
            )
        else:
            inv_unit = t("analyze.investors_unit")
            div_bits = [
                f"{d.effective_date}: {_fmt_money(d.net_flow_try)} ({d.flow_pct_aum:+.1f}% AUM) / "
                f"{d.investor_delta:+,d} {inv_unit}"
                for d in sprof.divergence_days[:3]
            ]
            cnt_txt = t("analyze.flow_div_count", count=sprof.divergence_count)
            console.print(
                f"  [bold]{t('analyze.flow_div_label')}:[/bold] {cnt_txt} — "
                + escape(" · ".join(div_bits))
            )
            console.print(f"  [dim]{t('analyze.flow_div_note')}[/dim]")
    console.print()

    bm_rows = [bm for bm in report.metrics.benchmarks if bm.status == "ok"]
    if bm_rows:
        bm_tbl = Table(
            title=t("analyze.bm_title"),
            show_header=True,
            header_style="bold",
            box=box.SIMPLE,
            pad_edge=False,
        )
        bm_tbl.add_column(t("analyze.bm_col_ref"), style="cyan", no_wrap=True)
        bm_tbl.add_column(t("analyze.bm_col_return"), justify="right", no_wrap=True)
        bm_tbl.add_column(t("analyze.bm_col_spread"), justify="right", no_wrap=True)
        if verbose:
            bm_tbl.add_column(t("analyze.bm_col_same"), justify="right", no_wrap=True)
        bm_tbl.add_column(t("analyze.bm_col_align"), justify="right", no_wrap=True)
        bm_tbl.add_column(t("analyze.bm_col_beta"), justify="right", no_wrap=True)
        bm_tbl.add_column(t("analyze.bm_col_days"), justify="right", no_wrap=True)
        for bm in bm_rows:
            idx_label = _friendly_index(bm.index_code, bm.price_adjustment)
            sp = bm.spread_pts
            sp_str = (
                f"[green]{sp:+.1f}p[/green]"
                if (sp is not None and sp > 0)
                else (f"[red]{sp:+.1f}p[/red]" if sp is not None else "-")
            )
            cells = [idx_label, _pct_style(bm.index_return_pct), sp_str]
            if verbose:
                cells.append(_fmt_num(bm.corr_lag0, decimals=3))
            cells.extend(
                [
                    _fmt_num(bm.corr_lag1, decimals=2),
                    _fmt_num(bm.rolling_beta, decimals=2),
                    str(bm.aligned_days),
                ]
            )
            bm_tbl.add_row(*cells)
        console.print(bm_tbl)
        console.print(f"  [dim]{t('analyze.bm_note')}[/dim]")
        if not verbose:
            console.print(f"  [dim]→ {escape(t('analyze.bm_hint_verbose', code=code))}[/dim]")
    else:
        bm_hint = (
            t("analyze.bm_hint_gold_fx")
            if report.metrics.profile.profile_key in ("precious_metals", "foreign_equity")
            else (
                t("analyze.bm_hint_mm")
                if report.metrics.profile.profile_key == "money_market"
                else t("analyze.bm_hint_default")
            )
        )
        console.print(f"  [dim]→ {escape(bm_hint)}[/dim]")
    console.print()

    # ── 2) Top Holdings & Monthly Turnover ───────────────────────────────────
    if report.top_holdings or report.monthly_diffs:
        console.print(f"[bold]{t('analyze.sec_portfolio_v2')}[/bold]")
        if report.top_holdings:
            limit_n = len(report.top_holdings) if verbose else 10
            max_w = max((h.weight_pct for h in report.top_holdings[:limit_n]), default=1.0) or 1.0
            h_title = t("analyze.top_holdings_title", n=min(limit_n, len(report.top_holdings)))
            if report.latest_pdr_date:
                h_title += f" ({report.latest_pdr_date})"
            htbl = Table(
                title=h_title,
                title_justify="left",
                show_header=True,
                header_style="bold",
                box=box.SIMPLE,
                pad_edge=False,
            )
            htbl.add_column(t("analyze.col_code"), style="cyan", no_wrap=True)
            htbl.add_column(t("analyze.col_desc"))
            htbl.add_column(t("analyze.col_weight"), justify="right", no_wrap=True)
            htbl.add_column(t("analyze.col_share"), no_wrap=True)
            for item in report.top_holdings[:limit_n]:
                c_lbl, desc_lbl = _format_holding_label(item.ticker, item.name, item.isin)
                htbl.add_row(
                    escape(c_lbl),
                    escape(desc_lbl),
                    f"%{item.weight_pct:.2f}",
                    f"[cyan]{_hbar(item.weight_pct, max_w, width=10)}[/cyan]",
                )
            console.print(htbl)
            if not verbose and len(report.top_holdings) > limit_n:
                extra_n = len(report.top_holdings) - limit_n
                console.print(
                    f"  [dim]→ {escape(t('analyze.more_holdings', n=extra_n, code=code))}[/dim]"
                )

        if report.monthly_diffs:
            pdr_tbl = Table(
                title=t("analyze.monthly_diff_title"),
                title_justify="left",
                show_header=True,
                header_style="bold",
                box=box.SIMPLE,
                pad_edge=False,
            )
            pdr_tbl.add_column(t("analyze.col_period"), no_wrap=True)
            pdr_tbl.add_column(t("analyze.col_turnover"), justify="right", no_wrap=True)
            pdr_tbl.add_column(t("analyze.col_top5"), justify="right", no_wrap=True)
            if verbose:
                pdr_tbl.add_column("HHI", justify="right", no_wrap=True)
            pdr_tbl.add_column(t("analyze.col_entered"))
            pdr_tbl.add_column(t("analyze.col_exited"))
            for st in report.monthly_diffs:
                step_lbl = f"{st.from_date[5:7]} → {st.to_date[5:7]}"
                row_cells = [
                    step_lbl,
                    f"%{st.turnover_pct:.1f}",
                    f"%{st.top5_weight_pct:.1f}",
                ]
                if verbose:
                    row_cells.append(f"{st.hhi_curr:.3f}")
                row_cells.extend(
                    [
                        _fmt_tickers(st.entered, prefix="+", color="green"),
                        _fmt_tickers(st.exited, prefix="-", color="red"),
                    ]
                )
                pdr_tbl.add_row(*row_cells)
            console.print(pdr_tbl)

        if report.overall_diff is not None:
            ov = report.overall_diff
            movers = [c for c in ov.changes if c.status != "unchanged"][: (12 if verbose else 6)]
            if movers:
                max_abs = max((abs(c.delta_pts) for c in movers), default=1.0) or 1.0
                mv_tbl = Table(
                    title=t("analyze.movers_title", start=ov.from_date, end=ov.to_date),
                    title_justify="left",
                    show_header=True,
                    header_style="bold",
                    box=box.SIMPLE,
                    pad_edge=False,
                )
                mv_tbl.add_column(t("analyze.col_asset"), style="cyan", no_wrap=True)
                mv_tbl.add_column(t("analyze.col_status"), no_wrap=True)
                mv_tbl.add_column(t("analyze.col_prev_curr"), justify="right", no_wrap=True)
                mv_tbl.add_column(t("analyze.col_delta"), no_wrap=True)
                status_map = {
                    "entered": f"[green]{t('analyze.st_entered')}[/green]",
                    "exited": f"[red]{t('analyze.st_exited')}[/red]",
                    "increased": f"[cyan]{t('analyze.st_increased')}[/cyan]",
                    "decreased": f"[yellow]{t('analyze.st_decreased')}[/yellow]",
                }
                for c in movers:
                    c_lbl = _short_ticker_chip(c.ticker, c.isin)
                    p_str = f"%{c.prev_weight_pct:.2f}" if c.prev_weight_pct is not None else "—"
                    c_str = f"%{c.curr_weight_pct:.2f}" if c.curr_weight_pct is not None else "—"
                    col = "green" if c.delta_pts > 0 else "red"
                    bar = _hbar(abs(c.delta_pts), max_abs, width=8)
                    mv_tbl.add_row(
                        escape(c_lbl),
                        status_map.get(c.status, c.status),
                        f"{p_str} → {c_str}",
                        f"[{col}]{c.delta_pts:+.2f}p  {bar}[/{col}]",
                    )
                console.print(mv_tbl)
        console.print()

    # ── 3) Key Events (Flat Priority List — Routine Hidden by Default) ───────
    shown_refs: set[str] = set()
    ev_items, hidden_spk, hidden_oda = _collect_display_events(report, max_chains=max_chains)
    console.print(f"[bold]{t('analyze.sec_events')}[/bold]")
    if ev_items:
        shown_limit = len(ev_items) if verbose else 12
        for ev in ev_items[:shown_limit]:
            for r in ev.ref_ids:
                if r in report.sources:
                    shown_refs.add(r)
            ref_tag = f" [dim][{escape(', '.join(ev.ref_ids))}][/dim]" if ev.ref_ids else ""
            b_color = (
                "red"
                if ev.badge in ("SUÇ DUYURUSU", "FAAL. DURDURMA", "YETKİ İPTALİ", "LİSANS İPTALİ")
                else (
                    "magenta"
                    if ev.badge in ("TASFİYE", "İPC", "TEDBİR", "ÖDEME AKSAMASI")
                    else "cyan"
                )
            )
            console.print(
                f"  {ev.date}  [{b_color}][{escape(ev.badge)}][/{b_color}]  "
                f"[bold]{escape(ev.ticker)}[/bold] · {escape(_clip_label(ev.title, 88))}{ref_tag}"
            )
            if ev.context:
                ctx_col = "yellow" if "çıkmıştı" in ev.context else (
                    "cyan" if "yer alıyor" in ev.context else "dim"
                )
                console.print(f"    [{ctx_col}]↳ {escape(ev.context)}[/{ctx_col}]")
            if ev.snippet:
                snip_cap = 260 if verbose else 185
                console.print(f"    [dim]{escape(_clip_label(ev.snippet, snip_cap))}[/dim]")
        if not verbose and len(ev_items) > shown_limit:
            msg = t("analyze.more_critical", n=len(ev_items) - shown_limit, code=code)
            console.print(f"  [dim]→ {escape(msg)}[/dim]")
    else:
        console.print(f"  [dim]{t('analyze.no_critical_events')}[/dim]")

    if verbose:
        # In verbose mode, list routine SPK & KAP items concisely too.
        routine_lines: list[str] = []
        for ch in report.event_chains[: max(max_chains, 12)]:
            for node in compact_chain_nodes(ch.nodes):
                if node.node_type.startswith("pdr_"):
                    continue
                if is_critical_chain_node(node, is_fund_chain=ch.is_fund):
                    continue
                if node.node_type == "spk_review":
                    badge = "ADAY"
                else:
                    badge = classify_spk_badge(node.title, node.snippet or "")
                all_refs = node.ref_ids or ((node.ref_id,) if node.ref_id else ())
                for r in all_refs:
                    if r in report.sources:
                        shown_refs.add(r)
                ref_s = f" [{', '.join(all_refs)}]" if all_refs else ""
                routine_lines.append(
                    f"  {node.date}  [{badge}]  {ch.ticker} · "
                    f"{_clip_label(_clean_event_title(node.title, node.snippet), 76)}{ref_s}"
                )
        if routine_lines:
            console.print(f"  [dim]{t('analyze.routine_header')}[/dim]")
            for rline in routine_lines[:30]:
                console.print(f"[dim]{escape(rline)}[/dim]")
            if len(routine_lines) > 30:
                msg = t("analyze.more_routine", n=len(routine_lines) - 30, code=code)
                console.print(f"  [dim]→ {escape(msg)}[/dim]")
    elif hidden_spk > 0 or hidden_oda > 0:
        parts = []
        if hidden_spk > 0:
            parts.append(t("analyze.hidden_spk_fmt", n=hidden_spk))
        if hidden_oda > 0:
            parts.append(t("analyze.hidden_oda_fmt", n=hidden_oda))
        sep = " ve " if t("analyze.col_pub") == "Yayın" else " and "
        console.print(
            f"  [dim]→ {escape(sep.join(parts))} {t('analyze.hidden_suffix')} "
            f"(--verbose)[/dim]"
        )
    console.print()

    # ── 4) Notable Trading Days ──────────────────────────────────────────────
    has_signals = (
        report.stats is not None
        or report.graph is not None
        or report.ml_anomaly is not None
    )
    if has_signals:
        console.print(f"[bold]{t('analyze.sec_unusual')}[/bold]")
        med_flow: float | None = None
        if report.stats is not None:
            for a in report.stats.daily_anomalies:
                if a.status == "ok" and a.metric_name == "daily_net_flow_try":
                    med_flow = a.median

        if report.ml_anomaly is not None and report.ml_anomaly.status == "ok":
            pts = (
                [p for p in report.ml_anomaly.flagged_days if p.consensus == "both_models"][:5]
                or list(report.ml_anomaly.flagged_days[:5])
            )
            if pts:
                for pt in pts:
                    line = _human_anomaly_line(pt.effective_date, pt.drivers, med_flow)
                    if verbose:
                        flags = [
                            *(["IF"] if pt.iforest_flag else []),
                            *(["LOF"] if pt.lof_flag else []),
                            *(["MAD"] if pt.mad_overlap else []),
                        ]
                        line += f"  [{' + '.join(flags)}]"
                    console.print(escape(line))
            else:
                console.print(f"  [dim]{t('analyze.no_unusual_days')}[/dim]")
        elif report.ml_anomaly is not None and report.ml_anomaly.reason:
            console.print(f"  [dim]{escape(report.ml_anomaly.reason)}[/dim]")

        # Clean 1-line before/after calendar summaries (never a squashed 80-col table!)
        if report.stats is not None:
            ok_wins = [w for w in report.stats.event_windows if w.status == "ok"][:4]
            if ok_wins:
                days = report.stats.window_days_used
                console.print(
                    f"\n  [bold]{t('analyze.event_window_title', days=days)}[/bold]"
                )
                for w in ok_wins:
                    tag = _window_holding_tag(report, w.entity_code, w.event_date)
                    tag_txt = f" ({tag})" if tag else ""
                    pre_p = (
                        f"{w.pre_nav_return_pct:+.1f}%"
                        if w.pre_nav_return_pct is not None
                        else "-"
                    )
                    post_p = (
                        f"{w.post_nav_return_pct:+.1f}%"
                        if w.post_nav_return_pct is not None
                        else "-"
                    )
                    flow_s = ""
                    if w.pre_net_flow_try is not None and w.post_net_flow_try is not None:
                        flow_s = (
                            f" · akış {_fmt_money(w.pre_net_flow_try)} → "
                            f"{_fmt_money(w.post_net_flow_try)}"
                        )
                    ev_code = escape(w.entity_code)
                    console.print(
                        f"  • [cyan]{ev_code}[/cyan] {w.event_date}{escape(tag_txt)}: "
                        f"fon {pre_p} → {post_p}{escape(flow_s)}"
                    )
                console.print(f"  [dim]{t('analyze.calendar_note')}[/dim]")

        if verbose and report.graph is not None:
            gr = report.graph
            meta_txt = t(
                "analyze.graph_meta",
                edges=gr.edge_count,
                pairs=len(gr.co_occurrences),
            )
            console.print(
                f"\n  [bold]{t('analyze.graph_title')}[/bold] [dim]{meta_txt}[/dim]"
            )
            for pair in gr.co_occurrences[:5]:
                smp = pair.samples[0] if pair.samples else None
                desc = (
                    f" — {smp.event_date} · {_clip_label(_clean_co_title(smp.title), 44)}"
                    if smp
                    else ""
                )
                console.print(
                    f"  • {escape(pair.left_code)} ↔ {escape(pair.right_code)}"
                    f"[dim]{escape(desc)}[/dim]"
                )
        elif not verbose:
            console.print(
                f"  [dim]→ {escape(t('analyze.hint_signals_verbose', code=code))}[/dim]"
            )
        console.print()

    # ── 5) Sources (Kept clickable with full URLs!) ──────────────────────────
    if shown_refs:
        src_tbl = Table(
            title=t("analyze.sec_sources_v2"),
            title_justify="left",
            show_header=True,
            header_style="bold",
            box=box.SIMPLE,
            pad_edge=False,
        )
        src_tbl.add_column(t("analyze.col_ref"), style="dim", no_wrap=True)
        src_tbl.add_column(t("analyze.col_pub"), no_wrap=True)
        src_tbl.add_column(t("analyze.col_url"), overflow="fold")
        ordered_refs = sorted(
            shown_refs,
            key=lambda r: (0 if r.startswith("SPK-") else 1, r),
        )
        cap = len(ordered_refs) if verbose else 20
        for ref in ordered_refs[:cap]:
            src = report.sources[ref]
            src_tbl.add_row(ref, src.published_at, src.source_url)
        console.print(src_tbl)
        if not verbose and len(ordered_refs) > cap:
            msg = t("analyze.more_sources", n=len(ordered_refs), code=code)
            console.print(f"  [dim]→ {escape(msg)}[/dim]")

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
    """Render clean, shareable investor-friendly Markdown report."""
    lines: list[str] = [
        f"# mergen · {report.fund_code} ({report.fund_name})",
        "",
        f"- **{t('analyze.period')}:** `{report.window.start_iso}` → `{report.window.end_iso}` "
        f"({_window_display(report.window.label)})",
        f"- **{t('analyze.cutoff')}:** `{report.window.as_of_iso}`",
        f"- **{t('analyze.profile')}:** {report.metrics.profile.label_tr}",
        f"- **ISIN:** `{report.fund_isin or '-'}`",
    ]
    if report.warnings:
        lines.extend(["", "> **Uyarılar:**"])
        for w in report.warnings:
            lines.append(f"> - {w}")

    if report.highlights:
        lines.extend(["", f"## {t('analyze.sec_highlights')}", ""])
        for bullet in report.highlights:
            lines.append(f"- {bullet}")

    nav, aum, inv, flow = (
        report.metrics.nav,
        report.metrics.aum,
        report.metrics.investors,
        report.metrics.net_flow,
    )
    halt_lbl = t("analyze.halt_label")
    nav_md_chg = (
        halt_lbl
        if (nav.pct_change is None and nav.zero_value_date is not None)
        else f"{_fmt_num(nav.pct_change)}%"
    )
    aum_md_chg = (
        halt_lbl
        if (aum.pct_change is None and aum.zero_value_date is not None)
        else f"{_fmt_num(aum.pct_change)}%"
    )
    lines.extend(
        [
            "",
            f"## {t('analyze.sec_summary_v2')}",
            "",
            f"| {t('analyze.col_metric')} | {t('analyze.col_start')} | "
            f"{t('analyze.col_end')} | {t('analyze.col_change')} |",
            "| :--- | ---: | ---: | ---: |",
            f"| {t('analyze.metric_nav')} | {_fmt_num(nav.start_value, decimals=4)} TL | "
            f"{_fmt_num(nav.end_value, decimals=4)} TL | {nav_md_chg} |",
            f"| {t('analyze.metric_aum')} | {_fmt_money_plain(aum.start_value)} | "
            f"{_fmt_money_plain(aum.end_value)} | {aum_md_chg} |",
            f"| {t('analyze.metric_investors')} | {_fmt_num(inv.start_value, decimals=0)} | "
            f"{_fmt_num(inv.end_value, decimals=0)} | {_fmt_num(inv.pct_change)}% |",
            f"| {t('analyze.metric_flow_est')} | - | - | {_fmt_money(flow.total_flow_try)} |",
        ]
    )
    if nav.monthly_returns:
        m_txt = " · ".join(
            f"{_month_short(mr.month[5:7])} `{mr.return_pct:+.1f}%`"
            for mr in nav.monthly_returns
        )
        lines.extend(["", f"**{t('analyze.monthly_return')}:** {m_txt}"])
    cc = report.cost_context
    if cc is not None:
        md_cost: list[str] = []
        if cc.mgmt_fee_annual_pct is not None:
            md_cost.append(t("analyze.mgmt_fee_fmt", fee=cc.mgmt_fee_annual_pct))
        if cc.stopaj is not None:
            md_cost.append(
                t("analyze.stopaj_fmt", rate=cc.stopaj.rate_pct, ref=cc.stopaj.decree_ref)
            )
        if cc.cpi_period_pct is not None and cc.real_return_pct is not None:
            md_cost.append(
                f"{t('analyze.cpi_real_fmt', cpi=cc.cpi_period_pct, span='')} "
                f"`{cc.real_return_pct:+.2f}%`".replace(" ()", "")
            )
        if md_cost:
            lines.extend(["", f"**{t('analyze.cost_real')}:** " + " · ".join(md_cost)])
        if cc.official_benchmark:
            lines.append(f"*({t('analyze.official_bm')}: {cc.official_benchmark})*")
        if cc.mgmt_fee_annual_pct is None and cc.cost_note and cc.cost_note.startswith("Bu as_of"):
            lines.append(f"*({cc.cost_note.split('. ', 1)[0]}.)*")
    sprof = report.metrics.structural_profile
    if sprof is not None:
        md_sp: list[str] = []
        if sprof.positive_day_pct is not None:
            md_sp.append(
                t(
                    "analyze.pos_day_fmt",
                    pct=sprof.positive_day_pct,
                    pos=sprof.positive_days,
                    tot=sprof.total_return_days,
                )
            )
        if sprof.daily_volatility_pct is not None:
            md_sp.append(t("analyze.daily_vol_fmt", vol=sprof.daily_volatility_pct))
        if sprof.max_single_holding_code and sprof.max_single_holding_pct is not None:
            max_isin = report.top_holdings[0].isin if report.top_holdings else None
            chip = _short_ticker_chip(sprof.max_single_holding_code, max_isin)
            md_sp.append(
                t("analyze.max_single_fmt", chip=chip, pct=sprof.max_single_holding_pct)
            )
        if md_sp:
            lines.extend(["", f"**{t('analyze.struct_profile')}:** " + " · ".join(md_sp)])
        if sprof.divergence_count == 0:
            lines.append(
                f"**{t('analyze.flow_div_label')}:** `{t('analyze.flow_div_zero')}`"
            )
        else:
            inv_unit = t("analyze.investors_unit")
            div_bits = [
                f"`{d.effective_date}`: {_fmt_money(d.net_flow_try)} "
                f"({d.flow_pct_aum:+.1f}% AUM) / `{d.investor_delta:+,d}` {inv_unit}"
                for d in sprof.divergence_days[:3]
            ]
            cnt_txt = t("analyze.flow_div_count", count=sprof.divergence_count)
            lines.append(
                f"**{t('analyze.flow_div_label')}:** `{cnt_txt}` — "
                + " · ".join(div_bits)
            )

    bm_rows = [bm for bm in report.metrics.benchmarks if bm.status == "ok"]
    if bm_rows:
        lines.extend(
            [
                "",
                f"### {t('analyze.bm_title')}",
                "",
                f"| {t('analyze.bm_col_ref')} | {t('analyze.bm_col_return')} | "
                f"{t('analyze.bm_col_spread')} | {t('analyze.bm_col_align')} | "
                f"{t('analyze.bm_col_beta')} | {t('analyze.bm_col_days')} |",
                "| :--- | ---: | ---: | ---: | ---: | ---: |",
            ]
        )
        for bm in bm_rows:
            idx_label = _friendly_index(bm.index_code, bm.price_adjustment)
            lines.append(
                f"| {idx_label} | {_fmt_num(bm.index_return_pct)}% | "
                f"{_fmt_num(bm.spread_pts)} p | {_fmt_num(bm.corr_lag1, decimals=2)} | "
                f"{_fmt_num(bm.rolling_beta, decimals=2)} | {bm.aligned_days} |"
            )

    if report.top_holdings:
        limit_n = len(report.top_holdings) if verbose else 10
        h_hdr = t("analyze.top_holdings_title", n=min(limit_n, len(report.top_holdings)))
        lines.extend(
            [
                "",
                f"## 2. {h_hdr} ({report.latest_pdr_date or '-'})",
                "",
                f"| {t('analyze.col_code')} | {t('analyze.col_desc')} | "
                f"{t('analyze.col_weight')} |",
                "| :--- | :--- | ---: |",
            ]
        )
        for item in report.top_holdings[:limit_n]:
            c_lbl, desc_lbl = _format_holding_label(item.ticker, item.name, item.isin)
            lines.append(f"| `{c_lbl}` | {desc_lbl} | %{item.weight_pct:.2f} |")

    if report.monthly_diffs:
        lines.extend(
            [
                "",
                f"### {t('analyze.monthly_diff_title')}",
                "",
                f"| {t('analyze.col_period')} | {t('analyze.col_turnover')} | "
                f"{t('analyze.col_top5')} | {t('analyze.col_entered')} | "
                f"{t('analyze.col_exited')} |",
                "| :--- | ---: | ---: | :--- | :--- |",
            ]
        )
        for st in report.monthly_diffs:
            ent_txt = ", ".join(
                f"+{_short_ticker_chip(c.ticker, c.isin)}" for c in st.entered[:5]
            ) or "-"
            ext_txt = ", ".join(
                f"-{_short_ticker_chip(c.ticker, c.isin)}" for c in st.exited[:5]
            ) or "-"
            lines.append(
                f"| `{st.from_date}` → `{st.to_date}` | %{st.turnover_pct:.1f} | "
                f"%{st.top5_weight_pct:.1f} | {ent_txt} | {ext_txt} |"
            )

    ev_items, hidden_spk, hidden_oda = _collect_display_events(report, max_chains=max_chains)
    lines.extend(["", f"## {t('analyze.sec_events')}", ""])
    shown_refs: set[str] = set()
    if ev_items:
        for ev in ev_items:
            for r in ev.ref_ids:
                if r in report.sources:
                    shown_refs.add(r)
            ref = f" `[{', '.join(ev.ref_ids)}]`" if ev.ref_ids else ""
            lines.append(f"- `{ev.date}` **[{ev.badge}] {ev.ticker}** · {ev.title}{ref}")
            if ev.context:
                lines.append(f"  - *{t('analyze.md_context')}:* {ev.context}")
            if ev.snippet:
                lines.append(f"  - *{t('analyze.md_summary')}:* {ev.snippet}")
    else:
        lines.append(f"- {t('analyze.no_critical_events')}")
    if hidden_spk or hidden_oda:
        lines.append(
            f"\n*({t('analyze.md_routine_note', spk=hidden_spk, oda=hidden_oda)})*"
        )

    lines.extend(["", f"## {t('analyze.sec_unusual')}", ""])
    med_flow: float | None = None
    if report.stats is not None:
        for a in report.stats.daily_anomalies:
            if a.status == "ok" and a.metric_name == "daily_net_flow_try":
                med_flow = a.median
    if report.ml_anomaly is not None and report.ml_anomaly.status == "ok":
        pts = (
            [p for p in report.ml_anomaly.flagged_days if p.consensus == "both_models"][:5]
            or list(report.ml_anomaly.flagged_days[:5])
        )
        for pt in pts:
            anom = _human_anomaly_line(pt.effective_date, pt.drivers, med_flow)
            lines.append("-" + anom.removeprefix("  •"))

    lines.extend(["", f"## {t('analyze.sec_sources_v2')}", ""])
    ordered_refs = sorted(shown_refs, key=lambda r: (0 if r.startswith("SPK-") else 1, r))
    for ref in ordered_refs:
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
