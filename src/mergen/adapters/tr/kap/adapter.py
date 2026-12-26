"""KAP monthly Portfolio Distribution Report (PDR) adapter for RBH."""

from __future__ import annotations

import calendar
import json
import re
from collections.abc import Callable, Iterator
from datetime import date, datetime
from pathlib import Path
from typing import Any

import httpx

from mergen.adapters.base import AdapterManifest, ParsedBatch
from mergen.adapters.http import PoliteHttpClient
from mergen.adapters.tr.kap.ocr import OcrRow, extract_pdr_rows, strip_java_pdf_wrapper
from mergen.adapters.tr.kap.pdr_parser import parse_pdr_rows, validate_pdr_holdings
from mergen.domain.errors import ConfigError, RecordValidationError
from mergen.domain.ids import compute_content_hash
from mergen.domain.models import (
    Edge,
    Entity,
    EntityAlias,
    Event,
    Evidence,
    Observation,
    RawRecord,
    utc_now_iso,
)

BASE_URL = "https://www.kap.org.tr"
PDR_SUBJECT_OID = "8aca490d502e34b801502e380044002b"
# Verified KAP fund OIDs from Phase 0 discovery.
KNOWN_FUND_OIDS: dict[str, str] = {
    "RBH": "4028328d65442dfb0165b3cb827867e4",
}
_DOWNLOAD_LINK_RE = re.compile(
    r"/tr/api/file/download/[A-Za-z0-9]+|"
    r"https?://www\.kap\.org\.tr/tr/api/file/download/[A-Za-z0-9]+"
)


def _period_end_date(year: int, month: int) -> str:
    last_day = calendar.monthrange(year, month)[1]
    return date(year, month, last_day).isoformat()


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
        code = (fund_code or "RBH").strip().upper()
        fund_oid = KNOWN_FUND_OIDS.get(code)
        if not fund_oid:
            raise ConfigError(
                f"KAP PDR fundOid henüz tanımlı değil: {code} "
                f"(bilinenler: {', '.join(sorted(KNOWN_FUND_OIDS))})"
            )

        ts = fetched_at or utc_now_iso()
        # Add 35-day buffer because a month's PDR is published in the first week of next month.
        days = max(30, min(365, (until - since).days + 35))
        list_url = (
            f"{BASE_URL}/tr/api/disclosure/filter/FILTERYFBF/"
            f"{fund_oid}/{PDR_SUBJECT_OID}/{days}"
        )
        since_iso = since.isoformat()
        until_iso = until.isoformat()

        with PoliteHttpClient(
            rate_limit_rps=self._rate_limit_rps,
            transport=self._transport,
        ) as client:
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
                pub_raw = str(basic.get("publishDate") or "")
                if not isinstance(disc_index, int) or not year or not donem:
                    continue
                effective_date = _period_end_date(int(year), int(donem))
                published_at = _parse_kap_publish_date(pub_raw)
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
                pdf_url = matches[0]
                if pdf_url.startswith("/"):
                    pdf_url = f"{BASE_URL}{pdf_url}"

                pdf_resp = client.get(pdf_url)
                clean_pdf = strip_java_pdf_wrapper(pdf_resp.content)

                def _report_ocr(
                    msg: str,
                    _i: int = idx,
                    _t: int = total,
                    _d: str = effective_date,
                ) -> None:
                    if on_progress:
                        on_progress(f"[tr_kap] {_i}/{_t} {_d} {msg}")

                method, page_count, rows = extract_pdr_rows(clean_pdf, on_progress=_report_ocr)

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
        holdings, group_totals = parse_pdr_rows(ocr_rows)
        validate_pdr_holdings(holdings, group_totals)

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
            # Key company identity by ISIN so occasional OCR ticker glitches
            # across months map to the same canonical entity.
            company = Entity.create(
                entity_type="company",
                canonical_name=h.issuer_name,
                primary_code=h.ticker,
                unique_key=h.isin,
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
