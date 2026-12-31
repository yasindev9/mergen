"""TCMB EVDS3 adapter: BIST indices, gold, FX, AOFM policy rate, and monthly CPI (2025=100)."""

# Author: Yasin Durak | https://github.com/yasindev9/mergen

from __future__ import annotations

import calendar
import json
from collections.abc import Callable, Iterator
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx

from mergen.adapters.base import AdapterManifest, ParsedBatch
from mergen.adapters.http import PoliteHttpClient
from mergen.domain.errors import ConfigError, RecordValidationError
from mergen.domain.models import (
    Entity,
    Evidence,
    Observation,
    PriceAdjustment,
    RawRecord,
    utc_now_iso,
)

BASE_URL = "https://evds3.tcmb.gov.tr/igmevdsms-dis"

DEFAULT_SERIES: tuple[tuple[str, str, PriceAdjustment], ...] = (
    ("TP.MK.F.BILESIK", "BİST 100 Fiyat Endeksi (XU100)", "raw"),
    ("TP.MK.G.BILESIK", "BİST 100 Getiri Endeksi (XU100-CFNNTLTL)", "total_return"),
    ("TP.MK.F.BILESIK.TUM", "BİST Tüm-100 Fiyat Endeksi (XTUMY)", "raw"),
    ("TP.MK.G.BILESIK.TUM", "BİST Tüm-100 Getiri Endeksi (XTUMY)", "total_return"),
    ("TP.MK.G.HIZMET", "BİST Hizmetler Getiri Endeksi (XUHIZ)", "total_return"),
    ("TP.MK.G.MALI", "BİST Mali Getiri Endeksi (XUMAL)", "total_return"),
    ("TP.MK.G.SINAI", "BİST Sınai Getiri Endeksi (XUSIN)", "total_return"),
    ("TP.MK.G.TEKNOLOJI", "BİST Teknoloji Getiri Endeksi (XUTEK)", "total_return"),
    ("TP.ALTINPIYASA.KAP02", "BİST Altın Kapanış Fiyatı (TL/kg)", "raw"),
    ("TP.ALTINPIYASA.KAP03", "BİST Altın Kapanış Fiyatı (USD/ons)", "raw"),
    ("TP.DK.USD.A.YTL", "TCMB USD/TRY Döviz Alış Kuru", "not_applicable"),
    ("TP.DK.EUR.A.YTL", "TCMB EUR/TRY Döviz Alış Kuru", "not_applicable"),
    ("TP.APIFON4", "TCMB Ağırlıklı Ortalama Fonlama Maliyeti (AOFM)", "not_applicable"),
    ("TP.TUKFIY2025.GENEL", "TÜİK Tüketici Fiyat Endeksi - TÜFE (2025=100)", "not_applicable"),
)
_RATE_SERIES_CODES = frozenset({"TP.APIFON4"})
_FX_SERIES_CODES = frozenset({"TP.DK.USD.A.YTL", "TP.DK.EUR.A.YTL"})
_USD_SERIES_CODES = frozenset({"TP.ALTINPIYASA.KAP03"})
_CPI_SERIES_CODES = frozenset({"TP.TUKFIY2025.GENEL"})


def _next_cpi_release_date(latest_cpi_date: date) -> date:
    """Return the 4th of month M+2 (conservative TÜİK release date for M+1 CPI)."""
    year = latest_cpi_date.year
    month = latest_cpi_date.month + 2
    while month > 12:
        month -= 12
        year += 1
    return date(year, month, 4)


def _parse_evds_date(raw_date: str) -> str:
    """Parse daily (`DD-MM-YYYY`) or monthly (`YYYY-M` / `YYYY-MM`) EVDS3 dates."""
    cleaned = raw_date.strip()
    if "-" in cleaned and len(cleaned.split("-")) == 3:
        return datetime.strptime(cleaned, "%d-%m-%Y").strftime("%Y-%m-%d")
    parts = cleaned.split("-")
    if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
        year, month = int(parts[0]), int(parts[1])
        if 1 <= month <= 12:
            last_day = calendar.monthrange(year, month)[1]
            return date(year, month, last_day).isoformat()
    return datetime.strptime(cleaned, "%d-%m-%Y").strftime("%Y-%m-%d")


class EvdsAdapter:
    """Fetches daily BIST index series from TCMB EVDS3 using user's API key."""

    def __init__(
        self,
        manifest: AdapterManifest,
        *,
        api_key: str | None = None,
        series: tuple[tuple[str, str, PriceAdjustment], ...] = DEFAULT_SERIES,
        rate_limit_rps: float | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.manifest = manifest
        self._api_key = (api_key or "").strip()
        self._series = series
        self._rate_limit_rps = (
            min(manifest.rate_limit_rps, rate_limit_rps)
            if rate_limit_rps is not None
            else manifest.rate_limit_rps
        )
        self._transport = transport

    @classmethod
    def manifest_path(cls) -> Path:
        return Path(__file__).with_name("manifest.yaml")

    def _require_api_key(self) -> str:
        if not self._api_key:
            raise ConfigError(
                "TCMB_EVDS_API_KEY bulunamadı. Anahtarı lokal .env dosyasına ekleyin."
            )
        return self._api_key

    def fetch_raw(
        self,
        *,
        since: date,
        until: date,
        fund_code: str | None = None,
        fetched_at: str | None = None,
        existing_ids: set[str] | None = None,
        on_progress: Callable[[str], None] | None = None,
        target_companies: list[dict[str, str]] | None = None,
    ) -> Iterator[RawRecord]:
        del fund_code, target_companies  # Shared index series.
        seen_existing = existing_ids or set()
        api_key = self._require_api_key()
        ts = fetched_at or utc_now_iso()

        # Index existing ISO dates per series for fast incremental skipping.
        dates_by_series: dict[str, list[date]] = {}
        for sid in seen_existing:
            if ":" not in sid:
                continue
            s_code, raw_d = sid.rsplit(":", 1)
            try:
                dates_by_series.setdefault(s_code, []).append(date.fromisoformat(raw_d))
            except ValueError:
                continue

        with PoliteHttpClient(
            rate_limit_rps=self._rate_limit_rps,
            headers={"key": api_key, "Accept": "application/json"},
            secrets=(api_key,),
            transport=self._transport,
        ) as client:
            total_series = len(self._series)
            for idx, (series_code, series_name, adjustment) in enumerate(self._series, start=1):
                eff_since = since
                eff_until = until
                existing_dates = dates_by_series.get(series_code)
                if existing_dates:
                    earliest = min(existing_dates)
                    latest = max(existing_dates)
                    is_monthly = series_code in _CPI_SERIES_CODES
                    start_tol = timedelta(days=35 if is_monthly else 5)
                    covered_end = (
                        until < _next_cpi_release_date(latest)
                        if is_monthly
                        else latest >= until
                    )
                    if earliest <= since + start_tol:
                        if covered_end:
                            if on_progress:
                                on_progress(
                                    f"[tr_evds] {idx}/{total_series} {series_code} "
                                    "zaten mevcut, atlandı"
                                )
                            continue
                        if latest >= since:
                            eff_since = latest + timedelta(days=1)
                    elif covered_end and earliest > since:
                        eff_until = earliest - timedelta(days=1)

                if eff_since > eff_until:
                    if on_progress:
                        on_progress(
                            f"[tr_evds] {idx}/{total_series} {series_code} zaten mevcut, atlandı"
                        )
                    continue

                if on_progress:
                    on_progress(
                        f"[tr_evds] {idx}/{total_series} {series_code} "
                        f"({eff_since.isoformat()} → {eff_until.isoformat()}) çekiliyor..."
                    )
                start_str = eff_since.strftime("%d-%m-%Y")
                end_str = eff_until.strftime("%d-%m-%Y")
                url = (
                    f"{BASE_URL}/series={series_code}"
                    f"&startDate={start_str}&endDate={end_str}&type=json"
                )
                resp = client.get(url)
                if "json" not in resp.headers.get("content-type", "").lower():
                    raise RecordValidationError(
                        f"EVDS3 beklenen JSON yanıtı döndürmedi ({series_code})."
                    )
                body = resp.json()
                items = body.get("items") if isinstance(body, dict) else None
                if not isinstance(items, list):
                    continue

                json_key = series_code.replace(".", "_")
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    raw_date = str(item.get("Tarih") or "").strip()
                    if not raw_date:
                        continue
                    iso_date = _parse_evds_date(raw_date)
                    yield RawRecord.create(
                        adapter_id=self.manifest.id,
                        slot="eod_market",
                        source_record_id=f"{series_code}:{iso_date}",
                        source_url=url,
                        payload_format="json",
                        payload=json.dumps(
                            {
                                "series_code": series_code,
                                "series_name": series_name,
                                "price_adjustment": adjustment,
                                "date": iso_date,
                                "raw_date": raw_date,
                                "value": item.get(json_key),
                            },
                            ensure_ascii=False,
                            sort_keys=True,
                        ),
                        effective_date=iso_date,
                        published_at=iso_date,
                        fetched_at=ts,
                    )

    def parse_raw(self, raw: RawRecord) -> ParsedBatch:
        try:
            data: dict[str, Any] = json.loads(raw.payload)
        except json.JSONDecodeError as exc:
            raise RecordValidationError(f"EVDS ham JSON bozuk: {exc}") from exc

        series_code = str(data.get("series_code") or "").strip()
        series_name = str(data.get("series_name") or series_code).strip()
        iso_date = str(data.get("date") or "").strip()
        raw_value = data.get("value")
        adjustment_raw = str(data.get("price_adjustment") or "raw")

        if not series_code or not iso_date:
            raise RecordValidationError("EVDS kaydında series_code veya date eksik.")

        # Official holidays return null or empty string — skip honestly without imputation.
        if raw_value is None or str(raw_value).strip() == "":
            return ParsedBatch(skipped_reason="empty_holiday_value")

        try:
            num = float(str(raw_value).replace(",", "."))
        except ValueError as exc:
            raise RecordValidationError(f"Geçersiz EVDS sayısal değeri: {raw_value!r}") from exc

        if adjustment_raw not in ("raw", "split_adjusted", "total_return", "not_applicable"):
            raise RecordValidationError(f"Geçersiz price_adjustment değeri: {adjustment_raw!r}")
        adjustment: PriceAdjustment = adjustment_raw  # type: ignore[assignment]

        entity = Entity.create(
            entity_type="index",
            canonical_name=series_name,
            primary_code=series_code,
            created_from_raw_id=raw.id,
            created_at=raw.fetched_at,
        )
        published_at = raw.published_at or iso_date
        is_rate = series_code in _RATE_SERIES_CODES
        is_fx = series_code in _FX_SERIES_CODES
        is_usd = series_code in _USD_SERIES_CODES
        is_cpi = series_code in _CPI_SERIES_CODES
        metric_name = (
            "policy_rate_pct"
            if is_rate
            else ("fx_rate" if is_fx else ("cpi_index" if is_cpi else "index_close"))
        )
        unit = "pct" if is_rate else ("currency" if is_fx else "index_points")
        currency = None if (is_rate or is_cpi) else ("USD" if is_usd else "TRY")
        obs = Observation.create(
            subject_type="entity",
            subject_id=entity.id,
            metric_name=metric_name,
            value_num=num,
            unit=unit,
            currency=currency,
            price_adjustment=adjustment,
            effective_date=iso_date,
            published_at=published_at,
            fetched_at=raw.fetched_at,
            raw_record_id=raw.id,
            source_record_id=raw.source_record_id,
        )
        evidence = Evidence.create(
            adapter_id=raw.adapter_id,
            source_url=raw.source_url,
            published_at=published_at,
            fetched_at=raw.fetched_at,
            raw_excerpt=f"{series_code} {iso_date} close={num} ({adjustment})",
        )
        return ParsedBatch(
            entities=[entity],
            observations=[obs],
            evidence=[evidence],
            evidence_links=[("observation", obs.id, evidence.id)],
        )
