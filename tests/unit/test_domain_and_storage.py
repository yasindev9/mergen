"""Unit tests for deterministic IDs, Turkish normalization, and SQLite storage."""

from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

from mergen.cli.app import app
from mergen.config import WorkspacePaths
from mergen.domain import (
    Edge,
    Entity,
    EntityAlias,
    Event,
    Evidence,
    Observation,
    RawRecord,
    ReadOnlyViolationError,
    deterministic_id,
    normalize_name_tr,
)
from mergen.storage import (
    EdgeRepository,
    EntityRepository,
    EventRepository,
    EvidenceRepository,
    ObservationRepository,
    RawRecordRepository,
    check_schema_version,
    init_database,
    open_readonly_connection,
    open_write_connection,
)


def test_deterministic_id_and_turkish_normalization() -> None:
    id_a = deterministic_id("obs", "RBH", "2026-12-23", "nav_price")
    id_b = deterministic_id("obs", " RBH ", "2026-12-23", "nav_price")
    id_c = deterministic_id("obs", "RBH", "2026-12-22", "nav_price")
    assert id_a == id_b
    assert id_a != id_c
    assert id_a.startswith("obs_")

    assert normalize_name_tr("İSTANBUL TEKNOLOJİ A.Ş.") == "istanbul teknoloji"
    assert normalize_name_tr("IĞDIR ENERJİ LTD. ŞTİ.") == "ığdır enerji"


def test_init_database_is_idempotent(tmp_path: Path) -> None:
    db_path = tmp_path / "workspace.db"
    created_first, applied_first = init_database(db_path)
    assert created_first is True
    assert applied_first == ["0001_initial"]

    conn = open_write_connection(db_path)
    try:
        entity = Entity.create(
            entity_type="fund",
            canonical_name="Örnek Katılım Fonu",
            primary_code="TST",
            created_at="2026-12-24T00:00:00+00:00",
        )
        EntityRepository(conn).upsert(entity)
    finally:
        conn.close()

    created_second, applied_second = init_database(db_path)
    assert created_second is False
    assert applied_second == []

    ro_conn = open_readonly_connection(db_path)
    try:
        check_schema_version(ro_conn)
        found = EntityRepository(ro_conn).find_by_code("TST")
        assert found is not None
        assert found.id == entity.id
    finally:
        ro_conn.close()


def test_full_record_lifecycle_bitemporal_fts_and_unmerge(tmp_path: Path) -> None:
    db_path = tmp_path / "workspace.db"
    init_database(db_path)

    conn = open_write_connection(db_path)
    try:
        raw_repo = RawRecordRepository(conn)
        ent_repo = EntityRepository(conn)
        evt_repo = EventRepository(conn)
        edg_repo = EdgeRepository(conn)
        obs_repo = ObservationRepository(conn)
        evd_repo = EvidenceRepository(conn)

        raw = RawRecord.create(
            adapter_id="synthetic",
            slot="fund_data",
            source_record_id="pdr-2026-11",
            source_url="https://example.invalid/pdr/2026-11",
            payload_format="json",
            payload='{"fund": "TST", "holding": "ORNEK", "weight": 7.1}',
            effective_date="2026-11-30",
            published_at="2026-12-04",
            fetched_at="2026-12-24T10:00:00+00:00",
        )
        assert raw_repo.upsert(raw) is True
        # Repeating the exact same record must be a no-op
        assert raw_repo.upsert(raw) is False

        fund = Entity.create(
            entity_type="fund",
            canonical_name="Örnek Fon",
            primary_code="TST",
            created_from_raw_id=raw.id,
            created_at=raw.fetched_at,
        )
        comp = Entity.create(
            entity_type="company",
            canonical_name="Örnek Sanayi A.Ş.",
            primary_code="ORNEK",
            created_from_raw_id=raw.id,
            created_at=raw.fetched_at,
        )
        comp_dup = Entity.create(
            entity_type="company",
            canonical_name="ORNEK SANAYI",
            created_from_raw_id=raw.id,
            created_at=raw.fetched_at,
        )
        ent_repo.upsert(fund)
        ent_repo.upsert(comp)
        ent_repo.upsert(comp_dup)

        # Reversible merge & unmerge
        alias = EntityAlias.create(
            source_entity_id=comp_dup.id,
            canonical_entity_id=comp.id,
            alias_text="ORNEK SANAYI",
            match_method="rapidfuzz",
            match_score=0.95,
            created_at=raw.fetched_at,
        )
        ent_repo.add_alias(alias)
        assert ent_repo.resolve_canonical_id(comp_dup.id) == comp.id
        assert ent_repo.deactivate_alias(alias.id) is True
        assert ent_repo.resolve_canonical_id(comp_dup.id) == comp_dup.id

        # Bitemporal events (one before as_of, one after)
        evt_early = Event.create(
            event_type="portfolio_report",
            title="Kasım Portföy Raporu",
            published_at="2026-12-04",
            fetched_at=raw.fetched_at,
            raw_record_id=raw.id,
            adapter_id="synthetic",
            source_record_id="pdr-2026-11",
            content_hash=raw.content_hash,
            primary_entity_id=fund.id,
            effective_date="2026-11-30",
        )
        evt_late = Event.create(
            event_type="disclosure",
            title="Aralık Bildirimi",
            published_at="2026-12-20",
            fetched_at=raw.fetched_at,
            raw_record_id=raw.id,
            adapter_id="synthetic",
            source_record_id="oda-2026-12",
            content_hash=raw.content_hash,
            primary_entity_id=fund.id,
            effective_date="2026-12-20",
        )
        evt_repo.upsert(evt_early)
        evt_repo.upsert(evt_late)

        early_ids = [e.id for e in evt_repo.list_for_entity(fund.id, as_of="2026-12-10")]
        assert early_ids == [evt_early.id]
        assert len(evt_repo.list_for_entity(fund.id, as_of="2026-12-24")) == 2

        edge = Edge.create(
            src_entity_id=fund.id,
            dst_entity_id=comp.id,
            relation_type="HOLDS",
            valid_from="2026-11-30",
            published_at="2026-12-04",
            fetched_at=raw.fetched_at,
            source_scope="snapshot",
            raw_record_id=raw.id,
            evidence_scope="pdr-2026-11",
        )
        edg_repo.upsert(edge)

        obs = Observation.create(
            subject_type="edge",
            subject_id=edge.id,
            metric_name="portfolio_weight_pct",
            value_num=7.1,
            unit="pct",
            effective_date="2026-11-30",
            published_at="2026-12-04",
            fetched_at=raw.fetched_at,
            raw_record_id=raw.id,
            source_record_id="pdr-2026-11",
        )
        assert obs_repo.upsert_many([obs, obs]) == 1

        evd_1 = Evidence.create(
            adapter_id="synthetic",
            source_url="https://example.invalid/pdr/2026-11",
            published_at="2026-12-04",
            fetched_at=raw.fetched_at,
            raw_excerpt="ORNEK SANAYI %7,1 ağırlık",
        )
        evd_2 = Evidence.create(
            adapter_id="synthetic",
            source_url="https://example.invalid/spk/2026-90",
            published_at="2026-12-05",
            fetched_at=raw.fetched_at,
            raw_excerpt="İlgili rapor ikinci kaynak doğrulaması",
        )
        evd_repo.upsert(evd_1)
        evd_repo.upsert(evd_2)
        evd_repo.link_record("event", evt_early.id, evd_1.id)
        evd_repo.link_record("event", evt_early.id, evd_2.id)

        assert len(evd_repo.get_for_record("event", evt_early.id)) == 2
        assert [e.id for e in ent_repo.search_fts("TST")] == [fund.id]
    finally:
        conn.close()


def test_readonly_connection_blocks_writes(tmp_path: Path) -> None:
    db_path = tmp_path / "workspace.db"
    init_database(db_path)

    ro_conn = open_readonly_connection(db_path)
    try:
        entity = Entity.create(
            entity_type="fund",
            canonical_name="Blocked Write Test",
            primary_code="BLK",
            created_at="2026-12-24T00:00:00+00:00",
        )
        with pytest.raises(ReadOnlyViolationError):
            EntityRepository(ro_conn).upsert(entity)
    finally:
        ro_conn.close()


def test_cli_init_and_help(tmp_path: Path) -> None:
    runner = CliRunner()
    ws = tmp_path / "ws"

    res_help = runner.invoke(app, ["help"])
    assert res_help.exit_code == 0
    assert "init [--workspace PATH]" in res_help.stdout

    res_init_1 = runner.invoke(app, ["init", "--workspace", str(ws)])
    assert res_init_1.exit_code == 0
    paths = WorkspacePaths(ws)
    assert paths.db_path.exists()
    assert paths.config_path.exists()
    assert paths.imports_dir.is_dir()

    res_init_2 = runner.invoke(app, ["init", "--workspace", str(ws)])
    assert res_init_2.exit_code == 0
    assert "Workspace already initialized" in res_init_2.stdout
