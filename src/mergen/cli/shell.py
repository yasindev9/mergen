"""Interactive `mergen>` console shell (REPL) reusing existing Typer commands."""

# Author: Yasin Durak | https://github.com/yasindev9/mergen

from __future__ import annotations

import os
import shlex
import sys
from collections.abc import Callable
from pathlib import Path

import click
import typer
from rich.console import Console
from rich.markup import escape
from rich.panel import Panel

from mergen import __author__, __version__
from mergen.config import WorkspacePaths
from mergen.config.settings import WORKSPACE_ENV_VAR
from mergen.i18n import t

_EXIT_COMMANDS = frozenset({"exit", "quit", "q"})
_CLS_COMMANDS = frozenset({"cls", "screen"})


def split_shell_args(line: str) -> list[str]:
    """Split an interactive command line safely across Windows and POSIX paths."""
    is_posix = os.name != "nt"
    tokens = shlex.split(line, posix=is_posix)
    if not is_posix:
        cleaned: list[str] = []
        for tok in tokens:
            if len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in ('"', "'"):
                cleaned.append(tok[1:-1])
            else:
                cleaned.append(tok)
        return cleaned
    return tokens


def clear_terminal_scrollback(console: Console) -> None:
    """Clear both visible viewport and terminal scrollback history (Windows & POSIX)."""
    if sys.stdout.isatty():
        if os.name == "nt":
            os.system("cls")
        sys.stdout.write("\x1b[3J\x1b[2J\x1b[H")
        sys.stdout.flush()
    else:
        console.clear()


def _print_banner(console: Console, paths: WorkspacePaths) -> None:
    db_info = str(paths.db_path) if paths.db_path.exists() else t("shell.no_db")
    funds_label = "-"
    if paths.db_path.exists():
        try:
            from mergen.pipeline.workspace_service import list_funds

            funds = list_funds(paths)
            funds_label = ", ".join(f.code for f in funds) if funds else t("shell.no_funds")
        except Exception:
            funds_label = t("shell.no_funds")

    body = (
        f"[bold cyan]mergen[/bold cyan] v{__version__}  ·  {t('app.tagline')}\n"
        f"[dim]{__author__} · github.com/yasindev9/mergen[/dim]\n\n"
        f"{t('shell.label_db'):14s}: {escape(db_info)}\n"
        f"{t('shell.label_funds'):14s}: {escape(funds_label)}\n\n"
        f"[dim]{t('shell.hints')}[/dim]"
    )
    console.print(Panel.fit(body, title="mergen shell", border_style="cyan"))


def run_interactive_shell(
    app: typer.Typer,
    console: Console,
    paths: WorkspacePaths,
    *,
    explicit_workspace: Path | None = None,
    input_fn: Callable[[str], str] | None = None,
) -> None:
    """Run an interactive `mergen>` REPL dispatching directly to `app` commands."""
    prompt_reader = input_fn if input_fn is not None else input
    click_cmd = typer.main.get_command(app)

    prev_env = os.environ.get(WORKSPACE_ENV_VAR)
    if explicit_workspace is not None:
        os.environ[WORKSPACE_ENV_VAR] = str(paths.root)

    try:
        _print_banner(console, paths)
        while True:
            try:
                raw_line = prompt_reader("mergen> ")
            except EOFError:
                console.print(f"[dim]{t('shell.bye')}[/dim]")
                break
            except KeyboardInterrupt:
                console.print(f"\n[dim]{t('shell.ctrl_c')}[/dim]")
                continue

            stripped = raw_line.strip()
            if not stripped:
                continue

            try:
                tokens = split_shell_args(stripped)
            except ValueError as exc:
                console.print(f"[red]{escape(t('shell.parse_error', msg=str(exc)))}[/red]")
                continue

            if not tokens:
                continue

            # Allow users who accidentally type `mergen funds` inside `mergen>`.
            if tokens[0].lower() == "mergen":
                tokens = tokens[1:]
                if not tokens:
                    continue

            cmd = tokens[0].lower()
            if cmd in _EXIT_COMMANDS:
                console.print(f"[dim]{t('shell.bye')}[/dim]")
                break
            if cmd in _CLS_COMMANDS:
                clear_terminal_scrollback(console)
                _print_banner(console, paths)
                continue
            if cmd == "shell":
                console.print(f"[dim]{t('shell.already_in_shell')}[/dim]")
                continue
            if cmd == "mcp":
                console.print(f"[yellow]{t('shell.mcp_hint')}[/yellow]")
                continue

            try:
                click_cmd.main(
                    args=tokens,
                    prog_name="mergen",
                    standalone_mode=False,
                )
            except (click.exceptions.Exit, typer.Exit, SystemExit):
                # Keep the interactive shell alive after a command finishes or returns non-zero.
                continue
            except click.ClickException as exc:
                console.print(f"[red]{escape(exc.format_message())}[/red]")
            except KeyboardInterrupt:
                console.print(f"\n[yellow]{t('common.cancelled')}[/yellow]")
            except Exception as exc:
                console.print(f"[red]{escape(str(exc))}[/red]")
    finally:
        if explicit_workspace is not None:
            if prev_env is None:
                os.environ.pop(WORKSPACE_ENV_VAR, None)
            else:
                os.environ[WORKSPACE_ENV_VAR] = prev_env


def should_enter_shell() -> bool:
    """Return True only when both stdin and stdout are attached to an interactive terminal."""
    return bool(sys.stdin.isatty() and sys.stdout.isatty())
