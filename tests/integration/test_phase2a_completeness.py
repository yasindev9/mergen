"""Offline tests for Phase 2A (OCR border padding, zero-silence unresolved ISIN warnings)."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import httpx
import numpy as np
import pytest
from typer.testing import CliRunner

from mergen.adapters.tr.kap import adapter as kap_mod
from mergen.adapters.tr.kap.ocr import OcrCell, OcrRow, _group_ocr_items, _pad_white_border
from mergen.cli.app import app
from mergen.config import WorkspacePaths
from mergen.pipeline import run_sync
from mergen.storage import SyncStateRepository, open_readonly_connection

SAMPLE_DIR_HTML = (
    '<html><script>'
    r'[{\"mkkMemberOid\":\"4028e4a1413b7ef401413bc2251e0047\",'
    r'\"kapMemberTitle\":\"ORNEK SAVUNMA A.S.\",\"stockCode\":\"ASELS\"}]'
    '</script></html>'
)


def _sample_pdr_with_unresolved() -> list[OcrRow]:
    def _row(y: float, *items: tuple[float, str]) -> OcrRow:
        return OcrRow(
            page=2,
            y_ratio=y,
            cells=tuple(OcrCell(x_ratio=x, text=t, score=0.99) for x, t in items),
        )

    return [
        _row(0.05, (0.02, "III-FONPORTFOYDEGERITABLOSU")),
        _row(0.10, (0.02, "A.Pay")),
        _row(
            0.15,
            (0.03, "ASELS ORNEK SAVUNMA"),
            (0.195, "TRAASELS91H2"),
            (0.83, "50,000,000.00"),
            (0.962, "60.00"),
        ),
        _row(
            0.20,
            (0.03, "ZZZZ0 BILINMEYEN A.S."),
            (0.195, "TREZZZZ00099"),
            (0.83, "30,000,000.00"),
            (0.962, "40.00"),
        ),
        _row(0.25, (0.03, "A.Grup Toplam"), (0.962, "100.00")),
        _row(0.35, (0.02, "IV-FON TOPLAM DEGER TABLOSU")),
    ]


def test_pad_white_border_and_coordinate_unshifting() -> None:
    orig = np.zeros((100, 200, 3), dtype=np.uint8)
    padded = _pad_white_border(orig, 40)
    assert padded.shape == (180, 280, 3)
    assert int(padded[0, 0, 0]) == 255
    assert int(padded[40, 40, 0]) == 0

    # A box placed at x=140, y=90 in padded space maps to x=100/200=0.5, y=50/100=0.5.
    fake_result = [
        [[[140, 80], [180, 80], [180, 100], [140, 100]], "LMKDC", 1.0],
        [[[10, 40], [30, 40], [30, 60], [10, 60]], "EDGE", 0.9],
    ]
    rows = _group_ocr_items(fake_result, page_num=2, orig_height=100, orig_width=200, pad=40)
    assert len(rows) == 2
    by_text = {c.text: (r.y_ratio, c.x_ratio) for r in rows for c in r.cells}
    assert abs(by_text["LMKDC"][0] - 0.5) < 1e-6
    assert abs(by_text["LMKDC"][1] - 0.5) < 1e-6
    # Box extending into left border is clamped cleanly to 0.0.
    assert by_text["EDGE"][1] == 0.0


def test_unresolved_isin_is_never_silent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        kap_mod,
        "extract_pdr_rows",
        lambda pdf_bytes, **kwargs: ("rapidocr", 2, _sample_pdr_with_unresolved()),
    )

    pdr_list = [
        {
            "disclosureBasic": {
                "disclosureIndex": 9001,
                "year": 2026,
                "donem": 11,
                "publishDate": "07.12.2026 12:00:00",
                "companyTitle": "ALBARAKA PORTFÖY KATILIM HİSSE SENEDİ FONU",
                "summary": "RBH- 11/2026 PDR",
            }
        }
    ]
    oda_list = [
        {
            "publishDate": "10.12.2026 14:00:00",
            "kapTitle": "ORNEK SAVUNMA A.S.",
            "disclosureClass": "ODA",
            "summary": "Örnek Bildirim",
            "subject": "Sözleşme",
            "relatedStocks": None,
            "stockCodes": "ASELS",
            "disclosureIndex": 9101,
        }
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
        if url.endswith("/tr/Bildirim/9001"):
            return httpx.Response(200, text='<a href="/tr/api/file/download/P1">PDF</a>')
        if url.endswith("/download/P1"):
            return httpx.Response(200, content=b"%PDF-FAKE%%EOF")
        if url.endswith("/tr/bist-sirketler"):
            return httpx.Response(200, text=SAMPLE_DIR_HTML)
        if url.endswith("/members/byCriteria"):
            return httpx.Response(200, json=oda_list)
        return httpx.Response(404)

    paths = WorkspacePaths(tmp_path / "ws")
    paths.ensure_layout(write_default_config=True)
    progress: list[str] = []
    summary = run_sync(
        paths,
        since=date(2026, 11, 1),
        until=date(2026, 12, 26),
        fund_code="RBH",
        adapter_ids=["tr_kap", "tr_kap_oda"],
        transport=httpx.MockTransport(handler),
        on_progress=progress.append,
    )
    oda_res = summary.results[1]
    assert oda_res.resolved_count == 1
    assert oda_res.target_count == 2
    assert oda_res.unresolved_isins == ["TREZZZZ00099"]
    assert any("TREZZZZ00099" in line and "UYARI" in line for line in progress)

    ro = open_readonly_connection(paths.db_path)
    try:
        st = SyncStateRepository(ro).get_state("tr_kap_oda")
        assert st is not None
        assert st.last_error_code == "unresolved_isin"
        assert st.last_error_message is not None and "TREZZZZ00099" in st.last_error_message
    finally:
        ro.close()


def test_cli_sync_displays_unresolved_warning(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mergen.pipeline import sync_service as sync_mod
    from mergen.pipeline.sync_service import AdapterSyncResult, SyncSummary

    paths = WorkspacePaths(tmp_path / "ws")
    paths.ensure_layout(write_default_config=True)

    fake_summary = SyncSummary(
        run_id="run_fake",
        since=date(2026, 11, 1),
        until=date(2026, 12, 26),
        fund_code="RBH",
        dry_run=False,
        results=[
            AdapterSyncResult(
                adapter_id="tr_kap_oda",
                status="ok",
                fetched=10,
                inserted=10,
                duplicates=0,
                db_total=10,
                last_record_date="2026-12-25",
                resolved_count=32,
                target_count=33,
                unresolved_isins=["TRELIMK00029"],
            )
        ],
    )
    monkeypatch.setattr(sync_mod, "run_sync", lambda *a, **kw: fake_summary)

    runner = CliRunner()
    res = runner.invoke(app, ["sync", "2026/11", "--workspace", str(paths.root)])
    assert res.exit_code == 0
    assert "32/33" in res.stdout
    assert "TRELIMK00029" in res.stdout
    assert "Eksik Eşleşme Uyarısı" in res.stdout
