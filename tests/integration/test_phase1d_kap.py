"""Offline integration tests for Phase 1D (`tr_kap` PDR wrapper, OCR parser, snapshots)."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import httpx
import pytest

from mergen.adapters.tr.kap import adapter as kap_mod
from mergen.adapters.tr.kap.ocr import OcrCell, OcrRow, strip_java_pdf_wrapper
from mergen.adapters.tr.kap.pdr_parser import parse_pdr_rows, validate_pdr_holdings
from mergen.config import WorkspacePaths
from mergen.domain import RecordValidationError
from mergen.pipeline import run_parse, run_sync
from mergen.storage import (
    EdgeRepository,
    EntityRepository,
    ObservationRepository,
    open_readonly_connection,
)


def _row(page: int, y: float, *items: tuple[float, str]) -> OcrRow:
    return OcrRow(
        page=page,
        y_ratio=y,
        cells=tuple(OcrCell(x_ratio=x, text=t, score=0.99) for x, t in items),
    )


def _oct_rows() -> list[OcrRow]:
    return [
        _row(2, 0.05, (0.02, "III-FONPORTFOYDEGERITABLOSU")),
        _row(2, 0.10, (0.02, "A.Pay")),
        _row(
            2,
            0.15,
            (0.03, "ALBRKALBARAKATURK"),
            (0.195, "TREALBK00011"),
            (0.83, "50,000,000.00"),
            (0.895, "55.56"),
            (0.935, "50.00"),
            (0.962, "50.00"),
        ),
        _row(
            2,
            0.20,
            (0.03, "ASELS ASELSAN ELEKTRONIK"),
            (0.195, "TRAASELS91H2"),
            (0.83, "40,000,000.00"),
            (0.895, "44.44"),
            (0.935, "40.00"),
            (0.962, "40.00"),
        ),
        _row(2, 0.25, (0.03, "A.Grup Toplam"), (0.962, "90.00")),
        _row(2, 0.28, (0.02, "C.Kira Sertifikalari")),
        _row(
            2,
            0.295,
            (0.03, "KRS BEREKET VARLIK"),
            (0.156, "08/01/27TRDBRKT12718"),
            (0.83, "1,000,000.00"),
            (0.962, "3.73"),
        ),
        _row(2, 0.30, (0.02, "GY")),
        _row(
            2,
            0.35,
            (0.03, "EKGYO EMLAK KONUT GYO"),
            (0.195, "TREEGYO00017"),
            (0.83, "10,000,000.00"),
            (0.895, "100.00"),
            (0.935, "10.00"),
            (0.962, "10.00"),
        ),
        _row(2, 0.45, (0.02, "IV-FON TOPLAM DEGER TABLOSU")),
    ]


def _nov_rows() -> list[OcrRow]:
    # ALBRK stays, EKGYO stays, ASELS exits -> ASELS edge must get valid_to = 2026-11-29!
    return [
        _row(2, 0.05, (0.02, "III-FONPORTFOYDEGERITABLOSU")),
        _row(2, 0.10, (0.02, "A.Pay")),
        _row(
            2,
            0.15,
            (0.03, "ALBRK"),
            (0.06, "ALBARAKA TURK"),
            (0.195, "TREALBK00011"),
            (0.83, "60,000,000.00"),
            (0.895, "60.00"),
            (0.935, "60.00"),
            (0.962, "60.00"),
        ),
        _row(
            2,
            0.20,
            (0.03, "BIMAS BIM BIRLESIK"),
            (0.195, "TREBIMM00018"),
            (0.83, "30,000,000.00"),
            (0.895, "30.00"),
            (0.935, "30.00"),
            (0.962, "30.00"),
        ),
        _row(2, 0.25, (0.03, "A.Grup Toplam"), (0.962, "90.00")),
        _row(2, 0.28, (0.02, "C.Kira Sertifikalari")),
        _row(
            2,
            0.295,
            (0.03, "KRS BEREKET VARLIK"),
            (0.156, "08/01/27TRDBRKT12718"),
            (0.83, "1,000,000.00"),
            (0.962, "3.73"),
        ),
        _row(2, 0.30, (0.02, "GY")),
        _row(
            2,
            0.35,
            (0.03, "EKGYO EMLAK KONUT GYO"),
            (0.195, "TREEGYO00017"),
            (0.83, "10,000,000.00"),
            (0.895, "100.00"),
            (0.935, "10.00"),
            (0.962, "10.00"),
        ),
        _row(2, 0.45, (0.02, "IV-FON TOPLAM DEGER TABLOSU")),
    ]


def test_strip_java_wrapper_and_math_validation() -> None:
    wrapped = b"\xac\xed\x00\x05" + b"X" * 23 + b"%PDF-1.7\nhello\n%%EOF\ntrailing"
    clean = strip_java_pdf_wrapper(wrapped)
    assert clean.startswith(b"%PDF-1.7")
    assert clean.endswith(b"%%EOF")

    with pytest.raises(RecordValidationError):
        strip_java_pdf_wrapper(b"not a pdf")

    holdings, totals = parse_pdr_rows(_oct_rows())
    assert len(holdings) == 4
    by_isin = {h.isin: h for h in holdings}
    assert by_isin["TREALBK00011"].ticker == "ALBRK"
    assert by_isin["TRDBRKT12718"].ftd_pct == 3.73
    assert by_isin["TREEGYO00017"].is_equity is True
    assert totals["A_PAY_FTD"] == 90.0
    validate_pdr_holdings(holdings, totals)

    # Deliberately broken subtotal must be rejected
    with pytest.raises(RecordValidationError):
        validate_pdr_holdings(holdings, {"A_PAY_FTD": 40.0})


def test_kap_pdr_sync_parse_and_snapshot_edge_closing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_docs = {
        b"%PDF-OCT%%EOF": ("rapidocr", 2, _oct_rows()),
        b"%PDF-NOV%%EOF": ("rapidocr", 2, _nov_rows()),
    }

    monkeypatch.setattr(
        kap_mod,
        "extract_pdr_rows",
        lambda pdf_bytes, **kwargs: fake_docs[pdf_bytes],
    )

    list_payload = [
        {
            "disclosureBasic": {
                "disclosureIndex": 2002,
                "year": 2026,
                "donem": 11,
                "publishDate": "07.12.2026 12:00:00",
                "companyTitle": "ALBARAKA PORTFÖY KATILIM HİSSE SENEDİ FONU",
                "summary": "RBH- 01-30.11.2026 AYLIK PDR",
            }
        },
        {
            "disclosureBasic": {
                "disclosureIndex": 2001,
                "year": 2026,
                "donem": 10,
                "publishDate": "09.11.2026 18:00:00",
                "companyTitle": "ALBARAKA PORTFÖY KATILIM HİSSE SENEDİ FONU",
                "summary": "RBH- 01-31.10.2026 AYLIK PDR",
            }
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
            return httpx.Response(200, json=list_payload)
        if url.endswith("/tr/Bildirim/2001"):
            return httpx.Response(200, text='<a href="/tr/api/file/download/OCT123">PDF</a>')
        if url.endswith("/tr/Bildirim/2002"):
            return httpx.Response(200, text='<a href="/tr/api/file/download/NOV456">PDF</a>')
        if url.endswith("/download/OCT123"):
            return httpx.Response(200, content=b"\xac\xed\x00\x05" + b"0" * 23 + b"%PDF-OCT%%EOF")
        if url.endswith("/download/NOV456"):
            return httpx.Response(200, content=b"\xac\xed\x00\x05" + b"0" * 23 + b"%PDF-NOV%%EOF")
        return httpx.Response(404)

    paths = WorkspacePaths(tmp_path / "ws")
    paths.ensure_layout(write_default_config=True)
    transport = httpx.MockTransport(handler)

    sync_res = run_sync(
        paths,
        since=date(2026, 6, 1),
        until=date(2026, 12, 26),
        fund_code="RBH",
        adapter_ids=["tr_kap"],
        transport=transport,
    )
    assert sync_res.overall_status == "ok"
    assert sync_res.results[0].inserted == 2

    parse_res = run_parse(paths, adapter_ids=["tr_kap"])
    assert parse_res.parsed == 2
    assert parse_res.rejected == 0

    ro = open_readonly_connection(paths.db_path)
    try:
        ent_repo = EntityRepository(ro)
        edg_repo = EdgeRepository(ro)
        obs_repo = ObservationRepository(ro)

        fund = ent_repo.find_by_code("RBH")
        asels = ent_repo.find_by_code("ASELS")
        bimas = ent_repo.find_by_code("BIMAS")
        ekgyo = ent_repo.find_by_code("EKGYO")
        assert fund is not None and asels is not None and bimas is not None and ekgyo is not None

        asels_edges = [
            e for e in edg_repo.list_from_entity(fund.id, relation_type="HOLDS")
            if e.dst_entity_id == asels.id
        ]
        assert len(asels_edges) == 1
        assert asels_edges[0].valid_to == "2026-11-29"

        bimas_edges = [
            e for e in edg_repo.list_from_entity(fund.id, relation_type="HOLDS")
            if e.dst_entity_id == bimas.id
        ]
        assert len(bimas_edges) == 1
        assert bimas_edges[0].valid_to is None
        weights = obs_repo.list_series("edge", bimas_edges[0].id, "portfolio_weight_pct")
        assert len(weights) == 1 and weights[0].value_num == 30.0
    finally:
        ro.close()
