"""Integration tests for Phase 5B.7: `market [--sync]`, smart bare `sync`, and kap_oda msg."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner

from mergen.adapters.registry import load_manifest
from mergen.adapters.tr.kap_oda.adapter import KapOdaAdapter
from mergen.cli.app import app
from mergen.config import resolve_workspace_path
from mergen.domain.errors import ConfigError
from mergen.pipeline import (
    build_demo_workspace,
    get_fund_smart_since,
    get_market_snapshot,
    run_sync_all_existing,
)
from mergen.storage import init_database

runner = CliRunner()


def test_kap_oda_empty_targets_prints_plain_non_equity_message() -> None:
    adapter = KapOdaAdapter(load_manifest(KapOdaAdapter.manifest_path()))
    msgs: list[str] = []
    out = list(
        adapter.fetch_raw(
            since=date(2026, 6, 1),
            until=date(2026, 6, 30),
            target_companies=[],
            on_progress=msgs.append,
        )
    )
    assert out == []
    assert len(msgs) == 1
    assert "şirket hissesi" in msgs[0]
    assert "PDR sync" not in msgs[0]


def test_market_snapshot_reads_indices_and_policy_rate(tmp_path: Path) -> None:
    demo_dir = tmp_path / "demo_mkt"
    build_demo_workspace(demo_dir)
    paths = resolve_workspace_path(demo_dir)

    snap = get_market_snapshot(paths)
    assert snap.latest_date == "2026-11-30"
    codes = {r.series_code for r in snap.rows}
    assert "TP.MK.G.BILESIK" in codes
    assert "TP.APIFON4" in codes

    cli_res = runner.invoke(app, ["market", "--workspace", str(demo_dir)])
    assert cli_res.exit_code == 0
    assert "BIST 100 Getiri" in cli_res.stdout
    assert "TCMB AOFM" in cli_res.stdout


def test_smart_sync_all_existing_dry_run_and_empty_guard(tmp_path: Path) -> None:
    empty_ws = resolve_workspace_path(tmp_path / "empty_ws")
    empty_ws.ensure_layout(write_default_config=True)
    init_database(empty_ws.db_path)

    with pytest.raises(ConfigError):
        run_sync_all_existing(empty_ws)

    demo_dir = tmp_path / "demo_sync_all"
    build_demo_workspace(demo_dir)
    paths = resolve_workspace_path(demo_dir)

    smart = get_fund_smart_since(paths, "DEMO1")
    assert smart == date(2026, 11, 25)

    # Dry-run refreshes all 3 funds; shared EVDS/SPK planned only on first fund.
    summaries = run_sync_all_existing(
        paths,
        until=date(2026, 12, 1),
        dry_run=True,
        transport=httpx.MockTransport(lambda _req: httpx.Response(200)),
    )
    assert [s.fund_code for s in summaries] == ["DEMO1", "DEMO2", "DEMOPP"]
    first_ids = {r.adapter_id for r in summaries[0].results}
    second_ids = {r.adapter_id for r in summaries[1].results}
    assert "tr_evds" in first_ids
    assert "tr_evds" not in second_ids
    assert "tr_spk" not in second_ids
