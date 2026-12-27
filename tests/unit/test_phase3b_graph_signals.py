"""Synthetic unit tests for Phase 3B official-graph metrics and single-item co-occurrence."""

from __future__ import annotations

from mergen.analysis import (
    ChainTarget,
    EntityLabel,
    GraphEdgeInput,
    RawEventInput,
    build_official_graph,
    compute_graph_metrics,
    compute_graph_signals,
    find_shared_holdings,
    find_shortest_official_path,
    find_single_item_co_occurrences,
)


def _sample_labels() -> dict[str, EntityLabel]:
    return {
        "f1": EntityLabel("f1", "TST1", "ÖRNEK FON BİR", "fund"),
        "f2": EntityLabel("f2", "TST2", "ÖRNEK FON İKİ", "fund"),
        "c1": EntityLabel("c1", "AAA", "ALFA TEKNOLOJİ A.Ş.", "company"),
        "c2": EntityLabel("c2", "BBB", "BETA ENERJİ A.Ş.", "company"),
        "c3": EntityLabel("c3", "CCC", "GAMA BANKASI A.Ş.", "company"),
    }


def test_official_graph_centrality_paths_and_as_of_visibility() -> None:
    labels = _sample_labels()
    edges = [
        GraphEdgeInput("e1", "f1", "c1", "HOLDS", "2026-05-31", None, "2026-06-05"),
        GraphEdgeInput("e2", "f1", "c2", "HOLDS", "2026-05-31", "2026-07-31", "2026-06-05"),
        GraphEdgeInput("e3", "f2", "c1", "HOLDS", "2026-06-30", None, "2026-07-05"),
        GraphEdgeInput("e4", "f2", "c3", "HOLDS", "2026-08-31", None, "2026-09-05"),
    ]

    # As of 2026-07-10: e1, e2, e3 active; e4 not yet published!
    g_jul = build_official_graph(edges, labels, as_of="2026-07-10", active_only=True)
    assert g_jul.number_of_nodes() == 4
    assert g_jul.number_of_edges() == 3
    assert "c3" not in g_jul

    metrics = compute_graph_metrics(g_jul, labels)
    # `c1` (AAA) bridges f1 and f2; both funds have degree 2 and c1 is a bridge.
    by_code = {m.code: m for m in metrics}
    assert by_code["AAA"].betweenness_centrality > 0.0

    # As of 2026-09-10: e2 closed on 2026-07-31 so excluded when active_only=True; e4 visible.
    g_sep = build_official_graph(edges, labels, as_of="2026-09-10", active_only=True)
    assert "c2" not in g_sep
    path = find_shortest_official_path(g_sep, "f1", "c3", labels)
    assert path is not None
    assert path.path_codes == ("TST1", "AAA", "TST2", "CCC")
    assert path.hops == 3
    assert path.edge_relations == ("HOLDS", "HOLDS", "HOLDS")

    shared = find_shared_holdings(edges, labels, as_of="2026-09-10", active_only=True)
    assert shared == [("AAA", ("TST1", "TST2"))]


def test_single_item_co_occurrence_skips_flattened_tables() -> None:
    targets = [
        ChainTarget("c1", "AAA", "ALFA TEKNOLOJİ A.Ş."),
        ChainTarget("c2", "BBB", "BETA ENERJİ A.Ş."),
        ChainTarget("c3", "CCC", "GAMA BANKASI A.Ş."),
    ]
    # 1) Structured single table row mentioning AAA and CCC -> VALID co-occurrence!
    tbl_row = RawEventInput(
        event_id="ev_tbl",
        entity_id=None,
        event_type="bulletin_item",
        effective_date="2026-06-10",
        published_at="2026-06-10",
        fetched_at="2026-12-27",
        title="SPK 2026/35 · [TABLO] Diğer SPK Aracı · Alfa Teknoloji AŞ",
        summary="Kira Sertifikası · Kurucu: Gama Bankası AŞ",
        source_url="https://spk.example/35.pdf",
        raw_excerpt="Fon Kullanıcısı: Alfa Teknoloji AŞ | Kurucu: Gama Bankası AŞ",
    )
    # 2) Flattened multi-row PDF table blob mentioning AAA and BBB -> MUST BE SKIPPED!
    flat_blob = RawEventInput(
        event_id="ev_flat",
        entity_id=None,
        event_type="bulletin_item",
        effective_date="2026-06-10",
        published_at="2026-06-10",
        fetched_at="2026-12-27",
        title="SPK 2026/35 · A.3 Borçlanma Araçları",
        summary="İhraç Tavanı Alfa Teknoloji AŞ 1 Mr Beta Enerji AŞ 2 Mr",
        source_url="https://spk.example/35.pdf",
        raw_excerpt=(
            "Nominal İhraç Tavanı Satış Türü Alfa Teknoloji AŞ 1.000.000.000 "
            "Beta Enerji AŞ 2.000.000.000"
        ),
    )
    # 3) Future single event -> excluded when as_of is earlier.
    future_ev = RawEventInput(
        event_id="ev_future",
        entity_id="c1",
        event_type="disclosure",
        effective_date="2026-11-01",
        published_at="2026-11-01",
        fetched_at="2026-12-27",
        title="AAA · Ortak Sözleşme",
        summary="Beta Enerji AŞ ile yeni sözleşme imzalandı.",
        source_url="https://kap.example/999",
        raw_excerpt="Beta Enerji AŞ ile yeni sözleşme imzalandı.",
    )

    pairs = find_single_item_co_occurrences(
        [tbl_row, flat_blob, future_ev],
        targets,
        as_of="2026-08-01",
    )
    assert len(pairs) == 1
    assert (pairs[0].left_code, pairs[0].right_code) == ("AAA", "CCC")
    assert pairs[0].event_count == 1
    assert "[TABLO]" not in pairs[0].samples[0].title

    # Full report check
    rep = compute_graph_signals(
        edges=[],
        entity_labels=_sample_labels(),
        events=[tbl_row, flat_blob, future_ev],
        targets=targets,
        as_of="2026-08-01",
    )
    assert rep.node_count == 0
    assert len(rep.co_occurrences) == 1
