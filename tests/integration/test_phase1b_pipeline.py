"""Offline integration tests for Phase 1B (`tr_tefas`, `tr_evds`, `sync`, `parse`)."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner

from mergen.adapters import PoliteHttpClient, chunk_date_ranges, redact_secrets
from mergen.cli.app import app
from mergen.config import WorkspacePaths
from mergen.domain import AdapterBlockedError, RawRecord
from mergen.pipeline import parse_since_arg, run_parse, run_sync
from mergen.storage import (
    EntityRepository,
    EvidenceRepository,
    ObservationRepository,
    RawRecordRepository,
    init_database,
    open_readonly_connection,
    open_write_connection,
)


def _mock_transport(captured_payloads: list[tuple[str, dict[str, object]]]) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "/tr/fund-detail/TST" in url:
            html = (
                '<html><script>{"profilData":{"fonKodu":"TST",'
                '"fonUnvan":"ÖRNEK KATILIM FONU","isinKodu":"TRTEST000001",'
                '"fonGeriAlisValor":1,"fonSatisValor":2,"riskDegeri":"5"}}</script></html>'
            )
            return httpx.Response(200, text=html, headers={"content-type": "text/html"})

        if url.endswith("/fonGnlBlgSiraliGetir"):
            payload = json.loads(request.content.decode("utf-8"))
            captured_payloads.append(("general", payload))
            return httpx.Response(
                200,
                json={
                    "errorCode": None,
                    "errorMessage": None,
                    "resultList": [
                        {
                            "fonKodu": "TST",
                            "fonUnvan": "ÖRNEK KATILIM FONU",
                            "tarih": "2026-06-02",
                            "fiyat": 10.5,
                            "tedPaySayisi": 1000,
                            "kisiSayisi": 50,
                            "portfoyBuyukluk": 10500.0,
                        }
                    ],
                },
            )

        if url.endswith("/dagilimSiraliGetirT"):
            payload = json.loads(request.content.decode("utf-8"))
            captured_payloads.append(("alloc", payload))
            return httpx.Response(
                200,
                json={
                    "errorCode": None,
                    "errorMessage": None,
                    "resultList": [
                        {
                            "fonKodu": "TST",
                            "fonUnvan": "ÖRNEK KATILIM FONU",
                            "tarih": "2026-06-02",
                            "bilFiyat": "1798285874489",
                            "hs": 90.0,
                            "khtl": 6.0,
                            "osks": 4.0,
                            "bb": None,
                        }
                    ],
                },
            )

        if "evds3.tcmb.gov.tr" in url:
            if request.headers.get("key") != "FAKE_SECRET_KEY_123":
                return httpx.Response(401, text="Unauthorized")
            if "TP.MK.F.BILESIK" in url and "TUM" not in url:
                return httpx.Response(
                    200,
                    json={
                        "items": [
                            {"Tarih": "02-06-2026", "TP_MK_F_BILESIK": "10000.5"},
                            {"Tarih": "03-06-2026", "TP_MK_F_BILESIK": None},
                        ]
                    },
                )
            if "TP.MK.G.BILESIK" in url and "TUM" not in url:
                return httpx.Response(
                    200,
                    json={
                        "items": [
                            {"Tarih": "02-06-2026", "TP_MK_G_BILESIK": "20000.0"},
                        ]
                    },
                )
            return httpx.Response(200, json={"items": []})

        return httpx.Response(404, text="Not found")

    return httpx.MockTransport(handler)


def test_chunk_date_ranges_and_since_parser() -> None:
    chunks = chunk_date_ranges(date(2026, 6, 1), date(2026, 12, 26), max_days=28)
    assert len(chunks) == 8
    assert chunks[0] == (date(2026, 6, 1), date(2026, 6, 28))
    assert chunks[-1][1] == date(2026, 12, 26)
    for start, end in chunks:
        assert (end - start).days < 28

    assert parse_since_arg("2026/06") == date(2026, 6, 1)
    assert parse_since_arg("2026-06-15") == date(2026, 6, 15)


def test_polite_http_retry_block_and_redaction() -> None:
    attempts = {"count": 0}
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if "retry" in str(request.url):
            attempts["count"] += 1
            if attempts["count"] == 1:
                return httpx.Response(429, headers={"Retry-After": "1"})
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(403, text="Forbidden")

    with PoliteHttpClient(
        rate_limit_rps=100.0,
        secrets=("SUPER_SECRET_TOKEN",),
        transport=httpx.MockTransport(handler),
        sleep_fn=sleeps.append,
    ) as client:
        resp = client.get("https://example.invalid/retry?k=SUPER_SECRET_TOKEN")
        assert resp.status_code == 200
        assert attempts["count"] == 2

        with pytest.raises(AdapterBlockedError) as exc_info:
            client.get("https://example.invalid/blocked?k=SUPER_SECRET_TOKEN")
        assert "SUPER_SECRET_TOKEN" not in exc_info.value.message
        assert "[REDACTED]" in exc_info.value.message

    assert redact_secrets("key=SUPER_SECRET_TOKEN", ("SUPER_SECRET_TOKEN",)) == "key=[REDACTED]"


def test_sync_dry_run_writes_nothing(tmp_path: Path) -> None:
    paths = WorkspacePaths(tmp_path / "ws")
    paths.ensure_layout(write_default_config=True)
    summary = run_sync(
        paths,
        since=date(2026, 6, 1),
        until=date(2026, 6, 10),
        fund_code="TST",
        dry_run=True,
    )
    assert summary.overall_status == "dry_run"
    assert not paths.db_path.exists()


def test_sync_parse_idempotent_and_payload_keys(tmp_path: Path) -> None:
    paths = WorkspacePaths(tmp_path / "ws")
    paths.ensure_layout(write_default_config=True)
    env_file = tmp_path / ".env"
    env_file.write_text("TCMB_EVDS_API_KEY=FAKE_SECRET_KEY_123\n", encoding="utf-8")

    captured: list[tuple[str, dict[str, object]]] = []
    transport = _mock_transport(captured)

    sync_1 = run_sync(
        paths,
        since=date(2026, 6, 1),
        until=date(2026, 6, 10),
        fund_code="TST",
        adapter_ids=["tr_tefas", "tr_evds"],
        env_path=env_file,
        transport=transport,
    )
    assert sync_1.overall_status == "ok"
    assert any(name == "general" and "fonKodu" in body for name, body in captured)
    assert any(
        name == "alloc" and "fonKod" in body and "fonKodu" not in body
        for name, body in captured
    )

    # Second sync must insert 0 new rows (idempotent)
    sync_2 = run_sync(
        paths,
        since=date(2026, 6, 1),
        until=date(2026, 6, 10),
        fund_code="TST",
        adapter_ids=["tr_tefas", "tr_evds"],
        env_path=env_file,
        transport=transport,
    )
    assert all(r.inserted == 0 and r.duplicates == r.fetched for r in sync_2.results)

    parse_1 = run_parse(paths)
    # 1 profile + 1 general + 1 alloc + 2 valid EVDS rows = 5 parsed; 1 null EVDS row skipped
    assert parse_1.parsed == 5
    assert parse_1.skipped == 1
    assert parse_1.rejected == 0

    ro = open_readonly_connection(paths.db_path)
    try:
        ent_repo = EntityRepository(ro)
        obs_repo = ObservationRepository(ro)
        evd_repo = EvidenceRepository(ro)

        fund = ent_repo.find_by_code("TST")
        assert fund is not None
        nav_series = obs_repo.list_series("entity", fund.id, "nav_price")
        assert len(nav_series) == 1
        assert nav_series[0].value_num == 10.5
        assert len(evd_repo.get_for_record("observation", nav_series[0].id)) == 1

        # ISIN stored as exact_code alias on TST entity
        alias_row = ro.execute(
            "SELECT alias_text FROM entity_aliases WHERE canonical_entity_id = ? AND is_active = 1",
            (fund.id,),
        ).fetchone()
        assert alias_row is not None
        assert alias_row["alias_text"] == "TRTEST000001"

        idx_f = ent_repo.find_by_code("TP.MK.F.BILESIK")
        idx_g = ent_repo.find_by_code("TP.MK.G.BILESIK")
        assert idx_f is not None and idx_g is not None
        assert obs_repo.list_series("entity", idx_f.id, "index_close")[0].price_adjustment == "raw"
        assert (
            obs_repo.list_series("entity", idx_g.id, "index_close")[0].price_adjustment
            == "total_return"
        )
    finally:
        ro.close()

    # Reparse must keep totals stable (no duplicate observations)
    parse_2 = run_parse(paths, reparse=True)
    assert parse_2.parsed == 5
    assert parse_2.observations_inserted == 0


def test_sync_adapter_isolation_and_bad_raw_rejection(tmp_path: Path) -> None:
    paths = WorkspacePaths(tmp_path / "ws")
    paths.ensure_layout(write_default_config=True)
    captured: list[tuple[str, dict[str, object]]] = []
    # No .env file -> tr_evds degrades while tr_tefas still succeeds
    summary = run_sync(
        paths,
        since=date(2026, 6, 1),
        until=date(2026, 6, 10),
        fund_code="TST",
        adapter_ids=["tr_tefas", "tr_evds"],
        env_path=tmp_path / "missing.env",
        transport=_mock_transport(captured),
    )
    assert summary.overall_status == "degraded"
    by_id = {r.adapter_id: r for r in summary.results}
    assert by_id["tr_tefas"].status == "ok"
    assert by_id["tr_evds"].status == "degraded"
    assert by_id["tr_evds"].error_code == "config_error"

    # Inject a corrupted raw record and verify parse isolates it as rejected
    init_database(paths.db_path)
    conn = open_write_connection(paths.db_path)
    try:
        bad_raw = RawRecord.create(
            adapter_id="tr_tefas",
            slot="fund_data",
            source_record_id="corrupt-1",
            source_url="https://example.invalid/corrupt",
            payload_format="json",
            payload="{not valid json",
            fetched_at="2026-12-26T00:00:00+00:00",
        )
        RawRecordRepository(conn).upsert(bad_raw)
    finally:
        conn.close()

    p_summary = run_parse(paths)
    assert p_summary.parsed == 3
    assert p_summary.rejected == 1


def test_cli_help_lists_sync_and_parse() -> None:
    runner = CliRunner()
    res = runner.invoke(app, ["help"])
    assert res.exit_code == 0
    assert "sync <YYYY/MM>" in res.stdout
    assert "parse [--reparse]" in res.stdout
    assert "mcp" in res.stdout
    assert "cls" in res.stdout
