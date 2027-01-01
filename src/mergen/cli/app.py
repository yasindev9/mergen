"""mergen CLI (typer + rich)."""

from __future__ import annotations

import sys
from datetime import date
from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich.table import Table

from mergen import __author__, __version__
from mergen.cli.shell import (
    clear_terminal_scrollback,
    run_interactive_shell,
    should_enter_shell,
)
from mergen.config import WorkspacePaths, resolve_workspace_path
from mergen.domain.errors import EngineError
from mergen.i18n import (
    SUPPORTED_LANGUAGES,
    get_language,
    set_active_language,
    set_language,
    t,
)

app = typer.Typer(
    name="mergen",
    help=t("app.tagline", lang="en"),
    no_args_is_help=False,
    add_completion=False,
)
review_app = typer.Typer(
    name="review",
    help="Belirsiz varlık eşleşmelerini, unmerge ve manuel ISIN→ticker düzeltmelerini yönetir.",
    no_args_is_help=True,
)
app.add_typer(review_app, name="review")
console = Console()


def _activate_workspace_language(workspace: Path | None = None) -> WorkspacePaths:
    paths = resolve_workspace_path(workspace)
    set_active_language(get_language(paths.config_path))
    return paths


def _render_help() -> None:
    console.print(
        Panel.fit(
            f"[bold cyan]mergen[/bold cyan] v{__version__}  ·  "
            f"[dim]{__author__} · github.com/yasindev9/mergen[/dim]\n"
            f"{t('app.tagline')}\n"
            f"[dim]{t('help.prefix_note')}[/dim]",
            border_style="cyan",
        )
    )
    sections: tuple[tuple[str, tuple[tuple[str, str], ...]], ...] = (
        (
            t("help.cat_start"),
            (
                ("help", t("help.desc_help")),
                ("shell", t("help.desc_shell")),
                ("mcp [--allow-write] [--setup <CLIENT>]", t("help.desc_mcp")),
                ("init [--workspace PATH]", t("help.desc_init")),
                ("demo [--out PATH]", t("help.desc_demo")),
            ),
        ),
        (
            t("help.cat_data"),
            (
                ("sync <YYYY/MM> --fund <CODE>", t("help.desc_sync")),
                ("parse [--reparse]", t("help.desc_parse")),
                ("import <adapter_id>", t("help.desc_import")),
            ),
        ),
        (
            t("help.cat_analyze"),
            (
                ("funds", t("help.desc_funds")),
                ("market [--sync]", t("help.desc_market")),
                ("analyze <CODE> [6m]", t("help.desc_analyze")),
                ("compare <F1> <F2> [F3 ...] [6m]", t("help.desc_compare")),
            ),
        ),
        (
            t("help.cat_maintain"),
            (
                ("review list|approve|reject|alias", t("help.desc_review")),
                ("clear [--parse | --fund <CODE>]", t("help.desc_clear")),
                ("language [--list] [--set tr|en]", t("help.desc_language")),
            ),
        ),
        (
            t("help.cat_shell"),
            (
                ("cls", t("help.desc_cls")),
                ("exit / quit", t("help.desc_exit")),
            ),
        ),
    )
    for sec_title, rows in sections:
        table = Table(
            title=sec_title,
            title_justify="left",
            show_header=True,
            show_lines=True,
            header_style="bold",
            expand=True,
        )
        table.add_column(t("help.col_cmd"), style="green", ratio=4)
        table.add_column(t("help.col_desc"), ratio=5)
        for cmd, desc in rows:
            table.add_row(cmd, desc)
        console.print(table)
    console.print(f"[dim]{t('help.lang_tip')}[/dim]")


@app.callback(invoke_without_command=True)
def main_callback(ctx: typer.Context) -> None:
    """Launch interactive shell in a terminal, or render help in non-TTY contexts."""
    paths = _activate_workspace_language()
    if ctx.invoked_subcommand is None:
        if should_enter_shell():
            run_interactive_shell(app, console, paths)
        else:
            _render_help()


@app.command("shell")
def shell_command(
    workspace: Annotated[
        Path | None,
        typer.Option("--workspace", help="Özel çalışma alanı klasörü yolu."),
    ] = None,
) -> None:
    """Etkileşimli `mergen>` konsol kabuğunu başlatır."""
    paths = _activate_workspace_language(workspace)
    run_interactive_shell(app, console, paths, explicit_workspace=workspace)


@app.command("cls")
def cls_command() -> None:
    """Terminal ekranını ve geçmişini temizler (`clear` veritabanını temizler)."""
    clear_terminal_scrollback(console)


@app.command("help")
def help_command(
    workspace: Annotated[
        Path | None,
        typer.Option("--workspace", help="Özel çalışma alanı klasörü yolu."),
    ] = None,
) -> None:
    """Komut rehberini ve proje akışını gösterir."""
    _activate_workspace_language(workspace)
    _render_help()


@app.command("init")
def init_command(
    workspace: Annotated[
        Path | None,
        typer.Option("--workspace", help="Özel çalışma alanı klasörü yolu."),
    ] = None,
) -> None:
    """Boş workspace.db, config.toml ve klasör yapısını idempotent olarak kurar."""
    try:
        paths = _activate_workspace_language(workspace)
        created_config = paths.ensure_layout(write_default_config=True)
        from mergen.storage import init_database

        created_db, applied = init_database(paths.db_path)
    except EngineError as exc:
        err_prefix = t("common.error_prefix", code=exc.code)
        console.print(f"[red]{err_prefix}[/red] {exc.message}")
        raise typer.Exit(code=1) from exc

    status_label = t("init.new_done") if created_db else t("init.already_done")
    applied_label = ", ".join(applied) if applied else t("init.no_migrations")
    config_label = t("init.config_new") if created_config else t("init.config_kept")

    console.print(
        Panel.fit(
            f"[bold green]{status_label}[/bold green]\n\n"
            f"{t('init.label_workspace'):14s}: {paths.root}\n"
            f"{t('init.label_db'):14s}: {paths.db_path}\n"
            f"{t('init.label_config'):14s}: {paths.config_path} ({config_label})\n"
            f"{t('init.label_migrations'):14s}: {applied_label}",
            title="mergen init",
            border_style="green",
        )
    )


@app.command("sync")
def sync_command(
    since: Annotated[
        str | None,
        typer.Argument(help="Başlangıç dönemi (ör. 2026/06 veya 2026-06-01)."),
    ] = None,
    until: Annotated[
        str | None,
        typer.Option("--until", help="Bitiş tarihi (YYYY-MM-DD)."),
    ] = None,
    fund: Annotated[
        str | None,
        typer.Option("--fund", help="Hedef fon kodu (varsayılan: config.toml)."),
    ] = None,
    adapter: Annotated[
        list[str] | None,
        typer.Option("--adapter", help="Yalnızca belirtilen adaptörleri çalıştır."),
    ] = None,
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="Veritabanına yazmadan planı gösterir."),
    ] = False,
    workspace: Annotated[
        Path | None,
        typer.Option("--workspace", help="Özel çalışma alanı klasörü yolu."),
    ] = None,
) -> None:
    """Etkin adaptörlerden ham veriyi `raw_records` katmanına indirir."""
    try:
        paths = _activate_workspace_language(workspace)
        with console.status("[cyan]Adaptörler hazırlanıyor...[/cyan]"):
            from mergen.pipeline.sync_service import (
                get_fund_smart_since,
                parse_since_arg,
                run_sync,
                run_sync_all_existing,
            )

        parsed_since = parse_since_arg(since) if since else None
        parsed_until = date.fromisoformat(until) if until else None

        # Smart bare `sync` refreshes all already-synced funds + shared feeds incrementally.
        if since is None and fund is None and adapter is None:
            console.print(f"[dim]{escape(t('sync.workspace', path=paths.root))}[/dim]")
            console.print(f"[cyan]{escape(t('sync.smart_all'))}[/cyan]")

            def _on_smart_done(res: object) -> None:
                aid = getattr(res, "adapter_id", "")
                status = getattr(res, "status", "")
                if status == "ok":
                    console.print(
                        f"  [green][ok][/green] {escape(str(aid))}: "
                        f"çekilen={getattr(res, 'fetched', 0)}, "
                        f"yeni={getattr(res, 'inserted', 0)}, "
                        f"mükerrer={getattr(res, 'duplicates', 0)}"
                    )
                elif status == "degraded":
                    err = f"{getattr(res, 'error_code', '')}: {getattr(res, 'error_message', '')}"
                    console.print(
                        f"  [red][degraded][/red] {escape(str(aid))}: {escape(err)}"
                    )

            summaries = run_sync_all_existing(
                paths,
                until=parsed_until,
                dry_run=dry_run,
                on_adapter_done=_on_smart_done,
                on_progress=lambda msg: console.print(f"  [dim]{escape(msg)}[/dim]"),
            )
            console.print(
                f"[green]{t('sync.smart_done', count=len(summaries))}[/green]"
            )
            return

        if parsed_since is None and fund is not None:
            parsed_since = get_fund_smart_since(paths, fund)

        console.print(f"[dim]{escape(t('sync.workspace', path=paths.root))}[/dim]")
        start_msg = t(
            "sync.starting",
            fund=fund or t("sync.default_config"),
            since=parsed_since.isoformat() if parsed_since else t("sync.default_val"),
            until=parsed_until.isoformat() if parsed_until else date.today().isoformat(),
        )
        console.print(f"[cyan]{escape(start_msg)}[/cyan]")

        def _on_adapter_done(res: object) -> None:
            aid = getattr(res, "adapter_id", "")
            status = getattr(res, "status", "")
            if status == "ok":
                missing = getattr(res, "unresolved_isins", None) or []
                warn_suffix = ""
                if missing:
                    rc = getattr(res, "resolved_count", 0)
                    tc = getattr(res, "target_count", 0)
                    warn_text = t(
                        "sync.warn_suffix",
                        resolved=rc,
                        target=tc,
                        missing=", ".join(missing),
                    )
                    warn_suffix = f" [yellow]{escape(warn_text)}[/yellow]"
                line = t(
                    "sync.line_ok",
                    tag=f"[green]{escape('[ok]')}[/green]",
                    adapter=escape(str(aid)),
                    fetched=getattr(res, "fetched", 0),
                    inserted=getattr(res, "inserted", 0),
                    duplicates=getattr(res, "duplicates", 0),
                    warn=warn_suffix,
                )
                console.print(f"  {line}")
            elif status == "degraded":
                err = f"{getattr(res, 'error_code', '')}: {getattr(res, 'error_message', '')}"
                console.print(
                    f"  [red]{escape('[degraded]')}[/red] {escape(str(aid))}: {escape(err)}"
                )

        summary = run_sync(
            paths,
            since=parsed_since,
            until=parsed_until,
            fund_code=fund,
            adapter_ids=adapter,
            dry_run=dry_run,
            on_adapter_done=_on_adapter_done,
            on_progress=lambda msg: console.print(f"  [dim]{escape(msg)}[/dim]"),
        )
    except KeyboardInterrupt as exc:
        console.print(f"\n[yellow]{t('common.cancelled')}[/yellow] {t('common.cancelled_safe')}")
        raise typer.Exit(code=130) from exc
    except (EngineError, ValueError) as exc:
        code = exc.code if isinstance(exc, EngineError) else "config_error"
        msg = exc.message if isinstance(exc, EngineError) else str(exc)
        err_prefix = t("common.error_prefix", code=code)
        console.print(f"[red]{err_prefix}[/red] {msg}")
        raise typer.Exit(code=1) from exc

    mode_label = t("sync.dry_run_suffix") if summary.dry_run else ""
    table = Table(
        title=(
            f"mergen sync · {summary.fund_code} · "
            f"{summary.since.isoformat()} → {summary.until.isoformat()}{mode_label}"
        )
    )
    table.add_column(t("sync.col_adapter"), style="cyan")
    table.add_column(t("sync.col_status"))
    table.add_column(t("sync.col_fetched"), justify="right")
    table.add_column(t("sync.col_inserted"), justify="right")
    table.add_column(t("sync.col_duplicates"), justify="right")
    table.add_column(t("sync.col_db_total"), justify="right")
    table.add_column(t("sync.col_note"))

    warnings: list[str] = []
    for res in summary.results:
        if res.status == "ok":
            if res.unresolved_isins:
                status_cell = f"[yellow]{t('sync.status_ok_missing')}[/yellow]"
                matched_note = t(
                    "sync.note_matched",
                    resolved=res.resolved_count,
                    target=res.target_count,
                )
                note = f"{res.last_record_date or '-'} · [yellow]{matched_note}[/yellow]"
                warnings.append(
                    t(
                        "sync.warning_line",
                        adapter=res.adapter_id,
                        resolved=res.resolved_count,
                        target=res.target_count,
                        missing=", ".join(res.unresolved_isins),
                    )
                )
            else:
                status_cell = "[green]ok[/green]"
                note = res.last_record_date or "-"
        elif res.status == "dry_run":
            status_cell = "[yellow]dry_run[/yellow]"
            note = t("sync.chunks_note", chunks=res.chunks)
        else:
            status_cell = "[red]degraded[/red]"
            note = f"{res.error_code}: {res.error_message}"
        table.add_row(
            res.adapter_id,
            status_cell,
            str(res.fetched),
            str(res.inserted),
            str(res.duplicates),
            "-" if res.status == "dry_run" else str(res.db_total),
            note,
        )
    console.print(table)
    if warnings:
        console.print(
            Panel.fit(
                "\n".join(escape(w) for w in warnings),
                title=t("sync.warning_title"),
                border_style="yellow",
            )
        )
    if any(r.error_code == "fund_not_found" for r in summary.results):
        raise typer.Exit(code=1)
    if summary.overall_status == "degraded":
        raise typer.Exit(code=2)


@app.command("parse")
def parse_command(
    adapter: Annotated[
        list[str] | None,
        typer.Option("--adapter", help="Yalnızca belirtilen adaptör kayıtlarını işle."),
    ] = None,
    reparse: Annotated[
        bool,
        typer.Option("--reparse", help="Tüm ham kayıtları baştan yeniden işler."),
    ] = False,
    workspace: Annotated[
        Path | None,
        typer.Option("--workspace", help="Özel çalışma alanı klasörü yolu."),
    ] = None,
) -> None:
    """İnternete çıkmadan `raw_records` kayıtlarını işlenmiş tablolara dönüştürür."""
    try:
        paths = _activate_workspace_language(workspace)
        with console.status(f"[cyan]{t('parse.spinner')}[/cyan]"):
            from mergen.pipeline.parse_service import run_parse

            summary = run_parse(paths, adapter_ids=adapter, reparse=reparse)
    except EngineError as exc:
        err_prefix = t("common.error_prefix", code=exc.code)
        console.print(f"[red]{err_prefix}[/red] {exc.message}")
        raise typer.Exit(code=1) from exc

    reason_lines: list[str] = []
    if summary.skipped_reasons:
        top_sk = sorted(summary.skipped_reasons.items(), key=lambda kv: (-kv[1], kv[0]))[:4]
        reason_lines.append("")
        reason_lines.append(f"[yellow]{t('parse.skipped_reasons')}[/yellow]")
        for label, cnt in top_sk:
            reason_lines.append(f"  • {cnt}× {escape(label)}")
    if summary.rejected_reasons:
        top_rj = sorted(summary.rejected_reasons.items(), key=lambda kv: (-kv[1], kv[0]))[:4]
        reason_lines.append("")
        reason_lines.append(f"[red]{t('parse.rejected_reasons')}[/red]")
        for label, cnt in top_rj:
            reason_lines.append(f"  • {cnt}× {escape(label)}")
    extra_block = ("\n" + "\n".join(reason_lines)) if reason_lines else ""

    console.print(
        Panel.fit(
            f"{t('parse.considered'):17s}: {summary.total_considered}\n"
            f"{t('parse.parsed'):17s}: [green]{summary.parsed}[/green]\n"
            f"{t('parse.skipped'):17s}: [yellow]{summary.skipped}[/yellow]\n"
            f"{t('parse.rejected'):17s}: [red]{summary.rejected}[/red]\n"
            f"{t('parse.observations'):17s}: {summary.observations_inserted}\n"
            f"{t('parse.evidence'):17s}: {summary.evidence_linked}"
            f"{extra_block}",
            title="mergen parse",
            border_style="green" if summary.rejected == 0 else "yellow",
        )
    )
    if summary.rejected > 0 and summary.parsed == 0:
        raise typer.Exit(code=2)


@app.command("market")
def market_command(
    sync_first: Annotated[
        bool,
        typer.Option("--sync", help="Önce TCMB EVDS3 güncel endeks serilerini indirip işler."),
    ] = False,
    workspace: Annotated[
        Path | None,
        typer.Option("--workspace", help="Özel çalışma alanı klasörü yolu."),
    ] = None,
) -> None:
    """Son iş gününe ait BIST endeksleri ve TCMB AOFM günlük değişimini gösterir."""
    try:
        paths = _activate_workspace_language(workspace)
        spin_msg = t("market.spinner_sync") if sync_first else t("market.spinner")
        with console.status(f"[cyan]{spin_msg}[/cyan]"):
            from mergen.pipeline.market_service import get_market_snapshot

            snap = get_market_snapshot(paths, sync_first=sync_first)
    except (EngineError, ValueError) as exc:
        code = exc.code if isinstance(exc, EngineError) else "config_error"
        msg = exc.message if isinstance(exc, EngineError) else str(exc)
        console.print(f"[red]{t('common.error_prefix', code=code)}[/red] {msg}")
        raise typer.Exit(code=1) from exc

    if not snap.rows:
        console.print(f"[yellow]{t('market.empty')}[/yellow]")
        return

    from rich import box

    tbl = Table(
        title=f"{t('market.title')} ({snap.latest_date or '-'})",
        box=box.SIMPLE,
        pad_edge=False,
        show_header=True,
        header_style="bold",
    )
    tbl.add_column(t("market.col_series"))
    tbl.add_column(t("market.col_date"), no_wrap=True)
    tbl.add_column(t("market.col_value"), justify="right", no_wrap=True)
    tbl.add_column(t("market.col_change"), justify="right", no_wrap=True)
    for row in snap.rows:
        if row.metric_name == "policy_rate_pct":
            val_txt = f"%{row.latest_value:.2f}"
            if row.daily_change_pts is None:
                chg_txt = "-"
            else:
                color = "green" if row.daily_change_pts > 0 else (
                    "red" if row.daily_change_pts < 0 else "white"
                )
                chg_txt = f"[{color}]{row.daily_change_pts:+.2f} puan[/{color}]"
        else:
            val_txt = f"{row.latest_value:,.2f}"
            if row.daily_change_pct is None:
                chg_txt = "-"
            else:
                color = "green" if row.daily_change_pct > 0 else (
                    "red" if row.daily_change_pct < 0 else "white"
                )
                chg_txt = f"[{color}]{row.daily_change_pct:+.2f}%[/{color}]"
        tbl.add_row(escape(row.label), row.latest_date, val_txt, chg_txt)
    console.print(tbl)
    macro_parts: list[str] = []
    if snap.ppk is not None:
        if snap.ppk.latest_decision_date:
            macro_parts.append(f"{t('market.ppk_decision')}: {snap.ppk.latest_decision_date}")
        if snap.ppk.latest_summary_date:
            macro_parts.append(f"{t('market.ppk_summary')}: {snap.ppk.latest_summary_date}")
    if snap.latest_aofm_pct is not None:
        d_txt = f" ({snap.latest_aofm_date})" if snap.latest_aofm_date else ""
        macro_parts.append(f"{t('market.aofm_label')}: %{snap.latest_aofm_pct:.2f}{d_txt}")
    if snap.latest_cpi_mom_pct is not None:
        c_month = snap.latest_cpi_date[:7] if snap.latest_cpi_date else ""
        c_txt = f" ({c_month})" if c_month else ""
        macro_parts.append(
            f"{t('market.cpi_mom_label')}: {snap.latest_cpi_mom_pct:+.2f}%{c_txt}"
        )
    if macro_parts:
        console.print(f"[dim]{t('market.macro_summary')}: " + " · ".join(macro_parts) + "[/dim]")


@app.command("funds")
def funds_command(
    workspace: Annotated[
        Path | None,
        typer.Option("--workspace", help="Özel çalışma alanı klasörü yolu."),
    ] = None,
) -> None:
    """Veritabanında hazır bulunan fonları ve kapsamlarını listeler."""
    try:
        paths = _activate_workspace_language(workspace)
        with console.status("[cyan]Kayıtlı fonlar okunuyor...[/cyan]"):
            from mergen.pipeline.workspace_service import list_funds

            funds = list_funds(paths)
    except EngineError as exc:
        err_prefix = t("common.error_prefix", code=exc.code)
        console.print(f"[red]{err_prefix}[/red] {exc.message}")
        raise typer.Exit(code=1) from exc

    if not funds:
        console.print(f"[yellow]{t('funds.empty')}[/yellow]")
        return

    table = Table(title=t("funds.title"), show_header=True, header_style="bold")
    table.add_column(t("funds.col_code"), style="cyan", no_wrap=True)
    table.add_column(t("funds.col_isin"), no_wrap=True)
    table.add_column(t("funds.col_name"))
    table.add_column(t("funds.col_range"))
    table.add_column(t("funds.col_obs"), justify="right", no_wrap=True)
    table.add_column(t("funds.col_pdr"), justify="right", no_wrap=True)
    table.add_column(t("funds.col_holdings"), justify="right", no_wrap=True)

    for item in funds:
        span = (
            f"{item.first_date} → {item.last_date}"
            if item.first_date and item.last_date
            else "-"
        )
        table.add_row(
            item.code,
            item.isin or "-",
            escape(item.name),
            span,
            str(item.observation_count),
            str(item.pdr_count),
            f"{item.active_holdings}/{item.total_holdings}",
        )
    console.print(table)


@app.command("clear")
def clear_command(
    parse_only: Annotated[
        bool,
        typer.Option("--parse", help="Ham veriyi korur, yalnızca işlenmiş tabloları temizler."),
    ] = False,
    fund: Annotated[
        str | None,
        typer.Option(
            "--fund",
            help="Ortak şirketleri koruyarak yalnızca belirtilen fonu temizler (ör. IIH).",
        ),
    ] = None,
    yes: Annotated[
        bool,
        typer.Option("--yes", "-y", help="Onay sorusu sormadan devam eder."),
    ] = False,
    workspace: Annotated[
        Path | None,
        typer.Option("--workspace", help="Özel çalışma alanı klasörü yolu."),
    ] = None,
) -> None:
    """Tüm DB'yi, işlenmiş katmanı (`--parse`) veya tek fonu (`--fund`) temizler."""
    try:
        paths = _activate_workspace_language(workspace)
    except EngineError as exc:
        err_prefix = t("common.error_prefix", code=exc.code)
        console.print(f"[red]{err_prefix}[/red] {exc.message}")
        raise typer.Exit(code=1) from exc

    if parse_only and fund is not None:
        console.print(
            f"[red]{t('common.error_prefix', code='config_error')}[/red] "
            "--parse ve --fund birlikte kullanılamaz."
        )
        raise typer.Exit(code=1)

    if not paths.db_path.exists():
        console.print(f"[yellow]{escape(t('clear.not_found', path=paths.db_path))}[/yellow]")
        return

    if fund is not None:
        target_code = fund.strip().upper()
        prompt = t("clear.confirm_fund", code=target_code, path=paths.db_path)
        if not yes and not typer.confirm(prompt, default=False):
            console.print(f"[dim]{t('clear.cancelled')}[/dim]")
            return
        try:
            with console.status(f"[cyan]{target_code} fonu temizleniyor...[/cyan]"):
                from mergen.pipeline.workspace_service import clear_fund

                fund_sum = clear_fund(paths, target_code)
        except EngineError as exc:
            err_prefix = t("common.error_prefix", code=exc.code)
            console.print(f"[red]{err_prefix}[/red] {exc.message}")
            raise typer.Exit(code=1) from exc
        console.print(
            Panel.fit(
                f"[bold green]{t('clear.done_fund', code=fund_sum.fund_code)}[/bold green]\n"
                f"{t('clear.deleted_rows', count=fund_sum.total_deleted)}\n"
                f"{t('clear.kept_shared', count=fund_sum.kept_shared_companies)}\n"
                f"{t('clear.deleted_orphans', count=fund_sum.orphan_companies_deleted)}",
                title="mergen clear --fund",
                border_style="green",
            )
        )
        return

    prompt = (
        t("clear.confirm_parse", path=paths.db_path)
        if parse_only
        else t("clear.confirm_all", path=paths.db_path)
    )
    if not yes and not typer.confirm(prompt, default=False):
        console.print(f"[dim]{t('clear.cancelled')}[/dim]")
        return

    try:
        with console.status("[cyan]Veritabanı temizleniyor...[/cyan]"):
            from mergen.pipeline.workspace_service import clear_workspace

            summary = clear_workspace(paths, parse_only=parse_only)
    except EngineError as exc:
        err_prefix = t("common.error_prefix", code=exc.code)
        console.print(f"[red]{err_prefix}[/red] {exc.message}")
        raise typer.Exit(code=1) from exc

    mode_title = t("clear.done_parse") if parse_only else t("clear.done_all")
    extra_line = (
        f"\n{t('clear.reset_rows', count=summary.raw_records_reset)}"
        if parse_only
        else f"\n{t('clear.kept_schema')}"
    )
    console.print(
        Panel.fit(
            f"[bold green]{mode_title}[/bold green]\n"
            f"{t('clear.deleted_rows', count=summary.total_deleted)}{extra_line}",
            title="mergen clear",
            border_style="green",
        )
    )


@app.command("language")
def language_command(
    show_list: Annotated[
        bool,
        typer.Option("--list", help="Desteklenen arayüz dillerini listeler."),
    ] = False,
    set_code: Annotated[
        str | None,
        typer.Option("--set", help="Etkin arayüz dilini değiştirir (ör. tr, en)."),
    ] = None,
    workspace: Annotated[
        Path | None,
        typer.Option("--workspace", help="Özel çalışma alanı klasörü yolu."),
    ] = None,
) -> None:
    """Arayüz dilini görüntüler, listeler veya değiştirir (ham veriler çevrilmez)."""
    paths = _activate_workspace_language(workspace)
    if set_code is not None:
        try:
            chosen = set_language(paths.config_path, set_code)
        except EngineError as exc:
            err_prefix = t("common.error_prefix", code=exc.code)
            console.print(f"[red]{err_prefix}[/red] {exc.message}")
            raise typer.Exit(code=1) from exc
        console.print(
            f"[green]{t('lang.updated', code=chosen, name=SUPPORTED_LANGUAGES[chosen])}[/green]"
        )
        console.print(f"[dim]{t('lang.note')}[/dim]")
        return

    current = get_language(paths.config_path)
    if show_list:
        table = Table(title=t("lang.title"), show_header=True, header_style="bold")
        table.add_column(t("lang.col_code"), style="cyan", no_wrap=True)
        table.add_column(t("lang.col_name"))
        table.add_column(t("lang.col_status"))
        for code, name in SUPPORTED_LANGUAGES.items():
            status = f"[green]{t('lang.active')}[/green]" if code == current else "-"
            table.add_row(code, name, status)
        console.print(table)
        console.print(f"[dim]{t('lang.note')}[/dim]")
        return

    console.print(t("lang.current", code=current, name=SUPPORTED_LANGUAGES[current]))
    console.print(f"[dim]{t('lang.note')}[/dim]")


@app.command("analyze")
def analyze_command(
    query: Annotated[
        str,
        typer.Argument(help="Fon kodu veya adı (ör. 3 harfli TEFAS fon kodu)."),
    ],
    window: Annotated[
        str | None,
        typer.Argument(help="Dönem kısayolu: 1m, 3m, 6m, 1y, ytd (boşsa tüm aralık)."),
    ] = None,
    date_from: Annotated[
        str | None,
        typer.Option("--from", help="Kesin başlangıç tarihi (YYYY-MM-DD)."),
    ] = None,
    date_to: Annotated[
        str | None,
        typer.Option("--to", help="Kesin bitiş tarihi (YYYY-MM-DD)."),
    ] = None,
    as_of: Annotated[
        str | None,
        typer.Option("--as-of", help="O tarihte kamuya açık kayıtlarla bakış (YYYY-MM-DD)."),
    ] = None,
    fmt: Annotated[
        str,
        typer.Option("--format", help="Çıktı biçimi: rich, markdown veya json."),
    ] = "rich",
    out: Annotated[
        Path | None,
        typer.Option("--out", help="Çıktıyı belirtilen dosyaya kaydeder."),
    ] = None,
    no_save: Annotated[
        bool,
        typer.Option("--no-save", help="`derived_metrics` tablosuna yazmadan salt okunur çalışır."),
    ] = False,
    max_chains: Annotated[
        int,
        typer.Option("--max-chains", help="Gösterilecek azami olay zinciri sayısı."),
    ] = 8,
    verbose: Annotated[
        bool,
        typer.Option("--verbose", "-v", help="Aday SPK eşleşmelerini ve teknik notları gösterir."),
    ] = False,
    no_prompt: Annotated[
        bool,
        typer.Option("--no-prompt", help="Eksik veri için etkileşimli soru sormaz."),
    ] = False,
    workspace: Annotated[
        Path | None,
        typer.Option("--workspace", help="Özel çalışma alanı klasörü yolu."),
    ] = None,
) -> None:
    """İşlenmiş verileri birleştirerek okunabilir konsol, Markdown veya JSON raporu üretir."""
    chosen_fmt = fmt.strip().lower()
    paths = _activate_workspace_language(workspace)
    if chosen_fmt not in ("rich", "markdown", "json"):
        err_prefix = t("common.error_prefix", code="config_error")
        console.print(f"[red]{err_prefix}[/red] {t('analyze.bad_format', fmt=fmt)}")
        raise typer.Exit(code=1)

    can_prompt = chosen_fmt == "rich" and not no_prompt and should_enter_shell()
    if can_prompt and paths.db_path.exists():
        from mergen.pipeline.analyze_service import inspect_fund_readiness
        from mergen.pipeline.parse_service import run_parse
        from mergen.pipeline.sync_service import run_sync, validate_fund_code

        readiness = inspect_fund_readiness(paths, query)
        if not readiness.has_processed_data:
            if readiness.pending_raw_count > 0:
                if typer.confirm(
                    f"{readiness.fund_code} için {readiness.pending_raw_count} işlenmemiş ham "
                    "kayıt var. Analizden önce işlensin mi?",
                    default=True,
                ):
                    run_parse(paths)
            else:
                if typer.confirm(
                    f"{readiness.fund_code} veritabanında henüz yok. "
                    "Şimdi TEFAS + EVDS + KAP verilerini indirip işleyelim mi?",
                    default=False,
                ):
                    try:
                        code = validate_fund_code(readiness.fund_code)
                        sync_res = run_sync(
                            paths,
                            fund_code=code,
                            on_progress=lambda msg: console.print(f"  [dim]{escape(msg)}[/dim]"),
                        )
                        if any(r.error_code == "fund_not_found" for r in sync_res.results):
                            console.print(
                                f"[red]{escape(sync_res.results[0].error_message or '')}[/red]"
                            )
                            raise typer.Exit(code=1)
                        run_parse(paths)
                    except (EngineError, ValueError) as exc:
                        code_e = exc.code if isinstance(exc, EngineError) else "config_error"
                        msg_e = exc.message if isinstance(exc, EngineError) else str(exc)
                        console.print(f"[red]{t('common.error_prefix', code=code_e)}[/red] {msg_e}")
                        raise typer.Exit(code=1) from exc
        else:
            if readiness.pending_raw_count > 0 and typer.confirm(
                f"İşlenmemiş {readiness.pending_raw_count} yeni ham kayıt var. "
                "Analizden önce işlensin mi?",
                default=True,
            ):
                run_parse(paths)
            if (
                readiness.pdr_count > 0
                and readiness.equity_holdings_count > 0
                and readiness.held_oda_count == 0
                and typer.confirm(
                    f"{readiness.fund_code} portföy şirketleri için KAP ÖDA bildirimleri "
                    "henüz indirilmemiş. Şimdi indirip işleyelim mi?",
                    default=False,
                )
            ):
                run_sync(
                    paths,
                    fund_code=readiness.fund_code,
                    adapter_ids=["tr_kap_oda"],
                    on_progress=lambda msg: console.print(f"  [dim]{escape(msg)}[/dim]"),
                )
                run_parse(paths, adapter_ids=["tr_kap_oda"])

    try:
        if chosen_fmt == "rich":
            with console.status(f"[cyan]{t('analyze.spinner')}[/cyan]"):
                from mergen.cli.render_analyze import render_markdown, render_rich
                from mergen.pipeline.analyze_service import run_analyze

                report = run_analyze(
                    paths,
                    query,
                    window=window,
                    date_from=date_from,
                    date_to=date_to,
                    as_of=as_of,
                    save_metrics=not no_save,
                )
        else:
            from mergen.cli.render_analyze import render_json, render_markdown, render_rich
            from mergen.pipeline.analyze_service import run_analyze

            report = run_analyze(
                paths,
                query,
                window=window,
                date_from=date_from,
                date_to=date_to,
                as_of=as_of,
                save_metrics=not no_save,
            )
    except (EngineError, ValueError) as exc:
        code = exc.code if isinstance(exc, EngineError) else "config_error"
        msg = exc.message if isinstance(exc, EngineError) else str(exc)
        err_prefix = t("common.error_prefix", code=code)
        console.print(f"[red]{err_prefix}[/red] {msg}")
        raise typer.Exit(code=1) from exc

    if chosen_fmt == "json":
        rendered = render_json(report)
        if out is not None:
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(rendered, encoding="utf-8")
            console.print(f"[green]{escape(t('analyze.saved_file', path=out))}[/green]")
        else:
            typer.echo(rendered)
        return

    if chosen_fmt == "markdown":
        rendered = render_markdown(report, max_chains=max_chains, verbose=verbose)
        if out is not None:
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(rendered, encoding="utf-8")
            console.print(f"[green]{escape(t('analyze.saved_file', path=out))}[/green]")
        else:
            typer.echo(rendered)
        return

    render_rich(console, report, max_chains=max_chains, verbose=verbose)
    if out is not None:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(
            render_markdown(report, max_chains=max_chains, verbose=verbose),
            encoding="utf-8",
        )
        console.print(f"[green]{escape(t('analyze.saved_file', path=out))}[/green]")


@review_app.command("list")
def review_list_command(
    status: Annotated[
        str,
        typer.Option("--status", help="Durum filtresi: pending, approved, rejected, all."),
    ] = "pending",
    scan: Annotated[
        bool,
        typer.Option("--scan", help="Önce olası mükerrer şirket adaylarını tarar."),
    ] = False,
    workspace: Annotated[
        Path | None,
        typer.Option("--workspace", help="Özel çalışma alanı klasörü yolu."),
    ] = None,
) -> None:
    """Belirsiz varlık eşleşmelerini listeler."""
    chosen = status.strip().lower()
    if chosen not in ("pending", "approved", "rejected", "all"):
        console.print("[red]Geçersiz durum filtresi (pending, approved, rejected, all).[/red]")
        raise typer.Exit(code=1)
    try:
        paths = _activate_workspace_language(workspace)
        with console.status("[cyan]İnceleme kuyruğu yükleniyor...[/cyan]"):
            from mergen.pipeline.review_service import list_reviews, scan_review_candidates

            if scan:
                added = scan_review_candidates(paths)
            items = list_reviews(paths, status=chosen)  # type: ignore[arg-type]
        if scan:
            console.print(f"[dim]Tarama tamamlandı: {added} yeni aday eklendi.[/dim]")
    except EngineError as exc:
        console.print(f"[red]{t('common.error_prefix', code=exc.code)}[/red] {exc.message}")
        raise typer.Exit(code=1) from exc

    if not items:
        console.print(f"[dim]{t('review.empty')}[/dim]")
        return

    tbl = Table(title=t("review.title"), show_header=True, header_style="bold")
    tbl.add_column("ID", style="cyan", no_wrap=True)
    tbl.add_column("Sol Varlık")
    tbl.add_column("Sağ Varlık")
    tbl.add_column("Yöntem", no_wrap=True)
    tbl.add_column("Skor", justify="right", no_wrap=True)
    tbl.add_column("Durum", no_wrap=True)
    for it in items:
        tbl.add_row(
            it.id,
            f"{escape(it.left_code or '-')} · {escape(it.left_name[:28])}",
            f"{escape(it.right_code or '-')} · {escape(it.right_name[:28])}",
            it.match_method,
            f"{it.match_score:.2f}",
            it.status,
        )
    console.print(tbl)


@review_app.command("approve")
def review_approve_command(
    review_id: Annotated[str, typer.Argument(help="Onaylanacak inceleme ID.")],
    note: Annotated[str | None, typer.Option("--note", help="İsteğe bağlı not.")] = None,
    workspace: Annotated[
        Path | None,
        typer.Option("--workspace", help="Özel çalışma alanı klasörü yolu."),
    ] = None,
) -> None:
    """Belirsiz eşleşmeyi geri alınabilir `manual_review` alias ile onaylar."""
    try:
        paths = _activate_workspace_language(workspace)
        from mergen.pipeline.review_service import decide_review

        item = decide_review(paths, review_id, decision="approved", note=note)
    except EngineError as exc:
        console.print(f"[red]{t('common.error_prefix', code=exc.code)}[/red] {exc.message}")
        raise typer.Exit(code=1) from exc
    console.print(f"[green]{t('review.approved', id=item.id)}[/green]")


@review_app.command("reject")
def review_reject_command(
    review_id: Annotated[str, typer.Argument(help="Reddedilecek inceleme ID.")],
    note: Annotated[str | None, typer.Option("--note", help="İsteğe bağlı not.")] = None,
    workspace: Annotated[
        Path | None,
        typer.Option("--workspace", help="Özel çalışma alanı klasörü yolu."),
    ] = None,
) -> None:
    """Belirsiz eşleşmeyi reddeder (kayıt silinmez)."""
    try:
        paths = _activate_workspace_language(workspace)
        from mergen.pipeline.review_service import decide_review

        item = decide_review(paths, review_id, decision="rejected", note=note)
    except EngineError as exc:
        console.print(f"[red]{t('common.error_prefix', code=exc.code)}[/red] {exc.message}")
        raise typer.Exit(code=1) from exc
    console.print(f"[yellow]{t('review.rejected', id=item.id)}[/yellow]")


@review_app.command("unmerge")
def review_unmerge_command(
    alias_or_review_id: Annotated[
        str, typer.Argument(help="Pasifleştirilecek alias ID veya inceleme ID.")
    ],
    note: Annotated[str | None, typer.Option("--note", help="İsteğe bağlı not.")] = None,
    workspace: Annotated[
        Path | None,
        typer.Option("--workspace", help="Özel çalışma alanı klasörü yolu."),
    ] = None,
) -> None:
    """Birleştirilmiş bir alias kaydını veri kaybı olmadan pasifleştirir."""
    try:
        paths = _activate_workspace_language(workspace)
        from mergen.pipeline.review_service import unmerge_alias

        alias = unmerge_alias(paths, alias_or_review_id, note=note)
    except EngineError as exc:
        console.print(f"[red]{t('common.error_prefix', code=exc.code)}[/red] {exc.message}")
        raise typer.Exit(code=1) from exc
    console.print(
        f"[green]{t('review.unmerged', id=alias.id, text=escape(alias.alias_text))}[/green]"
    )


@review_app.command("alias")
def review_alias_command(
    isin_or_code: Annotated[str, typer.Argument(help="Mevcut ISIN veya ticker (ör. EBEB0).")],
    ticker: Annotated[str, typer.Argument(help="Doğru ticker kodu (ör. EBEBK).")],
    name: Annotated[
        str | None,
        typer.Option("--name", help="İsteğe bağlı doğru şirket adı."),
    ] = None,
    workspace: Annotated[
        Path | None,
        typer.Option("--workspace", help="Özel çalışma alanı klasörü yolu."),
    ] = None,
) -> None:
    """Manuel `ISIN → ticker` düzeltmesi ekler ve birincil kodu günceller."""
    try:
        paths = _activate_workspace_language(workspace)
        from mergen.pipeline.review_service import add_manual_alias

        alias = add_manual_alias(paths, isin_or_code, ticker, canonical_name=name)
    except EngineError as exc:
        console.print(f"[red]{t('common.error_prefix', code=exc.code)}[/red] {exc.message}")
        raise typer.Exit(code=1) from exc
    msg = t("review.aliased", src=escape(isin_or_code.upper()), dst=alias.alias_text)
    console.print(f"[green]{msg}[/green]")


@review_app.command("aliases")
def review_aliases_command(
    query: Annotated[str | None, typer.Option("--query", help="Kod/alias arama filtresi.")] = None,
    show_all: Annotated[
        bool, typer.Option("--all", help="Unmerge edilmiş pasif kayıtları da gösterir.")
    ] = False,
    workspace: Annotated[
        Path | None,
        typer.Option("--workspace", help="Özel çalışma alanı klasörü yolu."),
    ] = None,
) -> None:
    """Etkin (veya tüm) varlık alias kayıtlarını listeler."""
    try:
        paths = _activate_workspace_language(workspace)
        from mergen.pipeline.review_service import list_aliases

        items = list_aliases(paths, query=query, include_inactive=show_all)
    except EngineError as exc:
        console.print(f"[red]{t('common.error_prefix', code=exc.code)}[/red] {exc.message}")
        raise typer.Exit(code=1) from exc
    if not items:
        console.print("[dim]Eşleşen alias kaydı bulunamadı.[/dim]")
        return
    tbl = Table(title="Varlık Alias Kayıtları", show_header=True, header_style="bold")
    tbl.add_column("ID", style="cyan", no_wrap=True)
    tbl.add_column("Kod", no_wrap=True)
    tbl.add_column("Alias")
    tbl.add_column("Yöntem", no_wrap=True)
    tbl.add_column("Durum", no_wrap=True)
    for it in items:
        tbl.add_row(
            it.id,
            escape(it.canonical_code or "-"),
            escape(it.alias_text),
            it.match_method,
            "[green]aktif[/green]" if it.is_active else "[dim]pasif[/dim]",
        )
    console.print(tbl)


@app.command("compare")
def compare_command(
    targets: Annotated[
        list[str],
        typer.Argument(help="2+ fon kodu ve isteğe bağlı sonda dönem (ör. F1 F2 [F3 ...] [6m])."),
    ],
    window_opt: Annotated[
        str | None,
        typer.Option("--window", help="Dönem kısayolu: 1m, 3m, 6m, 1y, ytd veya all."),
    ] = None,
    date_from: Annotated[
        str | None,
        typer.Option("--from", help="Kesin başlangıç tarihi (YYYY-MM-DD)."),
    ] = None,
    date_to: Annotated[
        str | None,
        typer.Option("--to", help="Kesin bitiş tarihi (YYYY-MM-DD)."),
    ] = None,
    as_of: Annotated[
        str | None,
        typer.Option("--as-of", help="O tarihte kamuya açık kayıtlarla bakış (YYYY-MM-DD)."),
    ] = None,
    fmt: Annotated[
        str,
        typer.Option("--format", help="Çıktı biçimi: rich, markdown veya json."),
    ] = "rich",
    out: Annotated[
        Path | None,
        typer.Option("--out", help="Çıktıyı belirtilen dosyaya kaydeder."),
    ] = None,
    workspace: Annotated[
        Path | None,
        typer.Option("--workspace", help="Özel çalışma alanı klasörü yolu."),
    ] = None,
) -> None:
    """2 fonu detaylı, 3+ fonu ortak pencere kıyas matrisi olarak karşılaştırır."""
    chosen_fmt = fmt.strip().lower()
    paths = _activate_workspace_language(workspace)
    if chosen_fmt not in ("rich", "markdown", "json"):
        err_prefix = t("common.error_prefix", code="config_error")
        console.print(f"[red]{err_prefix}[/red] {t('analyze.bad_format', fmt=fmt)}")
        raise typer.Exit(code=1)

    import re

    fund_list = list(targets)
    window = window_opt
    if (
        window is None
        and len(fund_list) >= 3
        and (
            fund_list[-1].strip().lower() in {"1m", "3m", "6m", "1y", "ytd", "all"}
            or re.fullmatch(r"\d+[my]", fund_list[-1].strip().lower())
        )
    ):
        window = fund_list.pop()

    if len(fund_list) < 2:
        err_prefix = t("common.error_prefix", code="config_error")
        console.print(f"[red]{err_prefix}[/red] {t('compare.min_two_cli')}")
        raise typer.Exit(code=1)

    if len(fund_list) >= 3:
        try:
            with console.status(f"[cyan]{t('compare.spinner_multi')}[/cyan]"):
                from mergen.cli.render_compare import (
                    render_multi_compare_json,
                    render_multi_compare_markdown,
                    render_multi_compare_rich,
                )
                from mergen.pipeline.compare_service import run_compare_many

                multi_report = run_compare_many(
                    paths,
                    fund_list,
                    window=window,
                    date_from=date_from,
                    date_to=date_to,
                    as_of=as_of,
                )
        except (EngineError, ValueError) as exc:
            code = exc.code if isinstance(exc, EngineError) else "config_error"
            msg = exc.message if isinstance(exc, EngineError) else str(exc)
            console.print(f"[red]{t('common.error_prefix', code=code)}[/red] {msg}")
            raise typer.Exit(code=1) from exc

        if chosen_fmt == "json":
            rendered = render_multi_compare_json(multi_report)
            if out is not None:
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_text(rendered, encoding="utf-8")
                console.print(f"[green]{escape(t('analyze.saved_file', path=out))}[/green]")
            else:
                typer.echo(rendered)
            return
        if chosen_fmt == "markdown":
            rendered = render_multi_compare_markdown(multi_report)
            if out is not None:
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_text(rendered, encoding="utf-8")
                console.print(f"[green]{escape(t('analyze.saved_file', path=out))}[/green]")
            else:
                typer.echo(rendered)
            return
        render_multi_compare_rich(console, multi_report)
        if out is not None:
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(render_multi_compare_markdown(multi_report), encoding="utf-8")
            console.print(f"[green]{escape(t('analyze.saved_file', path=out))}[/green]")
        return

    fund_left, fund_right = fund_list[0], fund_list[1]
    try:
        with console.status(f"[cyan]{t('compare.spinner')}[/cyan]"):
            from mergen.cli.render_compare import (
                render_compare_json,
                render_compare_markdown,
                render_compare_rich,
            )
            from mergen.pipeline.compare_service import run_compare

            report = run_compare(
                paths,
                fund_left,
                fund_right,
                window=window,
                date_from=date_from,
                date_to=date_to,
                as_of=as_of,
            )
    except (EngineError, ValueError) as exc:
        code = exc.code if isinstance(exc, EngineError) else "config_error"
        msg = exc.message if isinstance(exc, EngineError) else str(exc)
        console.print(f"[red]{t('common.error_prefix', code=code)}[/red] {msg}")
        raise typer.Exit(code=1) from exc

    if chosen_fmt == "json":
        rendered = render_compare_json(report)
        if out is not None:
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(rendered, encoding="utf-8")
            console.print(f"[green]{escape(t('analyze.saved_file', path=out))}[/green]")
        else:
            typer.echo(rendered)
        return

    if chosen_fmt == "markdown":
        rendered = render_compare_markdown(report)
        if out is not None:
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(rendered, encoding="utf-8")
            console.print(f"[green]{escape(t('analyze.saved_file', path=out))}[/green]")
        else:
            typer.echo(rendered)
        return

    render_compare_rich(console, report)
    if out is not None:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(render_compare_markdown(report), encoding="utf-8")
        console.print(f"[green]{escape(t('analyze.saved_file', path=out))}[/green]")


@app.command("import")
def import_command(
    adapter_id: Annotated[
        str,
        typer.Argument(help="`imports/<adapter_id>/` klasör adı (ör. bist_eod_drop)."),
    ],
    slot: Annotated[
        str,
        typer.Option("--slot", help="Soket: eod_market, fund_data, disclosure, regulatory."),
    ] = "eod_market",
    date_from: Annotated[
        str | None,
        typer.Option("--from", help="Kayıt tarihi alt sınırı (YYYY-MM-DD)."),
    ] = None,
    date_to: Annotated[
        str | None,
        typer.Option("--to", help="Kayıt tarihi üst sınırı (YYYY-MM-DD)."),
    ] = None,
    workspace: Annotated[
        Path | None,
        typer.Option("--workspace", help="Özel çalışma alanı klasörü yolu."),
    ] = None,
) -> None:
    """`imports/<adapter_id>/` içindeki CSV/JSON/XLSX/PDF dosyalarını güvenle içeri alır."""
    chosen_slot = slot.strip().lower()
    if chosen_slot not in ("eod_market", "fund_data", "disclosure", "regulatory"):
        console.print(
            "[red]Geçersiz slot (eod_market, fund_data, disclosure, regulatory).[/red]"
        )
        raise typer.Exit(code=1)
    try:
        paths = _activate_workspace_language(workspace)
        since_d = date.fromisoformat(date_from) if date_from else None
        until_d = date.fromisoformat(date_to) if date_to else None
        with console.status("[cyan]Dosyalar içeri alınıyor...[/cyan]"):
            from mergen.pipeline.file_drop_service import import_file_drop

            summary = import_file_drop(
                paths,
                adapter_id,
                slot=chosen_slot,  # type: ignore[arg-type]
                since=since_d,
                until=until_d,
            )
    except (EngineError, ValueError) as exc:
        code = exc.code if isinstance(exc, EngineError) else "config_error"
        msg = exc.message if isinstance(exc, EngineError) else str(exc)
        console.print(f"[red]{t('common.error_prefix', code=code)}[/red] {msg}")
        raise typer.Exit(code=1) from exc

    if not summary.items:
        console.print(f"[dim]{t('import.empty', path=summary.import_dir)}[/dim]")
        return

    tbl = Table(title=f"mergen import · {summary.adapter_id}", show_header=True)
    tbl.add_column("Dosya", style="cyan")
    tbl.add_column("Durum", no_wrap=True)
    tbl.add_column("Kayıt", justify="right", no_wrap=True)
    tbl.add_column("Not")
    for it in summary.items:
        if it.status == "imported":
            st = "[green]alındı[/green]"
            note = (
                f"tarih dışı: {it.records_filtered}"
                if it.records_filtered
                else "processed/"
            )
        elif it.status == "skipped_duplicate":
            st = "[yellow]atlandı[/yellow]"
            note = "aynı SHA-256 daha önce işlendi"
        else:
            st = "[red]hatalı[/red]"
            note = escape(it.error_message or "failed/")
        tbl.add_row(escape(it.filename), st, str(it.records_inserted), note)
    console.print(tbl)
    summary_msg = t(
        "import.summary",
        imp=summary.imported_files,
        dup=summary.skipped_duplicates,
        fail=summary.failed_files,
        rows=summary.records_inserted,
    )
    console.print(f"[dim]{summary_msg}[/dim]")
    if summary.failed_files > 0 and summary.imported_files == 0:
        raise typer.Exit(code=2)


@app.command("mcp")
def mcp_command(
    allow_write: Annotated[
        bool,
        typer.Option(
            "--allow-write",
            help=(
                "Varsayılan kapalıdır. Açıldığında +5 kontrollü yazma/sync aracını "
                "etkinleştirir (sync_fund <=366g, sync_market <=366g, parse_workspace, "
                "import_file_drop, manage_review). Yıkıcı clear yalnızca CLI'da kalır."
            ),
        ),
    ] = False,
    force_stdio: Annotated[
        bool,
        typer.Option(
            "--force-stdio",
            help="Etkileşimli terminal kontrolünü atlayıp doğrudan JSON-RPC modunu açar.",
        ),
    ] = False,
    setup: Annotated[
        str | None,
        typer.Option(
            "--setup",
            help="Register mergen in an MCP client config (antigravity, claude, cursor, windsurf).",
        ),
    ] = None,
    workspace: Annotated[
        Path | None,
        typer.Option("--workspace", help="Özel çalışma alanı klasörü yolu."),
    ] = None,
) -> None:
    """Yerel stdio MCP sunucusunu başlatır (varsayılan: salt okunur mode=ro)."""
    if setup is not None:
        try:
            _activate_workspace_language(workspace)
            from mergen.mcp_server.setup import install_mcp_client_config

            res = install_mcp_client_config(
                setup,
                allow_write=allow_write,
                workspace=workspace,
            )
            mode_label = "--allow-write (21 tools)" if allow_write else "read_only (16 tools)"
            lines = [
                f"[bold green]{t('mcp.setup_ok', client=escape(res.client))}[/bold green]",
                "",
                f"{t('mcp.setup_file'):<7}: {escape(str(res.config_path))}",
                f"{t('mcp.setup_mode'):<7}: {escape(mode_label)}",
            ]
            if res.backup_path is not None:
                lines.append(f"{t('mcp.setup_backup'):<7}: {escape(str(res.backup_path))}")
            lines.append("")
            lines.append(f"[dim]{t('mcp.setup_restart', client=escape(res.client))}[/dim]")
            console.print(
                Panel.fit("\n".join(lines), title=t("mcp.setup_title"), border_style="cyan")
            )
            return
        except EngineError as exc:
            console.print(f"[red]{t('common.error_prefix', code=exc.code)}[/red] {exc.message}")
            raise typer.Exit(code=1) from exc
    if sys.stdin.isatty() and sys.stdout.isatty() and not force_stdio:
        args_list = '["mcp", "--allow-write"]' if allow_write else '["mcp"]'
        console.print(
            Panel.fit(
                f"{t('mcp.info_line1')}\n"
                f"{t('mcp.info_line2')}\n\n"
                f"[bold]{t('mcp.info_cfg_header')}[/bold]\n"
                f'  "mergen": {{"command": "mergen", "args": {args_list}}}\n\n'
                f"[dim]{t('mcp.info_tip_setup')}\n"
                f"{t('mcp.info_tip_ro')}\n"
                f"{t('mcp.info_tip_stdio')}[/dim]",
                title=t("mcp.info_title"),
                border_style="cyan",
            )
        )
        return
    try:
        paths = _activate_workspace_language(workspace)
        from mergen.mcp_server import run_mcp_server

        run_mcp_server(paths, allow_write=allow_write)
    except EngineError as exc:
        console.print(f"[red]{t('common.error_prefix', code=exc.code)}[/red] {exc.message}")
        raise typer.Exit(code=1) from exc


@app.command("demo")
def demo_command(
    out: Annotated[
        Path | None,
        typer.Option(
            "--out",
            help="Sentetik demo çalışma alanı klasörü (varsayılan: <workspace>/demo).",
        ),
    ] = None,
    force: Annotated[
        bool,
        typer.Option("--force", help="Var olan demo workspace.db dosyasının üzerine yazar."),
    ] = False,
    workspace: Annotated[
        Path | None,
        typer.Option("--workspace", help="Özel çalışma alanı klasörü yolu."),
    ] = None,
) -> None:
    """Tamamen kurgusal/sentetik veriyle internetsiz demo çalışma alanı kurar."""
    try:
        base_paths = _activate_workspace_language(workspace)
        target = out if out is not None else (base_paths.root / "demo")
        with console.status(f"[cyan]{t('demo.spinner')}[/cyan]"):
            from mergen.pipeline.demo_service import build_demo_workspace

            summary = build_demo_workspace(target, force=force)
    except EngineError as exc:
        console.print(f"[red]{t('common.error_prefix', code=exc.code)}[/red] {exc.message}")
        raise typer.Exit(code=1) from exc

    demo_path = escape(str(summary.workspace_dir))
    funds_val = t(
        "demo.funds_fmt",
        funds=", ".join(summary.funds),
        days=summary.trading_days,
        snaps=summary.snapshots,
    )
    recs_val = t(
        "demo.records_fmt",
        obs=summary.observations_created,
        evs=summary.events_created,
    )
    console.print(
        Panel.fit(
            f"[bold green]{t('demo.done')}[/bold green]\n\n"
            f"{t('demo.label_dir'):8s}: {demo_path}\n"
            f"{t('demo.label_funds'):8s}: {funds_val}\n"
            f"{t('demo.label_records'):8s}: {recs_val}\n\n"
            f"[cyan]{t('demo.try_next')}[/cyan]\n"
            f"  mergen analyze DEMO1 --workspace \"{demo_path}\"\n"
            f"  mergen compare DEMO1 DEMO2 --workspace \"{demo_path}\"\n"
            f"  mergen mcp --workspace \"{demo_path}\"",
            title="mergen demo",
            border_style="green",
        )
    )
