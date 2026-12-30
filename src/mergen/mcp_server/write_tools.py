"""Opt-in bounded write tools registered ONLY with `mergen mcp --allow-write`."""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

from mergen.config import WorkspacePaths
from mergen.mcp_server.envelope import build_envelope, error_envelope
from mergen.pipeline import (
    add_manual_alias,
    decide_review,
    import_file_drop,
    parse_since_arg,
    run_parse,
    run_sync,
    scan_review_candidates,
    unmerge_alias,
)

_ALLOWED_ADAPTERS = frozenset(
    {"tr_tefas", "tr_evds", "tr_spk", "tr_kap", "tr_kap_oda", "tr_tcmb_ppk"}
)
_MARKET_ADAPTERS = frozenset({"tr_evds", "tr_spk", "tr_tcmb_ppk"})
_MAX_SYNC_DAYS = 366


def register_write_tools(server: MCPServer[Any], paths: WorkspacePaths) -> None:
    """Register the 5 explicitly opted-in, strictly bounded workflow tools.

    Destructive full-database wipes (`clear`) are NEVER exposed over MCP.
    """

    @server.tool(
        name="sync_fund",
        description=(
            "[OPT-IN WRITE / NETWORK] Download unmodified public records into `raw_records` "
            "for ONE fund (TEFAS, EVDS3, SPK, KAP PDR/ODA). Strictly bounded to <= 366 days "
            "per call and respects configured `rate_limit_rps` to protect public servers. "
            "Note: First-time OCR extraction for scanned KAP PDR PDFs can take ~15s/PDF "
            "and may exceed short client timeouts; call `parse_workspace` afterwards."
        ),
        annotations=ToolAnnotations(
            read_only_hint=False,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=True,
        ),
    )
    def sync_fund(
        fund_code: str,
        since: str | None = None,
        until: str | None = None,
        adapters: list[str] | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        try:
            code = fund_code.strip().upper()
            if not code or not code.isalnum() or len(code) > 10:
                return build_envelope(
                    "error",
                    reason=f"Invalid single fund code: {fund_code!r}.",
                    mode="allow_write",
                    method="sync_fund",
                )
            since_d = parse_since_arg(since) if since else None
            until_d = date.fromisoformat(until) if until else date.today()
            if since_d is not None:
                if since_d > until_d:
                    return build_envelope(
                        "error",
                        reason=f"`since` ({since_d}) must be <= `until` ({until_d}).",
                        mode="allow_write",
                        method="sync_fund",
                    )
                if (until_d - since_d).days > _MAX_SYNC_DAYS:
                    return build_envelope(
                        "error",
                        reason=(
                            f"MCP sync is capped at {_MAX_SYNC_DAYS} days per call "
                            f"(requested {(until_d - since_d).days} days)."
                        ),
                        suggested_cli_command=f"mergen sync {since_d.isoformat()} --fund {code}",
                        mode="allow_write",
                        method="sync_fund",
                    )

            chosen_adapters: list[str] | None = None
            if adapters:
                bad = [a for a in adapters if a not in _ALLOWED_ADAPTERS]
                if bad:
                    return build_envelope(
                        "error",
                        reason=(
                            f"Unsupported adapter IDs: {bad}. "
                            f"Allowed: {sorted(_ALLOWED_ADAPTERS)}."
                        ),
                        mode="allow_write",
                        method="sync_fund",
                    )
                chosen_adapters = list(adapters)

            summary = run_sync(
                paths,
                since=since_d,
                until=until_d,
                fund_code=code,
                adapter_ids=chosen_adapters,
                dry_run=dry_run,
            )
            return build_envelope(
                "ok" if summary.overall_status != "degraded" else "skipped",
                summary,
                window=f"{summary.since.isoformat()}..{summary.until.isoformat()}",
                method="sync_fund",
                mode="allow_write",
            )
        except Exception as exc:
            return error_envelope(exc, mode="allow_write", method="sync_fund")

    @server.tool(
        name="sync_market",
        description=(
            "[OPT-IN WRITE / NETWORK] Refresh fund-independent public adapters (`tr_evds`, "
            "`tr_spk`, and/or `tr_tcmb_ppk`) into `raw_records` without needing a fund code "
            "(MCP equivalent of `mergen market --sync`). Strictly bounded to <= 366 days per "
            "call and respects `rate_limit_rps`; call `parse_workspace` afterwards."
        ),
        annotations=ToolAnnotations(
            read_only_hint=False,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=True,
        ),
    )
    def sync_market(
        since: str | None = None,
        until: str | None = None,
        adapters: list[str] | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        try:
            until_d = date.fromisoformat(until) if until else date.today()
            since_d = parse_since_arg(since) if since else (until_d - timedelta(days=14))
            if since_d > until_d:
                return build_envelope(
                    "error",
                    reason=f"`since` ({since_d}) must be <= `until` ({until_d}).",
                    mode="allow_write",
                    method="sync_market",
                )
            if (until_d - since_d).days > _MAX_SYNC_DAYS:
                return build_envelope(
                    "error",
                    reason=(
                        f"MCP market sync is capped at {_MAX_SYNC_DAYS} days per call "
                        f"(requested {(until_d - since_d).days} days)."
                    ),
                    suggested_cli_command=f"mergen sync {since_d.isoformat()}",
                    mode="allow_write",
                    method="sync_market",
                )
            chosen_adapters = ["tr_evds", "tr_spk", "tr_tcmb_ppk"]
            if adapters:
                bad = [a for a in adapters if a not in _MARKET_ADAPTERS]
                if bad:
                    return build_envelope(
                        "error",
                        reason=(
                            f"Unsupported market adapter IDs: {bad}. "
                            f"Allowed: {sorted(_MARKET_ADAPTERS)}."
                        ),
                        mode="allow_write",
                        method="sync_market",
                    )
                chosen_adapters = list(adapters)

            summary = run_sync(
                paths,
                since=since_d,
                until=until_d,
                fund_code=None,
                adapter_ids=chosen_adapters,
                dry_run=dry_run,
            )
            return build_envelope(
                "ok" if summary.overall_status != "degraded" else "skipped",
                summary,
                window=f"{summary.since.isoformat()}..{summary.until.isoformat()}",
                method="sync_market",
                mode="allow_write",
            )
        except Exception as exc:
            return error_envelope(exc, mode="allow_write", method="sync_market")

    @server.tool(
        name="parse_workspace",
        description=(
            "[OPT-IN WRITE / OFFLINE] Convert downloaded `raw_records` into structured "
            "`entities`, `events`, `edges`, `observations`, and `evidence` with zero "
            "network access. Preserves source priority (`manual_review > digital/pdfplumber "
            "> rapidocr`). Set `reparse=true` to rebuild processed tables safely from local "
            "raw records without deleting anything."
        ),
        annotations=ToolAnnotations(
            read_only_hint=False,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=False,
        ),
    )
    def parse_workspace(
        adapters: list[str] | None = None,
        reparse: bool = False,
    ) -> dict[str, Any]:
        try:
            if adapters:
                bad = [a for a in adapters if a not in _ALLOWED_ADAPTERS]
                if bad:
                    return build_envelope(
                        "error",
                        reason=f"Unsupported adapter IDs: {bad}.",
                        mode="allow_write",
                        method="parse_workspace",
                    )
            summary = run_parse(paths, adapter_ids=adapters, reparse=reparse)
            return build_envelope(
                "ok",
                summary,
                method="parse_workspace",
                mode="allow_write",
            )
        except Exception as exc:
            return error_envelope(exc, mode="allow_write", method="parse_workspace")

    @server.tool(
        name="import_file_drop",
        description=(
            "[OPT-IN WRITE / SANDBOXED] Import CSV, JSON, optional XLSX, or PDF files strictly "
            "from `<workspace>/imports/<adapter_id>/` (path traversal blocked). Deduplicates "
            "by SHA-256, filters by record date (not filename), commits DB + `file_drop_log` "
            "first, then moves files into `processed/` or `failed/`."
        ),
        annotations=ToolAnnotations(
            read_only_hint=False,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=False,
        ),
    )
    def import_file_drop_tool(
        adapter_id: str,
        slot: str = "eod_market",
        date_from: str | None = None,
        date_to: str | None = None,
    ) -> dict[str, Any]:
        try:
            chosen_slot = slot.strip().lower()
            if chosen_slot not in ("eod_market", "fund_data", "disclosure", "regulatory"):
                return build_envelope(
                    "error",
                    reason="Invalid slot (eod_market, fund_data, disclosure, regulatory).",
                    mode="allow_write",
                    method="import_file_drop",
                )
            since_d = date.fromisoformat(date_from) if date_from else None
            until_d = date.fromisoformat(date_to) if date_to else None
            summary = import_file_drop(
                paths,
                adapter_id,
                slot=chosen_slot,
                since=since_d,
                until=until_d,
            )
            return build_envelope(
                "ok",
                summary,
                method="import_file_drop",
                mode="allow_write",
            )
        except Exception as exc:
            return error_envelope(exc, mode="allow_write", method="import_file_drop")

    @server.tool(
        name="manage_review",
        description=(
            "[OPT-IN WRITE / REVERSIBLE] Manage entity identity reviews without deleting raw "
            "records or entities. Allowed `action` values: `scan`, `approve`, `reject`, "
            "`unmerge`, `alias`. For `alias`, `target_id` is the existing ISIN/ticker and "
            "`ticker` is the corrected symbol (manual overrides outrank digital & OCR PDFs)."
        ),
        annotations=ToolAnnotations(
            read_only_hint=False,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=False,
        ),
    )
    def manage_review(
        action: str,
        target_id: str | None = None,
        ticker: str | None = None,
        canonical_name: str | None = None,
        note: str | None = None,
    ) -> dict[str, Any]:
        try:
            act = action.strip().lower()
            if act == "scan":
                added = scan_review_candidates(paths)
                return build_envelope(
                    "ok",
                    {"candidates_added": added},
                    method="manage_review:scan",
                    mode="allow_write",
                )
            if not target_id or not target_id.strip():
                return build_envelope(
                    "error",
                    reason=f"`target_id` is required for action `{act}`.",
                    mode="allow_write",
                    method="manage_review",
                )
            if act == "approve":
                item = decide_review(paths, target_id, decision="approved", note=note)
                return build_envelope(
                    "ok", item, method="manage_review:approve", mode="allow_write"
                )
            if act == "reject":
                item = decide_review(paths, target_id, decision="rejected", note=note)
                return build_envelope("ok", item, method="manage_review:reject", mode="allow_write")
            if act == "unmerge":
                alias = unmerge_alias(paths, target_id, note=note)
                return build_envelope(
                    "ok", alias, method="manage_review:unmerge", mode="allow_write"
                )
            if act == "alias":
                if not ticker or not ticker.strip():
                    return build_envelope(
                        "error",
                        reason="`ticker` is required for action `alias`.",
                        mode="allow_write",
                        method="manage_review",
                    )
                alias = add_manual_alias(
                    paths, target_id, ticker, canonical_name=canonical_name
                )
                return build_envelope(
                    "ok", alias, method="manage_review:alias", mode="allow_write"
                )
            return build_envelope(
                "error",
                reason=f"Unsupported action {action!r}. Use scan/approve/reject/unmerge/alias.",
                mode="allow_write",
                method="manage_review",
            )
        except Exception as exc:
            return error_envelope(exc, mode="allow_write", method="manage_review")
