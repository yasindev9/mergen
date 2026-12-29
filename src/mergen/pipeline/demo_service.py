"""Deterministic offline synthetic demo workspace generator (zero real market data)."""

from __future__ import annotations

import json
import math
import shutil
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path

from mergen.config import WorkspacePaths, resolve_workspace_path
from mergen.domain.errors import ConfigError
from mergen.domain.models import (
    Edge,
    Entity,
    EntityAlias,
    Event,
    Evidence,
    Observation,
    RawRecord,
    SyncRun,
    SyncState,
    utc_now_iso,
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
    open_write_connection,
)

_DEMO_FETCHED_AT = "2026-12-01T09:00:00+00:00"
_BASE_URL = "https://synthetic.example.invalid"


@dataclass(frozen=True)
class DemoSummary:
    """Summary returned after building a synthetic offline demo workspace."""

    workspace_dir: Path
    db_path: Path
    funds: tuple[str, ...]
    trading_days: int
    snapshots: int
    events_created: int
    observations_created: int


def _weekdays(start: date, end: date) -> list[date]:
    days: list[date] = []
    cur = start
    while cur <= end:
        if cur.weekday() < 5:
            days.append(cur)
        cur += timedelta(days=1)
    return days


def build_demo_workspace(target_dir: Path, *, force: bool = False) -> DemoSummary:
    """Create a fully synthetic, offline-ready workspace for testing `analyze`/`compare`/`mcp`.

    Every fund, ticker, event, and numeric series is purely fictional and clearly marked
    as `[KURGUSAL DEMO]`; no real market data or network calls are used.
    """
    paths: WorkspacePaths = resolve_workspace_path(target_dir)
    if paths.db_path.exists():
        if not force:
            raise ConfigError(
                f"Hedef dizinde zaten bir veritabanı var: {paths.db_path}. "
                "Üzerine yazmak için `--force` kullanın veya başka bir `--out` yolu verin."
            )
        for suffix in ("", "-wal", "-shm"):
            candidate = Path(str(paths.db_path) + suffix)
            if candidate.exists():
                candidate.unlink()
        if paths.cache_dir.exists():
            shutil.rmtree(paths.cache_dir, ignore_errors=True)

    paths.ensure_layout(write_default_config=True)
    init_database(paths.db_path)

    days = _weekdays(date(2026, 9, 1), date(2026, 11, 30))
    conn = open_write_connection(paths.db_path)
    try:
        raw_repo = RawRecordRepository(conn)
        ent_repo = EntityRepository(conn)
        edge_repo = EdgeRepository(conn)
        ev_repo = EventRepository(conn)
        obs_repo = ObservationRepository(conn)
        evd_repo = EvidenceRepository(conn)
        state_repo = SyncStateRepository(conn)

        conn.execute("BEGIN IMMEDIATE;")

        raw_seed = RawRecord.create(
            adapter_id="tr_tefas",
            slot="fund_data",
            source_record_id="demo:seed:tefas",
            source_url=f"{_BASE_URL}/tefas/demo",
            payload_format="json",
            payload=json.dumps({"synthetic": True, "label": "KURGUSAL DEMO"}, ensure_ascii=False),
            effective_date="2026-11-30",
            published_at="2026-11-30",
            fetched_at=_DEMO_FETCHED_AT,
        )
        raw_evds = RawRecord.create(
            adapter_id="tr_evds",
            slot="eod_market",
            source_record_id="demo:seed:evds",
            source_url=f"{_BASE_URL}/evds/demo",
            payload_format="json",
            payload=json.dumps({"synthetic": True}, ensure_ascii=False),
            effective_date="2026-11-30",
            published_at="2026-11-30",
            fetched_at=_DEMO_FETCHED_AT,
        )
        raw_pdr = RawRecord.create(
            adapter_id="tr_kap",
            slot="fund_data",
            source_record_id="demo:seed:pdr",
            source_url=f"{_BASE_URL}/kap/pdr/demo",
            payload_format="json",
            payload=json.dumps(
                {"synthetic": True, "extraction_method": "pdfplumber"}, ensure_ascii=False
            ),
            effective_date="2026-11-30",
            published_at="2026-12-01",
            fetched_at=_DEMO_FETCHED_AT,
        )
        raw_oda = RawRecord.create(
            adapter_id="tr_kap_oda",
            slot="disclosure",
            source_record_id="demo:seed:oda",
            source_url=f"{_BASE_URL}/kap/oda/demo",
            payload_format="json",
            payload=json.dumps({"synthetic": True}, ensure_ascii=False),
            effective_date="2026-11-12",
            published_at="2026-11-12",
            fetched_at=_DEMO_FETCHED_AT,
        )
        raw_spk = RawRecord.create(
            adapter_id="tr_spk",
            slot="regulatory",
            source_record_id="demo:seed:spk",
            source_url=f"{_BASE_URL}/spk/2026-99-demo.pdf",
            payload_format="pdf_text",
            payload="[KURGUSAL DEMO] Örnek SPK bülten metni.",
            effective_date="2026-10-22",
            published_at="2026-10-22",
            fetched_at=_DEMO_FETCHED_AT,
        )
        for rr in (raw_seed, raw_evds, raw_pdr, raw_oda, raw_spk):
            raw_repo.upsert(rr)

        # Fictional funds
        demo1 = Entity.create(
            entity_type="fund",
            canonical_name="ÖRNEK KATILIM HİSSE SENEDİ FONU (KURGUSAL)",
            primary_code="DEMO1",
            created_from_raw_id=raw_seed.id,
            created_at=_DEMO_FETCHED_AT,
        )
        demo2 = Entity.create(
            entity_type="fund",
            canonical_name="ÖRNEK KLASİK HİSSE SENEDİ FONU (KURGUSAL)",
            primary_code="DEMO2",
            created_from_raw_id=raw_seed.id,
            created_at=_DEMO_FETCHED_AT,
        )
        demopp = Entity.create(
            entity_type="fund",
            canonical_name="ÖRNEK PARA PİYASASI TL FONU (KURGUSAL)",
            primary_code="DEMOPP",
            created_from_raw_id=raw_seed.id,
            created_at=_DEMO_FETCHED_AT,
        )
        for fund_ent, isin in (
            (demo1, "TRYDEMO00011"),
            (demo2, "TRYDEMO00029"),
            (demopp, "TRYDEMO00037"),
        ):
            ent_repo.upsert(fund_ent)
            ent_repo.add_alias(
                EntityAlias.create(
                    source_entity_id=fund_ent.id,
                    canonical_entity_id=fund_ent.id,
                    alias_text=isin,
                    match_method="exact_code",
                    match_score=1.0,
                    created_at=_DEMO_FETCHED_AT,
                )
            )

        # Fictional companies (valid 12-char TRE keys)
        companies: dict[str, Entity] = {}
        for ticker, name, isin in (
            ("ORNA", "ÖRNEK TEKNOLOJİ A.Ş. (KURGUSAL)", "TREORNA00011"),
            ("ORNB", "ÖRNEK ENERJİ A.Ş. (KURGUSAL)", "TREORNB00022"),
            ("ORNC", "ÖRNEK PERAKENDE A.Ş. (KURGUSAL)", "TREORNC00033"),
            ("ORND", "ÖRNEK LOJİSTİK A.Ş. (KURGUSAL)", "TREORND00044"),
            ("ORNE", "ÖRNEK SAĞLIK A.Ş. (KURGUSAL)", "TREORNE00055"),
        ):
            ent = Entity.create(
                entity_type="company",
                canonical_name=name,
                primary_code=ticker,
                unique_key=isin,
                created_from_raw_id=raw_pdr.id,
                created_at=_DEMO_FETCHED_AT,
            )
            ent_repo.upsert(ent)
            ent_repo.add_alias(
                EntityAlias.create(
                    source_entity_id=ent.id,
                    canonical_entity_id=ent.id,
                    alias_text=isin,
                    match_method="exact_code",
                    match_score=1.0,
                    created_at=_DEMO_FETCHED_AT,
                )
            )
            companies[ticker] = ent

        # Fictional benchmark index entities
        idx_g = Entity.create(
            entity_type="index",
            canonical_name="BIST 100 Getiri (Kurgusal Demo)",
            primary_code="TP.MK.G.BILESIK",
            created_from_raw_id=raw_evds.id,
            created_at=_DEMO_FETCHED_AT,
        )
        idx_f = Entity.create(
            entity_type="index",
            canonical_name="BIST 100 Fiyat (Kurgusal Demo)",
            primary_code="TP.MK.F.BILESIK",
            created_from_raw_id=raw_evds.id,
            created_at=_DEMO_FETCHED_AT,
        )
        idx_tum = Entity.create(
            entity_type="index",
            canonical_name="BIST Tüm-100 Getiri (Kurgusal Demo)",
            primary_code="TP.MK.G.BILESIK.TUM",
            created_from_raw_id=raw_evds.id,
            created_at=_DEMO_FETCHED_AT,
        )
        idx_aofm = Entity.create(
            entity_type="macro_series",
            canonical_name="TCMB AOFM (Kurgusal Demo)",
            primary_code="TP.APIFON4",
            created_from_raw_id=raw_evds.id,
            created_at=_DEMO_FETCHED_AT,
        )
        for ie in (idx_g, idx_f, idx_tum, idx_aofm):
            ent_repo.upsert(ie)

        # Generate deterministic synthetic daily market + fund series (lag=+1 alignment).
        obs_items: list[Observation] = []
        idx_ret: list[float] = []
        idx_val_g = 10_000.0
        idx_val_f = 9_200.0
        idx_val_tum = 18_000.0

        d1_nav = 10.0
        d1_aum = 200_000_000.0
        d1_inv = 5_000.0

        d2_nav = 25.0
        d2_aum = 450_000_000.0
        d2_inv = 11_000.0

        pp_nav = 1.50
        pp_aum = 300_000_000.0
        pp_inv = 8_000.0

        for i, day in enumerate(days):
            d_iso = day.isoformat()
            wave = 0.008 * math.sin(i * 0.45) + 0.004 * math.cos(i * 0.9)
            if i == 25:
                wave = -0.028  # clear synthetic market dip
            idx_ret.append(wave)
            if i > 0:
                idx_val_g *= 1.0 + wave
                idx_val_f *= 1.0 + (wave * 0.96)
                idx_val_tum *= 1.0 + (wave * 1.15)
                # TEFAS reflects prior trading day's close (lag=+1).
                prev_mkt = idx_ret[i - 1]
                d1_nav *= 1.0 + (0.92 * prev_mkt) + 0.0007
                d2_nav *= 1.0 + (0.98 * prev_mkt) + 0.0004
                pp_nav *= 1.0 + 0.0014

                flow_spike = -24_000_000.0 if i == 40 else (18_000_000.0 if i == 50 else 0.0)
                inv_spike = -95.0 if i == 40 else (65.0 if i == 50 else 0.0)
                d1_aum = max(
                    50_000_000.0,
                    d1_aum * (1.0 + 0.92 * prev_mkt) + 450_000.0 + flow_spike,
                )
                d1_inv = max(1_000.0, d1_inv + 6.0 + inv_spike)
                d2_aum = max(80_000_000.0, d2_aum * (1.0 + 0.98 * prev_mkt) + 200_000.0)
                d2_inv = max(1_000.0, d2_inv + 4.0)
                pp_aum += 2_200_000.0
                pp_inv += 18.0

            for idx_ent, val, metric, unit, adj in (
                (idx_g, idx_val_g, "index_close", "index", "total_return"),
                (idx_f, idx_val_f, "index_close", "index", "raw"),
                (idx_tum, idx_val_tum, "index_close", "index", "total_return"),
                (idx_aofm, 39.0, "policy_rate_pct", "pct", "not_applicable"),
            ):
                obs_items.append(
                    Observation.create(
                        subject_type="entity",
                        subject_id=idx_ent.id,
                        metric_name=metric,
                        value_num=round(val, 4),
                        unit=unit,
                        price_adjustment=adj,  # type: ignore[arg-type]
                        effective_date=d_iso,
                        published_at=d_iso,
                        fetched_at=_DEMO_FETCHED_AT,
                        raw_record_id=raw_evds.id,
                        source_record_id=f"demo:{idx_ent.primary_code}:{d_iso}",
                    )
                )

            for f_ent, nav, aum, inv in (
                (demo1, d1_nav, d1_aum, d1_inv),
                (demo2, d2_nav, d2_aum, d2_inv),
                (demopp, pp_nav, pp_aum, pp_inv),
            ):
                obs_items.extend(
                    [
                        Observation.create(
                            subject_type="entity",
                            subject_id=f_ent.id,
                            metric_name="nav_price",
                            value_num=round(nav, 6),
                            unit="try",
                            effective_date=d_iso,
                            published_at=d_iso,
                            fetched_at=_DEMO_FETCHED_AT,
                            raw_record_id=raw_seed.id,
                            source_record_id=f"demo:{f_ent.primary_code}:nav:{d_iso}",
                        ),
                        Observation.create(
                            subject_type="entity",
                            subject_id=f_ent.id,
                            metric_name="aum",
                            value_num=round(aum, 2),
                            unit="try",
                            effective_date=d_iso,
                            published_at=d_iso,
                            fetched_at=_DEMO_FETCHED_AT,
                            raw_record_id=raw_seed.id,
                            source_record_id=f"demo:{f_ent.primary_code}:aum:{d_iso}",
                        ),
                        Observation.create(
                            subject_type="entity",
                            subject_id=f_ent.id,
                            metric_name="investor_count",
                            value_num=round(inv, 0),
                            unit="count",
                            effective_date=d_iso,
                            published_at=d_iso,
                            fetched_at=_DEMO_FETCHED_AT,
                            raw_record_id=raw_seed.id,
                            source_record_id=f"demo:{f_ent.primary_code}:inv:{d_iso}",
                        ),
                    ]
                )

        # Asset allocations for profile detection (equity vs money_market)
        for f_ent, mix in (
            (demo1, (("alloc_hs", 88.5), ("alloc_khtl", 11.5))),
            (demo2, (("alloc_hs", 92.0), ("alloc_tr", 8.0))),
            (demopp, (("alloc_tr", 55.0), ("alloc_vm", 45.0))),
        ):
            for metric_name, val in mix:
                obs_items.append(
                    Observation.create(
                        subject_type="entity",
                        subject_id=f_ent.id,
                        metric_name=metric_name,
                        value_num=val,
                        unit="pct",
                        effective_date="2026-11-30",
                        published_at="2026-11-30",
                        fetched_at=_DEMO_FETCHED_AT,
                        raw_record_id=raw_seed.id,
                        source_record_id=f"demo:{f_ent.primary_code}:{metric_name}",
                    )
                )

        # 3 monthly PDR snapshots (DEMO1 exits ORND before SPK item, enters ORNE in Nov)
        snap_plans: dict[str, dict[str, dict[str, float]]] = {
            "DEMO1": {
                "2026-09-30": {"ORNA": 24.0, "ORNB": 22.0, "ORNC": 22.0, "ORND": 20.5},
                "2026-10-31": {"ORNA": 27.0, "ORNB": 24.0, "ORNC": 21.0, "ORND": 16.5},
                "2026-11-30": {"ORNA": 30.0, "ORNB": 25.0, "ORNC": 20.0, "ORNE": 13.5},
            },
            "DEMO2": {
                "2026-09-30": {"ORNA": 20.0, "ORNB": 30.0, "ORNE": 42.0},
                "2026-10-31": {"ORNA": 22.0, "ORNB": 28.0, "ORNE": 42.0},
                "2026-11-30": {"ORNA": 25.0, "ORNB": 26.0, "ORNE": 41.0},
            },
        }
        fund_map = {"DEMO1": demo1, "DEMO2": demo2}
        ev_count = 0
        for f_code, by_month in snap_plans.items():
            f_ent = fund_map[f_code]
            for snap_d, weights in by_month.items():
                pub_d = (date.fromisoformat(snap_d) + timedelta(days=4)).isoformat()
                rep_evt = Event.create(
                    event_type="portfolio_report",
                    title=f"{f_code} · {snap_d} Aylık Portföy Dağılım Raporu (Kurgusal)",
                    summary=f"{f_code} · {len(weights)} pozisyon (sentetik demo)",
                    primary_entity_id=f_ent.id,
                    effective_date=snap_d,
                    published_at=pub_d,
                    fetched_at=_DEMO_FETCHED_AT,
                    raw_record_id=raw_pdr.id,
                    adapter_id="tr_kap",
                    source_record_id=f"demo:pdr:{f_code}:{snap_d}",
                    content_hash=raw_pdr.content_hash,
                )
                rep_evd = Evidence.create(
                    adapter_id="tr_kap",
                    source_url=f"{_BASE_URL}/kap/pdr/{f_code}/{snap_d}",
                    published_at=pub_d,
                    fetched_at=_DEMO_FETCHED_AT,
                    raw_excerpt=f"[KURGUSAL DEMO] {f_code} {snap_d} portföy dağılım özeti.",
                )
                ev_repo.upsert(rep_evt)
                evd_repo.upsert(rep_evd)
                evd_repo.link_record("event", rep_evt.id, rep_evd.id)
                ev_count += 1

                keep_ids: set[str] = set()
                for ticker, w_pct in weights.items():
                    c_ent = companies[ticker]
                    keep_ids.add(c_ent.id)
                    edge = Edge.create(
                        src_entity_id=f_ent.id,
                        dst_entity_id=c_ent.id,
                        relation_type="HOLDS",
                        valid_from=snap_d,
                        published_at=pub_d,
                        fetched_at=_DEMO_FETCHED_AT,
                        source_scope="snapshot",
                        raw_record_id=raw_pdr.id,
                        evidence_scope=f"demo:pdr:{f_code}:{snap_d}",
                    )
                    edge_repo.upsert(edge)
                    evd_repo.link_record("edge", edge.id, rep_evd.id)
                    obs_items.append(
                        Observation.create(
                            subject_type="edge",
                            subject_id=edge.id,
                            metric_name="portfolio_weight_pct",
                            value_num=w_pct,
                            unit="pct",
                            effective_date=snap_d,
                            published_at=pub_d,
                            fetched_at=_DEMO_FETCHED_AT,
                            raw_record_id=raw_pdr.id,
                            source_record_id=f"demo:{f_code}:{ticker}:{snap_d}",
                        )
                    )
                edge_repo.close_missing_snapshot_edges(f_ent.id, "HOLDS", snap_d, keep_ids)

        obs_inserted = obs_repo.upsert_many(obs_items)

        # Synthetic KAP ÖDA + SPK bulletin events (with single-item co-occurrence!)
        demo_events = [
            (
                "disclosure",
                "ORNA · Kapasite Artışı Açıklaması (Kurgusal)",
                "[KURGUSAL DEMO] Örnek Teknoloji A.Ş. yeni üretim hattı yatırımını açıkladı.",
                companies["ORNA"].id,
                "2026-11-12",
                raw_oda,
                "tr_kap_oda",
                "demo:oda:1",
                f"{_BASE_URL}/kap/oda/demo-1",
            ),
            (
                "regulatory_decision",
                "SPK 2026/99 · İPC Kararı (Kurgusal)",
                (
                    "[KURGUSAL DEMO] Örnek Lojistik A.Ş. (ORND) hakkında açıklama "
                    "yükümlülüğüne ilişkin temsili bülten maddesi."
                ),
                None,
                "2026-11-05",
                raw_spk,
                "tr_spk",
                "demo:spk:ipc-1",
                f"{_BASE_URL}/spk/2026-99-demo.pdf",
            ),
            (
                "bulletin_item",
                "SPK 2026/99 · İhraç Tavanı Onayı (Kurgusal)",
                (
                    "[KURGUSAL DEMO] Örnek Teknoloji A.Ş. (ORNA) ve Örnek Enerji A.Ş. "
                    "(ORNB) ortak konsorsiyum temsili duyurusu."
                ),
                None,
                "2026-10-22",
                raw_spk,
                "tr_spk",
                "demo:spk:co-1",
                f"{_BASE_URL}/spk/2026-99-demo.pdf",
            ),
        ]
        for ev_type, title, excerpt, prim_id, eff_d, rr, aid, s_rec_id, url in demo_events:
            ev = Event.create(
                event_type=ev_type,  # type: ignore[arg-type]
                title=title,
                summary=excerpt,
                primary_entity_id=prim_id,
                effective_date=eff_d,
                published_at=f"{eff_d}T10:00:00+00:00",
                fetched_at=_DEMO_FETCHED_AT,
                raw_record_id=rr.id,
                adapter_id=aid,
                source_record_id=s_rec_id,
                content_hash=rr.content_hash,
            )
            evd = Evidence.create(
                adapter_id=aid,
                source_url=url,
                published_at=f"{eff_d}T10:00:00+00:00",
                fetched_at=_DEMO_FETCHED_AT,
                raw_excerpt=excerpt,
            )
            ev_repo.upsert(ev)
            evd_repo.upsert(evd)
            evd_repo.link_record("event", ev.id, evd.id)
            ev_count += 1

        # Healthy sync_state entries so `mergen mcp` get_workspace_status shows full coverage.
        for aid, last_d in (
            ("tr_tefas", "2026-11-30"),
            ("tr_evds", "2026-11-30"),
            ("tr_kap", "2026-11-30"),
            ("tr_kap_oda", "2026-11-12"),
            ("tr_spk", "2026-11-05"),
        ):
            state_repo.upsert_state(
                SyncState(
                    adapter_id=aid,
                    last_cursor=last_d,
                    last_success_at=_DEMO_FETCHED_AT,
                    last_record_date=last_d,
                    avg_batch_count=1.0,
                    health_status="ok",
                )
            )
        now = utc_now_iso()
        state_repo.start_run(
            SyncRun(
                run_id="demo_seed_run",
                command="sync",
                started_at=now,
                status="running",
                params_json='{"mode":"synthetic_demo"}',
            )
        )
        state_repo.finish_run(
            "demo_seed_run",
            status="ok",
            finished_at=now,
            summary_json='{"synthetic":true}',
        )

        conn.execute("COMMIT;")
        return DemoSummary(
            workspace_dir=paths.root,
            db_path=paths.db_path,
            funds=("DEMO1", "DEMO2", "DEMOPP"),
            trading_days=len(days),
            snapshots=3,
            events_created=ev_count,
            observations_created=obs_inserted,
        )
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK;")
        raise
    finally:
        conn.close()
