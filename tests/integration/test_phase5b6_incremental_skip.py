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

    # Extend until June 15 -> only requests startDate=11-06-2026!
    requested_urls.clear()
    run_sync(
        paths,
        since=date(2026, 6, 1),
        until=date(2026, 6, 15),
        adapter_ids=["tr_evds"],
        env_path=env_file,
        transport=transport,
    )
    assert len(requested_urls) == first_count
    assert all("startDate=11-06-2026&endDate=15-06-2026" in u for u in requested_urls)
