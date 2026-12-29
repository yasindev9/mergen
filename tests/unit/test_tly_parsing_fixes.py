"""Unit tests for leveraged TEFAS repo allocation & tall/repo-collateral PDR rows."""

from __future__ import annotations

import json

from mergen.adapters.registry import load_manifest
from mergen.adapters.tr.kap.ocr import OcrCell, OcrRow
from mergen.adapters.tr.kap.pdr_parser import parse_pdr_rows
from mergen.adapters.tr.tefas.adapter import TefasAdapter
from mergen.domain.models import RawRecord


def test_tefas_accepts_negative_repo_allocation_when_net_sum_is_100() -> None:
    adapter = TefasAdapter(load_manifest(TefasAdapter.manifest_path()))
    raw = RawRecord.create(
        adapter_id="tr_tefas",
        slot="fund_data",
        source_record_id="alloc:TST:2026-09-16",
        source_url="https://example.test/tefas",
        payload_format="json",
        payload=json.dumps(
            {
                "kind": "alloc",
                "data": {
                    "fonKodu": "TST",
                    "fonUnvan": "ÖRNEK SERBEST FON",
                    "tarih": "2026-09-16",
                    "hs": 107.61,
                    "r": -7.61,
                },
            }
        ),
        effective_date="2026-09-16",
        published_at="2026-09-16",
        fetched_at="2026-12-29T20:00:00+00:00",
    )
    batch = adapter.parse_raw(raw)
    vals = {o.metric_name: o.value_num for o in batch.observations}
    assert vals == {"alloc_hs": 107.61, "alloc_r": -7.61}


def _c(x: float, text: str) -> OcrCell:
    return OcrCell(x_ratio=x, text=text, score=1.0)


def test_pdr_parser_matches_repo_suffix_and_tall_wrapped_issuer_rows() -> None:
    rows = [
        OcrRow(1, 0.05, (_c(0.05, "III-FON PORTFÖY DEĞERİ"),)),
        OcrRow(1, 0.08, (_c(0.05, "A.PAY"),)),
        # Tall wrapped name (7 lines apart from numeric anchor!)
        OcrRow(
            1,
            0.10,
            (
                _c(0.02, "ORNA"),
                _c(0.13, "UZUN"),
                _c(0.94, "1.25"),
            ),
        ),
        OcrRow(1, 0.11, (_c(0.13, "A"),)),
        OcrRow(1, 0.12, (_c(0.13, "B"),)),
        OcrRow(1, 0.13, (_c(0.13, "C"),)),
        OcrRow(1, 0.14, (_c(0.13, "D"),)),
        OcrRow(1, 0.15, (_c(0.13, "E"),)),
        OcrRow(1, 0.16, (_c(0.13, "F"),)),
        OcrRow(1, 0.17, (_c(0.13, "G"), _c(0.24, "TREORNA00011"))),
        # Repo collateral line `<ISIN>_Rep.` directly above wrapped `<ISIN>` line
        OcrRow(
            1,
            0.30,
            (
                _c(0.02, "TRFTRYBE2614_Rep."),
                _c(0.13, "ÖRNEK BANKA"),
                _c(0.94, "1.91"),
            ),
        ),
        OcrRow(
            1,
            0.31,
            (
                _c(0.02, "Tem."),
                _c(0.13, "BANKASI"),
                _c(0.24, "TRFTRYBE2614"),
            ),
        ),
        OcrRow(1, 0.50, (_c(0.05, "IV-FON TOPLAM DEĞER"),)),
    ]
    holdings, _ = parse_pdr_rows(rows)
    assert len(holdings) == 2  # No double-counting of TRFTRYBE2614_Rep.!
    by_isin = {h.isin: h.ftd_pct for h in holdings}
    assert by_isin["TREORNA00011"] == 1.25
    assert by_isin["TRFTRYBE2614"] == 1.91
