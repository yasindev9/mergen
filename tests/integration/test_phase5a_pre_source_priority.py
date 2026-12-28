"""Integration tests for Phase 5A-pre: manual_review > digital/pdfplumber > rapidocr."""

from __future__ import annotations

import json
from pathlib import Path

from mergen.config import resolve_workspace_path
from mergen.domain.models import RawRecord
from mergen.pipeline import add_manual_alias, run_parse
from mergen.storage import (
    EntityRepository,
    RawRecordRepository,
    init_database,
    open_readonly_connection,
    open_write_connection,
)

_NOW = "2026-12-28T09:00:00+00:00"
_ISIN = "TREEBEB00019"


def _make_pdr_raw(
    *,
    fund_code: str,
    effective_date: str,
    published_at: str,
    method: str,
    ticker: str,
    issuer_name: str,
) -> RawRecord:
    rows = [
        {
            "page": 1,
            "y_ratio": 0.10,
            "cells": [{"t": "III-FON PORTFÖY DEĞERİ", "x": 0.05}],
        },
        {"page": 1, "y_ratio": 0.15, "cells": [{"t": "A.PAY", "x": 0.05}]},
        {
            "page": 1,
            "y_ratio": 0.25,
            "cells": [
                {"t": ticker, "x": 0.05},
                {"t": issuer_name, "x": 0.12},
                {"t": _ISIN, "x": 0.35},
                {"t": "1,000,000.00", "x": 0.80},
                {"t": "100.00", "x": 0.89},
                {"t": "100.00", "x": 0.92},
                {"t": "4.50", "x": 0.96},
            ],
        },
        {"page": 1, "y_ratio": 0.40, "cells": [{"t": "IV-FON TOPLAM DEĞER", "x": 0.05}]},
    ]
    payload = json.dumps(
        {
            "fund_code": fund_code,
            "company_title": f"{fund_code} FONU",
            "disclosure_index": 12345,
            "summary": f"{fund_code} PDR",
            "effective_date": effective_date,
            "published_at": published_at,
            "detail_url": f"https://example.test/{fund_code}",
            "pdf_url": f"https://example.test/{fund_code}.pdf",
            "pdf_sha256": f"sha_{fund_code}_{effective_date}",
            "extraction_method": method,
            "page_count": 1,
            "rows": rows,
        },
        ensure_ascii=False,
    )
    return RawRecord.create(
        adapter_id="tr_kap",
        slot="fund_data",
        source_record_id=f"pdr:{fund_code}:{effective_date}",
        source_url=f"https://example.test/{fund_code}",
        payload_format="pdf_text",
        payload=payload,
        effective_date=effective_date,
        published_at=published_at,
        fetched_at=_NOW,
    )


def _insert_raws(db_path: Path, raws: list[RawRecord]) -> None:
    conn = open_write_connection(db_path)
    try:
        repo = RawRecordRepository(conn)
        for rr in raws:
            repo.upsert(rr)
        conn.commit()
    finally:
        conn.close()


def test_digital_pdr_beats_newer_ocr_and_manual_beats_both(tmp_path: Path) -> None:
    paths = resolve_workspace_path(tmp_path / "ws_prio")
    paths.ensure_layout(write_default_config=True)
    init_database(paths.db_path)

    # 1) Digital PDF parsed FIRST (older date).
    dig = _make_pdr_raw(
        fund_code="DIG",
        effective_date="2026-06-30",
        published_at="2026-07-05T10:00:00+00:00",
        method="pdfplumber",
        ticker="EBEBK",
        issuer_name="EBEBEK MAĞAZACILIK A.Ş.",
    )
    # 2) OCR PDF parsed SECOND (newer date) with noisy ticker/name.
    ocr_later = _make_pdr_raw(
        fund_code="OCR",
        effective_date="2026-11-30",
        published_at="2026-12-05T10:00:00+00:00",
        method="rapidocr",
        ticker="EBEB0",
        issuer_name="A.S.",
    )
    _insert_raws(paths.db_path, [dig, ocr_later])

    summary = run_parse(paths, adapter_ids=["tr_kap"])
    assert summary.parsed == 2
    assert summary.rejected == 0

    ro = open_readonly_connection(paths.db_path)
    try:
        ent = EntityRepository(ro).find_by_code("EBEBK")
        assert ent is not None
        assert ent.canonical_name == "EBEBEK MAĞAZACILIK A.Ş."
        # Noisy OCR ticker remains searchable as an alias.
        alias_row = ro.execute(
            "SELECT 1 FROM entity_aliases "
            "WHERE canonical_entity_id = ? AND alias_text = 'EBEB0' AND is_active = 1",
            (ent.id,),
        ).fetchone()
        assert alias_row is not None
        # FTS still matches clean digital name.
        assert [h.id for h in EntityRepository(ro).search_fts("EBEBEK")] == [ent.id]
    finally:
        ro.close()

    # 3) Manual review correction survives a full --reparse with both digital and OCR raws.
    add_manual_alias(paths, _ISIN, "EBBCK", canonical_name="EBEBEK MANUEL UNVAN A.Ş.")
    resum = run_parse(paths, adapter_ids=["tr_kap"], reparse=True)
    assert resum.parsed == 2

    ro = open_readonly_connection(paths.db_path)
    try:
        ent = EntityRepository(ro).find_by_code("EBBCK")
        assert ent is not None
        assert ent.canonical_name == "EBEBEK MANUEL UNVAN A.Ş."
    finally:
        ro.close()


def test_ocr_first_gets_upgraded_by_later_digital_and_locked_against_third_ocr(
    tmp_path: Path,
) -> None:
    paths = resolve_workspace_path(tmp_path / "ws_upgrade")
    paths.ensure_layout(write_default_config=True)
    init_database(paths.db_path)

    ocr_1 = _make_pdr_raw(
        fund_code="OC1",
        effective_date="2026-05-31",
        published_at="2026-06-05T10:00:00+00:00",
        method="rapidocr",
        ticker="EBEB0",
        issuer_name="A.S.",
    )
    dig = _make_pdr_raw(
        fund_code="DIG",
        effective_date="2026-06-30",
        published_at="2026-07-05T10:00:00+00:00",
        method="pdfplumber",
        ticker="EBEBK",
        issuer_name="EBEBEK MAĞAZACILIK A.Ş.",
    )
    ocr_2 = _make_pdr_raw(
        fund_code="OC2",
        effective_date="2026-11-30",
        published_at="2026-12-05T10:00:00+00:00",
        method="rapidocr",
        ticker="EBEB0",
        issuer_name="VE TIC.A.S.",
    )
    _insert_raws(paths.db_path, [ocr_1, dig, ocr_2])

    summary = run_parse(paths, adapter_ids=["tr_kap"])
    assert summary.parsed == 3
    assert summary.rejected == 0

    ro = open_readonly_connection(paths.db_path)
    try:
        ent = EntityRepository(ro).find_by_code("EBEBK")
        assert ent is not None
        assert ent.canonical_name == "EBEBEK MAĞAZACILIK A.Ş."
        # FTS upgraded from OCR noise to digital name.
        assert [h.id for h in EntityRepository(ro).search_fts("EBEBEK")] == [ent.id]
    finally:
        ro.close()
