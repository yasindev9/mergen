"""Standard JSON response envelope helpers for the mergen MCP server."""

from __future__ import annotations

import json
from dataclasses import asdict, is_dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any, Literal

from mergen.domain.errors import EngineError, NotApplicableError

EnvelopeStatus = Literal["ok", "not_applicable", "skipped", "not_found", "error"]
McpMode = Literal["read_only", "allow_write"]


def to_json_safe(value: Any) -> Any:
    """Recursively convert dataclasses, dates, and Paths into JSON-safe primitives."""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, Path):
        return str(value)
    if is_dataclass(value) and not isinstance(value, type):
        return {k: to_json_safe(v) for k, v in asdict(value).items()}
    if isinstance(value, dict):
        return {str(k): to_json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [to_json_safe(item) for item in value]
    return str(value)


def build_envelope(
    status: EnvelopeStatus,
    data: Any = None,
    *,
    reason: str | None = None,
    suggested_alternative: str | None = None,
    suggested_cli_command: str | None = None,
    as_of: str | None = None,
    window: str | None = None,
    method: str | None = None,
    mode: McpMode = "read_only",
    limit: int | None = None,
    truncated: bool = False,
    metrics_stale: bool | None = None,
) -> dict[str, Any]:
    """Build the standardized mergen MCP response envelope."""
    payload: dict[str, Any] = {
        "status": status,
        "data": to_json_safe(data),
        "reason": reason,
        "suggested_alternative": suggested_alternative,
        "suggested_cli_command": suggested_cli_command,
        "meta": {
            "as_of": as_of,
            "window": window,
            "method": method,
            "mode": mode,
            "limit": limit,
            "truncated": truncated,
            "metrics_stale": metrics_stale,
        },
    }
    # Round-trip sanity ensures downstream MCP JSON serialization always succeeds.
    return json.loads(json.dumps(payload, ensure_ascii=False, default=str))


def error_envelope(
    exc: Exception,
    *,
    mode: McpMode = "read_only",
    method: str | None = None,
    suggested_cli_command: str | None = None,
) -> dict[str, Any]:
    """Convert domain/value exceptions into honest structured MCP error envelopes."""
    if isinstance(exc, NotApplicableError):
        return build_envelope(
            "not_applicable",
            reason=exc.message,
            mode=mode,
            method=method,
            suggested_cli_command=suggested_cli_command,
        )
    if isinstance(exc, EngineError):
        msg = exc.message
        status: EnvelopeStatus = "not_found" if "bulunamadı" in msg.lower() else "error"
        return build_envelope(
            status,
            reason=f"[{exc.code}] {msg}",
            mode=mode,
            method=method,
            suggested_cli_command=suggested_cli_command,
        )
    return build_envelope(
        "error",
        reason=str(exc),
        mode=mode,
        method=method,
        suggested_cli_command=suggested_cli_command,
    )
