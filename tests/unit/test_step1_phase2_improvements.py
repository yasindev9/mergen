"""Unit & offline integration tests for Faz 2 Step 1 (KAP days, as_of note, market PPK, profile)."""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

import httpx
import pytest
import yaml

from mergen.adapters.base import AdapterManifest
from mergen.adapters.tr.kap import adapter as kap_mod
from mergen.analysis.fund_metrics import (
    TimePoint,
    compute_structural_profile,
    detect_flow_investor_divergences,
)
from mergen.config import WorkspacePaths
from mergen.domain.models import Entity, Event, Evidence, Observation, RawRecord
from mergen.pipeline.analyze_service import _build_cost_context
from mergen.pipeline.market_service import get_market_snapshot
from mergen.storage import (
    EntityRepository,
    EventRepository,
    EvidenceRepository,
    ObservationRepository,
    RawRecordRepository,
    init_database,
    open_readonly_connection,
    open_write_connection,
)


def _kap_manifest() -> AdapterManifest:
    data = yaml.safe_load((Path(kap_mod.__file__).parent / "manifest.yaml").read_text("utf-8"))
    return AdapterManifest.model_validate(data)


def test_kap_pdr_days_looks_back_from_today_and_warns_above_365(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        seen_urls.append(url)
        if "/tr/fund-detail/AAA" in url:
            return httpx.Response(
                200,
                text='{"profilData":{"kapLink":"https://www.kap.org.tr/tr/fon-bilgileri/genel/aaa"}}',
            )
        if "/tr/fon-bilgileri/genel/aaa" in url:
            return httpx.Response(
                200,
                text='{"generalInfo":{"objId":"4028328d65442dfb0165b3cb827867e4"}}',
            )
        if "/filter/FILTERYFBF/" in url:
            return httpx.Response(200, json=[])
        return httpx.Response(404)

    class _FakeDate(date):
        @classmethod
        def today(cls) -> _FakeDate:
            return cls(2026, 12, 30)

    monkeypatch.setattr(kap_mod, "date", _FakeDate)
    adapter = kap_mod.KapPdrAdapter(_kap_manifest(), transport=httpx.MockTransport(handler))

    # Historical window 2026-06-01..2026-06-30: until-since=29, but today-since=212 -> 247 days!
    list(
        adapter.fetch_raw(
            since=date(2026, 6, 1),
            until=date(2026, 6, 30),
            fund_code="AAA",
        )
    )
    list_url_1 = next(u for u in seen_urls if "/filter/FILTERYFBF/" in u)
    assert list_url_1.endswith("/247")

    # Older window >365 days from today -> clamped to 365 and warns clearly.
    seen_urls.clear()
    logs: list[str] = []
    list(
        adapter.fetch_raw(
            since=date(2025, 10, 1),
            until=date(2025, 12, 31),
            fund_code="AAA",
            on_progress=logs.append,
        )
    )
    list_url_2 = next(u for u in seen_urls if "/filter/FILTERYFBF/" in u)
    assert list_url_2.endswith("/365")
    assert any("365 gün" in msg for msg in logs)


def test_build_cost_context_keeps_future_fee_none_and_adds_reference_note(
    tmp_path: Path,
) -> None:
    paths = WorkspacePaths(tmp_path / "ws")
    paths.ensure_layout(write_default_config=True)
    init_database(paths.db_path)

    with open_write_connection(paths.db_path) as conn:
        raw_repo = RawRecordRepository(conn)
        ent_repo = EntityRepository(conn)
        obs_repo = ObservationRepository(conn)
        evi_repo = EvidenceRepository(conn)

        raw = RawRecord.create(
            adapter_id="tr_kap",
            slot="disclosure",
            source_record_id="fund_meta:ZZZ:1",
            source_url="https://www.kap.org.tr/tr/fon-bilgileri/genel/zzz",
            payload_format="json",
            payload='{"kind":"fund_meta","fund_code":"ZZZ"}',
            effective_date="2026-12-30",
            published_at="2026-12-30",
            fetched_at="2026-12-30T10:00:00Z",
        )
        raw_repo.upsert(raw)

        fund = Entity.create(entity_type="fund", primary_code="ZZZ", canonical_name="ÖRNEK FON")
        ent_repo.upsert(fund)
        obs = Observation.create(
            subject_type="entity",
            subject_id=fund.id,
            metric_name="mgmt_fee_annual_pct",
            value_num=1.95,
            unit="pct",
            effective_date="2026-12-30",
            published_at="2026-12-30",
            fetched_at="2026-12-30T10:00:00Z",
            raw_record_id=raw.id,
            source_record_id=raw.source_record_id,
        )
        obs_repo.upsert_many([obs])
        evi = Evidence.create(
            adapter_id="tr_kap",
            source_url="https://www.kap.org.tr/tr/fon-bilgileri/genel/zzz",
            published_at="2026-12-30",
            fetched_at="2026-12-30T10:00:00Z",
            raw_excerpt="yönetim ücreti: %1.95",
        )
        evi_repo.upsert(evi)
        evi_repo.link_record("observation", obs.id, evi.id)

    ro = open_readonly_connection(paths.db_path)
    try:
        ctx_past = _build_cost_context(
            ro,
            fund_id=fund.id,
            fund_name=fund.canonical_name,
            profile_key="equity",
            nav_pct_change=10.0,
            window_start="2026-06-01",
            window_end="2026-09-01",
            as_of_iso="2026-09-01",
        )
        assert ctx_past.mgmt_fee_annual_pct is None
        assert ctx_past.cost_note is not None
        assert "2026-09-01" in ctx_past.cost_note
        assert "2026-12-30" in ctx_past.cost_note
        assert "%1.95" in ctx_past.cost_note

        ctx_curr = _build_cost_context(
            ro,
            fund_id=fund.id,
            fund_name=fund.canonical_name,
            profile_key="equity",
            nav_pct_change=10.0,
            window_start="2026-06-01",
            window_end="2026-12-30",
            as_of_iso="2026-12-30",
        )
        assert ctx_curr.mgmt_fee_annual_pct == pytest.approx(1.95)
        assert ctx_curr.cost_note is not None
        assert "Bu as_of tarihi" not in ctx_curr.cost_note
    finally:
        ro.close()


def test_market_snapshot_includes_ppk_aofm_and_cpi_summary(tmp_path: Path) -> None:
    paths = WorkspacePaths(tmp_path / "ws")
    paths.ensure_layout(write_default_config=True)
    init_database(paths.db_path)

    with open_write_connection(paths.db_path) as conn:
        raw_repo = RawRecordRepository(conn)
        ent_repo = EntityRepository(conn)
        obs_repo = ObservationRepository(conn)
        ev_repo = EventRepository(conn)
        evi_repo = EvidenceRepository(conn)

        raw = RawRecord.create(
            adapter_id="tr_evds",
            slot="eod_market",
            source_record_id="evds:macro:1",
            source_url="https://evds3.tcmb.gov.tr/test",
            payload_format="json",
            payload="{}",
            effective_date="2026-12-29",
            published_at="2026-12-29",
            fetched_at="2026-12-30T10:00:00Z",
        )
        raw_repo.upsert(raw)

        aofm = Entity.create(
            entity_type="macro_series", primary_code="TP.APIFON4", canonical_name="AOFM"
        )
        cpi = Entity.create(
            entity_type="macro_series", primary_code="TP.TUKFIY2025.GENEL", canonical_name="TÜFE"
        )
        tcmb = Entity.create(entity_type="institution", primary_code="TCMB", canonical_name="TCMB")
        ent_repo.upsert(aofm)
        ent_repo.upsert(cpi)
        ent_repo.upsert(tcmb)

        obs_list: list[Observation] = []
        for d, val in [("2026-12-28", 38.0), ("2026-12-29", 38.5)]:
            obs_list.append(
                Observation.create(
                    subject_type="entity",
                    subject_id=aofm.id,
                    metric_name="policy_rate_pct",
                    value_num=val,
                    unit="pct",
                    effective_date=d,
                    published_at=d,
                    fetched_at="2026-12-30T10:00:00Z",
                    raw_record_id=raw.id,
                    source_record_id=f"aofm:{d}",
                )
            )
        for d, val in [("2026-10-31", 100.0), ("2026-11-30", 102.0)]:
            obs_list.append(
                Observation.create(
                    subject_type="entity",
                    subject_id=cpi.id,
                    metric_name="cpi_index",
                    value_num=val,
                    unit="index",
                    effective_date=d,
                    published_at=d,
                    fetched_at="2026-12-30T10:00:00Z",
                    raw_record_id=raw.id,
                    source_record_id=f"cpi:{d}",
                )
            )
        obs_repo.upsert_many(obs_list)

        ev_dec = Event.create(
            event_type="regulatory_decision",
            title="TCMB PPK Faiz Kararı (2026-12-10)",
            summary="Karar",
            primary_entity_id=tcmb.id,
            effective_date="2026-12-10",
            published_at="2026-12-10",
            fetched_at="2026-12-30T10:00:00Z",
            raw_record_id=raw.id,
            adapter_id="tr_tcmb_ppk",
            source_record_id="ppk:2026-12-10:rate",
            content_hash=raw.content_hash,
        )
        ev_sum = Event.create(
            event_type="regulatory_decision",
            title="TCMB PPK Toplantı Özeti (2026-12-17)",
            summary="Özet",
            primary_entity_id=tcmb.id,
            effective_date="2026-12-17",
            published_at="2026-12-17",
            fetched_at="2026-12-30T10:00:00Z",
            raw_record_id=raw.id,
            adapter_id="tr_tcmb_ppk",
            source_record_id="ppk:2026-12-17:summary",
            content_hash=raw.content_hash,
        )
        ev_repo.upsert(ev_dec)
        ev_repo.upsert(ev_sum)
        evi = Evidence.create(
            adapter_id="tr_tcmb_ppk",
            source_url="https://www.tcmb.gov.tr/ppk/2026",
            published_at="2026-12-10",
            fetched_at="2026-12-30T10:00:00Z",
            raw_excerpt="PPK karar",
        )
        evi_repo.upsert(evi)
        evi_repo.link_record("event", ev_dec.id, evi.id)

    snap = get_market_snapshot(paths, sync_first=False)
    assert snap.ppk is not None
    assert snap.ppk.latest_decision_date == "2026-12-10"
    assert snap.ppk.latest_summary_date == "2026-12-17"
    assert snap.ppk.source_url == "https://www.tcmb.gov.tr/ppk/2026"
    assert snap.latest_aofm_pct == pytest.approx(38.5)
    assert snap.latest_cpi_mom_pct == pytest.approx(2.0)


def test_structural_profile_and_flow_divergence_and_rule() -> None:
    start = date(2026, 1, 2)
    nav_pts: list[TimePoint] = []
    aum_pts: list[TimePoint] = []
    inv_pts: list[TimePoint] = []

    nav = 100.0
    aum = 1_000_000_000.0
    inv = 10_000.0
    # 25 synthetic days: tiny alternating flows (0.1% AUM) + 1 quiet 0.4% spike (no flag)
    # + 1 genuine -10% outflow with +500 investors (MUST flag).
    for i in range(26):
        d_iso = (start + timedelta(days=i)).isoformat()
        if i == 0:
            pass
        elif i == 15:
            # Tiny 0.4% outflow with +20 investors -> |MAD z| > 2.5, but < 2% AUM -> NO flag!
            nav *= 1.005
            aum = aum * 1.005 - 4_000_000.0
            inv += 20
        elif i == 22:
            # Massive -10% outflow with +500 investors -> MUST flag!
            nav *= 1.005
            aum = aum * 1.005 - 100_000_000.0
            inv += 500
        else:
            nav *= 1.01 if i % 2 == 0 else 0.995
            flow = 1_000_000.0 if i % 2 == 0 else -500_000.0
            aum = aum * (1.01 if i % 2 == 0 else 0.995) + flow
            inv += 5 if flow > 0 else -5
        nav_pts.append(TimePoint(d_iso, nav))
        aum_pts.append(TimePoint(d_iso, aum))
        inv_pts.append(TimePoint(d_iso, inv))

    # Append a 0-TL halt day; must be ignored by positive-day %, volatility, and divergence.
    halt_iso = (start + timedelta(days=30)).isoformat()
    nav_pts.append(TimePoint(halt_iso, 0.0))
    aum_pts.append(TimePoint(halt_iso, 0.0))
    inv_pts.append(TimePoint(halt_iso, inv))

    count, days = detect_flow_investor_divergences(nav_pts, aum_pts, inv_pts)
    assert count == 1
    assert days[0].effective_date == (start + timedelta(days=22)).isoformat()
    assert days[0].investor_delta == 500
    assert days[0].flow_pct_aum < -9.0
    assert days[0].mad_zscore is not None and abs(days[0].mad_zscore) >= 2.5

    sp = compute_structural_profile(
        nav_pts,
        aum_pts,
        inv_pts,
        max_single_holding=("TEST", 25.4),
    )
    assert sp.total_return_days == 25
    assert sp.positive_day_pct is not None and 50.0 < sp.positive_day_pct < 70.0
    assert sp.daily_volatility_pct is not None and sp.daily_volatility_pct > 0.0
    assert sp.max_single_holding_code == "TEST"
    assert sp.max_single_holding_pct == pytest.approx(25.4)
    assert sp.divergence_count == 1
