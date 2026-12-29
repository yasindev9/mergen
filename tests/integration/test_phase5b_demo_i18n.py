"""Integration tests for Phase 5B: synthetic `mergen demo` and `tr`/`en` i18n parity."""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from typing import Any

from typer.testing import CliRunner

from mergen.cli.app import app
from mergen.config import resolve_workspace_path
from mergen.mcp_server import build_mcp_server

runner = CliRunner()
_LOCALES_DIR = Path(__file__).resolve().parents[2] / "src" / "mergen" / "i18n" / "locales"


def _call_mcp(server: Any, name: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
    res = asyncio.run(server.call_tool(name, args or {}))
    if hasattr(res, "structured_content") and res.structured_content is not None:
        return dict(res.structured_content)
    return dict(json.loads(res.content[0].text))


def test_tr_and_en_locale_key_and_placeholder_parity() -> None:
    tr = json.loads((_LOCALES_DIR / "tr.json").read_text(encoding="utf-8"))
    en = json.loads((_LOCALES_DIR / "en.json").read_text(encoding="utf-8"))

    assert set(tr.keys()) == set(en.keys())
    for key in tr:
        assert str(tr[key]).strip() != "", f"Empty TR key: {key}"
        assert str(en[key]).strip() != "", f"Empty EN key: {key}"
        tr_vars = set(re.findall(r"\{(\w+)\}", str(tr[key])))
        en_vars = set(re.findall(r"\{(\w+)\}", str(en[key])))
        assert tr_vars == en_vars, f"Placeholder mismatch in {key}: {tr_vars} vs {en_vars}"


def test_demo_workspace_works_offline_with_analyze_compare_and_mcp(tmp_path: Path) -> None:
    demo_dir = tmp_path / "demo_ws"

    res = runner.invoke(app, ["demo", "--out", str(demo_dir)])
    assert res.exit_code == 0
    assert "DEMO1" in res.stdout
    assert "DEMOPP" in res.stdout

    # Refuses accidental overwrite without --force.
    res_dup = runner.invoke(app, ["demo", "--out", str(demo_dir)])
    assert res_dup.exit_code == 1

    # Switch CLI language to English and verify `help` renders English labels.
    lang_res = runner.invoke(app, ["language", "--set", "en", "--workspace", str(demo_dir)])
    assert lang_res.exit_code == 0
    help_en = runner.invoke(app, ["help", "--workspace", str(demo_dir)])
    assert help_en.exit_code == 0
    assert "Start & AI Agents (MCP)" in help_en.stdout
    assert "demo" in help_en.stdout

    # Analyze equity & money-market demo funds (no DB writes).
    an1 = runner.invoke(
        app,
        ["analyze", "DEMO1", "--no-save", "--format", "json", "--workspace", str(demo_dir)],
    )
    assert an1.exit_code == 0
    rep1 = json.loads(an1.stdout)
    assert rep1["fund_code"] == "DEMO1"
    assert len(rep1["monthly_diffs"]) == 2
    assert rep1["ml_anomaly"]["status"] == "ok"

    an_pp = runner.invoke(
        app,
        ["analyze", "DEMOPP", "--no-save", "--format", "json", "--workspace", str(demo_dir)],
    )
    assert an_pp.exit_code == 0
    rep_pp = json.loads(an_pp.stdout)
    assert rep_pp["metrics"]["benchmarks"][0]["status"] == "not_applicable"

    # Compare DEMO1 vs DEMO2.
    cmp_res = runner.invoke(
        app,
        ["compare", "DEMO1", "DEMO2", "--format", "json", "--workspace", str(demo_dir)],
    )
    assert cmp_res.exit_code == 0
    cmp_data = json.loads(cmp_res.stdout)
    assert cmp_data["shared_count"] == 3
    assert cmp_data["cosine_similarity"] is not None

    # Default read-only MCP server over demo workspace.
    server = build_mcp_server(resolve_workspace_path(demo_dir), allow_write=False)
    assert _call_mcp(server, "get_workspace_status")["status"] == "ok"
    assert [f["code"] for f in _call_mcp(server, "list_funds")["data"]] == [
        "DEMO1",
        "DEMO2",
        "DEMOPP",
    ]
    assert _call_mcp(server, "find_co_occurrences", {"fund_code": "DEMO1"})["status"] == "ok"
    assert _call_mcp(server, "get_evidence", {"query": "KURGUSAL DEMO"})["status"] == "ok"
