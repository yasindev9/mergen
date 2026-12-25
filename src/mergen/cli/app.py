"""mergen CLI (typer + rich) — Phase 1A skeleton (`init` and `help`)."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from mergen import __version__
from mergen.config import resolve_workspace_path
from mergen.domain.errors import EngineError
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
            "mergen sync 2026/06 --fund RBH",
            "[dim]Adım 1B–1D[/dim]",
            "Ham veriyi raw_records katmanına indirir",
        ),
        (
            "mergen parse [--reparse]",
            "[dim]Adım 1B–1D[/dim]",
            "İnternetsiz olarak ham veriyi düğüm ve bağlara işler",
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
