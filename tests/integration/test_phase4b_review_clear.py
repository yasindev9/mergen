"""Integration tests for Phase 4B: review/unmerge/alias CLI and reference-counted clear --fund."""

from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

from mergen.cli.app import app
from mergen.config import resolve_workspace_path
from mergen.domain.errors import ConfigError
from mergen.domain.models import (
    DerivedMetric,
    Edge,
    Entity,
    EntityAlias,
    Event,
    Evidence,
    Observation,
    RawRecord,
)
from mergen.pipeline import (
    add_manual_alias,
    clear_fund,
    decide_review,
    list_aliases,
    list_funds,
    list_reviews,
    scan_review_candidates,
    unmerge_alias,
)
from mergen.storage import (
    DerivedMetricsRepository,
    EdgeRepository,
    EntityRepository,
    EventRepository,
    EvidenceRepository,
    ObservationRepository,
    RawRecordRepository,
    init_database,
    open_readonly_connection,
    open_write_connection,
)

runner = CliRunner()
_NOW = "2026-12-26T10:00:00+00:00"


def _seed_review_workspace(tmp_path: Path) -> tuple[Path, dict[str, str]]:
    paths = resolve_workspace_path(tmp_path / "ws_rev")
    paths.ensure_layout(write_default_config=True)
    init_database(paths.db_path)

    conn = open_write_connection(paths.db_path)
    try:
        ent_repo = EntityRepository(conn)

        # Pair 1: exact_code duplicate without distinct equity ISINs -> should be flagged.
        c_dup_a = Entity.create(
            entity_type="company",
            canonical_name="ÖRNEK TEKNOLOJİ A.Ş.",
            primary_code="ORNK",
            unique_key="OCR_A",
            created_at=_NOW,
        )
        c_dup_b = Entity.create(
            entity_type="company",
            canonical_name="ÖRNEK TEKNOLOJİ ANONİM ŞİRKETİ",
            primary_code="ORNK",
            unique_key="OCR_B",
            created_at=_NOW,
        )

        # Pair 2: rapidfuzz duplicate (same prefix, no conflicting ISINs) -> should be flagged.
        c_fz_a = Entity.create(
            entity_type="company",
            canonical_name="KARTAL ENERJİ ÜRETİM A.Ş.",
            primary_code="KRT1",
            unique_key="FZ_A",
            created_at=_NOW,
        )
        c_fz_b = Entity.create(
            entity_type="company",
            canonical_name="KARTAL ENERJİ ÜRETİM SANAYİ A.Ş.",
            primary_code="KRT2",
            unique_key="FZ_B",
            created_at=_NOW,
        )

        # Pair 3: same similar name BUT distinct valid equity ISINs -> MUST NOT be flagged.
        c_isin_a = Entity.create(
            entity_type="company",
            canonical_name="ANADOLU HOLDİNG A.Ş.",
            primary_code="ANHO",
            unique_key="TREANHO00011",
            created_at=_NOW,
        )
        c_isin_b = Entity.create(
            entity_type="company",
            canonical_name="ANADOLU HOLDİNG GRUP A.Ş.",
            primary_code="ANHG",
            unique_key="TRAANHG91A11",
            created_at=_NOW,
        )

        # Pair 4: OCR legal-suffix noise fragment -> MUST NOT be flagged.
        c_noise = Entity.create(
            entity_type="company",
            canonical_name="A.S.",
            primary_code="EBEB0",
            unique_key="TREEBEB00019",
            created_at=_NOW,
        )
        c_noise_2 = Entity.create(
            entity_type="company",
            canonical_name="VE TIC.A.S.",
            primary_code="KCAE0",
            unique_key="TRENOIS00022",
            created_at=_NOW,
        )

        # Pair 5: distinct valid government bond ISINs (TRT...) -> MUST NOT be flagged.
        c_bond_a = Entity.create(
            entity_type="company",
            canonical_name="TRT070329T15",
            primary_code="07032",
            unique_key="TRT070329T15",
            created_at=_NOW,
        )
        c_bond_b = Entity.create(
            entity_type="company",
            canonical_name="TRT100332T15",
            primary_code="10033",
            unique_key="TRT100332T15",
            created_at=_NOW,
        )

        for ent in (
            c_dup_a,
            c_dup_b,
            c_fz_a,
            c_fz_b,
            c_isin_a,
            c_isin_b,
            c_noise,
            c_noise_2,
            c_bond_a,
            c_bond_b,
        ):
            ent_repo.upsert(ent)

        # Add self-ISIN aliases for pair 3, pair 5, and noise entity.
        for ent, isin in (
            (c_isin_a, "TREANHO00011"),
            (c_isin_b, "TRAANHG91A11"),
            (c_noise, "TREEBEB00019"),
            (c_bond_a, "TRT070329T15"),
            (c_bond_b, "TRT100332T15"),
        ):
            ent_repo.add_alias(
                EntityAlias.create(
                    source_entity_id=ent.id,
                    canonical_entity_id=ent.id,
                    alias_text=isin,
                    match_method="exact_code",
                    match_score=1.0,
                    created_at=_NOW,
                )
            )
        conn.commit()
    finally:
        conn.close()

    return paths.root, {
        "dup_a": c_dup_a.id,
        "dup_b": c_dup_b.id,
        "fz_a": c_fz_a.id,
        "fz_b": c_fz_b.id,
        "noise": c_noise.id,
    }


def test_review_scan_decide_unmerge_and_manual_alias(tmp_path: Path) -> None:
    ws_root, ids = _seed_review_workspace(tmp_path)
    paths = resolve_workspace_path(ws_root)

    added = scan_review_candidates(paths)
    assert added == 2
    assert scan_review_candidates(paths) == 0  # idempotent

    pending = list_reviews(paths, status="pending")
    assert len(pending) == 2
    methods = {it.match_method for it in pending}
    assert methods == {"exact_code", "rapidfuzz"}

    exact_item = next(it for it in pending if it.match_method == "exact_code")
    fuzzy_item = next(it for it in pending if it.match_method == "rapidfuzz")

    # Approve exact_code -> creates reversible manual_review alias without deleting entities.
    approved = decide_review(paths, exact_item.id, decision="approved", note="aynı şirket")
    assert approved.status == "approved"
    assert approved.note == "aynı şirket"

    # Reject fuzzy item -> status becomes rejected, no alias created.
    rejected = decide_review(paths, fuzzy_item.id, decision="rejected", note="farklı")
    assert rejected.status == "rejected"

    # Unmerge by review ID -> deactivates alias and flips review back to rejected.
    unmerged = unmerge_alias(paths, exact_item.id, note="geri al")
    assert unmerged.is_active is False
    assert unmerged.match_method == "manual_review"
    after_rev = [it for it in list_reviews(paths, status="all") if it.id == exact_item.id][0]
    assert after_rev.status == "rejected"

    # Re-approve and unmerge by alias ID directly.
    decide_review(paths, exact_item.id, decision="approved")
    active_aliases = [
        a for a in list_aliases(paths, include_inactive=False) if a.id == unmerged.id
    ]
    assert len(active_aliases) == 1
    unmerged_again = unmerge_alias(paths, unmerged.id, note="alias id ile")
    assert unmerged_again.is_active is False

    # Self-alias cannot be unmerged.
    self_alias = next(a for a in list_aliases(paths) if a.alias_text == "TREEBEB00019")
    with pytest.raises(ConfigError):
        unmerge_alias(paths, self_alias.id)

    # Manual ISIN -> ticker correction updates primary_code, canonical_name, and FTS5.
    aliased = add_manual_alias(
        paths,
        "TREEBEB00019",
        "EBEBK",
        canonical_name="EBEBEK MAĞAZACILIK A.Ş.",
    )
    assert aliased.canonical_code == "EBEBK"
    assert aliased.alias_text == "EBEBK"

    ro = open_readonly_connection(paths.db_path)
    try:
        ent = EntityRepository(ro).get_by_id(ids["noise"])
        assert ent is not None
        assert ent.primary_code == "EBEBK"
        assert ent.canonical_name == "EBEBEK MAĞAZACILIK A.Ş."
        fts_hits = EntityRepository(ro).search_fts("EBEBEK")
        assert [h.id for h in fts_hits] == [ids["noise"]]
    finally:
        ro.close()


def _seed_two_fund_workspace(tmp_path: Path) -> Path:
    paths = resolve_workspace_path(tmp_path / "ws_clear")
    paths.ensure_layout(write_default_config=True)
    init_database(paths.db_path)

    conn = open_write_connection(paths.db_path)
    try:
        raw_repo = RawRecordRepository(conn)
        ent_repo = EntityRepository(conn)
        edge_repo = EdgeRepository(conn)
        ev_repo = EventRepository(conn)
        obs_repo = ObservationRepository(conn)
        evd_repo = EvidenceRepository(conn)
        dm_repo = DerivedMetricsRepository(conn)

        raw_t_a = RawRecord.create(
            adapter_id="tr_tefas",
            slot="fund_data",
            source_record_id="profile:AAA",
            source_url="https://example.test/tefas/AAA",
            payload_format="json",
            payload='{"fund":"AAA"}',
            fetched_at=_NOW,
        )
        raw_t_b = RawRecord.create(
            adapter_id="tr_tefas",
            slot="fund_data",
            source_record_id="profile:BBB",
            source_url="https://example.test/tefas/BBB",
            payload_format="json",
            payload='{"fund":"BBB"}',
            fetched_at=_NOW,
        )
        raw_t_b_gen = RawRecord.create(
            adapter_id="tr_tefas",
            slot="fund_data",
            source_record_id="general:BBB:2026-11-30",
            source_url="https://example.test/tefas/BBB/gen",
            payload_format="json",
            payload='{"nav":10.5}',
            fetched_at=_NOW,
        )
        raw_pdr_a = RawRecord.create(
            adapter_id="tr_kap",
            slot="disclosure",
            source_record_id="pdr:AAA:2026-11-30",
            source_url="https://example.test/kap/AAA",
            payload_format="json",
            payload='{"pdr":"AAA"}',
            fetched_at=_NOW,
        )
        raw_pdr_b = RawRecord.create(
            adapter_id="tr_kap",
            slot="disclosure",
            source_record_id="pdr:BBB:2026-11-30",
            source_url="https://example.test/kap/BBB",
            payload_format="json",
            payload='{"pdr":"BBB"}',
            fetched_at=_NOW,
        )
        raw_oda_shrd = RawRecord.create(
            adapter_id="tr_kap_oda",
            slot="disclosure",
            source_record_id="oda:1001",
            source_url="https://example.test/oda/1001",
            payload_format="json",
            payload='{"oda":"shared"}',
            fetched_at=_NOW,
        )
        raw_oda_onlyb = RawRecord.create(
            adapter_id="tr_kap_oda",
            slot="disclosure",
            source_record_id="oda:1002",
            source_url="https://example.test/oda/1002",
            payload_format="json",
            payload='{"oda":"onlyb"}',
            fetched_at=_NOW,
        )
        raw_spk = RawRecord.create(
            adapter_id="tr_spk",
            slot="regulatory",
            source_record_id="bulletin:2026/90",
            source_url="https://example.test/spk/90",
            payload_format="pdf_text",
            payload="spk text",
            fetched_at=_NOW,
        )
        raw_evds = RawRecord.create(
            adapter_id="tr_evds",
            slot="eod_market",
            source_record_id="series:TP.MK.G.BILESIK:2026-11-30",
            source_url="https://example.test/evds/1",
            payload_format="json",
            payload='{"v":10000}',
            fetched_at=_NOW,
        )
        for rr in (
            raw_t_a,
            raw_t_b,
            raw_t_b_gen,
            raw_pdr_a,
            raw_pdr_b,
            raw_oda_shrd,
            raw_oda_onlyb,
            raw_spk,
            raw_evds,
        ):
            raw_repo.upsert(rr)

        fund_a = Entity.create(
            entity_type="fund",
            canonical_name="AAA HİSSE FONU",
            primary_code="AAA",
            created_from_raw_id=raw_t_a.id,
            created_at=_NOW,
        )
        fund_b = Entity.create(
            entity_type="fund",
            canonical_name="BBB HİSSE FONU",
            primary_code="BBB",
            created_from_raw_id=raw_t_b.id,
            created_at=_NOW,
        )
        # Shared company intentionally created FIRST from BBB's PDR raw row!
        shrd = Entity.create(
            entity_type="company",
            canonical_name="ORTAK SANAYİ A.Ş.",
            primary_code="SHRD",
            unique_key="TRE000100001",
            created_from_raw_id=raw_pdr_b.id,
            created_at=_NOW,
        )
        only_a = Entity.create(
            entity_type="company",
            canonical_name="YALNIZ A A.Ş.",
            primary_code="ONYA",
            unique_key="TRE000200001",
            created_from_raw_id=raw_pdr_a.id,
            created_at=_NOW,
        )
        only_b = Entity.create(
            entity_type="company",
            canonical_name="YALNIZ B A.Ş.",
            primary_code="ONYB",
            unique_key="TRE000300001",
            created_from_raw_id=raw_pdr_b.id,
            created_at=_NOW,
        )
        for ent in (fund_a, fund_b, shrd, only_a, only_b):
            ent_repo.upsert(ent)

        # Edges
        edg_a_shrd = Edge.create(
            src_entity_id=fund_a.id,
            dst_entity_id=shrd.id,
            relation_type="HOLDS",
            valid_from="2026-11-30",
            published_at="2026-12-05T10:00:00+00:00",
            fetched_at=_NOW,
            source_scope="snapshot",
            raw_record_id=raw_pdr_a.id,
        )
        edg_a_onlya = Edge.create(
            src_entity_id=fund_a.id,
            dst_entity_id=only_a.id,
            relation_type="HOLDS",
            valid_from="2026-11-30",
            published_at="2026-12-05T10:00:00+00:00",
            fetched_at=_NOW,
            source_scope="snapshot",
            raw_record_id=raw_pdr_a.id,
        )
        edg_b_shrd = Edge.create(
            src_entity_id=fund_b.id,
            dst_entity_id=shrd.id,
            relation_type="HOLDS",
            valid_from="2026-11-30",
            published_at="2026-12-05T10:00:00+00:00",
            fetched_at=_NOW,
            source_scope="snapshot",
            raw_record_id=raw_pdr_b.id,
        )
        edg_b_onlyb = Edge.create(
            src_entity_id=fund_b.id,
            dst_entity_id=only_b.id,
            relation_type="HOLDS",
            valid_from="2026-11-30",
            published_at="2026-12-05T10:00:00+00:00",
            fetched_at=_NOW,
            source_scope="snapshot",
            raw_record_id=raw_pdr_b.id,
        )
        for edg in (edg_a_shrd, edg_a_onlya, edg_b_shrd, edg_b_onlyb):
            edge_repo.upsert(edg)

        # Observations + Events + Evidence + Derived Metrics
        obs_b_nav = Observation.create(
            subject_type="entity",
            subject_id=fund_b.id,
            metric_name="nav_price",
            value_num=10.5,
            unit="try",
            effective_date="2026-11-30",
            published_at="2026-11-30",
            fetched_at=_NOW,
            raw_record_id=raw_t_b_gen.id,
            source_record_id=raw_t_b_gen.source_record_id,
        )
        obs_edge_b = Observation.create(
            subject_type="edge",
            subject_id=edg_b_onlyb.id,
            metric_name="portfolio_weight_pct",
            value_num=5.0,
            unit="pct",
            effective_date="2026-11-30",
            published_at="2026-12-05T10:00:00+00:00",
            fetched_at=_NOW,
            raw_record_id=raw_pdr_b.id,
            source_record_id=raw_pdr_b.source_record_id,
        )
        obs_repo.upsert_many([obs_b_nav, obs_edge_b])

        evt_shrd = Event.create(
            event_type="disclosure",
            title="ORTAK ÖDA",
            published_at="2026-12-01T09:00:00+00:00",
            fetched_at=_NOW,
            raw_record_id=raw_oda_shrd.id,
            adapter_id="tr_kap_oda",
            source_record_id="oda:1001",
            content_hash=raw_oda_shrd.content_hash,
            primary_entity_id=shrd.id,
        )
        evt_onlyb = Event.create(
            event_type="disclosure",
            title="YALNIZ B ÖDA",
            published_at="2026-12-01T10:00:00+00:00",
            fetched_at=_NOW,
            raw_record_id=raw_oda_onlyb.id,
            adapter_id="tr_kap_oda",
            source_record_id="oda:1002",
            content_hash=raw_oda_onlyb.content_hash,
            primary_entity_id=only_b.id,
        )
        evt_spk = Event.create(
            event_type="bulletin_item",
            title="SPK Bülten 2026/90",
            published_at="2026-12-02T10:00:00+00:00",
            fetched_at=_NOW,
            raw_record_id=raw_spk.id,
            adapter_id="tr_spk",
            source_record_id="bulletin:2026/90",
            content_hash=raw_spk.content_hash,
        )
        for evt in (evt_shrd, evt_onlyb, evt_spk):
            ev_repo.upsert(evt)

        evd_shrd = Evidence.create(
            adapter_id="tr_kap_oda",
            source_url=raw_oda_shrd.source_url,
            published_at=evt_shrd.published_at,
            fetched_at=_NOW,
            raw_excerpt="Ortak şirket bildirimi",
        )
        evd_onlyb = Evidence.create(
            adapter_id="tr_kap_oda",
            source_url=raw_oda_onlyb.source_url,
            published_at=evt_onlyb.published_at,
            fetched_at=_NOW,
            raw_excerpt="Yalnız B bildirimi",
        )
        evd_repo.upsert(evd_shrd)
        evd_repo.link_record("event", evt_shrd.id, evd_shrd.id)
        evd_repo.upsert(evd_onlyb)
        evd_repo.link_record("event", evt_onlyb.id, evd_onlyb.id)

        dm_repo.upsert(
            DerivedMetric(
                id="dm_bbb_1",
                entity_id=fund_b.id,
                metric_name="nav_return_pct",
                status="ok",
                value_num=1.2,
                method="simple_return",
                as_of="2026-12-05",
                computed_at=_NOW,
            )
        )
        conn.commit()
    finally:
        conn.close()
    return paths.root


def test_clear_fund_preserves_shared_companies_spk_and_evds(tmp_path: Path) -> None:
    ws_root = _seed_two_fund_workspace(tmp_path)
    paths = resolve_workspace_path(ws_root)

    summary = clear_fund(paths, "BBB")
    assert summary.fund_code == "BBB"
    assert summary.kept_shared_companies == 1
    assert summary.orphan_companies_deleted == 1

    # Only AAA remains as a fund.
    funds = list_funds(paths)
    assert [f.code for f in funds] == ["AAA"]

    ro = open_readonly_connection(paths.db_path)
    try:
        rows = ro.execute("SELECT primary_code FROM entities ORDER BY primary_code").fetchall()
        remaining_codes = {str(r[0]) for r in rows}
        assert remaining_codes == {"AAA", "ONYA", "SHRD"}

        # Shared company's created_from_raw_id was safely re-pointed to AAA's PDR raw record.
        shrd_raw = ro.execute(
            "SELECT r.source_record_id FROM entities e "
            "JOIN raw_records r ON r.id = e.created_from_raw_id "
            "WHERE e.primary_code = 'SHRD'"
        ).fetchone()
        assert shrd_raw is not None
        assert str(shrd_raw[0]) == "pdr:AAA:2026-11-30"

        # SPK, EVDS, AAA raws, and shared ÖDA remain intact; BBB raws and ONLYB ÖDA are gone.
        raw_ids = {
            str(r[0])
            for r in ro.execute("SELECT source_record_id FROM raw_records").fetchall()
        }
        assert raw_ids == {
            "profile:AAA",
            "pdr:AAA:2026-11-30",
            "oda:1001",
            "bulletin:2026/90",
            "series:TP.MK.G.BILESIK:2026-11-30",
        }

        # Orphan evidence and BBB derived metrics removed; shared evidence intact.
        evd_texts = {
            str(r[0]) for r in ro.execute("SELECT raw_excerpt FROM evidence").fetchall()
        }
        assert evd_texts == {"Ortak şirket bildirimi"}
        assert ro.execute("SELECT COUNT(*) FROM derived_metrics").fetchone()[0] == 0
    finally:
        ro.close()


def test_cli_review_and_clear_fund_commands(tmp_path: Path) -> None:
    rev_ws, _ = _seed_review_workspace(tmp_path)
    clear_ws = _seed_two_fund_workspace(tmp_path)

    help_res = runner.invoke(app, ["help", "--workspace", str(rev_ws)])
    assert help_res.exit_code == 0
    assert "review" in help_res.stdout

    list_res = runner.invoke(app, ["review", "list", "--scan", "--workspace", str(rev_ws)])
    assert list_res.exit_code == 0
    assert "exact_code" in list_res.stdout

    paths = resolve_workspace_path(rev_ws)
    rev_id = list_reviews(paths, status="pending")[0].id

    app_res = runner.invoke(app, ["review", "approve", rev_id, "--workspace", str(rev_ws)])
    assert app_res.exit_code == 0

    unm_res = runner.invoke(app, ["review", "unmerge", rev_id, "--workspace", str(rev_ws)])
    assert unm_res.exit_code == 0

    al_res = runner.invoke(
        app,
        [
            "review",
            "alias",
            "TREEBEB00019",
            "EBEBK",
            "--name",
            "EBEBEK",
            "--workspace",
            str(rev_ws),
        ],
    )
    assert al_res.exit_code == 0

    list_al_res = runner.invoke(
        app,
        ["review", "aliases", "--query", "EBEBK", "--all", "--workspace", str(rev_ws)],
    )
    assert list_al_res.exit_code == 0
    assert "EBEBK" in list_al_res.stdout

    # Mutual exclusion: --parse and --fund cannot be combined.
    bad_clear = runner.invoke(
        app,
        ["clear", "--parse", "--fund", "BBB", "--yes", "--workspace", str(clear_ws)],
    )
    assert bad_clear.exit_code == 1

    ok_clear = runner.invoke(
        app,
        ["clear", "--fund", "BBB", "--yes", "--workspace", str(clear_ws)],
    )
    assert ok_clear.exit_code == 0
    assert "BBB" in ok_clear.stdout
