"""Unit tests for `mergen mcp --setup <client>` config registration."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from mergen.cli.app import app
from mergen.domain.errors import ConfigError
from mergen.mcp_server.setup import install_mcp_client_config, resolve_client_config_path


def test_resolve_client_config_paths_across_platforms(tmp_path: Path) -> None:
    assert (
        resolve_client_config_path("antigravity", home=tmp_path)
        == tmp_path / ".gemini" / "config" / "mcp_config.json"
    )
    assert resolve_client_config_path("cursor", home=tmp_path) == tmp_path / ".cursor" / "mcp.json"
    assert (
        resolve_client_config_path("windsurf", home=tmp_path)
        == tmp_path / ".codeium" / "windsurf" / "mcp_config.json"
    )
    assert (
        resolve_client_config_path("claude", home=tmp_path, platform="win32", appdata="C:/AppData")
        == Path("C:/AppData") / "Claude" / "claude_desktop_config.json"
    )
    assert (
        resolve_client_config_path("claude", home=tmp_path, platform="darwin")
        == tmp_path / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json"
    )
    assert (
        resolve_client_config_path("claude", home=tmp_path, platform="linux")
        == tmp_path / ".config" / "Claude" / "claude_desktop_config.json"
    )


def test_install_creates_new_config_ro_and_allow_write_with_workspace(tmp_path: Path) -> None:
    cfg = tmp_path / "nested" / "mcp_config.json"
    res = install_mcp_client_config("antigravity", config_path_override=cfg)
    assert res.created is True
    assert res.backup_path is None
    data = json.loads(cfg.read_text(encoding="utf-8"))
    assert data == {"mcpServers": {"mergen": {"command": "mergen", "args": ["mcp"]}}}

    ws = tmp_path / "custom_ws"
    res_rw = install_mcp_client_config(
        "antigravity",
        allow_write=True,
        workspace=ws,
        config_path_override=cfg,
    )
    assert res_rw.created is False
    assert res_rw.backup_path is not None and res_rw.backup_path.exists()
    data_rw = json.loads(cfg.read_text(encoding="utf-8"))
    assert data_rw["mcpServers"]["mergen"] == {
        "command": "mergen",
        "args": ["mcp", "--allow-write", "--workspace", str(ws.resolve())],
    }


def test_install_preserves_sibling_servers_and_creates_backup(tmp_path: Path) -> None:
    cfg = tmp_path / "mcp_config.json"
    original = {
        "theme": "dark",
        "mcpServers": {
            "other": {"command": "node", "args": ["server.js"]},
        },
    }
    cfg.write_text(json.dumps(original, indent=2), encoding="utf-8")

    res = install_mcp_client_config("cursor", allow_write=True, config_path_override=cfg)
    assert res.backup_path is not None
    assert json.loads(res.backup_path.read_text(encoding="utf-8")) == original

    updated = json.loads(cfg.read_text(encoding="utf-8"))
    assert updated["theme"] == "dark"
    assert updated["mcpServers"]["other"] == {"command": "node", "args": ["server.js"]}
    assert updated["mcpServers"]["mergen"] == {
        "command": "mergen",
        "args": ["mcp", "--allow-write"],
    }


def test_install_refuses_corrupt_json_without_overwriting(tmp_path: Path) -> None:
    cfg = tmp_path / "mcp_config.json"
    bad = "{not valid json"
    cfg.write_text(bad, encoding="utf-8")

    with pytest.raises(ConfigError):
        install_mcp_client_config("antigravity", config_path_override=cfg)

    assert cfg.read_text(encoding="utf-8") == bad


def test_install_rejects_unsupported_client() -> None:
    with pytest.raises(ConfigError):
        resolve_client_config_path("unknown-client")


def test_cli_mcp_setup_smoke(tmp_path: Path) -> None:
    target = tmp_path / "antigravity" / "mcp_config.json"
    runner = CliRunner()
    with patch("mergen.mcp_server.setup.resolve_client_config_path", return_value=target):
        result = runner.invoke(
            app,
            ["mcp", "--setup", "antigravity", "--allow-write", "--workspace", str(tmp_path)],
        )
    assert result.exit_code == 0, result.output
    data = json.loads(target.read_text(encoding="utf-8"))
    assert data["mcpServers"]["mergen"]["command"] == "mergen"
    assert data["mcpServers"]["mergen"]["args"][:2] == ["mcp", "--allow-write"]
    assert "antigravity" in result.output.lower()
