"""Quick market snapshot service (`mergen market [--sync]`) over EVDS3 series."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path

import httpx

from mergen.config import WorkspacePaths
from mergen.domain.errors import ConfigError
from mergen.pipeline.parse_service import run_parse
from mergen.pipeline.sync_service import run_sync
from mergen.storage import open_readonly_connection

_DISPLAY_ORDER = (
    "TP.MK.G.BILESIK",
    "TP.MK.F.BILESIK",
    "TP.MK.G.BILESIK.TUM",
    "TP.MK.F.BILESIK.TUM",
    "TP.MK.G.HIZMET",
    "TP.MK.G.MALI",
    "TP.MK.G.SINAI",
    "TP.MK.G.TEKNOLOJI",
    "TP.ALTINPIYASA.KAP02",
    "TP.ALTINPIYASA.KAP03",
    "TP.DK.USD.A.YTL",
    "TP.DK.EUR.A.YTL",
    "TP.APIFON4",
    "TP.TUKFIY2025.GENEL",
)
_FRIENDLY_LABELS: dict[str, str] = {
    "TP.MK.G.BILESIK": "BIST 100 Getiri",
    "TP.MK.F.BILESIK": "BIST 100 Fiyat",
    "TP.MK.G.BILESIK.TUM": "BIST Tüm-100 Getiri",
    "TP.MK.F.BILESIK.TUM": "BIST Tüm-100 Fiyat",
    "TP.MK.G.HIZMET": "BIST Hizmetler (Getiri)",
    "TP.MK.G.MALI": "BIST Mali (Getiri)",
    "TP.MK.G.SINAI": "BIST Sınai (Getiri)",
    "TP.MK.G.TEKNOLOJI": "BIST Teknoloji (Getiri)",
    "TP.ALTINPIYASA.KAP02": "BİST Altın (TL/kg)",
    "TP.ALTINPIYASA.KAP03": "BİST Altın (USD/ons)",
    "TP.DK.USD.A.YTL": "TCMB USD/TRY",
    "TP.DK.EUR.A.YTL": "TCMB EUR/TRY",
    "TP.APIFON4": "TCMB AOFM (Faiz %)",
    "TP.TUKFIY2025.GENEL": "TÜFE (2025=100, Aylık)",
}


@dataclass(frozen=True)
class MarketRow:
    series_code: str
    label: str
    metric_name: str
    latest_date: str
    latest_value: float
    prev_date: str | None
    prev_value: float | None
    daily_change_pct: float | None
    daily_change_pts: float | None


@dataclass(frozen=True)
class MarketSnapshot:
    latest_date: str | None
    rows: tuple[MarketRow, ...]
    synced: bool = False


def get_market_snapshot(
    paths: WorkspacePaths,
    *,
    sync_first: bool = False,
    env_path: Path | None = None,
    transport: httpx.BaseTransport | None = None,
) -> MarketSnapshot:
    """Return latest daily index/rate snapshot, optionally refreshing `tr_evds` first."""
    if not paths.db_path.exists() and not sync_first:
        raise ConfigError(
            f"Veritabanı bulunamadı: {paths.db_path}. Önce `init` ve `sync` çalıştırın."
        )

    synced = False
    if sync_first:
        since_d = date.today() - timedelta(days=14)
        if paths.db_path.exists():
            ro_check = open_readonly_connection(paths.db_path)
            try:
                max_row = ro_check.execute(
                    "SELECT last_record_date FROM sync_state WHERE adapter_id = 'tr_evds'"
                ).fetchone()
                if max_row and max_row[0]:
                    since_d = date.fromisoformat(str(max_row[0])) - timedelta(days=5)
            finally:
                ro_check.close()
        run_sync(
            paths,
            since=since_d,
            until=date.today(),
            adapter_ids=["tr_evds"],
            env_path=env_path,
            transport=transport,
        )
        run_parse(paths, adapter_ids=["tr_evds"])
        synced = True

    ro = open_readonly_connection(paths.db_path)
    try:
        entities = ro.execute(
            """
            SELECT id, primary_code, canonical_name
            FROM entities
            WHERE entity_type IN ('index', 'macro_series')
            ORDER BY primary_code ASC
            """
        ).fetchall()

        order_map = {code: idx for idx, code in enumerate(_DISPLAY_ORDER)}
        rows: list[MarketRow] = []
        max_date: str | None = None
        for ent in entities:
            code = str(ent["primary_code"] or "")
            obs_rows = ro.execute(
                """
                SELECT effective_date, value_num, metric_name
                FROM observations
                WHERE subject_type = 'entity' AND subject_id = ?
                  AND metric_name IN ('index_close', 'policy_rate_pct', 'fx_rate', 'cpi_index')
                ORDER BY effective_date DESC
                LIMIT 2
                """,
                (str(ent["id"]),),
            ).fetchall()
            if not obs_rows:
                continue
            lat_d = str(obs_rows[0]["effective_date"])
            lat_v = float(obs_rows[0]["value_num"])
            metric_name = str(obs_rows[0]["metric_name"])
            prev_d = str(obs_rows[1]["effective_date"]) if len(obs_rows) > 1 else None
            prev_v = float(obs_rows[1]["value_num"]) if len(obs_rows) > 1 else None

            chg_pct: float | None = None
            chg_pts: float | None = None
            if prev_v is not None:
                if metric_name == "policy_rate_pct":
                    chg_pts = lat_v - prev_v
                elif prev_v != 0:
                    chg_pct = ((lat_v / prev_v) - 1.0) * 100.0

            if max_date is None or lat_d > max_date:
                max_date = lat_d
            rows.append(
                MarketRow(
                    series_code=code,
                    label=_FRIENDLY_LABELS.get(code, str(ent["canonical_name"])),
                    metric_name=metric_name,
                    latest_date=lat_d,
                    latest_value=lat_v,
                    prev_date=prev_d,
                    prev_value=prev_v,
                    daily_change_pct=chg_pct,
                    daily_change_pts=chg_pts,
                )
            )
        rows.sort(key=lambda r: (order_map.get(r.series_code, 999), r.series_code))
        return MarketSnapshot(latest_date=max_date, rows=tuple(rows), synced=synced)
    finally:
        ro.close()
