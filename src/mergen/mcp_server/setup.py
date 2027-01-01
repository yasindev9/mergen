"""Auto-register `mergen` inside local MCP client configuration files."""

from __future__ import annotations

import json
import os
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mergen.domain.errors import ConfigError

SUPPORTED_MCP_CLIENTS: tuple[str, ...] = ("antigravity", "claude", "cursor", "windsurf")


@dataclass(frozen=True)
class McpSetupResult:
    """Summary returned after registering `mergen` in an MCP client config."""

    client: str
    config_path: Path
    backup_path: Path | None
    command: str
    args: tuple[str, ...]
    created: bool


def resolve_client_config_path(
    client: str,
    *,
    home: Path | None = None,
    platform: str | None = None,
    appdata: str | None = None,
) -> Path:
    """Resolve the standard MCP JSON config path for a supported desktop/IDE client."""
    key = client.strip().lower()
    if key not in SUPPORTED_MCP_CLIENTS:
        valid = ", ".join(SUPPORTED_MCP_CLIENTS)
        raise ConfigError(f"Unsupported MCP client '{client}'. Supported clients: {valid}.")

    base_home = (home or Path.home()).expanduser()
    plat = platform if platform is not None else sys.platform

    if key == "antigravity":
        return base_home / ".gemini" / "config" / "mcp_config.json"
    if key == "cursor":
        return base_home / ".cursor" / "mcp.json"
    if key == "windsurf":
        return base_home / ".codeium" / "windsurf" / "mcp_config.json"

    # Claude Desktop
    if plat == "win32":
        raw_appdata = appdata if appdata is not None else os.environ.get("APPDATA")
        base_dir = Path(raw_appdata) if raw_appdata else (base_home / "AppData" / "Roaming")
        return base_dir / "Claude" / "claude_desktop_config.json"
    if plat == "darwin":
        return (
            base_home
            / "Library"
            / "Application Support"
            / "Claude"
            / "claude_desktop_config.json"
        )
    return base_home / ".config" / "Claude" / "claude_desktop_config.json"


def install_mcp_client_config(
    client: str,
    *,
    allow_write: bool = False,
    workspace: Path | None = None,
    config_path_override: Path | None = None,
) -> McpSetupResult:
    """Merge the `mergen` MCP server entry into the client config without clobbering siblings."""
    key = client.strip().lower()
    target = (
        config_path_override.expanduser()
        if config_path_override is not None
        else resolve_client_config_path(key)
    )

    args: list[str] = ["mcp"]
    if allow_write:
        args.append("--allow-write")
    if workspace is not None:
        args.extend(["--workspace", str(workspace.expanduser().resolve())])

    existed = target.exists()
    data: dict[str, Any] = {}
    backup_path: Path | None = None

    if existed:
        raw_text = target.read_text(encoding="utf-8")
        if raw_text.strip():
            try:
                parsed = json.loads(raw_text)
            except json.JSONDecodeError as exc:
                raise ConfigError(
                    f"Existing MCP config is not valid JSON ({target}): {exc.msg}. "
                    "No changes were written."
                ) from exc
            if not isinstance(parsed, dict):
                raise ConfigError(
                    f"Existing MCP config root must be a JSON object ({target}). "
                    "No changes were written."
                )
            existing_servers = parsed.get("mcpServers")
            if existing_servers is not None and not isinstance(existing_servers, dict):
                raise ConfigError(
                    f"Existing 'mcpServers' field must be a JSON object ({target}). "
                    "No changes were written."
                )
            data = parsed
            backup_path = target.with_name(f"{target.name}.bak")
            shutil.copy2(target, backup_path)

    mcp_servers = data.setdefault("mcpServers", {})
    mcp_servers["mergen"] = {
        "command": "mergen",
        "args": args,
    }

    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    return McpSetupResult(
        client=key,
        config_path=target,
        backup_path=backup_path,
        command="mergen",
        args=tuple(args),
        created=not existed,
    )
