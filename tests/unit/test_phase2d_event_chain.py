"""Synthetic unit tests for Phase 2D smart SPK matching and chronological event chains."""

from __future__ import annotations

from mergen.analysis import (
    ChainNode,
    ChainTarget,
    HoldingPosition,
    PortfolioSnapshot,
    RawEventInput,
    build_event_chains,
    collapse_repeated_disclosures,
    compact_chain_nodes,
    diff_all_snapshots,
    extract_context_snippet,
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


def test_per_event_spk_sources_safe_snippet_context_and_collapse() -> None:
    fund = ChainTarget(
        "f_rbh",
        "RBH",
        "ALBARAKA PORTFÖY KATILIM HİSSE SENEDİ FONU",
        is_fund=True,
    )
    selec = ChainTarget("c_sel", "SELEC", "SELÇUK ECZA DEPOSU TİCARET VE SANAYİ A.Ş.")
    # Two distinct items sharing the SAME SPK PDF URL must keep separate citations & excerpts.
    spk_same_pdf_1 = RawEventInput(
        event_id="spk_1",
        entity_id=None,
        event_type="bulletin_item",
        effective_date="2026-10-27",
        published_at="2026-10-27",
        fetched_at="2026-12-26",
        title="SPK 2026/77 · A.1 Suç Duyuruları",
        summary="Selçuk Ecza",
        source_url="https://spk.example/2026-77.pdf",
        raw_excerpt=(
            "Önceki alakasız madde Aztek Teknoloji AŞ hakkındadır. "
            "a) Selçuk Ecza Deposu Ticaret ve Sanayi AŞ (SELEC) pay piyasasında "
            "gerçekleştirilen işlemlerde suç duyurusu kararı alındı."
        ),
    )
    spk_same_pdf_2 = RawEventInput(
        event_id="spk_2",
        entity_id=None,
        event_type="bulletin_item",
        effective_date="2026-10-27",
        published_at="2026-10-27",
        fetched_at="2026-12-26",
        title="SPK 2026/77 · E.3 Devredilen Fonlar",
        summary="Albaraka Portföy",
        source_url="https://spk.example/2026-77.pdf",
        raw_excerpt="Albaraka Portföy Yönetimi AŞ tarafından başka bir fon devralındı.",
    )
    history = {
        "c_sel": [("2026-06-30", 3.62), ("2026-07-31", None), ("2026-11-30", None)],
    }
    chains, sources = build_event_chains(
        fund_target=fund,
        companies=[selec],
        snapshot_diffs=[],
        latest_holdings={},
        disclosures=[],
        spk_events=[spk_same_pdf_1, spk_same_pdf_2],
        holding_history=history,
    )
    assert len(sources) == 2

    sel_chain = next(c for c in chains if c.ticker == "SELEC")
    sel_node = sel_chain.nodes[0]
    assert sel_node.portfolio_context is not None
    assert "2026-07-31 raporunda çıkmıştı" in sel_node.portfolio_context
    assert "88 gün sonra" in sel_node.portfolio_context
    assert sel_node.snippet is not None and "SELEC" in sel_node.snippet
    assert "Aztek" not in sel_node.snippet

    fund_chain = next(c for c in chains if c.is_fund)
    assert fund_chain.scope_label is not None and "Yönetim Şirketi" in fund_chain.scope_label

    # Safe snippet clipping never breaks words mid-way.
    long_text = (
        "Başlangıç cümlesi biraz uzundur ve detay içerir. "
        + " ".join(["kelime"] * 50)
        + " SELEC pay piyasası kararı alınmıştır. "
        + " ".join(["sonraki"] * 40)
    )
    snip = extract_context_snippet(long_text, selec, max_chars=140)
    assert "SELEC" in snip
    assert snip.startswith("…") and snip.endswith("…")

    # Repeated routine disclosures collapse cleanly.
    repeated = (
        ChainNode("kap_oda", "2026-12-22", "2026-12-22", "MAVI · 22.12.2026 Tarihli Geri Alım", ""),
        ChainNode("kap_oda", "2026-12-23", "2026-12-23", "MAVI · 23.12.2026 Tarihli Geri Alım", ""),
        ChainNode("kap_oda", "2026-12-25", "2026-12-25", "MAVI · 25.12.2026 Tarihli Geri Alım", ""),
    )
    collapsed = collapse_repeated_disclosures(repeated)
    assert len(collapsed) == 1
    assert collapsed[0].title == "3x Geri Alım (2026-12-22 → 2026-12-25)"


def test_pre_first_snapshot_sentence_abbrs_table_and_bulletin_grouping() -> None:
    fund = ChainTarget("f_tst", "TST", "ÖRNEK KATILIM FONU", is_fund=True)
    bimas = ChainTarget("c_bim", "BIMAS", "BİM BİRLEŞİK MAĞAZALAR A.Ş.")

    # Event before earliest PDR snapshot must NOT claim the fund "added" the stock.
    early_spk = RawEventInput(
        event_id="s_early",
        entity_id=None,
        event_type="bulletin_item",
        effective_date="2026-05-07",
        published_at="2026-05-07",
        fetched_at="2026-12-26",
        title="SPK 2026/29 · A.2 Halka Açık Ortaklıkların Pay İhraçları",
        summary="BİM",
        source_url="https://spk.example/29",
        raw_excerpt=(
            "2. Halka Açık Ortaklıkların Pay İhraçları Mevcut Sermaye Satış Türü "
            "Önceki Satır 123.456 BİM Birleşik Mağazalar A.Ş. 600.000.000 1.200.000.000"
        ),
    )
    chains, _ = build_event_chains(
        fund_target=fund,
        companies=[bimas],
        snapshot_diffs=[],
        latest_holdings={"c_bim": 8.31},
        disclosures=[],
        spk_events=[early_spk],
        holding_history={"c_bim": [("2026-05-31", 8.31)]},
    )
    b_node = next(c for c in chains if c.ticker == "BIMAS").nodes[0]
    assert b_node.portfolio_context is not None
    assert "İlk rapor (2026-05-31) öncesi durum bilinmiyor" in b_node.portfolio_context
    assert "ekledi" not in b_node.portfolio_context
    # Table-row snippet starts at company name without dragging previous row garbage in.
    assert b_node.snippet is not None
    assert b_node.snippet.startswith("BİM Birleşik")
    assert "123.456" not in b_node.snippet
    assert "[PDF tablosu" in b_node.snippet

    # Real Turkish sentence boundaries must not split on `II-22.1`, `A.Ş.`, or `500.000.000`.
    mavi = ChainTarget("c_mavi", "MAVI", "MAVİ GİYİM SANAYİ VE TİCARET A.Ş.")
    prose = (
        "2. Mavi Giyim Sanayi ve Ticaret A.Ş. tarafından 500.000.000 TL tutarındaki "
        "işlem için Kurulumuzun II-22.1 sayılı Tebliği kapsamında izin verilmiştir. "
        "Sonraki başka bir cümle."
    )
    snip = extract_context_snippet(prose, mavi, max_chars=220)
    assert "II-22.1" in snip and "izin verilmiştir." in snip
    assert "A.Ş." in snip

    # Same-bulletin multi-item SPK nodes collapse into one line with all refs preserved.
    g_nodes = (
        ChainNode(
            "spk_matched", "2026-09-16", "2026-09-16",
            "SPK 2026/59 · B.1 Suç Duyuruları", "", ref_id="SPK-01",
            snippet="kısa", portfolio_context="çıkış", is_sanction=True,
        ),
        ChainNode(
            "spk_matched", "2026-09-16", "2026-09-16",
            "SPK 2026/59 · B.2 Tedbirler", "", ref_id="SPK-02",
            snippet="daha uzun ve tam cümle.", portfolio_context="çıkış", is_sanction=True,
        ),
    )
    compacted = compact_chain_nodes(g_nodes)
    assert len(compacted) == 1
    assert compacted[0].ref_ids == ("SPK-01", "SPK-02")
    assert "B.1 Suç Duyuruları" in compacted[0].title and "B.2 Tedbirler" in compacted[0].title
    assert compacted[0].snippet == "daha uzun ve tam cümle."

