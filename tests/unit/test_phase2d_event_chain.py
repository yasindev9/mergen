"""Synthetic unit tests for Phase 2D smart SPK matching and chronological event chains."""

from __future__ import annotations

from mergen.analysis import (
    ChainTarget,
    HoldingPosition,
    PortfolioSnapshot,
    RawEventInput,
    build_event_chains,
    diff_all_snapshots,
    match_spk_event_to_target,
)


def test_spk_false_positives_rejected() -> None:
    hrket = ChainTarget("e_hrket", "HRKET", "HAREKET PROJE TAŞIMACILIĞI VE YÜK MÜHENDİSLİĞİ A.Ş.")
    alkim = ChainTarget("e_alkim", "ALKIM", "ALKİM ALKALİ KİMYA A.Ş.")
    krdmd = ChainTarget("e_krdmd", "KRDMD", "KARDEMİR KARABÜK DEMİR ÇELİK SANAYİ VE TİCARET A.Ş.")
    mavi = ChainTarget("e_mavi", "MAVI", "MAVİ GİYİM SANAYİ VE TİCARET A.Ş.")

    # Ordinary word "hareketleri" must never link to HRKET.
    assert (
        match_spk_event_to_target(
            event_text="Pay piyasasında olağan dışı fiyat hareketleri nedeniyle tedbir alındı.",
            target=hrket,
        )
        is None
    )
    # "Alkima" must never link to ALKIM.
    assert (
        match_spk_event_to_target(
            event_text="Alkima Enerji A.Ş. hakkında borçlanma aracı ihraç onayı verildi.",
            target=alkim,
        )
        is None
    )
    # "Kardemir Çelik (KARCL)" must NOT auto-link as `matched` to KRDMD.
    k_res = match_spk_event_to_target(
        event_text="Kardemir Çelik Sanayi AŞ (KARCL) pay ihracı başvurusu.",
        target=krdmd,
    )
    assert k_res is None or k_res.status == "review_candidate"
    # Adjective "mavi" must never link to MAVI.
    assert (
        match_spk_event_to_target(
            event_text="Mavi bayraklı tesis projeleri kapsamında açıklama.",
            target=mavi,
        )
        is None
    )


def test_spk_real_matches_accepted() -> None:
    enjsa = ChainTarget("e_enjsa", "ENJSA", "ENERJİSA ENERJİ A.Ş.")
    krdmd = ChainTarget("e_krdmd", "KRDMD", "KARDEMİR KARABÜK DEMİR ÇELİK SANAYİ VE TİCARET A.Ş.")
    rbh = ChainTarget(
        "e_rbh",
        "RBH",
        "ALBARAKA PORTFÖY KATILIM HİSSE SENEDİ FONU",
        is_fund=True,
    )

    m1 = match_spk_event_to_target(
        event_text="Enerjisa Enerji AŞ tahvil/finansman bonosu ihraç tavanı onaylandı.",
        target=enjsa,
    )
    assert m1 is not None and m1.status == "matched"

    m2 = match_spk_event_to_target(
        event_text="Kardemir Karabük Demir Çelik (KRDMD) hakkında idari para cezası.",
        target=krdmd,
    )
    assert m2 is not None and m2.status == "matched" and m2.method == "exact_ticker"

    m3 = match_spk_event_to_target(
        event_text="Albaraka Portföy Yönetimi AŞ yeni fon kuruluş izni.",
        target=rbh,
    )
    assert m3 is not None and m3.status == "matched"


def test_build_event_chains_orders_chronologically_and_respects_as_of() -> None:
    fund = ChainTarget("f_tst", "TST", "ÖRNEK KATILIM FONU", is_fund=True)
    comp = ChainTarget("c_aaa", "AAA", "ÖRNEK ENERJİ A.Ş.", isin="TRAAA0000001")

    s1 = PortfolioSnapshot("2026-06-30", "2026-07-05", {})
    s2 = PortfolioSnapshot(
        "2026-07-31",
        "2026-08-05",
        {"c_aaa": HoldingPosition("c_aaa", "AAA", "ÖRNEK ENERJİ A.Ş.", "TRAAA0000001", 5.2)},
    )
    _, steps = diff_all_snapshots([s1, s2])

    oda = RawEventInput(
        event_id="ev1",
        entity_id="c_aaa",
        event_type="disclosure",
        effective_date="2026-07-14",
        published_at="2026-07-14",
        fetched_at="2026-12-26",
        title="AAA · Yeni İş İlişkisi",
        summary="[Yeni İş İlişkisi] Sözleşme imzalandı",
        source_url="https://kap.example/1",
        raw_excerpt="Sözleşme imzalandı",
    )
    spk = RawEventInput(
        event_id="ev2",
        entity_id=None,
        event_type="bulletin_item",
        effective_date="2026-07-23",
        published_at="2026-07-23",
        fetched_at="2026-12-26",
        title="SPK 2026/40 · Borçlanma",
        summary="Örnek Enerji AŞ ihraç onayı",
        source_url="https://spk.example/40",
        raw_excerpt="Örnek Enerji AŞ ihraç onayı",
    )
    future_oda = RawEventInput(
        event_id="ev3",
        entity_id="c_aaa",
        event_type="disclosure",
        effective_date="2026-09-01",
        published_at="2026-09-01",
        fetched_at="2026-12-26",
        title="AAA · Gelecek Bildirim",
        summary="as_of sonrası gizli kalmalı",
        source_url="https://kap.example/future",
        raw_excerpt="gelecek",
    )

    chains, sources = build_event_chains(
        fund_target=fund,
        companies=[comp],
        snapshot_diffs=steps,
        latest_holdings={"c_aaa": 5.2},
        disclosures=[oda, future_oda],
        spk_events=[spk],
        as_of="2026-08-10",
    )
    comp_chain = next(c for c in chains if c.entity_id == "c_aaa")
    assert [n.node_type for n in comp_chain.nodes] == [
        "kap_oda",
        "spk_matched",
        "pdr_entered",
    ]
    assert comp_chain.disclosure_count == 1
    assert comp_chain.spk_matched_count == 1
    assert comp_chain.pdr_changes_count == 1
    assert "KAP-001" in sources and "SPK-001" in sources
    assert all("future" not in s.source_url for s in sources.values())
