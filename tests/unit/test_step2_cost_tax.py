"""Unit tests for Step 2: KAP fees/benchmark, EVDS3 monthly CPI, real return & stopaj ref."""

from __future__ import annotations

from mergen.adapters.tr.evds.adapter import _parse_evds_date
from mergen.adapters.tr.kap.adapter import extract_kap_fund_meta
from mergen.analysis.cost_tax import (
    compute_cpi_period_return,
    compute_real_return_pct,
    resolve_stopaj_reference,
)
from mergen.analysis.fund_metrics import TimePoint


def test_parse_evds_date_daily_and_monthly() -> None:
    assert _parse_evds_date("29-12-2026") == "2026-12-29"
    assert _parse_evds_date("2026-1") == "2026-01-31"
    assert _parse_evds_date("2026-2") == "2026-02-28"
    assert _parse_evds_date("2026-11") == "2026-11-30"


def test_extract_kap_fund_meta_parses_fees_and_benchmarks() -> None:
    sample_html = r"""
    {\"uygulananYonetimUcretiOraniGunlukYuzde\":\"0,00411\",
     \"uygulananYonetimUcretiOranYillikYuzde\":\"1,5\",
     \"ictuzukteYerAlanYonetimUcretiOraniGunlukYuzde\":\"0,005\",
     \"ictuzukteYerAlanYonetimUcretiOraniYillikYuzde\":\"1,95\",
     \"karsilastirmaOlcutu\":\"BIST 30 Getiri Endeksi\",\"karsilastirmaOlcutununOrani\":\"95\",
     \"karsilastirmaOlcutu\":\"BIST-KYD Repo (Brüt) Endeksi?dir.\",
     \"karsilastirmaOlcutununOrani\":\"5\"}
    """
    meta = extract_kap_fund_meta(sample_html)
    assert meta["mgmt_fee_annual_pct"] == 1.5
    assert meta["mgmt_fee_daily_pct"] == 0.00411
    assert meta["official_benchmark"] == (
        "%95 BIST 30 Getiri Endeksi + %5 BIST-KYD Repo (Brüt) Endeksi'dir"
    )


def test_fisher_real_return_and_cpi_period() -> None:
    pts = [
        TimePoint("2026-05-31", 100.0),
        TimePoint("2026-08-31", 105.0),
        TimePoint("2026-11-30", 110.0),
    ]
    d0, d1, cpi_pct = compute_cpi_period_return(
        pts, start_date="2026-06-01", end_date="2026-12-29"
    )
    assert d0 == "2026-05-31"
    assert d1 == "2026-11-30"
    assert cpi_pct is not None and round(cpi_pct, 2) == 10.0
    real = compute_real_return_pct(21.0, cpi_pct)
    assert real is not None and round(real, 2) == 10.0


def test_stopaj_reference_categories() -> None:
    rbh = resolve_stopaj_reference(
        fund_name="ÖRNEK KATILIM HİSSE SENEDİ FONU (HİSSE SENEDİ YOĞUN FON)",
        profile_key="participation_equity",
        is_tefas_traded=True,
    )
    assert rbh.rate_pct == 0.0

    free_non_tefas = resolve_stopaj_reference(
        fund_name="ÖRNEK HİSSE SENEDİ SERBEST FON (HİSSE SENEDİ YOĞUN FON)",
        profile_key="equity",
        is_tefas_traded=False,
    )
    assert free_non_tefas.rate_pct == 17.5
    assert "11107" in free_non_tefas.decree_ref

    enr = resolve_stopaj_reference(
        fund_name="ÖRNEK PARA PİYASASI (TL) FONU",
        profile_key="money_market",
    )
    assert enr.rate_pct == 17.5

    tca = resolve_stopaj_reference(
        fund_name="ÖRNEK ALTIN KATILIM FONU",
        profile_key="precious_metals",
    )
    assert tca.rate_pct == 17.5
    assert "10041" in tca.decree_ref


def test_entity_upsert_never_clobbers_official_name_with_bare_code(tmp_path: object) -> None:
    from pathlib import Path

    from mergen.domain.models import Entity
    from mergen.storage import EntityRepository, init_database, open_write_connection

    assert isinstance(tmp_path, Path)
    db_path = tmp_path / "ws.db"
    init_database(db_path)
    conn = open_write_connection(db_path)
    try:
        repo = EntityRepository(conn)
        rich = Entity.create(
            entity_type="fund",
            canonical_name="ÖRNEK KATILIM HİSSE SENEDİ FONU",
            primary_code="AAA",
            created_at="2026-12-30T00:00:00+00:00",
        )
        bare = Entity.create(
            entity_type="fund",
            canonical_name="AAA",
            primary_code="AAA",
            created_at="2026-12-30T00:00:00+00:00",
        )
        repo.upsert(rich)
        repo.upsert(bare)
        found = repo.find_by_code("AAA")
        assert found is not None
        assert found.canonical_name == "ÖRNEK KATILIM HİSSE SENEDİ FONU"
    finally:
        conn.close()
