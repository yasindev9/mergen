"""mergen CLI (typer + rich) — Phase 1A skeleton (`init` and `help`)."""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich.table import Table

from mergen import __version__
from mergen.config import resolve_workspace_path
from mergen.domain.errors import EngineError
from mergen.pipeline import parse_since_arg, run_parse, run_sync
from mergen.storage import init_database

app = typer.Typer(
    name="mergen",
    help="Yerel, kanıtlı ve LLM bağımsız finansal araştırma motoru.",
    no_args_is_help=False,
    add_completion=False,
)
console = Console()


def _render_help() -> None:
    console.print(
        Panel.fit(
            f"[bold cyan]mergen[/bold cyan] v{__version__}\n"
            "Yerel, kanıtlı ve LLM bağımsız araştırma motoru",
            border_style="cyan",
        )
    )
    table = Table(title="Komut Akışı", show_header=True, header_style="bold")
    table.add_column("Komut", style="green")
    table.add_column("Durum")
    table.add_column("Açıklama")
    rows = (
        (
            "mergen init [--workspace PATH]",
            "[green]Hazır[/green]",
            "Çalışma alanı, config.toml ve workspace.db kurar",
        ),
        (
            "mergen help",
            "[green]Hazır[/green]",
            "Bu özet ve komut rehberini gösterir",
        ),
        (
            "mergen sync [2026/06] [--fund RBH]",
            "[green]Hazır[/green]",
            "Ham veriyi indirir (TEFAS + EVDS3 + SPK + KAP PDR/ÖDA)",
        ),
        (
            "mergen parse [--reparse]",
            "[green]Hazır[/green]",
            "İnternetsiz olarak ham veriyi düğüm, bağ, olay ve ölçümlere işler",
        ),
        (
            "mergen analyze RBH [6m]",
            "[dim]Faz 2[/dim]",
            "Okunabilir konsol analizi ve metrik özetini üretir",
        ),
        (
            "mergen review list|approve|unmerge",
            "[dim]Faz 4[/dim]",
            "Belirsiz varlık eşleşmelerini yönetir",
        ),
        (
            "mergen mcp",
            "[dim]Faz 5[/dim]",
            "Salt okunur yerel stdio MCP sunucusunu başlatır",
        ),
    )
    for cmd, status, desc in rows:
        table.add_row(cmd, status, desc)
    console.print(table)


@app.callback(invoke_without_command=True)
def main_callback(ctx: typer.Context) -> None:
    """Display friendly overview when invoked with no subcommand."""
    if ctx.invoked_subcommand is None:
        _render_help()


@app.command("help")
def help_command() -> None:
    """Komut rehberini ve proje akışını gösterir."""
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
        paths = resolve_workspace_path(workspace)
        created_config = paths.ensure_layout(write_default_config=True)
        created_db, applied = init_database(paths.db_path)
    except EngineError as exc:
        console.print(f"[red]Hata ({exc.code}):[/red] {exc.message}")
        raise typer.Exit(code=1) from exc

    status_label = "Yeni kurulum tamamlandı" if created_db else "Çalışma alanı zaten kurulu"
    applied_label = ", ".join(applied) if applied else "yok (şema güncel)"
    config_label = "yeni oluşturuldu" if created_config else "mevcut korundu"

    console.print(
        Panel.fit(
            f"[bold green]{status_label}[/bold green]\n\n"
            f"Çalışma alanı : {paths.root}\n"
            f"Veritabanı    : {paths.db_path}\n"
            f"Yapılandırma  : {paths.config_path} ({config_label})\n"
            f"Migrasyonlar  : {applied_label}",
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
        paths = resolve_workspace_path(workspace)
        parsed_since = parse_since_arg(since) if since else None
        parsed_until = date.fromisoformat(until) if until else None
        console.print(f"[dim]Çalışma alanı: {escape(str(paths.root))}[/dim]")
        console.print(
            f"[cyan]Sync başlıyor[/cyan] · fon={fund or 'varsayılan (config.toml)'} · "
            f"başlangıç={parsed_since.isoformat() if parsed_since else 'varsayılan'} · "
            f"bitiş={parsed_until.isoformat() if parsed_until else date.today().isoformat()}"
        )

        def _on_adapter_done(res: object) -> None:
            aid = getattr(res, "adapter_id", "")
            status = getattr(res, "status", "")
            if status == "ok":
                console.print(
                    f"  [green]{escape('[ok]')}[/green] {escape(str(aid))}: "
                    f"çekilen={getattr(res, 'fetched', 0)}, "
                    f"yeni={getattr(res, 'inserted', 0)}, "
                    f"mükerrer={getattr(res, 'duplicates', 0)}"
                )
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
        console.print(
            "\n[yellow]İşlem kullanıcı tarafından durduruldu.[/yellow] "
            "Şu ana kadar tamamlanan kayıtlar veritabanında korundu."
        )
        raise typer.Exit(code=130) from exc
    except (EngineError, ValueError) as exc:
        code = exc.code if isinstance(exc, EngineError) else "config_error"
        msg = exc.message if isinstance(exc, EngineError) else str(exc)
        console.print(f"[red]Hata ({code}):[/red] {msg}")
        raise typer.Exit(code=1) from exc

    mode_label = " (dry-run — yazma yapılmadı)" if summary.dry_run else ""
    table = Table(
        title=(
            f"mergen sync · {summary.fund_code} · "
            f"{summary.since.isoformat()} → {summary.until.isoformat()}{mode_label}"
        )
    )
    table.add_column("Adaptör", style="cyan")
    table.add_column("Durum")
    table.add_column("Çekilen", justify="right")
    table.add_column("Yeni", justify="right")
    table.add_column("Mükerrer", justify="right")
    table.add_column("Son Tarih / Not")

    for res in summary.results:
        if res.status == "ok":
            status_cell = "[green]ok[/green]"
            note = res.last_record_date or "-"
        elif res.status == "dry_run":
            status_cell = "[yellow]dry_run[/yellow]"
            note = f"{res.chunks} istek parçası"
        else:
            status_cell = "[red]degraded[/red]"
            note = f"{res.error_code}: {res.error_message}"
        table.add_row(
            res.adapter_id,
            status_cell,
            str(res.fetched),
            str(res.inserted),
            str(res.duplicates),
            note,
        )
    console.print(table)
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
        paths = resolve_workspace_path(workspace)
        with console.status("[cyan]Ham kayıtlar yerel olarak işleniyor...[/cyan]"):
            summary = run_parse(paths, adapter_ids=adapter, reparse=reparse)
    except EngineError as exc:
        console.print(f"[red]Hata ({exc.code}):[/red] {exc.message}")
        raise typer.Exit(code=1) from exc

    console.print(
        Panel.fit(
            f"Değerlendirilen : {summary.total_considered}\n"
            f"İşlenen (parsed): [green]{summary.parsed}[/green]\n"
            f"Atlanan (skip)  : [yellow]{summary.skipped}[/yellow]\n"
            f"Reddedilen      : [red]{summary.rejected}[/red]\n"
            f"Yeni gözlem     : {summary.observations_inserted}\n"
            f"Kanıt bağı      : {summary.evidence_linked}",
            title="mergen parse",
            border_style="green" if summary.rejected == 0 else "yellow",
        )
    )
    if summary.rejected > 0 and summary.parsed == 0:
        raise typer.Exit(code=2)
