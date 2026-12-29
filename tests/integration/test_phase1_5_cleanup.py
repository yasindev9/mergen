"""Tests for Phase 1.5 cleanup: TEFAS noise, sync date, clear, funds, KAP ODA fallback."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import httpx
from typer.testing import CliRunner

from mergen.adapters.tr.kap_oda.adapter import _resolve_directory_entry
from mergen.cli.app import app
from mergen.config import WorkspacePaths
from mergen.pipeline import clear_workspace, list_funds, run_parse, run_sync
from mergen.storage import SyncStateRepository, open_readonly_connection


def _tefas_dynamic_transport(state: dict[str, int]) -> httpx.MockTransport:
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
            state["rn"] += 1
            return httpx.Response(
                200,
                json={
                    "resultList": [
                        {
                            "fonKodu": "TST",
                            "fonUnvan": "ÖRNEK KATILIM FONU",
                            "tarih": "2026-06-02",
                            "rn": state["rn"],
                            "fiyat": 12.5,
                            "tedPaySayisi": 1000,
                            "kisiSayisi": 50,
                            "portfoyBuyukluk": 12500.0,
                        }
                    ]
                },
            )
        if url.endswith("/dagilimSiraliGetirT"):
            state["ts"] += 1000
            return httpx.Response(
                200,
                json={
                    "resultList": [
                        {
                            "fonKodu": "TST",
                            "fonUnvan": "ÖRNEK KATILIM FONU",
                            "tarih": "2026-06-02",
                            "bilFiyat": str(state["ts"]),
                            "rn": state["rn"],
                            "hs": 90.0,
                            "khtl": 10.0,
                        }
                    ]
                },
            )
        return httpx.Response(404)

    return httpx.MockTransport(handler)


def test_tefas_volatile_fields_do_not_create_duplicate_rows(tmp_path: Path) -> None:
    paths = WorkspacePaths(tmp_path / "ws")
    paths.ensure_layout(write_default_config=True)
    state = {"rn": 1, "ts": 1798000000000}
    transport = _tefas_dynamic_transport(state)

    s1 = run_sync(
        paths,
        since=date(2026, 6, 1),
        until=date(2026, 6, 5),
        fund_code="TST",
        adapter_ids=["tr_tefas"],
        transport=transport,
    )
    assert s1.results[0].inserted == 3
    assert s1.results[0].db_total == 3

    # Second run returns completely different `rn` and `bilFiyat` values.
    s2 = run_sync(
        paths,
        since=date(2026, 6, 1),
        until=date(2026, 6, 5),
        fund_code="TST",
        adapter_ids=["tr_tefas"],
        transport=transport,
    )
    assert s2.results[0].inserted == 0
    assert s2.results[0].duplicates == 3
    assert s2.results[0].db_total == 3

    ro = open_readonly_connection(paths.db_path)
    try:
        rows = ro.execute("SELECT payload FROM raw_records WHERE adapter_id='tr_tefas'").fetchall()
        for row in rows:
            parsed = json.loads(row["payload"])
            data = parsed["data"]
            if parsed["kind"] in ("general", "alloc"):
                assert "rn" not in data
                assert "bilFiyat" not in data
    finally:
        ro.close()


def test_sync_state_last_record_date_never_regresses(tmp_path: Path) -> None:
    paths = WorkspacePaths(tmp_path / "ws")
    paths.ensure_layout(write_default_config=True)

    # First sync seeds Dec 2026 row via direct mock transport on tr_spk-like data using tr_tefas.
    state = {"rn": 1, "ts": 1798000000000}

    def dec_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("/fonGnlBlgSiraliGetir"):
            return httpx.Response(
                200,
                json={
                    "resultList": [
                        {
                            "fonKodu": "TST",
                            "fonUnvan": "ÖRNEK FON",
                            "tarih": "2026-12-20",
                            "fiyat": 10.0,
                            "tedPaySayisi": 100,
                            "kisiSayisi": 10,
                            "portfoyBuyukluk": 1000.0,
                        }
                    ]
                },
            )
        if url.endswith("/dagilimSiraliGetirT"):
            return httpx.Response(200, json={"resultList": []})
        return httpx.Response(
            200,
            text=(
                '<html><script>{"profilData":{"fonKodu":"TST",'
                '"fonUnvan":"ÖRNEK FON","isinKodu":"TRTEST000001"}}</script></html>'
            ),
        )

    def may_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("/fonGnlBlgSiraliGetir"):
            return httpx.Response(
                200,
                json={
                    "resultList": [
                        {
                            "fonKodu": "TST",
                            "fonUnvan": "ÖRNEK FON",
                            "tarih": "2026-05-15",
                            "fiyat": 9.0,
                            "tedPaySayisi": 100,
                            "kisiSayisi": 10,
                            "portfoyBuyukluk": 900.0,
                        }
                    ]
                },
            )
        if url.endswith("/dagilimSiraliGetirT"):
            return httpx.Response(200, json={"resultList": []})
        return httpx.Response(
            200,
            text=(
                '<html><script>{"profilData":{"fonKodu":"TST",'
                '"fonUnvan":"ÖRNEK FON","isinKodu":"TRTEST000001"}}</script></html>'
            ),
        )

    del state
    s_dec = run_sync(
        paths,
        since=date(2026, 12, 1),
        until=date(2026, 12, 25),
        fund_code="TST",
        adapter_ids=["tr_tefas"],
        transport=httpx.MockTransport(dec_handler),
    )
    assert s_dec.results[0].last_record_date == "2026-12-25"

    s_may = run_sync(
        paths,
        since=date(2026, 5, 1),
        until=date(2026, 5, 25),
        fund_code="TST",
        adapter_ids=["tr_tefas"],
        transport=httpx.MockTransport(may_handler),
    )
    assert s_may.results[0].last_record_date == "2026-12-25"
    assert s_may.results[0].db_total == 3

    ro = open_readonly_connection(paths.db_path)
    try:
        st = SyncStateRepository(ro).get_state("tr_tefas")
        assert st is not None and st.last_record_date == "2026-12-25"
    finally:
        ro.close()


def test_funds_and_clear_commands(tmp_path: Path) -> None:
    paths = WorkspacePaths(tmp_path / "ws")
    paths.ensure_layout(write_default_config=True)
    state = {"rn": 1, "ts": 1798000000000}

    run_sync(
        paths,
        since=date(2026, 6, 1),
        until=date(2026, 6, 5),
        fund_code="TST",
        adapter_ids=["tr_tefas"],
        transport=_tefas_dynamic_transport(state),
    )
    run_parse(paths)

    funds = list_funds(paths)
    assert len(funds) == 1
    assert funds[0].code == "TST"
    assert funds[0].isin == "TRTEST000001"
    assert funds[0].observation_count == 6

    runner = CliRunner()
    help_res = runner.invoke(app, ["help", "--workspace", str(paths.root)])
    assert help_res.exit_code == 0
    assert "Yatırım fonları ve şirket bildirimleri için yerel veri ve analiz aracı" in (
        help_res.stdout
    )
    assert "funds" in help_res.stdout
    assert "clear [--parse | --fund <CODE>]" in help_res.stdout

    funds_res = runner.invoke(app, ["funds", "--workspace", str(paths.root)])
    assert funds_res.exit_code == 0
    assert "TST" in funds_res.stdout
    assert "TRTEST000001" in funds_res.stdout

    # Declining confirmation must leave data untouched.
    cancel_res = runner.invoke(
        app,
        ["clear", "--parse", "--workspace", str(paths.root)],
        input="n\n",
    )
    assert cancel_res.exit_code == 0
    assert len(list_funds(paths)) == 1

    # clear --parse keeps raw_records and resets them to pending.
    parse_clear = runner.invoke(
        app,
        ["clear", "--parse", "--yes", "--workspace", str(paths.root)],
    )
    assert parse_clear.exit_code == 0
    assert list_funds(paths) == []

    re_parse = run_parse(paths)
    assert re_parse.parsed == 3
    assert len(list_funds(paths)) == 1

    # Full clear removes raw + processed rows while preserving schema_migrations and config.toml.
    summary = clear_workspace(paths, parse_only=False)
    assert summary.deleted_counts["raw_records"] == 3
    assert paths.config_path.exists()
    ro = open_readonly_connection(paths.db_path)
    try:
        mig_cnt = ro.execute("SELECT COUNT(*) FROM schema_migrations").fetchone()[0]
        raw_cnt = ro.execute("SELECT COUNT(*) FROM raw_records").fetchone()[0]
        assert mig_cnt >= 1
        assert raw_cnt == 0
    finally:
        ro.close()


def test_kap_oda_isin_and_prefix_fallback() -> None:
    directory = {
        "EGGUB": {"oid": "1", "title": "EGE GUBRE"},
        "GUBRF": {"oid": "2", "title": "GUBRE FABRIKALARI"},
        "EUPWR": {"oid": "3", "title": "EUROPOWER ENERJI"},
        "MAVI": {"oid": "4", "title": "MAVI GIYIM"},
        "OBAMS": {"oid": "5", "title": "OBA MAKARNACILIK"},
        "YEOTK": {"oid": "6", "title": "YEO TEKNOLOJI"},
        "ABCD1": {"oid": "7", "title": "AMB 1"},
        "ABCD2": {"oid": "8", "title": "AMB 2"},
    }
    cases = [
        ("TRAEGGUB91E8", ["AEGGU"], "EGGUB"),
        ("TRAGUBRF91E2", ["AGUBR"], "GUBRF"),
        ("TREEUPW00019", ["EUPW0"], "EUPWR"),
        ("TREMAVI00037", ["MAVI0"], "MAVI"),
        ("TREOBAM00011", ["OBAM0"], "OBAMS"),
        ("TREYEOT00010", ["YEOT0"], "YEOTK"),
    ]
    for isin, cands, expected in cases:
        resolved = _resolve_directory_entry(isin, cands, directory)
        assert resolved is not None, f"Failed to resolve {isin}"
        assert resolved[0] == expected

    # Ambiguous stem must NOT guess blindly.
    assert _resolve_directory_entry("TREABCD00001", ["ABCD0"], directory) is None
