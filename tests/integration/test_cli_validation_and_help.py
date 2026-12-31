"""Integration tests for fund code validation, help layout, and readiness."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner

from mergen.cli.app import app
from mergen.config import resolve_workspace_path
from mergen.domain.errors import ConfigError
from mergen.domain.models import Edge, Entity, Event, Observation, RawRecord
from mergen.pipeline import (
    build_demo_workspace,
    inspect_fund_readiness,
    run_sync,
    validate_fund_code,
)
from mergen.storage import (
    EdgeRepository,
    EntityRepository,
    EventRepository,
    ObservationRepository,
    RawRecordRepository,
    init_database,
    open_write_connection,
)

runner = CliRunner()
_NOW = "2026-12-29T20:00:00+00:00"


def test_fund_code_validation_rejects_short_invalid_and_missing_default(tmp_path: Path) -> None:
    for bad in ("", "A", "1", "ABCDEFG", "AB$"):
        with pytest.raises(ConfigError):
            validate_fund_code(bad)
    assert validate_fund_code("rbh") == "RBH"

    paths = resolve_workspace_path(tmp_path / "ws_no_default")
    paths.ensure_layout(write_default_config=True)
    init_database(paths.db_path)

    # No --fund and empty default_fund must raise instead of silently falling back to RBH.
    with pytest.raises(ConfigError):
        run_sync(paths, since=date(2026, 11, 1), until=date(2026, 11, 5))

    cli_bad = runner.invoke(
        app, ["sync", "2026/11", "--fund", "a", "--workspace", str(paths.root)]
    )
    assert cli_bad.exit_code == 1


def test_tefas_fund_not_found_aborts_sync_before_other_adapters(tmp_path: Path) -> None:
    paths = resolve_workspace_path(tmp_path / "ws_missing_fund")
    paths.ensure_layout(write_default_config=True)
    init_database(paths.db_path)

    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        # Return HTML with NO profilData -> simulates nonexistent TEFAS fund.
        return httpx.Response(200, text="<html><body>Not found</body></html>")

    summary = run_sync(
        paths,
        since=date(2026, 11, 1),
        until=date(2026, 11, 5),
        fund_code="ZZZ",
        adapter_ids=["tr_tefas", "tr_evds", "tr_spk", "tr_kap", "tr_kap_oda"],
        transport=httpx.MockTransport(handler),
    )
    assert len(calls) == 1  # Only TEFAS preflight ran!
    assert len(summary.results) == 1  # Remaining adapters aborted immediately!
    assert summary.results[0].adapter_id == "tr_tefas"
    assert summary.results[0].error_code == "fund_not_found"


def test_help_screen_is_categorized_clean_and_has_no_rbh_or_hazir() -> None:
    res = runner.invoke(app, ["help"])
    assert res.exit_code == 0
    assert "RBH" not in res.stdout
    assert "IIH" not in res.stdout
    assert "Hazır" not in res.stdout
    assert "mcp" in res.stdout
    assert "cls" in res.stdout
    assert "exit" in res.stdout
    # MCP & Start category comes BEFORE Data & Analysis.
    assert res.stdout.index("MCP") < res.stdout.index("sync")

    cls_res = runner.invoke(app, ["cls"])
    assert cls_res.exit_code == 0


def test_inspect_fund_readiness_detects_missing_oda_and_pending_raws(tmp_path: Path) -> None:
    ws_dir = tmp_path / "ws_ready"
    build_demo_workspace(ws_dir)
    paths = resolve_workspace_path(ws_dir)

    missing = inspect_fund_readiness(paths, "ZZZ")
    assert missing.has_processed_data is False
    assert missing.pending_raw_count == 0

    ready_demo = inspect_fund_readiness(paths, "DEMO1")
    assert ready_demo.has_processed_data is True
    assert ready_demo.pdr_count == 3
    assert ready_demo.held_oda_count >= 1

    # Seed a fund with PDR holding but ZERO disclosures + 1 pending raw.
    conn = open_write_connection(paths.db_path)
    try:
        rr = RawRecord.create(
            adapter_id="tr_tefas",
            slot="fund_data",
            source_record_id="general:NEWF:2026-11-30",
            source_url="https://example.test/newf",
            payload_format="json",
            payload="{}",
            fetched_at=_NOW,
        )
        RawRecordRepository(conn).upsert(rr)
        ent_repo = EntityRepository(conn)
        fund = Entity.create(
            entity_type="fund",
            canonical_name="YENİ FON",
            primary_code="NEWF",
            created_from_raw_id=rr.id,
            created_at=_NOW,
        )
        comp = Entity.create(
            entity_type="company",
            canonical_name="YENİ ŞİRKET A.Ş.",
            primary_code="YNSC",
            unique_key="TREYNSC00011",
            created_from_raw_id=rr.id,
            created_at=_NOW,
        )
        ent_repo.upsert(fund)
        ent_repo.upsert(comp)
        EventRepository(conn).upsert(
            Event.create(
                event_type="portfolio_report",
                title="NEWF PDR",
                published_at="2026-11-30",
                fetched_at=_NOW,
                raw_record_id=rr.id,
                adapter_id="tr_kap",
                source_record_id="pdr:NEWF:2026-11-30",
                content_hash=rr.content_hash,
                primary_entity_id=fund.id,
            )
        )
        EdgeRepository(conn).upsert(
            Edge.create(
                src_entity_id=fund.id,
                dst_entity_id=comp.id,
                relation_type="HOLDS",
                valid_from="2026-11-30",
                published_at="2026-11-30",
                fetched_at=_NOW,
                source_scope="snapshot",
                raw_record_id=rr.id,
            )
        )
        ObservationRepository(conn).upsert_many(
            [
                Observation.create(
                    subject_type="entity",
                    subject_id=fund.id,
                    metric_name="nav_price",
                    value_num=10.0,
                    unit="try",
                    effective_date="2026-11-30",
                    published_at="2026-11-30",
                    fetched_at=_NOW,
                    raw_record_id=rr.id,
                    source_record_id="newf:nav",
                )
            ]
        )
        conn.commit()
    finally:
        conn.close()

    st = inspect_fund_readiness(paths, "NEWF")
    assert st.has_processed_data is True
    assert st.pending_raw_count == 1
    assert st.equity_holdings_count == 1
    assert st.held_oda_count == 0
