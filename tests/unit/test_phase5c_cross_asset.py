"""Synthetic unit tests for foreign ISIN, precious metals, legacy PDR, SPK merge, lazy CLI."""

from __future__ import annotations

import subprocess
import sys

from mergen.adapters.tr.kap.ocr import OcrCell, OcrRow
from mergen.adapters.tr.kap.pdr_parser import (
    aggregate_pdr_holdings,
    parse_pdr_rows,
    validate_pdr_holdings,
)
from mergen.analysis import (
    ChainNode,
    compact_chain_nodes,
    compare_benchmark,
    detect_fund_profile,
)
from mergen.analysis.fund_metrics import TimePoint


def _row(page: int, y: float, *cells: tuple[float, str]) -> OcrRow:
    return OcrRow(
        page=page,
        y_ratio=y,
        cells=tuple(OcrCell(x_ratio=x, text=t, score=1.0) for x, t in cells),
    )


def test_foreign_equity_isin_and_two_char_ticker_and_no_double_count() -> None:
    rows = [
        _row(1, 0.20, (0.02, "III-FON"), (0.06, "PORTFÖY"), (0.11, "DEĞERİ"), (0.16, "TABLOSU")),
        _row(1, 0.24, (0.02, "Hisse"), (0.05, "Yabancı")),
        _row(
            1,
            0.28,
            (0.02, "MSFT"),
            (0.04, "US"),
            (0.10, "USD"),
            (0.12, "MICROSOFT"),
            (0.24, "US5949181045"),
            (0.81, "500,000,000.00"),
            (0.88, "60.00"),
            (0.91, "60.00"),
            (0.94, "60.00"),
        ),
        # Wrapped 2-char ticker (`MU`) where ISIN lands on next line
        _row(
            1,
            0.32,
            (0.02, "MU"),
            (0.04, "US"),
            (0.10, "USD"),
            (0.12, "MICRON"),
            (0.81, "300,000,000.00"),
            (0.88, "40.00"),
            (0.91, "40.00"),
            (0.94, "40.00"),
        ),
        _row(1, 0.33, (0.12, "TECH"), (0.24, "US5951121038")),
    ]
    raw_h, gtot = parse_pdr_rows(rows)
    validate_pdr_holdings(raw_h, gtot)
    agg = aggregate_pdr_holdings(raw_h)
    assert len(agg) == 2
    by_isin = {h.isin: h for h in agg}
    assert by_isin["US5949181045"].ticker == "MSFT"
    assert by_isin["US5949181045"].is_equity is True
    assert by_isin["US5951121038"].ticker == "MU"
    assert by_isin["US5951121038"].ftd_pct == 40.0
    assert by_isin["US5951121038"].is_equity is True


def test_modern_precious_metals_and_legacy_rayic_layout() -> None:
    # Modern template with `3 - FON`, `ALTIN.S1`, `SGOLD995`, and `4 - TOPLAM DEĞERİ TABLOSU`.
    modern = [
        _row(
            2,
            0.10,
            (0.02, "3"),
            (0.03, "-"),
            (0.04, "FON"),
            (0.07, "PORTFÖY"),
            (0.11, "DEĞERİ"),
            (0.15, "TABLOSU"),
        ),
        _row(2, 0.14, (0.04, "A.PAY")),
        _row(
            2,
            0.18,
            (0.12, "ALTIN.S1"),
            (0.20, "DARPHANE"),
            (0.81, "100.000,00"),
            (0.87, "100,00"),
            (0.93, "20,00"),
        ),
        _row(2, 0.24, (0.04, "E."), (0.06, "ALTIN"), (0.09, "VE")),
        _row(2, 0.25, (0.04, "KIYMETLİ"), (0.09, "MADENLER")),
        _row(
            2,
            0.29,
            (0.12, "SGOLD995"),
            (0.81, "400.000,00"),
            (0.87, "100,00"),
            (0.93, "80,00"),
        ),
        _row(
            3,
            0.10,
            (0.02, "4"),
            (0.03, "-"),
            (0.04, "TOPLAM"),
            (0.08, "DEĞERİ"),
            (0.12, "TABLOSU"),
        ),
        # Must stop before post-Section-III redemption history!
        _row(
            4,
            0.10,
            (0.10, "11.11.2026"),
            (0.20, "TRD111126T10"),
            (0.30, "Anapara"),
            (0.35, "Ödemesi"),
        ),
    ]
    mh, mgt = parse_pdr_rows(modern)
    validate_pdr_holdings(mh, mgt)
    assert {h.ticker: h.ftd_pct for h in mh} == {"ALTIN.S1": 20.0, "SGOLD995": 80.0}
    assert all(not h.is_equity for h in mh)

    # Legacy template (`Rayiç Değer | Oran (%)` with 6-decimal Turkish comma numbers).
    legacy = [
        _row(
            1,
            0.50,
            (0.02, "3"),
            (0.03, "-"),
            (0.04, "FON"),
            (0.07, "PORTFÖY"),
            (0.11, "DEĞERİ"),
            (0.15, "TABLOSU"),
        ),
        _row(
            1,
            0.54,
            (0.06, "A"),
            (0.08, "HİSSE"),
            (0.29, "İhraçcı"),
            (0.54, "Rayiç"),
            (0.57, "Değer"),
            (0.65, "Oran"),
            (0.68, "(%)"),
        ),
        _row(
            1,
            0.58,
            (0.16, "1"),
            (0.17, "ALTIN.S1"),
            (0.29, "DARPHANE"),
            (0.51, "200.000,00"),
            (0.65, "22,191720"),
        ),
        _row(
            1,
            0.62,
            (0.16, "1"),
            (0.17, "SGOLD995-0,9950"),
            (0.52, "500.000,00"),
            (0.65, "77,808280"),
        ),
        _row(
            2,
            0.10,
            (0.02, "4"),
            (0.03, "-"),
            (0.04, "TOPLAM"),
            (0.08, "DEĞERİ"),
            (0.12, "TABLOSU"),
        ),
    ]
    lh, lgt = parse_pdr_rows(legacy)
    validate_pdr_holdings(lh, lgt)
    assert round(sum(h.ftd_pct for h in lh), 2) == 100.00
    assert {h.ticker for h in lh} == {"ALTIN.S1", "SGOLD995"}


def test_profiles_and_gold_fx_benchmark_eligibility() -> None:
    fx_prof = detect_fund_profile(
        fund_name="ÖRNEK YABANCI HİSSE FONU",
        latest_asset_mix={"yhs": 95.0, "tr": 5.0},
    )
    assert fx_prof.profile_key == "foreign_equity"
    assert fx_prof.benchmark_eligible is False

    gold_prof = detect_fund_profile(
        fund_name="ÖRNEK ALTIN KATILIM FONU",
        latest_asset_mix={"km": 51.0, "kmkks": 24.0, "kmbyf": 6.0},
    )
    assert gold_prof.profile_key == "precious_metals"
    assert gold_prof.is_participation is True

    nav = [
        TimePoint("2026-06-01", 10.0),
        TimePoint("2026-06-02", 10.2),
        TimePoint("2026-06-03", 10.1),
        TimePoint("2026-06-04", 10.4),
    ]
    gold = [
        TimePoint("2026-06-01", 100.0),
        TimePoint("2026-06-02", 101.0),
        TimePoint("2026-06-03", 103.0),
        TimePoint("2026-06-04", 102.0),
    ]
    bm = compare_benchmark(
        profile=gold_prof,
        nav_points=nav,
        index_code="TP.ALTINPIYASA.KAP02",
        price_adjustment="raw",
        index_points=gold,
    )
    assert bm.status == "ok"


def test_compact_chain_nodes_merges_direct_and_pys_same_bulletin() -> None:
    n_pys = ChainNode(
        node_type="spk_matched",
        date="2026-09-17",
        published_at="2026-09-17",
        title="SPK 2026/61 · A.1 Tasfiye Esasları",
        summary="Önsöz",
        ref_id="SPK-01",
        snippet="Yönetim şirketi önsözü...",
        portfolio_context="Doğrudan AAA adı geçmiyor; yönetim şirketi kapsamı.",
        scope_label="Yönetim Şirketi (Alfa Portföy)",
    )
    n_dir = ChainNode(
        node_type="spk_matched",
        date="2026-09-17",
        published_at="2026-09-17",
        title="SPK 2026/61 · A.1 Tasfiye Esasları",
        summary="Liste",
        ref_id="SPK-01",
        snippet="126 ALFA PORTFÖY BİRİNCİ SERBEST FON",
        portfolio_context="Doğrudan AAA fonu bu maddede yer alıyor.",
        scope_label=None,
    )
    merged = compact_chain_nodes((n_pys, n_dir))
    assert len(merged) == 1
    assert merged[0].portfolio_context == "Doğrudan AAA fonu bu maddede yer alıyor."
    assert "126 ALFA PORTFÖY" in (merged[0].snippet or "")


def test_cli_app_import_stays_lazy() -> None:
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys, mergen.cli.app; "
                "bad = [m for m in ('sklearn', 'pdfplumber', 'mcp', 'mergen.mcp_server') "
                "if m in sys.modules]; "
                "assert not bad, f'Eager heavy imports found: {bad}'"
            ),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
