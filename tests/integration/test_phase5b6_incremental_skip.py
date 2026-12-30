"""Integration tests for incremental chunk skipping in `tr_tefas` and `tr_evds`."""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

import httpx

from mergen.config import WorkspacePaths
from mergen.pipeline import run_sync


def test_tefas_skips_completed_historical_chunks_and_refreshes_tail(tmp_path: Path) -> None:
    paths = WorkspacePaths(tmp_path / "ws_tefas_inc")
    paths.ensure_layout(write_default_config=True)

    # First sync spans June 1 -> July 20 (2 chunks: [06-01..06-28] and [06-29..07-20]).
    post_ranges_1: list[str] = []
    post_ranges_2: list[str] = []
    active_log = post_ranges_1

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("/fonGnlBlgSiraliGetir") or url.endswith("/dagilimSiraliGetirT"):
            import json

            body = json.loads(request.content.decode("utf-8"))
            b_str = body["basTarih"]
            e_str = body["bitTarih"]
            active_log.append(f"{url.rsplit('/', 1)[-1]}:{b_str}-{e_str}")
            cur = date(int(b_str[:4]), int(b_str[4:6]), int(b_str[6:8]))
            end = date(int(e_str[:4]), int(e_str[4:6]), int(e_str[6:8]))
            rows = []
            while cur <= end:
                if cur.weekday() < 5:
                    rows.append(
                        {
                            "fonKodu": "TST",
                            "fonUnvan": "ÖRNEK FON",
                            "tarih": cur.isoformat(),
                            "fiyat": 10.0,
                            "tedPaySayisi": 100,
                            "kisiSayisi": 10,
                            "portfoyBuyukluk": 1000.0,
                            "hs": 90.0,
                        }
                    )
                cur += timedelta(days=1)
            return httpx.Response(200, json={"resultList": rows})
        return httpx.Response(
            200,
            text=(
                '<html><script>{"profilData":{"fonKodu":"TST",'
                '"fonUnvan":"ÖRNEK FON","isinKodu":"TRTEST000001"}}</script></html>'
            ),
        )

    transport = httpx.MockTransport(handler)
    run_sync(
        paths,
        since=date(2026, 6, 1),
        until=date(2026, 7, 20),
        fund_code="TST",
        adapter_ids=["tr_tefas"],
        transport=transport,
    )
    assert len(post_ranges_1) == 4  # 2 chunks x (general + alloc)

    active_log = post_ranges_2
    progress: list[str] = []
    run_sync(
        paths,
        since=date(2026, 6, 1),
        until=date(2026, 7, 20),
        fund_code="TST",
        adapter_ids=["tr_tefas"],
        transport=transport,
        on_progress=progress.append,
    )
    # Chunk 1 (June) skipped completely; only tail chunk fetched!
    assert len(post_ranges_2) == 2
    assert any("zaten mevcut, atlandı" in msg for msg in progress)


def test_evds_skips_fully_covered_range_and_fetches_only_missing_tail(tmp_path: Path) -> None:
    paths = WorkspacePaths(tmp_path / "ws_evds_inc")
    paths.ensure_layout(write_default_config=True)
    env_file = tmp_path / ".env"
    env_file.write_text("TCMB_EVDS_API_KEY=dummy_key\n", encoding="utf-8")

    requested_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        requested_urls.append(url)
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            json={
                "items": [
                    {"Tarih": "01-06-2026", "TP_MK_F_BILESIK": 10000},
                    {"Tarih": "10-06-2026", "TP_MK_F_BILESIK": 10100},
                ]
            },
        )

    transport = httpx.MockTransport(handler)
    run_sync(
        paths,
        since=date(2026, 6, 1),
        until=date(2026, 6, 10),
        adapter_ids=["tr_evds"],
        env_path=env_file,
        transport=transport,
    )
    first_count = len(requested_urls)
    assert first_count > 0

    # Re-run exact covered range -> ZERO HTTP requests!
    requested_urls.clear()
    progress: list[str] = []
    run_sync(
        paths,
        since=date(2026, 6, 1),
        until=date(2026, 6, 10),
        adapter_ids=["tr_evds"],
        env_path=env_file,
        transport=transport,
        on_progress=progress.append,
    )
    assert requested_urls == []
    assert any("zaten mevcut, atlandı" in msg for msg in progress)

    # Extend until June 15 -> 13 daily series fetch startDate=11-06-2026;
    # monthly CPI (`TP.TUKFIY2025.GENEL`) is skipped until its release window (Aug 4).
    requested_urls.clear()
    run_sync(
        paths,
        since=date(2026, 6, 1),
        until=date(2026, 6, 15),
        adapter_ids=["tr_evds"],
        env_path=env_file,
        transport=transport,
    )
    assert len(requested_urls) == first_count - 1
    assert all("startDate=11-06-2026&endDate=15-06-2026" in u for u in requested_urls)
    assert all("TP.TUKFIY2025.GENEL" not in u for u in requested_urls)


def test_evds_monthly_cpi_fetches_after_release_day_4() -> None:
    from mergen.adapters.tr.evds.adapter import _next_cpi_release_date

    # October CPI (2026-10-31): November CPI is expected after Dec 4, not mid-Dec.
    cutoff = _next_cpi_release_date(date(2026, 10, 31))
    assert cutoff == date(2026, 12, 4)
    assert date(2026, 11, 30) < cutoff
    assert date(2026, 12, 10) >= cutoff
    # Year rollover: December CPI -> February 4 next year.
    assert _next_cpi_release_date(date(2026, 12, 31)) == date(2027, 2, 4)


def test_tefas_skips_general_independently_when_alloc_missing(tmp_path: Path) -> None:
    """When historical chunk has general rows but no alloc rows, skip only general."""
    import json

    paths = WorkspacePaths(tmp_path / "ws_tefas_split")
    paths.ensure_layout(write_default_config=True)
    include_alloc = False
    called_endpoints: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("/fonGnlBlgSiraliGetir"):
            called_endpoints.append("general")
            body = json.loads(request.content.decode("utf-8"))
            b_str, e_str = body["basTarih"], body["bitTarih"]
            cur = date(int(b_str[:4]), int(b_str[4:6]), int(b_str[6:8]))
            end = date(int(e_str[:4]), int(e_str[4:6]), int(e_str[6:8]))
            rows = []
            while cur <= end:
                if cur.weekday() < 5:
                    rows.append(
                        {
                            "fonKodu": "TST",
                            "fonUnvan": "ÖRNEK FON",
                            "tarih": cur.isoformat(),
                            "fiyat": 10.0,
                            "tedPaySayisi": 100,
                            "kisiSayisi": 10,
                            "portfoyBuyukluk": 1000.0,
                        }
                    )
                cur += timedelta(days=1)
            return httpx.Response(200, json={"resultList": rows})
        if url.endswith("/dagilimSiraliGetirT"):
            called_endpoints.append("alloc")
            if not include_alloc:
                return httpx.Response(200, json={"resultList": []})
            return httpx.Response(200, json={"resultList": []})
        return httpx.Response(
            200,
            text=(
                '<html><script>{"profilData":{"fonKodu":"TST",'
                '"fonUnvan":"ÖRNEK FON","isinKodu":"TRTEST000001"}}</script></html>'
            ),
        )

    transport = httpx.MockTransport(handler)
    # Chunk 1 [06-01..06-28] is historical relative to until=07-20.
    run_sync(
        paths,
        since=date(2026, 6, 1),
        until=date(2026, 7, 20),
        fund_code="TST",
        adapter_ids=["tr_tefas"],
        transport=transport,
    )
    assert called_endpoints == ["general", "alloc", "general", "alloc"]

    called_endpoints.clear()
    progress: list[str] = []
    run_sync(
        paths,
        since=date(2026, 6, 1),
        until=date(2026, 7, 20),
        fund_code="TST",
        adapter_ids=["tr_tefas"],
        transport=transport,
        on_progress=progress.append,
    )
    # Historical chunk skips general and fetches only alloc; tail chunk fetches both.
    assert called_endpoints == ["alloc", "general", "alloc"]
    assert any("varlık dağılımı çekiliyor" in msg and "genel bilgi" not in msg for msg in progress)


def test_parse_reports_skipped_and_rejected_reasons(tmp_path: Path) -> None:
    """ParseSummary and CLI output group skipped and rejected reasons."""
    from typer.testing import CliRunner

    from mergen.cli.app import app
    from mergen.domain import RawRecord
    from mergen.pipeline import run_parse
    from mergen.storage import RawRecordRepository, init_database, open_write_connection

    paths = WorkspacePaths(tmp_path / "ws_parse_reasons")
    paths.ensure_layout(write_default_config=True)
    init_database(paths.db_path)
    conn = open_write_connection(paths.db_path)
    try:
        repo = RawRecordRepository(conn)
        for day in ("2026-06-01", "2026-06-02"):
            repo.upsert(
                RawRecord.create(
                    adapter_id="tr_evds",
                    slot="eod_market",
                    source_record_id=f"TP.MK.F.BILESIK:{day}",
                    source_url="https://example.invalid/evds",
                    payload_format="json",
                    payload=(
                        '{"series_code":"TP.MK.F.BILESIK","series_name":"BIST 100 Fiyat",'
                        '"price_adjustment":"raw","date":"' + day + '","value":null}'
                    ),
                    effective_date=day,
                    published_at=day,
                    fetched_at="2026-12-26T00:00:00+00:00",
                )
            )
        repo.upsert(
            RawRecord.create(
                adapter_id="tr_tefas",
                slot="fund_data",
                source_record_id="corrupt-parse-1",
                source_url="https://example.invalid/tefas",
                payload_format="json",
                payload="{broken",
                fetched_at="2026-12-26T00:00:00+00:00",
            )
        )
    finally:
        conn.close()

    res = CliRunner().invoke(app, ["parse", "--workspace", str(paths.root)])
    # 0 parsed + 1 rejected -> intentionally exits degraded (code 2).
    assert res.exit_code == 2
    assert "Atlanan nedenleri:" in res.stdout
    assert "2× tr_evds: empty_holiday_value" in res.stdout
    assert "Reddedilen nedenleri:" in res.stdout
    assert "1× tr_tefas:" in res.stdout

    summary = run_parse(paths, reparse=True)
    assert summary.skipped_reasons == {"tr_evds: empty_holiday_value": 2}
    assert sum(summary.rejected_reasons.values()) == 1
    assert any(k.startswith("tr_tefas:") for k in summary.rejected_reasons)
