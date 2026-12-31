"""TCMB PPK (Monetary Policy Committee) meeting dates and press release calendar adapter."""

# Author: Yasin Durak | https://github.com/yasindev9/mergen

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterator
from datetime import date
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

import httpx
from selectolax.lexbor import LexborHTMLParser

from mergen.adapters.base import AdapterManifest, ParsedBatch
from mergen.adapters.http import PoliteHttpClient
from mergen.domain.errors import RecordValidationError
from mergen.domain.models import Entity, Event, Evidence, RawRecord, utc_now_iso

BASE_URL = "https://www.tcmb.gov.tr"
PPK_YEAR_URL = (
    f"{BASE_URL}/wps/wcm/connect/TR/TCMB+TR/Main+Menu/Temel+Faaliyetler/Para+Politikasi/PPK/{{year}}"
)
_MONTH_MAP_TR: dict[str, int] = {
    "ocak": 1,
    "subat": 2,
    "şubat": 2,
    "mart": 3,
    "nisan": 4,
    "mayis": 5,
    "mayıs": 5,
    "haziran": 6,
    "temmuz": 7,
    "agustos": 8,
    "ağustos": 8,
    "eylul": 9,
    "eylül": 9,
    "ekim": 10,
    "kasim": 11,
    "kasım": 11,
    "aralik": 12,
    "aralık": 12,
}
_TR_DATE_RE = re.compile(
    r"(\d{1,2})\s+(Ocak|Şubat|Subat|Mart|Nisan|Mayıs|Mayis|Haziran|Temmuz|"
    r"Ağustos|Agustos|Eylül|Eylul|Ekim|Kasım|Kasim|Aralık|Aralik)\s+(\d{4})",
    re.IGNORECASE,
)
_PRESS_LINK_RE = re.compile(r"/duyurular/basin/(\d{4})/(duy\d{4}-\d+)", re.IGNORECASE)


def parse_ppk_year_html(html: str, year: int) -> list[dict[str, str]]:
    """Extract dated PPK meeting decision & summary entries from TCMB annual HTML page."""
    tree = LexborHTMLParser(html)
    entries: list[dict[str, str]] = []
    seen_slugs: set[str] = set()

    for node in tree.css("a[href]"):
        href = (node.attributes.get("href") or "").strip()
        m_link = _PRESS_LINK_RE.search(href)
        if not m_link:
            continue
        link_year = int(m_link.group(1))
        slug = m_link.group(2).lower()
        if link_year != year or slug in seen_slugs:
            continue

        text = " ".join(node.text(separator=" ").split())
        m_date = _TR_DATE_RE.search(text)
        if not m_date:
            continue
        day_n = int(m_date.group(1))
        month_n = _MONTH_MAP_TR.get(m_date.group(2).lower())
        yr_n = int(m_date.group(3))
        if month_n is None:
            continue
        iso_date = date(yr_n, month_n, day_n).isoformat()

        # Inspect cell/row text and 2-column TCMB schedule layout (`[decision, summary]`).
        td_node = node.parent if (node.parent and node.parent.tag in ("td", "th")) else None
        row_node = td_node.parent if (td_node and td_node.parent) else None
        ctx_node = row_node if row_node is not None else td_node
        parent_txt = " ".join((ctx_node.text(separator=" ") if ctx_node else text).split())
        if "özet" in parent_txt.lower() or "ozet" in parent_txt.lower():
            kind = "summary"
        elif row_node is not None and td_node is not None:
            row_cells = row_node.css("td, th")
            kind = "summary" if (len(row_cells) == 2 and row_cells[1] == td_node) else "rate"
        else:
            kind = "rate"
        title = (
            f"TCMB PPK Toplantı Özeti ({iso_date})"
            if kind == "summary"
            else f"TCMB PPK Faiz Kararı ({iso_date})"
        )
        full_url = urljoin(BASE_URL, href)
        seen_slugs.add(slug)
        entries.append(
            {
                "slug": slug,
                "date": iso_date,
                "kind": kind,
                "title": title,
                "url": full_url,
                "raw_text": text[:200],
            }
        )

    entries.sort(key=lambda item: (item["date"], item["slug"]))
    return entries


class TcmbPpkAdapter:
    """Downloads official annual TCMB PPK decision & summary dates."""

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
        del fund_code, target_companies
        seen_existing = existing_ids or set()
        ts = fetched_at or utc_now_iso()
        since_iso = since.isoformat()
        until_iso = until.isoformat()

        with PoliteHttpClient(
            rate_limit_rps=self._rate_limit_rps,
            transport=self._transport,
        ) as client:
            for year in range(since.year, until.year + 1):
                url = PPK_YEAR_URL.format(year=year)
                if on_progress:
                    on_progress(f"[tr_tcmb_ppk] {year} PPK takvimi kontrol ediliyor...")
                resp = client.get(url)
                entries = parse_ppk_year_html(resp.text, year)
                for item in entries:
                    if item["date"] < since_iso or item["date"] > until_iso:
                        continue
                    source_rec_id = f"ppk:{item['slug']}"
                    if source_rec_id in seen_existing:
                        continue
                    yield RawRecord.create(
                        adapter_id=self.manifest.id,
                        slot="regulatory",
                        source_record_id=source_rec_id,
                        source_url=item["url"],
                        payload_format="json",
                        payload=json.dumps(item, ensure_ascii=False, sort_keys=True),
                        effective_date=item["date"],
                        published_at=item["date"],
                        fetched_at=ts,
                    )

    def parse_raw(self, raw: RawRecord) -> ParsedBatch:
        try:
            data: dict[str, Any] = json.loads(raw.payload)
        except json.JSONDecodeError as exc:
            raise RecordValidationError(f"TCMB PPK ham JSON bozuk: {exc}") from exc

        iso_date = str(data.get("date") or "").strip()
        title = str(data.get("title") or "").strip()
        if not iso_date or not title:
            raise RecordValidationError("TCMB PPK kaydında date veya title eksik.")

        inst = Entity.create(
            entity_type="institution",
            canonical_name="Türkiye Cumhuriyet Merkez Bankası (PPK)",
            primary_code="TCMB_PPK",
            created_from_raw_id=raw.id,
            created_at=raw.fetched_at,
        )
        ev = Event.create(
            event_type="regulatory_decision",
            title=title,
            summary=str(data.get("raw_text") or title)[:280],
            primary_entity_id=inst.id,
            effective_date=iso_date,
            published_at=iso_date,
            fetched_at=raw.fetched_at,
            raw_record_id=raw.id,
            adapter_id=raw.adapter_id,
            source_record_id=raw.source_record_id,
            content_hash=raw.content_hash,
        )
        evd = Evidence.create(
            adapter_id=raw.adapter_id,
            source_url=raw.source_url,
            published_at=iso_date,
            fetched_at=raw.fetched_at,
            raw_excerpt=f"{title} | {data.get('raw_text') or ''}".strip(),
        )
        return ParsedBatch(
            entities=[inst],
            events=[ev],
            evidence=[evd],
            evidence_links=[("event", ev.id, evd.id)],
        )
