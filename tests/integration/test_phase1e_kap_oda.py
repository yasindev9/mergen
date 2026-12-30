"""Offline integration tests for Phase 1E (ISIN dedup, skip_existing, tr_kap_oda)."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import httpx
import pytest

from mergen.adapters.tr.kap import adapter as kap_mod
from mergen.adapters.tr.kap.ocr import OcrCell, OcrRow
from mergen.adapters.tr.kap_oda.adapter import extract_bist_directory
from mergen.config import WorkspacePaths
from mergen.pipeline import run_parse, run_sync
from mergen.storage import (
    EdgeRepository,
    EntityRepository,
    EventRepository,
    EvidenceRepository,
    open_readonly_connection,
)

SAMPLE_BIST_HTML = (
    '<html><script>'
    r'[{\"mkkMemberOid\":\"4028e4a1413b7ef401413bc2251e0047\",'
    r'\"kapMemberTitle\":\"ORNEK SAVUNMA A.S.\",\"stockCode\":\"ASELS\"},'
    r'{\"mkkMemberOid\":\"4028e4a1413b7ef401413bc2251e0099\",'
    r'\"kapMemberTitle\":\"ORNEK ENERJI A.S.\",\"stockCode\":\"ENJSA\"}]'
    '</script></html>'
)


def _row(page: int, y: float, *items: tuple[float, str]) -> OcrRow:
    return OcrRow(
        page=page,
        y_ratio=y,
        cells=tuple(OcrCell(x_ratio=x, text=t, score=0.99) for x, t in items),
    )


def _pdr_rows_with_ticker_glitch(first_ticker: str) -> list[OcrRow]:
    # Same ISIN (`TRAASELS91H2`) across both months even when OCR alters the ticker text.
    return [
        _row(2, 0.05, (0.02, "III-FONPORTFOYDEGERITABLOSU")),
        _row(2, 0.10, (0.02, "A.Pay")),
        _row(
            2,
            0.15,
            (0.03, f"{first_ticker} ORNEK SAVUNMA"),
            (0.195, "TRAASELS91H2"),
            (0.83, "50,000,000.00"),
            (0.962, "60.00"),
        ),
        _row(
            2,
            0.20,
            (0.03, "ENJSA ORNEK ENERJI"),
            (0.195, "TREENSA00014"),
            (0.83, "30,000,000.00"),
            (0.962, "40.00"),
        ),
        _row(2, 0.25, (0.03, "A.Grup Toplam"), (0.962, "100.00")),
        _row(2, 0.35, (0.02, "IV-FON TOPLAM DEGER TABLOSU")),
    ]


def test_bist_directory_extraction() -> None:
    directory = extract_bist_directory(SAMPLE_BIST_HTML)
    assert directory["ASELS"]["oid"] == "4028e4a1413b7ef401413bc2251e0047"
    assert directory["ENJSA"]["oid"] == "4028e4a1413b7ef401413bc2251e0099"


def test_isin_dedup_skip_existing_and_two_wave_kap_oda(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ocr_calls = {"count": 0}
    fake_docs = {
        b"%PDF-OCT%%EOF": ("rapidocr", 2, _pdr_rows_with_ticker_glitch("ASELS")),
        b"%PDF-NOV%%EOF": ("rapidocr", 2, _pdr_rows_with_ticker_glitch("AASEL")),
    }

    def fake_extract(pdf_bytes: bytes, **kwargs: object) -> tuple[str, int, list[OcrRow]]:
        ocr_calls["count"] += 1
        return fake_docs[pdf_bytes]

    monkeypatch.setattr(kap_mod, "extract_pdr_rows", fake_extract)

    pdr_list = [
        {
            "disclosureBasic": {
                "disclosureIndex": 2002,
                "year": 2026,
                "donem": 11,
                "publishDate": "07.12.2026 12:00:00",
                "companyTitle": "ALBARAKA PORTFÖY KATILIM HİSSE SENEDİ FONU",
                "summary": "RBH- 11/2026 PDR",
            }
        },
        {
            "disclosureBasic": {
                "disclosureIndex": 2001,
                "year": 2026,
                "donem": 10,
                "publishDate": "09.11.2026 18:00:00",
                "companyTitle": "ALBARAKA PORTFÖY KATILIM HİSSE SENEDİ FONU",
                "summary": "RBH- 10/2026 PDR",
            }
        },
    ]
    oda_list = [
        {
            "publishDate": "10.12.2026 14:39:38",
            "kapTitle": "SAHA KURUMSAL YÖNETİM A.Ş.",
            "disclosureClass": "ODA",
            "summary": "Derecelendirme Not Bildirimi",
            "subject": "Kurumsal Yönetim",
            "relatedStocks": "ASELS",
            "stockCodes": "SAHAR",
            "disclosureIndex": 3001,
        },
        {
            "publishDate": "01.11.2026 09:00:00",
            "kapTitle": "ORNEK ENERJI A.S.",
            "disclosureClass": "ODA",
            "summary": "Yeni Yatırım Kararı",
            "subject": "Yeni İş İlişkisi",
            "relatedStocks": None,
            "stockCodes": "ENJSA",
            "disclosureIndex": 3002,
        },
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "/tr/fund-detail/RBH" in url:
            return httpx.Response(
                200,
                text=(
                    '{"profilData":{"kapLink":'
                    '"https://www.kap.org.tr/tr/fon-bilgileri/genel/rbh-test"}}'
                ),
            )
        if "/tr/fon-bilgileri/genel/rbh-test" in url:
            return httpx.Response(
                200,
                text='{"generalInfo":{"objId":"4028328d65442dfb0165b3cb827867e4"}}',
            )
        if "/filter/FILTERYFBF/" in url:
            return httpx.Response(200, json=pdr_list)
        if url.endswith("/tr/Bildirim/2001"):
            return httpx.Response(200, text='<a href="/tr/api/file/download/OCT">PDF</a>')
        if url.endswith("/tr/Bildirim/2002"):
            return httpx.Response(200, text='<a href="/tr/api/file/download/NOV">PDF</a>')
        if url.endswith("/download/OCT"):
            return httpx.Response(200, content=b"\xac\xed\x00\x05" + b"0" * 23 + b"%PDF-OCT%%EOF")
        if url.endswith("/download/NOV"):
            return httpx.Response(200, content=b"\xac\xed\x00\x05" + b"0" * 23 + b"%PDF-NOV%%EOF")
        if url.endswith("/tr/bist-sirketler"):
            return httpx.Response(200, text=SAMPLE_BIST_HTML)
        if url.endswith("/members/byCriteria"):
            return httpx.Response(200, json=oda_list)
        return httpx.Response(404)

    paths = WorkspacePaths(tmp_path / "ws")
    paths.ensure_layout(write_default_config=True)
    transport = httpx.MockTransport(handler)
    progress_lines: list[str] = []

    # Deliberately pass tr_kap_oda BEFORE tr_kap to prove Wave-1 -> Wave-2 ordering.
    sync_1 = run_sync(
        paths,
        since=date(2026, 6, 1),
        until=date(2026, 12, 26),
        fund_code="RBH",
        adapter_ids=["tr_kap_oda", "tr_kap"],
        transport=transport,
        on_progress=progress_lines.append,
    )
    assert sync_1.overall_status == "ok"
    assert [r.adapter_id for r in sync_1.results] == ["tr_kap", "tr_kap_oda"]
    assert ocr_calls["count"] == 2
    assert sync_1.results[1].inserted == 3  # 2 ODA disclosures + 1 official bist_dir record
    assert any("OCR" in line or "PDF" in line for line in progress_lines)

    # Second sync must skip both PDR PDFs (no re-OCR!) and both ODA disclosures.
    sync_2 = run_sync(
        paths,
        since=date(2026, 6, 1),
        until=date(2026, 12, 26),
        fund_code="RBH",
        adapter_ids=["tr_kap", "tr_kap_oda"],
        transport=transport,
    )
    assert ocr_calls["count"] == 2
    assert sync_2.results[0].inserted == 0
    assert sync_2.results[1].inserted == 0

    parse_res = run_parse(paths, adapter_ids=["tr_kap", "tr_kap_oda"])
    assert parse_res.parsed == 5  # 2 PDR + 2 ODA + 1 bist_dir
    assert parse_res.rejected == 0

    ro = open_readonly_connection(paths.db_path)
    try:
        companies = ro.execute("SELECT * FROM entities WHERE entity_type = 'company'").fetchall()
        # Only 2 canonical company entities despite ASELS/AASEL OCR ticker mismatch!
        assert len(companies) == 2

        fund = EntityRepository(ro).find_by_code("RBH")
        assert fund is not None
        holds = EdgeRepository(ro).list_from_entity(fund.id, relation_type="HOLDS")
        assert len(holds) == 4
        # No false edge closure because ISIN stayed identical across both months
        assert all(h.valid_to is None for h in holds)

        # ODA events must link directly to the exact same ISIN-keyed company entities
        asels_row = ro.execute(
            "SELECT e.id FROM entities e JOIN entity_aliases a ON a.canonical_entity_id = e.id "
            "WHERE a.alias_text = 'TRAASELS91H2'"
        ).fetchone()
        assert asels_row is not None
        asels_events = EventRepository(ro).list_for_entity(str(asels_row["id"]))
        assert len(asels_events) == 1
        assert asels_events[0].event_type == "disclosure"
        assert len(EvidenceRepository(ro).get_for_record("event", asels_events[0].id)) == 1
    finally:
        ro.close()
