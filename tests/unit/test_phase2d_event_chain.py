"""Synthetic unit tests for Phase 2D smart SPK matching and chronological event chains."""

from __future__ import annotations

from mergen.adapters.tr.spk.tables import (
    _normalize_headers_and_rows,
    classify_table_schema,
    format_spk_table_row,
)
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


def test_spk_table_normalization_math_guard_and_precedence() -> None:
    # 1) Multi-row spanning header (`Bedelsiz Sermaye Artırımı` -> İç Kaynak / Kâr Payı)
    #    plus disjoint pdfplumber border jitter (row 1 puts value in col 4, row 2 in col 5).
    raw_eq = [
        [
            "Ortaklık",
            "Mevcut\nSermaye",
            "Yeni\nSermaye",
            "Bedelli\nSermaye\nArtırımı",
            "",
            "Bedelsiz Sermaye Artırımı",
            None,
            None,
            "Satış Türü",
        ],
        [None, None, None, None, "", "İç", "", "Kâr", None],
        [None, None, None, None, None, "Kaynaklardan", None, "Payından", None],
        [
            "Örnek Mağaza AŞ",
            "600.000.000",
            "1.200.000.000",
            "-",
            "-",
            "600.000.000",
            "-",
            None,
            "-",
        ],
        [
            "Kurgusal Sanayi AŞ",
            "100.000.000",
            "150.000.000",
            "20.000.000",
            "-",
            None,
            "-",
            "30.000.000",
            "Tahsisli",
        ],
    ]
    # Note: row 4 puts `-` in col 4 and row 3 puts `600M` in col 5 -> disjoint merge!
    eq_norm = _normalize_headers_and_rows(raw_eq)
    assert eq_norm is not None
    eq_headers, eq_rows = eq_norm
    assert classify_table_schema(eq_headers) == "equity_issuance"
    _, h1, s1, exc1 = format_spk_table_row(eq_headers, eq_rows[0])
    assert "Örnek Mağaza" in h1
    assert "Sermaye: 600M TL → 1,2 Mr TL" in s1
    assert "Bedelsiz (İç Kaynak): +600M TL" in s1
    assert "600.000.000" in exc1

    _, _, s2, _ = format_spk_table_row(eq_headers, eq_rows[1])
    assert "Sermaye: 100M TL → 150M TL" in s2
    assert "Bedelli: +20M TL" in s2
    assert "Bedelsiz (Kâr Payı): +30M TL" in s2
    assert "Satış: Tahsisli" in s2

    # Math mismatch must fall back safely to labeled excerpt (never invent a summary).
    bad_row = {
        "Ortaklık": "Bozuk AŞ",
        "Mevcut Sermaye": "100.000.000",
        "Yeni Sermaye": "999.000.000",
        "Bedelli Sermaye Artırımı": "5.000.000",
    }
    _, _, s_bad, exc_bad = format_spk_table_row(tuple(bad_row.keys()), bad_row)
    assert s_bad == exc_bad

    # 2) Debt issuance preserves USD currency & Turkish `İ` lowercasing works cleanly.
    debt_raw = [
        ["İhraççı", "Türü", "", "Nominal", "Satış Türü"],
        [None, None, None, "İhraç Tavanı", None],
        [
            "Kurgusal Kimya AŞ",
            "Tahvil/Finansman Bonosu",
            "500.000.000\nABD Doları",
            None,
            "Yurt Dışı",
        ],
    ]
    d_norm = _normalize_headers_and_rows(debt_raw)
    assert d_norm is not None
    d_headers, d_rows = d_norm
    assert classify_table_schema(d_headers) == "debt_issuance"
    _, _, d_sum, _ = format_spk_table_row(d_headers, d_rows[0])
    assert d_sum == "Tahvil/Finansman Bonosu · Tavan: 500M ABD Doları · Yurt Dışı"

    # Sorted dict keys (as persisted in JSON) must NOT confuse `Satış Türü` with `Türü`
    # nor `Eylemin Aykırılık...` with `İPC Uygulanmasına Neden Olan Eylem`.
    sorted_debt = dict(sorted(d_rows[0].items()))
    _, _, sd_sum, _ = format_spk_table_row(d_headers, sorted_debt)
    assert sd_sum == "Tahvil/Finansman Bonosu · Tavan: 500M ABD Doları · Yurt Dışı"

    sorted_ipc_row = {
        "Eylemin Aykırılık Teşkil Ettiği Düzenleme": "",
        "Verilen İPC Tutarı": "1.234.567",
        "İPC Uygulanan Şahıs/Şirket": "Örnek AŞ",
        "İPC Uygulanmasına Neden Olan Eylem": "İzahnamede eksik dava bilgisi",
    }
    _, _, s_ipc_sum, _ = format_spk_table_row(tuple(sorted_ipc_row.keys()), sorted_ipc_row)
    assert "İPC: 1.234.567 TL" in s_ipc_sum
    assert "İzahnamede eksik dava bilgisi" in s_ipc_sum

    # Header containing bare `Fon` (`Kaynak Kuruluş/Fon Kullanıcı`) must stay a header row.
    ks_table_raw = [
        [
            "İhraççı",
            "Sermaye Piyasası Aracı Türü",
            "Nominal İhraç Tavanı",
            "Satış Türü",
            "Kira Sertifikası ve VDMK İhraçlarında",
            None,
            None,
        ],
        [None, None, None, None, "Kurucu", None, "Kaynak Kuruluş/Fon Kullanıcı"],
        [
            "Örnek VKŞ",
            "Kira Sertifikası",
            "3.000.000.000",
            "Tahsisli/Nitelikli Yatırımcı",
            "Örnek Katılım Bankası AŞ",
            None,
            "Hayali Perakende AŞ",
        ],
    ]
    ks_norm = _normalize_headers_and_rows(ks_table_raw)
    assert ks_norm is not None
    ks_n_headers, ks_n_rows = ks_norm
    assert len(ks_n_rows) == 1
    assert all("Sütun" not in h for h in ks_n_headers)
    assert classify_table_schema(ks_n_headers) == "other_instrument"

    # 3) Other instrument (Kira Sertifikası) surfaces founder + fund user.
    ks_headers = (
        "İhraççı",
        "Kurucu",
        "Fon Kullanıcısı",
        "Sermaye Piyasası Aracı Türü",
        "Nominal İhraç Tavanı",
    )
    ks_row = {
        "İhraççı": "Örnek VKŞ",
        "Kurucu": "Örnek Katılım Bankası AŞ",
        "Fon Kullanıcısı": "Hayali Perakende AŞ",
        "Sermaye Piyasası Aracı Türü": "Kira Sertifikası",
        "Nominal İhraç Tavanı": "2.500.000.000",
    }
    assert classify_table_schema(ks_headers) == "other_instrument"
    _, ks_head, ks_sum, _ = format_spk_table_row(ks_headers, ks_row)
    assert "Hayali Perakende" in ks_head
    assert "Tavan: 2,5 Mr TL" in ks_sum
    assert "Kurucu: Örnek Katılım Bankası AŞ" in ks_sum

    # 4) Admin fine forward-fills blank company cell & keeps exact kuruş TL.
    ipc_raw = [
        [
            "İPC Uygulanan\nŞirket",
            "İPC Uygulanmasına\nNeden Olan Eylem",
            "Eylemin Aykırılık Teşkil\nEttiği Düzenleme",
            "Verilen\nİPC Tutarı",
        ],
        ["Hayali Enerji AŞ", "Gecikmeli açıklama", "II-15.1 sayılı Tebliğ", "445.243,49"],
        [None, "İkinci ihlal açıklaması", "III-48.1 sayılı Tebliğ", "155.567"],
    ]
    i_norm = _normalize_headers_and_rows(ipc_raw)
    assert i_norm is not None
    i_headers, i_rows = i_norm
    assert classify_table_schema(i_headers) == "admin_fine"
    et2, head2, sum2, _ = format_spk_table_row(i_headers, i_rows[1])
    assert et2 == "regulatory_decision"
    assert "Hayali Enerji AŞ" in head2
    assert "İPC: 155.567 TL" in sum2

    # 5) Event chain prefers structured `[TABLO]` rows over flattened table copies
    #    in the same bulletin, preserves prose decisions, and keeps table rows separate.
    fund = ChainTarget("f_tst", "TST", "ÖRNEK KATILIM FONU", is_fund=True)
    comp = ChainTarget("c_mag", "ORNEK", "ÖRNEK MAĞAZA A.Ş.")
    tbl_ev_1 = RawEventInput(
        event_id="tbl_1",
        entity_id=None,
        event_type="bulletin_item",
        effective_date="2026-08-01",
        published_at="2026-08-01",
        fetched_at="2026-12-26",
        title="SPK 2026/50 · [TABLO] Pay İhracı / Sermaye Artırımı · Örnek Mağaza AŞ",
        summary="Sermaye: 600M TL → 1,2 Mr TL · Bedelsiz (İç Kaynak): +600M TL",
        source_url="https://spk.example/50.pdf",
        raw_excerpt=(
            "Ortaklık: Örnek Mağaza AŞ | Mevcut Sermaye: 600.000.000 | "
            "Yeni Sermaye: 1.200.000.000"
        ),
    )
    tbl_ev_2 = RawEventInput(
        event_id="tbl_2",
        entity_id=None,
        event_type="bulletin_item",
        effective_date="2026-08-01",
        published_at="2026-08-01",
        fetched_at="2026-12-26",
        title="SPK 2026/50 · [TABLO] Borçlanma Aracı İhracı · Örnek Mağaza AŞ",
        summary="Tahvil/Finansman Bonosu · Tavan: 5 Mr TL · Nitelikli Yatırımcı",
        source_url="https://spk.example/50.pdf",
        raw_excerpt=(
            "İhraççı: Örnek Mağaza AŞ | Türü: Tahvil/Finansman Bonosu | "
            "Nominal İhraç Tavanı: 5.000.000.000"
        ),
    )
    flat_dup = RawEventInput(
        event_id="flat_1",
        entity_id=None,
        event_type="bulletin_item",
        effective_date="2026-08-01",
        published_at="2026-08-01",
        fetched_at="2026-12-26",
        title="SPK 2026/50 · A.2 Halka Açık Ortaklıkların Pay İhraçları",
        summary="Mevcut Sermaye Satış Türü Örnek Mağaza AŞ 600.000.000 Komşu Şirket 999.000.000",
        source_url="https://spk.example/50.pdf",
        raw_excerpt=(
            "Mevcut Sermaye Satış Türü Örnek Mağaza AŞ 600.000.000 Komşu Şirket 999.000.000"
        ),
    )
    prose_ev = RawEventInput(
        event_id="prose_1",
        entity_id=None,
        event_type="bulletin_item",
        effective_date="2026-08-01",
        published_at="2026-08-01",
        fetched_at="2026-12-26",
        title="SPK 2026/50 · D.1 Diğer Duyurular",
        summary="Örnek Mağaza AŞ esas sözleşme tadili uygun görüldü.",
        source_url="https://spk.example/50.pdf",
        raw_excerpt="Örnek Mağaza AŞ esas sözleşme tadili uygun görüldü.",
    )
    chains, _ = build_event_chains(
        fund_target=fund,
        companies=[comp],
        snapshot_diffs=[],
        latest_holdings={},
        disclosures=[],
        spk_events=[flat_dup, tbl_ev_1, tbl_ev_2, prose_ev],
    )
    c_nodes = compact_chain_nodes(next(c for c in chains if c.ticker == "ORNEK").nodes)
    assert len(c_nodes) == 3  # both table rows + prose decision kept; flat_dup suppressed!
    titles = [n.title for n in c_nodes]
    assert all("[TABLO]" not in t for t in titles)
    assert any("Pay İhracı" in t for t in titles)
    assert any("Borçlanma" in t for t in titles)
    assert any("D.1 Diğer Duyurular" in t for t in titles)
    snippets = [n.snippet or "" for n in c_nodes]
    assert any("Bedelsiz (İç Kaynak): +600M TL" in s for s in snippets)
    assert any("Tavan: 5 Mr TL" in s for s in snippets)
    assert all("Komşu Şirket" not in s for s in snippets)

    # 6) PYŞ capital increase schema avoids merged-header collision.
    cap_headers = (
        "Portföy Yönetim Şirketinin Ünvanı",
        "Mevcut Çıkarılmış Sermaye",
        "Mevcut Çıkarılmış Sermaye Yeni Çıkarılmış Sermaye",
    )
    cap_row = {
        cap_headers[0]: "Örnek Portföy Yönetimi AŞ",
        cap_headers[1]: "400.000.000",
        cap_headers[2]: "900.000.000",
    }
    assert classify_table_schema(cap_headers) == "capital_increase"
    _, cap_head, cap_sum, _ = format_spk_table_row(cap_headers, cap_row)
    assert "Örnek Portföy" in cap_head
    assert cap_sum == "Çıkarılmış Sermaye: 400M TL → 900M TL (+500M TL)"

    # 7) Single-column `Fonun Ünvanı` list keeps only matching fund line,
    #    and alphabetical sub-item (`b) `) clips out preceding person's `a)` row.
    fund_list = (
        "6. Fon tasfiye talepleri olumlu karşılanmıştır.\n"
        "Fonun Ünvanı\n"
        "Örnek Portföy Yönetimi AŞ Alfa Fonu\n"
        "Başka Portföy Yönetimi AŞ Beta Fonu\n"
    )
    list_target = ChainTarget(
        "f_tst", "TST", "ÖRNEK PORTFÖY KATILIM FONU", is_fund=True
    )
    assert (
        extract_context_snippet(fund_list, list_target)
        == "Fon: Örnek Portföy Yönetimi AŞ Alfa Fonu"
    )
    sub_prose = (
        "Lisans İptal Süresi Örnek Kişi 11*******38 Tüm Lisanslar "
        "b) Örnek Mağaza AŞ pay piyasası işlemleri nedeniyle iptal kararı verildi."
    )
    sub_snip = extract_context_snippet(sub_prose, comp, max_chars=180)
    assert sub_snip.startswith("…b) Örnek Mağaza")
    assert "Örnek Kişi" not in sub_snip


def test_cross_founder_fuzzy_rejection_and_direct_fund_scope() -> None:
    """Prevent `TEB Portföy` <-> `TERA Portföy` leaks and preserve direct fund SPK notes."""
    fund_a = ChainTarget(
        "f_aaa",
        "AAA",
        "ALFA PORTFÖY BİRİNCİ SERBEST FON",
        is_fund=True,
    )
    fund_short = ChainTarget(
        "f_bbb",
        "BBB",
        "TERA PORTFÖY BİRİNCİ SERBEST FON",
        is_fund=True,
    )
    # Different founder sharing generic words `PORTFOY BIRINCI` must NEVER match.
    assert (
        match_spk_event_to_target(
            event_text="TEB Portföy Birinci Hisse Senedi Fonu birleşme talebi onaylandı.",
            target=fund_short,
        )
        is None
    )
    assert (
        match_spk_event_to_target(
            event_text=(
                "Dönüşüm Sonrası Fonun Ünvanı: TEB Portföy Kıymetli Madenler Fon Sepeti Fonu"
            ),
            target=fund_short,
        )
        is None
    )
    # Distinct 4+ char brand name sharing `PORTFOY BIRINCI` must also stay rejected.
    assert (
        match_spk_event_to_target(
            event_text="Bulls Portföy Birinci Serbest Fon izahname onayı.",
            target=fund_a,
        )
        is None
    )
    # Genuine typo on 5+ char leading token still matches cleanly.
    typo_hit = match_spk_event_to_target(
        event_text="Enerjisa Enerji AŞ tahvil ihracı onaylandı.",
        target=ChainTarget("c_en", "ENR", "ENERJISA ENERJİ A.Ş."),
    )
    assert typo_hit is not None and typo_hit.status == "matched"

    # Mixed PYŞ-wide + direct fund mention: clear branch-level `scope_label` and keep
    # per-item factual context notes accurately separated (no hardcoded fund subtype!).
    pys_ev = RawEventInput(
        event_id="ev_pys",
        entity_id=None,
        event_type="bulletin_item",
        effective_date="2026-09-01",
        published_at="2026-09-01",
        fetched_at="2026-12-26",
        title="SPK 2026/60 · A.1 Duyuru",
        summary="Alfa Portföy Yönetimi AŞ kuruluş izni.",
        source_url="https://spk.example/60.pdf",
        raw_excerpt="Alfa Portföy Yönetimi AŞ yeni fon kuruluş izni verildi.",
    )
    long_list_text = (
        "Alfa Portföy Yönetimi AŞ'nin kurucusu olduğu fonların tasfiyesine karar verilmiştir. "
        + ("99 ÖRNEK DİĞER PORTFÖY DEĞİŞKEN FONU " * 90)
        + "126 ALFA PORTFÖY BİRİNCİ SERBEST FON 127 BAŞKA FONU"
    )
    direct_ev = RawEventInput(
        event_id="ev_dir",
        entity_id=None,
        event_type="bulletin_item",
        effective_date="2026-09-17",
        published_at="2026-09-17",
        fetched_at="2026-12-26",
        title="SPK 2026/61 · A.1 Tasfiye Esasları",
        summary="Tasfiye usul ve esasları belirlendi.",
        source_url="https://spk.example/61.pdf",
        raw_excerpt=long_list_text,
    )
    chains, _ = build_event_chains(
        fund_target=fund_a,
        companies=[],
        snapshot_diffs=[],
        latest_holdings={},
        disclosures=[],
        spk_events=[pys_ev, direct_ev],
    )
    fund_chain = next(c for c in chains if c.is_fund)
    assert fund_chain.scope_label is None
    by_date = {n.date: n for n in fund_chain.nodes}
    assert by_date["2026-09-01"].scope_label is not None
    assert "başka bir fon/işlem" in (by_date["2026-09-01"].portfolio_context or "")
    assert by_date["2026-09-17"].scope_label is None
    assert "Doğrudan AAA fonu bu maddede yer alıyor." == by_date["2026-09-17"].portfolio_context
    # Snippet anchors right on the specific fund line rather than paragraph 1.
    assert "126 ALFA PORTFÖY BİRİNCİ SERBEST FON" in (by_date["2026-09-17"].snippet or "")

