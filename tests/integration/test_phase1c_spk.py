"""Offline integration tests for Phase 1C (`tr_spk` weekly bulletin adapter)."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import httpx
import pytest

from mergen.adapters.tr.spk import adapter as spk_mod
from mergen.adapters.tr.spk.adapter import (
    clean_spk_text,
    extract_archive_page_numbers,
    extract_bulletin_links,
    parse_bulletin_header,
    split_spk_items,
)
from mergen.config import WorkspacePaths
from mergen.pipeline import run_parse, run_sync
from mergen.storage import (
    EntityRepository,
    EventRepository,
    EvidenceRepository,
    open_readonly_connection,
)

SAMPLE_ARCHIVE_HTML = """
<html><body>
  <a href="/data/abc/2022-2026 STRATEJİK PLAN.pdf">Stratejik Plan</a>
  <a href="/data/id92/2026-92.pdf">2026/92</a>
  <a href="/data/id91/2026-91.pdf">2026/91</a>
  <a href="/data/id90/2026-90.pdf">2026/90</a>
  <a href="/data/id92/2026-92.pdf">Duplicate 2026/92</a>
  <a href="/spk-bultenleri/2026-yili-spk-bultenleri?s=2">2</a>
  <a href="/spk-bultenleri/2026-yili-spk-bultenleri?s=3">3</a>
</body></html>
"""

SAMPLE_TEXT_92 = """=== SAYFA 1 ===
SERMAYE PİYASASI KURULU
BÜLTENİ
2026/92 22/12/2026
A. İZAHNAME / İHRAÇ BELGESİ ONAYLANAN SERMAYE PİYASASI ARAÇLARI
1. Halka Açık Ortaklıkların Pay İhraçları
Örnek Sanayi AŞ bedelsiz sermaye artırımı 100.000.000 TL
2. Borçlanma Araçları
Örnek Finans AŞ tahvil ihracı 500.000.000 TL
1
________________________________________
MERKEZ Eskişehir Yolu 8.Km No:156 06530 ANKARA
İSTANBUL TEMSİLCİLİĞİ Harbiye Mah.
=== SAYFA 2 ===
C. SUÇ DUYURUSU, İDARİ PARA CEZASI İLE DİĞER YAPTIRIM VE TEDBİRLER
1. İdari Para Cezaları
a) Kurgusal Enerji AŞ hakkında gecikmeli bildirim nedeniyle idari para cezası.
b) Hayali GYO AŞ hakkında değerleme raporu eksikliği nedeniyle idari para cezası.
2
"""

SAMPLE_TEXT_91 = """=== SAYFA 1 ===
SERMAYE PİYASASI KURULU
BÜLTENİ
2026/91 15/12/2026
B. YENİ FAALİYET İZİNLERİ
1. Örnek Portföy Yönetimi AŞ şemsiye fon kuruluş izni olumlu karşılanmıştır.
"""

SAMPLE_TEXT_90 = """=== SAYFA 1 ===
SERMAYE PİYASASI KURULU
BÜLTENİ
2026/90 01/05/2026
B. YENİ FAALİYET İZİNLERİ
1. Eski tarihli bülten maddesi.
"""


def test_spk_header_link_cleaning_and_item_splitting() -> None:
    links = extract_bulletin_links(
        SAMPLE_ARCHIVE_HTML,
        "https://spk.gov.tr/spk-bultenleri/2026-yili-spk-bultenleri",
        2026,
    )
    assert [num for num, _ in links] == [92, 91, 90]
    assert extract_archive_page_numbers(SAMPLE_ARCHIVE_HTML) == [2, 3]

    header = parse_bulletin_header(SAMPLE_TEXT_92)
    assert header == ("2026/92", "2026-12-22")

    cleaned = clean_spk_text(SAMPLE_TEXT_92)
    assert "MERKEZ Eskişehir Yolu" not in cleaned
    assert "İSTANBUL TEMSİLCİLİĞİ" not in cleaned

    items = split_spk_items(cleaned)
    keys = [i.key for i in items]
    assert any(k.startswith("A.1") for k in keys)
    assert any(k.startswith("A.2") for k in keys)
    assert any(k.endswith(".a") for k in keys)
    assert any(k.endswith(".b") for k in keys)

    decisions = [i for i in items if i.event_type == "regulatory_decision"]
    assert len(decisions) >= 2
    assert any("Kurgusal Enerji" in d.body for d in decisions)
    assert any("Hayali GYO" in d.body for d in decisions)


def test_spk_sync_parse_idempotent_and_fts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_pdfs = {
        b"%PDF-FAKE-92": (2, SAMPLE_TEXT_92),
        b"%PDF-FAKE-91": (1, SAMPLE_TEXT_91),
        b"%PDF-FAKE-90": (1, SAMPLE_TEXT_90),
    }

    def fake_extract(pdf_bytes: bytes) -> tuple[int, str]:
        return fake_pdfs[pdf_bytes]

    monkeypatch.setattr(spk_mod, "extract_pdf_text", fake_extract)
    monkeypatch.setattr(spk_mod, "extract_spk_tables", lambda _pdf: [])

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("2026-yili-spk-bultenleri"):
            return httpx.Response(
                200,
                text=SAMPLE_ARCHIVE_HTML,
                headers={"content-type": "text/html"},
            )
        if url.endswith("2026-92.pdf"):
            return httpx.Response(200, content=b"%PDF-FAKE-92")
        if url.endswith("2026-91.pdf"):
            return httpx.Response(200, content=b"%PDF-FAKE-91")
        if url.endswith("2026-90.pdf"):
            return httpx.Response(200, content=b"%PDF-FAKE-90")
        return httpx.Response(404)

    paths = WorkspacePaths(tmp_path / "ws")
    paths.ensure_layout(write_default_config=True)
    transport = httpx.MockTransport(handler)

    # Only 2026/92 and 2026/91 are inside [2026-06-01, 2026-12-26]; 2026/90 is filtered out.
    sync_1 = run_sync(
        paths,
        since=date(2026, 6, 1),
        until=date(2026, 12, 26),
        adapter_ids=["tr_spk"],
        transport=transport,
    )
    assert sync_1.overall_status == "ok"
    assert sync_1.results[0].inserted == 2

    # Second sync must be idempotent
    sync_2 = run_sync(
        paths,
        since=date(2026, 6, 1),
        until=date(2026, 12, 26),
        adapter_ids=["tr_spk"],
        transport=transport,
    )
    # Second sync skips already-stored bulletins without re-downloading PDFs.
    assert sync_2.results[0].inserted == 0
    assert sync_2.results[0].fetched == 0

    p1 = run_parse(paths, adapter_ids=["tr_spk"])
    assert p1.parsed == 2
    assert p1.rejected == 0

    ro = open_readonly_connection(paths.db_path)
    try:
        spk = EntityRepository(ro).find_by_code("SPK")
        assert spk is not None
        events = EventRepository(ro).list_for_entity(spk.id)
        assert len(events) >= 4
        assert any(e.event_type == "regulatory_decision" for e in events)
        for ev in events:
            assert len(EvidenceRepository(ro).get_for_record("event", ev.id)) == 1

        fts_hits = ro.execute(
            "SELECT raw_excerpt FROM evidence_fts WHERE evidence_fts MATCH ?",
            ("Kurgusal",),
        ).fetchall()
        assert len(fts_hits) == 1
    finally:
        ro.close()

    # Second parse without reparse must do nothing
    p2 = run_parse(paths, adapter_ids=["tr_spk"])
    assert p2.total_considered == 0
