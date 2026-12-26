"""Offline integration tests for Phase 2E (`mergen analyze` rich/markdown/json & DB metrics)."""

from __future__ import annotations

import json
from pathlib import Path

from typer.testing import CliRunner

from mergen.cli.app import app
from mergen.config import WorkspacePaths
from mergen.domain.models import (
    Edge,
    Entity,
    EntityAlias,
    Event,
    Evidence,
    Observation,
    RawRecord,
    SyncState,
)
from mergen.storage import (
    EdgeRepository,
    EntityRepository,
    EventRepository,
    EvidenceRepository,
    ObservationRepository,
    RawRecordRepository,
    SyncStateRepository,
    init_database,
    open_readonly_connection,
    open_write_connection,
)


def _seed_synthetic_workspace(paths: WorkspacePaths) -> None:
    paths.ensure_layout(write_default_config=True)
    init_database(paths.db_path)
    conn = open_write_connection(paths.db_path)
    try:
        raw_repo = RawRecordRepository(conn)
        ent_repo = EntityRepository(conn)
        evt_repo = EventRepository(conn)
        edg_repo = EdgeRepository(conn)
        obs_repo = ObservationRepository(conn)
        evd_repo = EvidenceRepository(conn)
        st_repo = SyncStateRepository(conn)

        ts = "2026-12-26T10:00:00+00:00"
        raw = RawRecord.create(
            adapter_id="tr_tefas",
            slot="fund_data",
            source_record_id="seed:1",
            source_url="https://example.invalid/seed",
            payload_format="json",
            payload="{}",
            effective_date="2026-06-01",
            published_at="2026-06-01",
            fetched_at=ts,
        )
        raw_repo.upsert(raw)
        st_repo.upsert_state(
            SyncState(
                adapter_id="tr_kap_oda",
                last_cursor="2026-12-26",
                last_success_at=ts,
                last_record_date="2026-12-25",
                avg_batch_count=10.0,
                health_status="ok",
                last_error_code="unresolved_isin",
                last_error_message="1/2 şirket eşleşti; eksik: TRETEST00099",
            )
        )

        fund = Entity.create(
            entity_type="fund",
            canonical_name="ÖRNEK KATILIM HİSSE FONU",
            primary_code="TST",
            created_from_raw_id=raw.id,
            created_at=ts,
        )
        idx_g = Entity.create(
            entity_type="index",
            canonical_name="XU100 Getiri",
            primary_code="TP.MK.G.BILESIK",
            created_from_raw_id=raw.id,
            created_at=ts,
        )
        comp_a = Entity.create(
            entity_type="company",
            canonical_name="ENERJİSA ENERJİ A.Ş.",
            primary_code="ENJSA",
            unique_key="TREENSA00014",
            created_from_raw_id=raw.id,
            created_at=ts,
        )
        comp_b = Entity.create(
            entity_type="company",
            canonical_name="ÖRNEK ÇIKAN A.Ş.",
            primary_code="EXITA",
            unique_key="TREEXIT00001",
            created_from_raw_id=raw.id,
            created_at=ts,
        )
        for ent in (fund, idx_g, comp_a, comp_b):
            ent_repo.upsert(ent)

        for owner, code in (
            (fund, "TRTEST000001"),
            (comp_a, "TREENSA00014"),
            (comp_b, "TREEXIT00001"),
        ):
            ent_repo.add_alias(
                EntityAlias.create(
                    source_entity_id=owner.id,
                    canonical_entity_id=owner.id,
                    alias_text=code,
                    match_method="exact_code",
                    match_score=1.0,
                    created_at=ts,
                )
            )

        dates = ["2026-06-01", "2026-06-02", "2026-06-03", "2026-06-04", "2026-06-05", "2026-12-01"]
        navs = [10.0, 10.2, 9.9, 10.4, 10.5, 11.2]
        aums = [100.0, 105.0, 102.0, 110.0, 115.0, 140.0]
        invs = [1000.0, 1020.0, 1015.0, 1050.0, 1080.0, 1250.0]
        idxs = [100.0, 97.0, 102.0, 103.0, 105.0, 108.0]

        obs_list: list[Observation] = []
        for d, n, a, i, x in zip(dates, navs, aums, invs, idxs, strict=True):
            obs_list.append(
                Observation.create(
                    subject_type="entity",
                    subject_id=fund.id,
                    metric_name="nav_price",
                    value_num=n,
                    unit="currency",
                    currency="TRY",
                    price_adjustment="raw",
                    effective_date=d,
                    published_at=d,
                    fetched_at=ts,
                    raw_record_id=raw.id,
                    source_record_id=f"nav:{d}",
                )
            )
            obs_list.append(
                Observation.create(
                    subject_type="entity",
                    subject_id=fund.id,
                    metric_name="aum",
                    value_num=a * 1_000_000,
                    unit="currency",
                    currency="TRY",
                    effective_date=d,
                    published_at=d,
                    fetched_at=ts,
                    raw_record_id=raw.id,
                    source_record_id=f"aum:{d}",
                )
            )
            obs_list.append(
                Observation.create(
                    subject_type="entity",
                    subject_id=fund.id,
                    metric_name="investor_count",
                    value_num=i,
                    unit="count",
                    effective_date=d,
                    published_at=d,
                    fetched_at=ts,
                    raw_record_id=raw.id,
                    source_record_id=f"inv:{d}",
                )
            )
            obs_list.append(
                Observation.create(
                    subject_type="entity",
                    subject_id=idx_g.id,
                    metric_name="index_close",
                    value_num=x,
                    unit="points",
                    price_adjustment="total_return",
                    effective_date=d,
                    published_at=d,
                    fetched_at=ts,
                    raw_record_id=raw.id,
                    source_record_id=f"idx:{d}",
                )
            )
        obs_list.append(
            Observation.create(
                subject_type="entity",
                subject_id=fund.id,
                metric_name="alloc_hs",
                value_num=88.5,
                unit="pct",
                effective_date="2026-12-01",
                published_at="2026-12-01",
                fetched_at=ts,
                raw_record_id=raw.id,
                source_record_id="alloc:hs",
            )
        )

        # Two monthly PDR snapshots: EXITA exits, ENJSA grows
        e_a1 = Edge.create(
            src_entity_id=fund.id,
            dst_entity_id=comp_a.id,
            relation_type="HOLDS",
            valid_from="2026-10-31",
            published_at="2026-11-05",
            fetched_at=ts,
            source_scope="snapshot",
            raw_record_id=raw.id,
            evidence_scope="pdr:10",
        )
        e_b1 = Edge.create(
            src_entity_id=fund.id,
            dst_entity_id=comp_b.id,
            relation_type="HOLDS",
            valid_from="2026-10-31",
            published_at="2026-11-05",
            fetched_at=ts,
            source_scope="snapshot",
            raw_record_id=raw.id,
            evidence_scope="pdr:10",
        )
        e_a2 = Edge.create(
            src_entity_id=fund.id,
            dst_entity_id=comp_a.id,
            relation_type="HOLDS",
            valid_from="2026-11-30",
            published_at="2026-12-05",
            fetched_at=ts,
            source_scope="snapshot",
            raw_record_id=raw.id,
            evidence_scope="pdr:11",
        )
        for ed in (e_a1, e_b1, e_a2):
            edg_repo.upsert(ed)
        obs_list.extend(
            [
                Observation.create(
                    subject_type="edge",
                    subject_id=e_a1.id,
                    metric_name="portfolio_weight_pct",
                    value_num=60.0,
                    unit="pct",
                    effective_date="2026-10-31",
                    published_at="2026-11-05",
                    fetched_at=ts,
                    raw_record_id=raw.id,
                    source_record_id="p1a",
                ),
                Observation.create(
                    subject_type="edge",
                    subject_id=e_b1.id,
                    metric_name="portfolio_weight_pct",
                    value_num=40.0,
                    unit="pct",
                    effective_date="2026-10-31",
                    published_at="2026-11-05",
                    fetched_at=ts,
                    raw_record_id=raw.id,
                    source_record_id="p1b",
                ),
                Observation.create(
                    subject_type="edge",
                    subject_id=e_a2.id,
                    metric_name="portfolio_weight_pct",
                    value_num=90.0,
                    unit="pct",
                    effective_date="2026-11-30",
                    published_at="2026-12-05",
                    fetched_at=ts,
                    raw_record_id=raw.id,
                    source_record_id="p2a",
                ),
            ]
        )
        obs_repo.upsert_many(obs_list)

        # One KAP ODA disclosure + one matching SPK item
        ev_oda = Event.create(
            event_type="disclosure",
            title="ENJSA · Yeni Yatırım",
            summary="[Yeni İş İlişkisi] Sözleşme imzalandı",
            primary_entity_id=comp_a.id,
            effective_date="2026-11-12",
            published_at="2026-11-12",
            fetched_at=ts,
            raw_record_id=raw.id,
            adapter_id="tr_kap_oda",
            source_record_id="oda:1",
            content_hash="h1",
        )
        evd_oda = Evidence.create(
            adapter_id="tr_kap_oda",
            source_url="https://kap.example/1",
            published_at="2026-11-12",
            fetched_at=ts,
            raw_excerpt="Sözleşme imzalandı",
        )
        evt_repo.upsert(ev_oda)
        evd_repo.upsert(evd_oda)
        evd_repo.link_record("event", ev_oda.id, evd_oda.id)

        ev_spk = Event.create(
            event_type="bulletin_item",
            title="SPK 2026/88 · A.2 Borçlanma",
            summary="Enerjisa Enerji AŞ tahvil ihracı",
            primary_entity_id=None,
            effective_date="2026-11-20",
            published_at="2026-11-20",
            fetched_at=ts,
            raw_record_id=raw.id,
            adapter_id="tr_spk",
            source_record_id="spk:88",
            content_hash="h2",
        )
        evd_spk = Evidence.create(
            adapter_id="tr_spk",
            source_url="https://spk.example/88",
            published_at="2026-11-20",
            fetched_at=ts,
            raw_excerpt="Enerjisa Enerji AŞ tahvil ihracı",
        )
        evt_repo.upsert(ev_spk)
        evd_repo.upsert(evd_spk)
        evd_repo.link_record("event", ev_spk.id, evd_spk.id)
    finally:
        conn.close()


def test_analyze_rich_json_markdown_and_no_save(tmp_path: Path) -> None:
    paths = WorkspacePaths(tmp_path / "ws")
    _seed_synthetic_workspace(paths)
    runner = CliRunner()

    # --no-save must NOT populate derived_metrics
    no_save_res = runner.invoke(
        app,
        ["analyze", "TST", "--no-save", "--workspace", str(paths.root)],
    )
    assert no_save_res.exit_code == 0
    assert "TST" in no_save_res.stdout
    assert "TRETEST00099" in no_save_res.stdout
    assert "EXITA" in no_save_res.stdout
    assert "ENJSA" in no_save_res.stdout

    ro = open_readonly_connection(paths.db_path)
    try:
        assert ro.execute("SELECT COUNT(*) FROM derived_metrics").fetchone()[0] == 0
    finally:
        ro.close()

    # Default run saves derived_metrics while keeping edges strictly untouched (3 edges).
    rich_res = runner.invoke(app, ["analyze", "TST", "6m", "--workspace", str(paths.root)])
    assert rich_res.exit_code == 0
    ro = open_readonly_connection(paths.db_path)
    try:
        assert ro.execute("SELECT COUNT(*) FROM derived_metrics").fetchone()[0] >= 6
        assert ro.execute("SELECT COUNT(*) FROM edges").fetchone()[0] == 3
    finally:
        ro.close()

    # JSON output parses cleanly and includes SPK match + warning
    json_res = runner.invoke(
        app,
        ["analyze", "TST", "--format", "json", "--no-save", "--workspace", str(paths.root)],
    )
    assert json_res.exit_code == 0
    payload = json.loads(json_res.stdout)
    assert payload["fund_code"] == "TST"
    assert len(payload["monthly_diffs"]) == 1
    assert payload["warnings"] and "TRETEST00099" in payload["warnings"][0]
    enjsa_chain = next(c for c in payload["event_chains"] if c["ticker"] == "ENJSA")
    assert enjsa_chain["spk_matched_count"] == 1
    assert enjsa_chain["disclosure_count"] == 1

    # Markdown export via --out
    md_path = tmp_path / "report.md"
    md_res = runner.invoke(
        app,
        [
            "analyze",
            "TST",
            "--format",
            "markdown",
            "--out",
            str(md_path),
            "--no-save",
            "--workspace",
            str(paths.root),
        ],
    )
    assert md_res.exit_code == 0
    md_text = md_path.read_text(encoding="utf-8")
    assert "# mergen · TST" in md_text
    assert "SPK 2026/88" in md_text
