"""KAP monthly Portfolio Distribution Report (PDR) adapter."""

# Author: Yasin Durak | https://github.com/yasindev9/mergen

from __future__ import annotations

import calendar
import hashlib
import json
import re
from collections.abc import Callable, Iterator
from datetime import date, datetime
from pathlib import Path
from typing import Any

import httpx

from mergen.adapters.base import AdapterManifest, ParsedBatch
from mergen.adapters.http import PoliteHttpClient
from mergen.adapters.tr.kap.ocr import (
    OcrRow,
    _extract_digital_rows,
    extract_pdr_rows,
    strip_java_pdf_wrapper,
)
from mergen.adapters.tr.kap.pdr_parser import (
    aggregate_pdr_holdings,
    parse_pdr_rows,
    validate_pdr_holdings,
)
from mergen.domain.errors import ConfigError, RecordValidationError
from mergen.domain.ids import compute_content_hash
from mergen.domain.models import (
    Edge,
    Entity,
    EntityAlias,
    EntityType,
    Event,
    Evidence,
    Observation,
    RawRecord,
    utc_now_iso,
)

BASE_URL = "https://www.kap.org.tr"
TEFAS_DETAIL_URL = "https://www.tefas.gov.tr/tr/fund-detail/{fund_code}"
PDR_SUBJECT_OID = "8aca490d502e34b801502e380044002b"
_KAP_LINK_RE = re.compile(r'"kapLink"\s*:\s*"(https?://[^"]+kap\.org\.tr[^"]+)"')
_KAP_OBJ_ID_RE = re.compile(r'"generalInfo"\s*:\s*\{\s*"objId"\s*:\s*"([0-9A-Fa-f]{32})"')
_KAP_OBJ_FALLBACK_RE = re.compile(r"\b(4028[0-9A-Fa-f]{28})\b")
_DOWNLOAD_LINK_RE = re.compile(
    r"/tr/api/file/download/[A-Za-z0-9]+|"
    r"https?://www\.kap\.org\.tr/tr/api/file/download/[A-Za-z0-9]+"
)


_BENCHMARK_PAIR_RE = re.compile(
    r'"karsilastirmaOlcutu"\s*:\s*"([^"]+)"[^{}]{0,220}?'
    r'"karsilastirmaOlcutununOrani"\s*:\s*"?([0-9.,]+)"?'
)


def _parse_tr_pct_float(raw: str | None) -> float | None:
    if raw is None:
        return None
    cleaned = raw.strip().replace(" ", "").replace("%", "")
    if not cleaned:
        return None
    if "," in cleaned and "." in cleaned:
        cleaned = cleaned.replace(".", "").replace(",", ".")
    elif "," in cleaned:
        cleaned = cleaned.replace(",", ".")
    try:
        val = float(cleaned)
    except ValueError:
        return None
    return val if 0.0 <= val <= 100.0 else None


def extract_kap_fund_meta(kap_html: str) -> dict[str, Any]:
    """Extract management fees and official benchmark mix from KAP fund general page HTML."""
    normalized = kap_html.replace('\\"', '"')

    def _pick_num(*keys: str) -> float | None:
        for key in keys:
            m = re.search(rf'"{key}"\s*:\s*"?([0-9.,]+)"?', normalized)
            if m:
                parsed = _parse_tr_pct_float(m.group(1))
                if parsed is not None:
                    return parsed
        return None

    annual_fee = _pick_num(
        "uygulananYonetimUcretiOranYillikYuzde",
        "ictuzukteYerAlanYonetimUcretiOraniYillikYuzde",
    )
    daily_fee = _pick_num(
        "uygulananYonetimUcretiOraniGunlukYuzde",
        "ictuzukteYerAlanYonetimUcretiOraniGunlukYuzde",
    )

    benchmarks: list[str] = []
    seen_bm: set[str] = set()
    for m in _BENCHMARK_PAIR_RE.finditer(normalized):
        name = " ".join(m.group(1).strip().rstrip(".").split())
        # Repair broken `?` apostrophe encodings inside Turkish suffixes (e.g. `Endeksi?dir`).
        name = re.sub(r"(?<=[A-Za-zÇĞİÖŞÜçğıöşü])\?(?=[A-Za-zÇĞİÖŞÜçğıöşü])", "'", name)
        pct = _parse_tr_pct_float(m.group(2))
        if not name:
            continue
        label = f"%{pct:g} {name}" if pct is not None else name
        if label not in seen_bm:
            seen_bm.add(label)
            benchmarks.append(label)

    meta: dict[str, Any] = {}
    if annual_fee is not None:
        meta["mgmt_fee_annual_pct"] = annual_fee
    if daily_fee is not None:
        meta["mgmt_fee_daily_pct"] = daily_fee
    if benchmarks:
        meta["official_benchmark"] = " + ".join(benchmarks)
    return meta


def resolve_kap_fund_info(
    client: PoliteHttpClient,
    fund_code: str,
) -> tuple[str, str, dict[str, Any]]:
    """Resolve KAP `objId`, KAP page URL, and extracted fund fee/benchmark metadata."""
    code = fund_code.strip().upper()
    tefas_resp = client.get(TEFAS_DETAIL_URL.format(fund_code=code))
    tefas_html = tefas_resp.text.replace('\\"', '"')
    link_match = _KAP_LINK_RE.search(tefas_html)
    if link_match is None:
        raise ConfigError(
            f"TEFAS profil sayfasında {code} için KAP bağlantısı (`kapLink`) bulunamadı."
        )
    kap_url = link_match.group(1)
    kap_resp = client.get(kap_url)
    kap_html = kap_resp.text.replace('\\"', '"')
    oid_match = _KAP_OBJ_ID_RE.search(kap_html) or _KAP_OBJ_FALLBACK_RE.search(kap_html)
    if oid_match is None:
        raise ConfigError(
            f"KAP fon sayfasında {code} için `objId` bulunamadı ({kap_url})."
        )
    return oid_match.group(1), kap_url, extract_kap_fund_meta(kap_html)


def resolve_kap_fund_oid(client: PoliteHttpClient, fund_code: str) -> str:
    """Resolve ANY Turkish fund code to its KAP `objId` via TEFAS `kapLink`."""
    oid, _, _ = resolve_kap_fund_info(client, fund_code)
    return oid


def _rows_have_section_iii(rows: list[OcrRow]) -> bool:
    for row in rows:
        compact = "".join(c.text for c in row.cells).upper().replace(" ", "")
        if "III-FON" in compact or "PORTFÖYDEĞERİ" in compact or "PORTFOYDEGERI" in compact:
            return True
    return False


def _period_end_date(year: int, donem: int, period: str = "AB") -> str | None:
    """Resolve KAP PDR period (`AB` monthly, `HB` ISO weekly) safely to `YYYY-MM-DD`."""
    kind = period.strip().upper()
    if kind == "HB" and 1 <= donem <= 53:
        try:
            # Friday (ISO weekday 5) represents the closing trading day of the reported week.
            return date.fromisocalendar(year, donem, 5).isoformat()
        except ValueError:
            return None
    if 1 <= donem <= 12:
        last_day = calendar.monthrange(year, donem)[1]
        return date(year, donem, last_day).isoformat()
    return None


def _parse_kap_publish_date(raw_date: str) -> str:
    for fmt in ("%d.%m.%Y %H:%M:%S", "%d.%m.%Y"):
        try:
            return datetime.strptime(raw_date.strip(), fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return raw_date.strip()[:10]


class KapPdrAdapter:
    """Downloads KAP monthly PDR PDFs, runs text/OCR extraction, and emits HOLDS edges."""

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
        if not fund_code or not fund_code.strip():
            raise ConfigError("KAP PDR sync için fon kodu (--fund) gerekli.")
        code = fund_code.strip().upper()
        ts = fetched_at or utc_now_iso()
        since_iso = since.isoformat()
        until_iso = until.isoformat()
        # KAP's FILTERYFBF/{days} looks backwards from today, not from `until`.
        # Keep the 35-day buffer because a month's PDR is published early next month.
        today = date.today()
        requested_days = max((today - since).days, (until - since).days) + 35
        days = max(30, min(365, requested_days))
        if requested_days > 365 and on_progress:
            on_progress(
                f"[tr_kap] Uyarı: KAP listeleme penceresi en fazla 365 gün destekler; "
                f"{since_iso} öncesi eski raporlar liste dışı kalabilir."
            )

        with PoliteHttpClient(
            rate_limit_rps=self._rate_limit_rps,
            transport=self._transport,
        ) as client:
            if on_progress:
                on_progress(f"[tr_kap] {code} KAP fundOid çözümleniyor...")
            fund_oid, kap_url, fund_meta = resolve_kap_fund_info(client, code)
            if fund_meta:
                meta_json = json.dumps(fund_meta, ensure_ascii=False, sort_keys=True)
                meta_hash = hashlib.sha256(meta_json.encode("utf-8")).hexdigest()[:12]
                meta_rec_id = f"fund_meta:{code}:{meta_hash}"
                if meta_rec_id not in seen_existing:
                    yield RawRecord.create(
                        adapter_id=self.manifest.id,
                        slot="disclosure",
                        source_record_id=meta_rec_id,
                        source_url=kap_url,
                        payload_format="json",
                        payload=json.dumps(
                            {
                                "kind": "fund_meta",
                                "fund_code": code,
                                "effective_date": until_iso,
                                **fund_meta,
                            },
                            ensure_ascii=False,
                            sort_keys=True,
                        ),
                        effective_date=until_iso,
                        published_at=until_iso,
                        fetched_at=ts,
                    )
            list_url = (
                f"{BASE_URL}/tr/api/disclosure/filter/FILTERYFBF/"
                f"{fund_oid}/{PDR_SUBJECT_OID}/{days}"
            )
            list_resp = client.get(list_url)
            items = list_resp.json()
            if not isinstance(items, list):
                return

            matching_entries: list[tuple[int, str, str, dict[str, Any]]] = []
            for entry in items:
                basic = entry.get("disclosureBasic") if isinstance(entry, dict) else None
                if not isinstance(basic, dict):
                    continue
                disc_index = basic.get("disclosureIndex")
                year = basic.get("year")
                donem = basic.get("donem")
                period = str(basic.get("period") or "AB")
                pub_raw = str(basic.get("publishDate") or "")
                if not isinstance(disc_index, int) or not year or not donem:
                    continue
                published_at = _parse_kap_publish_date(pub_raw)
                effective_date = _period_end_date(int(year), int(donem), period)
                if effective_date is None:
                    # Unknown special KAP period code: fall back to publish date instead of failing.
                    if len(published_at) == 10 and published_at[4] == "-":
                        effective_date = published_at
                    else:
                        continue
                if effective_date < since_iso or effective_date > until_iso:
                    continue
                matching_entries.append((disc_index, effective_date, published_at, basic))

            total = len(matching_entries)
            for idx, (disc_index, effective_date, published_at, basic) in enumerate(
                matching_entries, start=1
            ):
                source_rec_id = f"pdr:{code}:{effective_date}"
                if source_rec_id in seen_existing:
                    if on_progress:
                        on_progress(
                            f"[tr_kap] {idx}/{total} {effective_date} zaten mevcut, atlandı"
                        )
                    continue

                summary = str(basic.get("summary") or basic.get("title") or "").strip()
                if on_progress:
                    on_progress(f"[tr_kap] {idx}/{total} {effective_date} PDF indiriliyor...")
                detail_url = f"{BASE_URL}/tr/Bildirim/{disc_index}"
                detail_resp = client.get(detail_url)
                matches = sorted(set(_DOWNLOAD_LINK_RE.findall(detail_resp.text)))
                if not matches:
                    continue

                def _report_ocr(
                    msg: str,
                    _i: int = idx,
                    _t: int = total,
                    _d: str = effective_date,
                ) -> None:
                    if on_progress:
                        on_progress(f"[tr_kap] {_i}/{_t} {_d} {msg}")

                # Some funds attach multiple PDFs (e.g. sales table + PDR table).
                # When multiple links exist, probe native text to pick the III-FON report.
                chosen_pdf_url = ""
                chosen_pdf_bytes = b""
                method = ""
                page_count = 0
                rows: list[OcrRow] = []

                if len(matches) == 1:
                    chosen_pdf_url = (
                        f"{BASE_URL}{matches[0]}" if matches[0].startswith("/") else matches[0]
                    )
                    chosen_pdf_bytes = strip_java_pdf_wrapper(client.get(chosen_pdf_url).content)
                    method, page_count, rows = extract_pdr_rows(
                        chosen_pdf_bytes, on_progress=_report_ocr
                    )
                else:
                    fallback_url = ""
                    fallback_bytes = b""
                    for cand in matches:
                        cand_url = f"{BASE_URL}{cand}" if cand.startswith("/") else cand
                        cand_bytes = strip_java_pdf_wrapper(client.get(cand_url).content)
                        if not fallback_url:
                            fallback_url, fallback_bytes = cand_url, cand_bytes
                        try:
                            cand_pages, dig_rows = _extract_digital_rows(cand_bytes)
                        except Exception:  # noqa: BLE001
                            cand_pages, dig_rows = 0, []
                        if dig_rows and _rows_have_section_iii(dig_rows):
                            chosen_pdf_url = cand_url
                            chosen_pdf_bytes = cand_bytes
                            method = "pdfplumber"
                            page_count = cand_pages
                            rows = dig_rows
                            break
                    if not rows:
                        chosen_pdf_url, chosen_pdf_bytes = fallback_url, fallback_bytes
                        method, page_count, rows = extract_pdr_rows(
                            chosen_pdf_bytes, on_progress=_report_ocr
                        )

                pdf_url = chosen_pdf_url
                clean_pdf = chosen_pdf_bytes

                payload = json.dumps(
                    {
                        "fund_code": code,
                        "company_title": str(basic.get("companyTitle") or code),
                        "disclosure_index": disc_index,
                        "summary": summary,
                        "effective_date": effective_date,
                        "published_at": published_at,
                        "detail_url": detail_url,
                        "pdf_url": pdf_url,
                        "pdf_sha256": compute_content_hash(clean_pdf),
                        "extraction_method": method,
                        "page_count": page_count,
                        "rows": [r.to_dict() for r in rows],
                    },
                    ensure_ascii=False,
                    sort_keys=True,
                )
                yield RawRecord.create(
                    adapter_id=self.manifest.id,
                    slot="fund_data",
                    source_record_id=source_rec_id,
                    source_url=detail_url,
                    payload_format="pdf_text",
                    payload=payload,
                    effective_date=effective_date,
                    published_at=published_at,
                    fetched_at=ts,
                )

    def parse_raw(self, raw: RawRecord) -> ParsedBatch:
        try:
            data: dict[str, Any] = json.loads(raw.payload)
        except json.JSONDecodeError as exc:
            raise RecordValidationError(f"KAP PDR ham JSON bozuk: {exc}") from exc

        if data.get("kind") == "fund_meta":
            meta_code = str(data.get("fund_code") or "").strip().upper()
            eff_d = str(data.get("effective_date") or raw.effective_date or raw.published_at or "")
            if not meta_code or not eff_d:
                raise RecordValidationError("KAP fund_meta kaydında fund_code/date eksik.")
            fund_ent = Entity.create(
                entity_type="fund",
                canonical_name=meta_code,
                primary_code=meta_code,
                created_from_raw_id=raw.id,
                created_at=raw.fetched_at,
            )
            excerpt_parts: list[str] = [f"{meta_code} KAP genel bilgi"]
            if data.get("mgmt_fee_annual_pct") is not None:
                excerpt_parts.append(f"yıllık yönetim ücreti: %{data['mgmt_fee_annual_pct']}")
            if data.get("mgmt_fee_daily_pct") is not None:
                excerpt_parts.append(f"günlük: %{data['mgmt_fee_daily_pct']}")
            if data.get("official_benchmark"):
                excerpt_parts.append(f"resmi ölçüt: {data['official_benchmark']}")
            meta_evd = Evidence.create(
                adapter_id=raw.adapter_id,
                source_url=raw.source_url,
                published_at=eff_d,
                fetched_at=raw.fetched_at,
                raw_excerpt=" | ".join(excerpt_parts)[:2500],
            )
            meta_batch = ParsedBatch(entities=[fund_ent], evidence=[meta_evd])
            for m_key in ("mgmt_fee_annual_pct", "mgmt_fee_daily_pct"):
                val = data.get(m_key)
                if val is None:
                    continue
                obs = Observation.create(
                    subject_type="entity",
                    subject_id=fund_ent.id,
                    metric_name=m_key,
                    value_num=float(val),
                    unit="pct",
                    currency=None,
                    price_adjustment="not_applicable",
                    effective_date=eff_d,
                    published_at=eff_d,
                    fetched_at=raw.fetched_at,
                    raw_record_id=raw.id,
                    source_record_id=f"{raw.source_record_id}:{m_key}",
                )
                meta_batch.observations.append(obs)
                meta_batch.evidence_links.append(("observation", obs.id, meta_evd.id))
            return meta_batch

        fund_code = str(data.get("fund_code") or "").strip().upper()
        fund_title = str(data.get("company_title") or fund_code).strip()
        effective_date = str(data.get("effective_date") or raw.effective_date or "").strip()
        published_at = str(data.get("published_at") or raw.published_at or "").strip()
        pdf_url = str(data.get("pdf_url") or raw.source_url).strip()
        summary = str(data.get("summary") or f"{fund_code} PDR {effective_date}").strip()
        raw_rows = data.get("rows") or []

        if not fund_code or not effective_date or not published_at:
            raise RecordValidationError("KAP PDR kaydında zorunlu alanlar eksik.")

        ocr_rows = [OcrRow.from_dict(r) for r in raw_rows if isinstance(r, dict)]
        raw_holdings, group_totals = parse_pdr_rows(ocr_rows)
        validate_pdr_holdings(raw_holdings, group_totals)
        holdings = aggregate_pdr_holdings(raw_holdings)

        fund_entity = Entity.create(
            entity_type="fund",
            canonical_name=fund_title,
            primary_code=fund_code,
            created_from_raw_id=raw.id,
            created_at=raw.fetched_at,
        )
        batch = ParsedBatch(
            entities=[fund_entity],
            snapshot_src_entity_id=fund_entity.id,
            snapshot_date=effective_date,
        )

        report_event = Event.create(
            event_type="portfolio_report",
            title=summary[:180],
            summary=(
                f"{fund_code} · {effective_date} · {len(holdings)} pozisyon "
                f"(yöntem: {data.get('extraction_method')})"
            ),
            primary_entity_id=fund_entity.id,
            effective_date=effective_date,
            published_at=published_at,
            fetched_at=raw.fetched_at,
            raw_record_id=raw.id,
            adapter_id=raw.adapter_id,
            source_record_id=raw.source_record_id,
            content_hash=raw.content_hash,
        )
        report_evd = Evidence.create(
            adapter_id=raw.adapter_id,
            source_url=pdf_url,
            published_at=published_at,
            fetched_at=raw.fetched_at,
            raw_excerpt=f"{summary} | {len(holdings)} ISIN pozisyonu | detay={raw.source_url}",
        )
        batch.events.append(report_event)
        batch.evidence.append(report_evd)
        batch.evidence_links.append(("event", report_event.id, report_evd.id))

        for h in holdings:
            # Key company identity by ISIN (or unique instrument code for ISIN-less
            # gold/certificate/deposit rows) so OCR glitches map to one entity.
            ent_type: EntityType = (
                "company" if (h.is_equity or len(h.isin) == 12) else "security"
            )
            ent_country = (
                h.isin[:2]
                if len(h.isin) == 12 and h.isin[:2].isalpha() and h.isin[-1].isdigit()
                else "TR"
            )
            company = Entity.create(
                entity_type=ent_type,
                canonical_name=h.issuer_name,
                primary_code=h.ticker,
                unique_key=h.isin if len(h.isin) == 12 else f"code:{h.isin}",
                country=ent_country,
                created_from_raw_id=raw.id,
                created_at=raw.fetched_at,
            )
            batch.entities.append(company)
            batch.aliases.append(
                EntityAlias.create(
                    source_entity_id=company.id,
                    canonical_entity_id=company.id,
                    alias_text=h.isin,
                    match_method="exact_code",
                    match_score=1.0,
                    created_at=raw.fetched_at,
                )
            )
            batch.aliases.append(
                EntityAlias.create(
                    source_entity_id=company.id,
                    canonical_entity_id=company.id,
                    alias_text=h.ticker,
                    match_method="exact_code",
                    match_score=1.0,
                    created_at=raw.fetched_at,
                )
            )

            edge = Edge.create(
                src_entity_id=fund_entity.id,
                dst_entity_id=company.id,
                relation_type="HOLDS",
                valid_from=effective_date,
                published_at=published_at,
                fetched_at=raw.fetched_at,
                source_scope="snapshot",
                raw_record_id=raw.id,
                evidence_scope=raw.source_record_id,
            )
            evd = Evidence.create(
                adapter_id=raw.adapter_id,
                source_url=pdf_url,
                published_at=published_at,
                fetched_at=raw.fetched_at,
                raw_excerpt=f"[{h.section}] {h.ticker} ({h.isin}) FTD={h.ftd_pct}% | {h.raw_line}",
            )
            batch.edges.append(edge)
            batch.evidence.append(evd)
            batch.evidence_links.append(("edge", edge.id, evd.id))

            weight_obs = Observation.create(
                subject_type="edge",
                subject_id=edge.id,
                metric_name="portfolio_weight_pct",
                value_num=h.ftd_pct,
                unit="pct",
                currency=None,
                price_adjustment="not_applicable",
                effective_date=effective_date,
                published_at=published_at,
                fetched_at=raw.fetched_at,
                raw_record_id=raw.id,
                source_record_id=f"{raw.source_record_id}:{h.isin}",
            )
            batch.observations.append(weight_obs)
            batch.evidence_links.append(("observation", weight_obs.id, evd.id))

            if h.total_value_try is not None:
                val_obs = Observation.create(
                    subject_type="edge",
                    subject_id=edge.id,
                    metric_name="holding_value_try",
                    value_num=h.total_value_try,
                    unit="currency",
                    currency="TRY",
                    price_adjustment="not_applicable",
                    effective_date=effective_date,
                    published_at=published_at,
                    fetched_at=raw.fetched_at,
                    raw_record_id=raw.id,
                    source_record_id=f"{raw.source_record_id}:{h.isin}",
                )
                batch.observations.append(val_obs)
                batch.evidence_links.append(("observation", val_obs.id, evd.id))

        return batch
