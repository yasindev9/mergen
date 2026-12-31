"""TEFAS adapter: fetches raw JSON/profile records and parses them offline."""

# Author: Yasin Durak | https://github.com/yasindev9/mergen

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import httpx

from mergen.adapters.base import AdapterManifest, ParsedBatch, chunk_date_ranges
from mergen.adapters.http import PoliteHttpClient
from mergen.domain.errors import RecordValidationError
from mergen.domain.models import (
    Entity,
    EntityAlias,
    Evidence,
    Observation,
    RawRecord,
    utc_now_iso,
)

BASE_API = "https://www.tefas.gov.tr/api/funds"
DETAIL_URL_TEMPLATE = "https://www.tefas.gov.tr/tr/fund-detail/{fund_code}"
_ALLOC_META_KEYS = frozenset({"fonKodu", "fonUnvan", "tarih", "rn", "bilFiyat"})
# Dynamic server-side fields that change across requests without altering data.
_VOLATILE_ROW_KEYS = frozenset({"rn", "bilFiyat"})


def _strip_volatile_keys(row: dict[str, Any]) -> dict[str, Any]:
    """Strip dynamic server metadata so identical historical rows keep the same hash."""
    return {k: v for k, v in row.items() if k not in _VOLATILE_ROW_KEYS}


def _extract_json_object(html: str, key: str) -> dict[str, Any] | None:
    """Extract a named JSON object embedded in Next.js SSR HTML."""
    normalized = html.replace('\\"', '"')
    marker = f'"{key}":'
    idx = normalized.find(marker)
    if idx == -1:
        return None
    start = idx + len(marker)
    if start >= len(normalized) or normalized[start] != "{":
        return None
    depth = 0
    for pos in range(start, len(normalized)):
        ch = normalized[pos]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                try:
                    parsed = json.loads(normalized[start : pos + 1])
                    return parsed if isinstance(parsed, dict) else None
                except json.JSONDecodeError:
                    return None
    return None


def _base_list_payload(start: date, end: date, *, page_size: int = 50) -> dict[str, Any]:
    return {
        "fonTipi": "YAT",
        "aramaMetni": None,
        "fonTurKod": None,
        "fonGrubu": None,
        "sfonTurKod": None,
        "basTarih": start.strftime("%Y%m%d"),
        "bitTarih": end.strftime("%Y%m%d"),
        "basSira": 1,
        "bitSira": page_size,
        "fonTurAciklama": None,
        "dil": "TR",
        "kurucuKod": None,
        "sira": None,
        "yon": None,
    }


def _to_float(value: Any, *, field_name: str) -> float:
    try:
        num = float(value)
    except (TypeError, ValueError) as exc:
        raise RecordValidationError(f"Geçersiz sayısal alan ({field_name}): {value!r}") from exc
    return num


def _feed_covered_in_existing(
    existing_ids: set[str],
    prefix: str,
    chunk_start: date,
    chunk_end: date,
) -> bool:
    """Return True when a historical chunk already has >=80% of weekdays for one feed."""
    weekdays = [
        chunk_start + timedelta(days=offset)
        for offset in range((chunk_end - chunk_start).days + 1)
        if (chunk_start + timedelta(days=offset)).weekday() < 5
    ]
    if not weekdays:
        return True
    hits = sum(1 for d in weekdays if f"{prefix}{d.isoformat()}" in existing_ids)
    # Require >= 80% coverage to tolerate 1–2 day public holidays while catching partial runs.
    min_needed = max(1, int(len(weekdays) * 0.8))
    return hits >= min_needed


class TefasAdapter:
    """Fetches fund price, AUM, investor count, asset mix, and ISIN profile from TEFAS."""

    def __init__(
        self,
        manifest: AdapterManifest,
        *,
        rate_limit_rps: float | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.manifest = manifest
        self._rate_limit_rps = (
            min(manifest.rate_limit_rps, rate_limit_rps)
            if rate_limit_rps is not None
            else manifest.rate_limit_rps
        )
        self._transport = transport

    @classmethod
    def manifest_path(cls) -> Path:
        return Path(__file__).with_name("manifest.yaml")

    def _build_client(self) -> PoliteHttpClient:
        return PoliteHttpClient(
            rate_limit_rps=self._rate_limit_rps,
            headers={
                "Origin": "https://www.tefas.gov.tr",
                "Referer": "https://www.tefas.gov.tr/",
            },
            transport=self._transport,
        )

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
        del target_companies
        seen_existing = existing_ids or set()
        code = (fund_code or "").strip().upper()
        if not code:
            raise RecordValidationError(
                "Fon kodu belirtilmedi (--fund <KOD>).",
                code="config_error",
            )
        ts = fetched_at or utc_now_iso()
        chunks = chunk_date_ranges(since, until, max_days=28)

        with self._build_client() as client:
            # 1) Profile SSR page verifies the fund actually exists before chunked calls.
            if on_progress:
                on_progress(f"[tr_tefas] {code} fon doğrulama ve profil bilgisi çekiliyor...")
            detail_url = DETAIL_URL_TEMPLATE.format(fund_code=code)
            ssr_resp = client.get(detail_url)
            profile = _extract_json_object(ssr_resp.text, "profilData")
            if (
                profile is None
                or not str(profile.get("fonKodu") or "").strip()
                or not str(profile.get("fonUnvan") or "").strip()
            ):
                raise RecordValidationError(
                    f"TEFAS'ta böyle bir fon bulunamadı: {code}. "
                    "Lütfen fon kodunu kontrol edin (ör. 3 harfli TEFAS kodu).",
                    code="fund_not_found",
                )
            yield RawRecord.create(
                adapter_id=self.manifest.id,
                slot="fund_data",
                source_record_id=f"profile:{code}",
                source_url=detail_url,
                payload_format="json",
                payload=json.dumps(
                    {"kind": "profile", "data": profile},
                    ensure_ascii=False,
                    sort_keys=True,
                ),
                effective_date=until.isoformat(),
                published_at=until.isoformat(),
                fetched_at=ts,
            )

            # 2) Chunked daily general info + asset class allocation (independent feed skip!)
            total_chunks = len(chunks)
            fresh_cutoff = until - timedelta(days=5)
            gen_prefix = f"general:{code}:"
            alloc_prefix = f"alloc:{code}:"
            for idx, (chunk_start, chunk_end) in enumerate(chunks, start=1):
                is_hist = chunk_end < fresh_cutoff
                skip_gen = is_hist and _feed_covered_in_existing(
                    seen_existing, gen_prefix, chunk_start, chunk_end
                )
                skip_alloc = is_hist and _feed_covered_in_existing(
                    seen_existing, alloc_prefix, chunk_start, chunk_end
                )
                if skip_gen and skip_alloc:
                    if on_progress:
                        on_progress(
                            f"[tr_tefas] {idx}/{total_chunks} "
                            f"({chunk_start.isoformat()} → {chunk_end.isoformat()}) "
                            "zaten mevcut, atlandı"
                        )
                    continue
                if on_progress:
                    parts = []
                    if not skip_gen:
                        parts.append("genel bilgi")
                    if not skip_alloc:
                        parts.append("varlık dağılımı")
                    on_progress(
                        f"[tr_tefas] {idx}/{total_chunks} "
                        f"({chunk_start.isoformat()} → {chunk_end.isoformat()}) "
                        f"{' + '.join(parts)} çekiliyor..."
                    )
                base_payload = _base_list_payload(chunk_start, chunk_end, page_size=100)

                if not skip_gen:
                    # NOTE: fonGnlBlgSiraliGetir expects `fonKodu`
                    gen_url = f"{BASE_API}/fonGnlBlgSiraliGetir"
                    gen_resp = client.post_json(gen_url, {**base_payload, "fonKodu": code})
                    gen_body = gen_resp.json()
                    for row in gen_body.get("resultList") or []:
                        row_date = str(row.get("tarih") or "").strip()
                        if not row_date:
                            continue
                        canonical_row = _strip_volatile_keys(row)
                        yield RawRecord.create(
                            adapter_id=self.manifest.id,
                            slot="fund_data",
                            source_record_id=f"general:{code}:{row_date}",
                            source_url=gen_url,
                            payload_format="json",
                            payload=json.dumps(
                                {"kind": "general", "data": canonical_row},
                                ensure_ascii=False,
                                sort_keys=True,
                            ),
                            effective_date=row_date,
                            published_at=row_date,
                            fetched_at=ts,
                        )

                if not skip_alloc:
                    # NOTE: dagilimSiraliGetirT expects `fonKod` (no trailing 'u')
                    alloc_url = f"{BASE_API}/dagilimSiraliGetirT"
                    alloc_resp = client.post_json(alloc_url, {**base_payload, "fonKod": code})
                    alloc_body = alloc_resp.json()
                    for row in alloc_body.get("resultList") or []:
                        row_date = str(row.get("tarih") or "").strip()
                        if not row_date:
                            continue
                        canonical_row = _strip_volatile_keys(row)
                        yield RawRecord.create(
                            adapter_id=self.manifest.id,
                            slot="fund_data",
                            source_record_id=f"alloc:{code}:{row_date}",
                            source_url=alloc_url,
                            payload_format="json",
                            payload=json.dumps(
                                {"kind": "alloc", "data": canonical_row},
                                ensure_ascii=False,
                                sort_keys=True,
                            ),
                            effective_date=row_date,
                            published_at=row_date,
                            fetched_at=ts,
                        )

    def parse_raw(self, raw: RawRecord) -> ParsedBatch:
        try:
            envelope = json.loads(raw.payload)
        except json.JSONDecodeError as exc:
            raise RecordValidationError(f"TEFAS ham JSON bozuk: {exc}") from exc

        if not isinstance(envelope, dict) or not isinstance(envelope.get("data"), dict):
            raise RecordValidationError("TEFAS ham kayıt şeması beklenmedik biçimde.")

        kind = envelope.get("kind")
        row: dict[str, Any] = envelope["data"]

        if kind == "profile":
            return self._parse_profile(raw, row)
        if kind == "general":
            return self._parse_general(raw, row)
        if kind == "alloc":
            return self._parse_alloc(raw, row)
        raise RecordValidationError(f"Bilinmeyen TEFAS kayıt tipi: {kind!r}")

    def _parse_profile(self, raw: RawRecord, row: dict[str, Any]) -> ParsedBatch:
        fund_code = str(row.get("fonKodu") or "").strip().upper()
        fund_name = str(row.get("fonUnvan") or "").strip()
        if not fund_code or not fund_name:
            raise RecordValidationError("TEFAS profil kaydında fonKodu/fonUnvan eksik.")

        entity = Entity.create(
            entity_type="fund",
            canonical_name=fund_name,
            primary_code=fund_code,
            created_from_raw_id=raw.id,
            created_at=raw.fetched_at,
        )
        batch = ParsedBatch(entities=[entity])

        isin = str(row.get("isinKodu") or "").strip().upper()
        if isin:
            batch.aliases.append(
                EntityAlias.create(
                    source_entity_id=entity.id,
                    canonical_entity_id=entity.id,
                    alias_text=isin,
                    match_method="exact_code",
                    match_score=1.0,
                    created_at=raw.fetched_at,
                )
            )
        excerpt = (
            f"kod={fund_code} isin={isin or '-'} "
            f"alis_valor=T+{row.get('fonGeriAlisValor')} "
            f"satis_valor=T+{row.get('fonSatisValor')} risk={row.get('riskDegeri')}"
        )
        batch.evidence.append(
            Evidence.create(
                adapter_id=raw.adapter_id,
                source_url=raw.source_url,
                published_at=raw.published_at or raw.fetched_at[:10],
                fetched_at=raw.fetched_at,
                raw_excerpt=excerpt,
            )
        )
        return batch

    def _parse_general(self, raw: RawRecord, row: dict[str, Any]) -> ParsedBatch:
        fund_code = str(row.get("fonKodu") or "").strip().upper()
        fund_name = str(row.get("fonUnvan") or fund_code).strip()
        row_date = str(row.get("tarih") or "").strip()
        if not fund_code or not row_date:
            raise RecordValidationError("TEFAS genel bilgi kaydında fonKodu/tarih eksik.")

        entity = Entity.create(
            entity_type="fund",
            canonical_name=fund_name,
            primary_code=fund_code,
            created_from_raw_id=raw.id,
            created_at=raw.fetched_at,
        )
        published_at = raw.published_at or row_date
        excerpt = (
            f"{fund_code} {row_date} fiyat={row.get('fiyat')} "
            f"aum={row.get('portfoyBuyukluk')} kisi={row.get('kisiSayisi')} "
            f"pay={row.get('tedPaySayisi')}"
        )
        evidence = Evidence.create(
            adapter_id=raw.adapter_id,
            source_url=raw.source_url,
            published_at=published_at,
            fetched_at=raw.fetched_at,
            raw_excerpt=excerpt,
        )

        metric_specs = (
            ("fiyat", "nav_price", "currency", "TRY", "raw"),
            ("portfoyBuyukluk", "aum", "currency", "TRY", "not_applicable"),
            ("kisiSayisi", "investor_count", "count", None, "not_applicable"),
            ("tedPaySayisi", "shares_outstanding", "count", None, "not_applicable"),
        )
        observations: list[Observation] = []
        links: list[tuple[str, str, str]] = []
        for src_key, metric_name, unit, currency, adjustment in metric_specs:
            val = row.get(src_key)
            if val is None:
                continue
            num = _to_float(val, field_name=src_key)
            if num < 0:
                raise RecordValidationError(f"Negatif TEFAS değeri ({src_key}): {num}")
            obs = Observation.create(
                subject_type="entity",
                subject_id=entity.id,
                metric_name=metric_name,
                value_num=num,
                unit=unit,
                currency=currency,
                price_adjustment=adjustment,  # type: ignore[arg-type]
                effective_date=row_date,
                published_at=published_at,
                fetched_at=raw.fetched_at,
                raw_record_id=raw.id,
                source_record_id=raw.source_record_id,
            )
            observations.append(obs)
            links.append(("observation", obs.id, evidence.id))

        if not observations:
            return ParsedBatch(skipped_reason="all_metrics_null")

        return ParsedBatch(
            entities=[entity],
            observations=observations,
            evidence=[evidence],
            evidence_links=links,
        )

    def _parse_alloc(self, raw: RawRecord, row: dict[str, Any]) -> ParsedBatch:
        fund_code = str(row.get("fonKodu") or "").strip().upper()
        fund_name = str(row.get("fonUnvan") or fund_code).strip()
        row_date = str(row.get("tarih") or "").strip()
        if not fund_code or not row_date:
            raise RecordValidationError("TEFAS dağılım kaydında fonKodu/tarih eksik.")

        entity = Entity.create(
            entity_type="fund",
            canonical_name=fund_name,
            primary_code=fund_code,
            created_from_raw_id=raw.id,
            created_at=raw.fetched_at,
        )
        published_at = raw.published_at or row_date

        parts: list[str] = []
        observations: list[Observation] = []
        evidence = Evidence.create(
            adapter_id=raw.adapter_id,
            source_url=raw.source_url,
            published_at=published_at,
            fetched_at=raw.fetched_at,
            raw_excerpt=json.dumps(
                {k: v for k, v in row.items() if k in _ALLOC_META_KEYS or v is not None},
                ensure_ascii=False,
                sort_keys=True,
            ),
        )
        links: list[tuple[str, str, str]] = []
        total_pct = 0.0
        for key, val in sorted(row.items()):
            if key in _ALLOC_META_KEYS or val is None:
                continue
            num = _to_float(val, field_name=key)
            # Leveraged / serbest funds may hold negative repo/short legs (e.g. r=-7.61%)
            # offsetting gross asset weights >100% so the net total stays near 100%.
            if num < -200 or num > 300:
                raise RecordValidationError(f"Geçersiz varlık dağılımı oranı ({key}): {num}")
            total_pct += num
            parts.append(f"{key}={num}")
            obs = Observation.create(
                subject_type="entity",
                subject_id=entity.id,
                metric_name=f"alloc_{key}",
                value_num=num,
                unit="pct",
                currency=None,
                price_adjustment="not_applicable",
                effective_date=row_date,
                published_at=published_at,
                fetched_at=raw.fetched_at,
                raw_record_id=raw.id,
                source_record_id=raw.source_record_id,
            )
            observations.append(obs)
            links.append(("observation", obs.id, evidence.id))

        if not observations:
            return ParsedBatch(skipped_reason="all_allocations_null")
        if total_pct < -5.0 or total_pct > 105.0:
            raise RecordValidationError(f"Varlık dağılım toplamı sınırı aştı: {total_pct:.2f}")

        return ParsedBatch(
            entities=[entity],
            observations=observations,
            evidence=[evidence],
            evidence_links=links,
        )
