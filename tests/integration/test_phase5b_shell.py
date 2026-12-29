"""Integration tests for the interactive `mergen>` shell and Windows arg splitting."""

from __future__ import annotations

import os
from io import StringIO
from pathlib import Path

from rich.console import Console
from typer.testing import CliRunner

from mergen.cli.app import app
from mergen.cli.shell import run_interactive_shell, split_shell_args
from mergen.config import resolve_workspace_path
from mergen.pipeline import build_demo_workspace

runner = CliRunner()


def test_split_shell_args_preserves_quotes_and_windows_paths() -> None:
    tokens = split_shell_args('review alias EBEB0 EBEBK --name "EBEBEK MAĞAZACILIK A.Ş."')
    assert tokens == ["review", "alias", "EBEB0", "EBEBK", "--name", "EBEBEK MAĞAZACILIK A.Ş."]

    if os.name == "nt":
        win_tokens = split_shell_args(r'demo --out "C:\tmp\mergen demo"')
        assert win_tokens == ["demo", "--out", r"C:\tmp\mergen demo"]


def test_non_tty_bare_invocation_renders_help_without_blocking() -> None:
    res = runner.invoke(app, [])
    assert res.exit_code == 0
    assert "shell" in res.stdout
    assert "mergen>" in res.stdout


def test_interactive_shell_dispatches_commands_and_handles_cls_mcp_and_exit(
    tmp_path: Path,
) -> None:
    demo_dir = tmp_path / "shell_demo"
    build_demo_workspace(demo_dir)
    paths = resolve_workspace_path(demo_dir)

    commands = iter(
        [
            "",
            "mergen funds",  # leading `mergen` politely stripped
            "cls",
            "shell",
            "mcp",
            'review alias "unclosed',  # bad quote should not crash shell
            "unknown_cmd_xyz",  # click error should not crash shell
            "exit",
        ]
    )
    buf = StringIO()
    con = Console(file=buf, width=100, force_terminal=False, no_color=True)
    run_interactive_shell(
        app,
        con,
        paths,
        explicit_workspace=demo_dir,
        input_fn=lambda _prompt: next(commands),
    )
    out = buf.getvalue()
    assert "mergen shell" in out
    assert "DEMO1" in out
    assert "MCP" in out
    assert "Görüşürüz." in out or "Goodbye." in out
