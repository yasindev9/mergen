"""SPK weekly bulletin PDF adapter: downloads PDFs, stores text, splits into events."""

# Author: Yasin Durak | https://github.com/yasindev9/mergen

from __future__ import annotations

import io
import json
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

import httpx
import pdfplumber
from selectolax.lexbor import LexborHTMLParser

from mergen.adapters.base import AdapterManifest, ParsedBatch
from mergen.adapters.http import PoliteHttpClient
from mergen.adapters.tr.spk.tables import (
    SpkTable,
    classify_table_schema,
    extract_spk_tables,
    format_spk_table_row,
)
from mergen.domain.errors import RecordValidationError
from mergen.domain.ids import compute_content_hash
from mergen.domain.models import Entity, Event, EventType, Evidence, RawRecord, utc_now_iso

ARCHIVE_URL_TEMPLATE = "https://spk.gov.tr/spk-bultenleri/{year}-yili-spk-bultenleri"
_BULLETIN_LINK_RE = re.compile(r"/data/[^\"'\s]+/(?P<year>\d{4})-(?P<num>\d+)\.pdf$", re.IGNORECASE)
_ARCHIVE_PAGE_RE = re.compile(r"[?&]s=(?P<page>\d+)\b")
_HEADER_RE = re.compile(r"(?P<no>\d{4}/\d+)\s+(?P<date>\d{2}/\d{2}/\d{4})")
_SECTION_RE = re.compile(r"^(?P<letter>[A-ZÇĞİÖŞÜ])\.\s+(?P<title>.+)$")
_NUMBERED_SUB_RE = re.compile(r"^(?P<num>\d{1,2})\.\s+(?P<title>.+)$")
_ALPHA_ITEM_RE = re.compile(r"^(?P<alpha>[a-zçğıöşü])\)\s+(?P<rest>.+)$")
_FOOTER_RULE_RE = re.compile(r"^_{10,}$")
_PAGE_NUMBER_RE = re.compile(r"^\d{1,3}$")
_PAGE_MARKER_RE = re.compile(r"^=== SAYFA \d+ ===$")
_MAX_EXCERPT_LEN = 20_000


@dataclass(frozen=True)
class BulletinItem:
    key: str
    section: str
    title: str
    body: str
    event_type: EventType


def parse_bulletin_header(text: str) -> tuple[str, str] | None:
    """Extract (bulletin_no, published_at_iso) from the opening lines of an SPK bulletin."""
    match = _HEADER_RE.search(text[:800])
    if match is None:
        return None
    bulletin_no = match.group("no")
    published_at = datetime.strptime(match.group("date"), "%d/%m/%Y").strftime("%Y-%m-%d")
    return bulletin_no, published_at


def clean_spk_text(raw_text: str) -> str:
    """Strip repeating SPK address footers, separator rules, and standalone page numbers."""
    cleaned_lines: list[str] = []
    skip_footer = False
    for line in raw_text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if _PAGE_MARKER_RE.match(stripped):
            skip_footer = False
            continue
        if _FOOTER_RULE_RE.match(stripped):
            skip_footer = True
            continue
        if skip_footer:
            if stripped.startswith(("MERKEZ ", "İSTANBUL TEMSİLCİLİĞİ", "ISTANBUL TEMSILCILIGI")):
                continue
            skip_footer = False
        if stripped.startswith(("MERKEZ Eskişehir Yolu", "İSTANBUL TEMSİLCİLİĞİ")):
            continue
        if _PAGE_NUMBER_RE.match(stripped):
            continue
        cleaned_lines.append(stripped)
    return "\n".join(cleaned_lines)


def _is_regulatory_section(section_letter: str, heading: str) -> bool:
    upper = heading.upper()
    return section_letter == "C" or any(
        kw in upper for kw in ("CEZA", "SUÇ DUYURUSU", "YAPTIRIM", "TEDBİR", "TEDBIR")
    )


def _looks_like_section_heading(line: str) -> tuple[str, str] | None:
    match = _SECTION_RE.match(line)
    if match is None:
        return None
    title = match.group("title").strip()
    letters = [ch for ch in title if ch.isalpha()]
    if not letters:
        return None
    upper_ratio = sum(1 for ch in letters if ch.isupper()) / len(letters)
    if upper_ratio < 0.7 or len(title) < 5:
        return None
    return match.group("letter"), title


def split_spk_items(cleaned_text: str) -> list[BulletinItem]:
    """Deterministically split cleaned SPK bulletin text into section/item events."""
    items: list[BulletinItem] = []
    current_section = "GENEL"
    current_section_title = "Genel Duyurular"
    current_sub_title = ""
    current_item_key: str | None = None
    current_item_title = ""
    buffer: list[str] = []
    sub_counter = 0

    def flush() -> None:
        nonlocal current_item_key, current_item_title, buffer
        body = "\n".join(buffer).strip()
        if current_item_key and body:
            ev_type: EventType = (
                "regulatory_decision"
                if _is_regulatory_section(current_section, current_section_title)
                else "bulletin_item"
            )
            title = current_item_title.strip() or current_section_title
            items.append(
                BulletinItem(
                    key=current_item_key,
                    section=current_section,
                    title=title[:180],
                    body=body,
                    event_type=ev_type,
                )
            )
        current_item_key = None
        current_item_title = ""
        buffer = []

    for line in cleaned_text.splitlines():
        if line in ("SERMAYE PİYASASI KURULU", "BÜLTENİ") or _HEADER_RE.fullmatch(line):
            continue

        sec = _looks_like_section_heading(line)
        if sec is not None:
            flush()
            current_section, current_section_title = sec
            current_sub_title = ""
            sub_counter = 0
            continue

        num_match = _NUMBERED_SUB_RE.match(line)
        if num_match is not None:
            sub_num = num_match.group("num")
            sub_rest = num_match.group("title").strip()
            # Keep numbered sub-headings cleanly separated across all sections
            flush()
            current_sub_title = sub_rest
            sub_counter += 1
            current_item_key = f"{current_section}.{sub_num}_{sub_counter}"
            current_item_title = f"{current_section}.{sub_num} {sub_rest}"
            buffer = [line]
            continue

        alpha_match = _ALPHA_ITEM_RE.match(line)
        if alpha_match is not None and current_section == "C":
            alpha_key = alpha_match.group("alpha")
            rest = alpha_match.group("rest").strip()
            flush()
            current_item_key = f"{current_section}.{sub_counter}.{alpha_key}"
            prefix = f"{current_sub_title} — " if current_sub_title else ""
            current_item_title = f"{current_section}) {prefix}{alpha_key}) {rest[:110]}"
            buffer = [line]
            continue

        if current_item_key is None:
            sub_counter += 1
            current_item_key = f"{current_section}.{sub_counter}"
            current_item_title = f"{current_section}. {current_section_title}"
        buffer.append(line)

    flush()
    return items


def extract_pdf_text(pdf_bytes: bytes) -> tuple[int, str]:
    """Extract page-delimited text from an SPK PDF using pdfplumber."""
    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        parts: list[str] = []
        for idx, page in enumerate(pdf.pages, start=1):
            text = page.extract_text() or ""
            parts.append(f"=== SAYFA {idx} ===\n{text}")
        return len(pdf.pages), "\n".join(parts)


def extract_archive_page_numbers(html: str) -> list[int]:
    """Extract sorted pagination page numbers (`?s=2`, `?s=3`, ...) from an SPK archive page."""
    pages = {int(match.group("page")) for match in _ARCHIVE_PAGE_RE.finditer(html)}
    return sorted(p for p in pages if p >= 2)


def extract_bulletin_links(html: str, page_url: str, year: int) -> list[tuple[int, str]]:
    """Return unique (bulletin_number, pdf_url) sorted newest-first for a given year."""
    tree = LexborHTMLParser(html)
    seen: dict[int, str] = {}
    for node in tree.css("a[href]"):
        href = (node.attributes.get("href") or "").strip()
        if not href:
            continue
        full_url = urljoin(page_url, href)
        match = _BULLETIN_LINK_RE.search(full_url)
        if match and int(match.group("year")) == year:
            num = int(match.group("num"))
            seen.setdefault(num, full_url)
    return sorted(seen.items(), key=lambda pair: pair[0], reverse=True)


class SpkAdapter:
    """Fetches weekly SPK bulletin PDFs and parses them into dated regulatory events."""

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
        del fund_code, target_companies  # Weekly bulletins are shared across all entities.
        seen_existing = existing_ids or set()
        ts = fetched_at or utc_now_iso()
        since_iso = since.isoformat()
        until_iso = until.isoformat()

        with PoliteHttpClient(
            rate_limit_rps=self._rate_limit_rps,
            transport=self._transport,
        ) as client:
            for year in range(until.year, since.year - 1, -1):
                archive_url = ARCHIVE_URL_TEMPLATE.format(year=year)
                resp = client.get(archive_url)
                if resp.status_code == 404:
                    continue

                page_urls = [archive_url]
                for page_num in extract_archive_page_numbers(resp.text):
                    page_urls.append(f"{archive_url}?s={page_num}")

                seen_nums: set[int] = set()
                older_streak = 0
                stop_year = False
                for idx, page_url in enumerate(page_urls):
                    page_html = resp.text if idx == 0 else client.get(page_url).text
                    links = extract_bulletin_links(page_html, page_url, year)
                    for num, pdf_url in links:
                        if num in seen_nums:
                            continue
                        seen_nums.add(num)
                        candidate_id = f"spk:{year}/{num}"
                        if candidate_id in seen_existing:
                            if on_progress:
                                on_progress(f"[tr_spk] {candidate_id} zaten mevcut, atlandı")
                            continue
                        if on_progress:
                            on_progress(f"[tr_spk] {candidate_id} indiriliyor...")
                        pdf_resp = client.get(pdf_url)
                        if pdf_resp.status_code != 200 or pdf_resp.content[:4] != b"%PDF":
                            continue

                        page_count, extracted_text = extract_pdf_text(pdf_resp.content)
                        tables = extract_spk_tables(pdf_resp.content)
                        header = parse_bulletin_header(extracted_text)
                        if header is None:
                            bulletin_no = f"{year}/{num}"
                            published_at = None
                        else:
                            bulletin_no, published_at = header

                        if published_at is not None:
                            if published_at > until_iso:
                                continue
                            if published_at < since_iso:
                                older_streak += 1
                                if older_streak >= 2:
                                    stop_year = True
                                    break
                                continue
                            older_streak = 0

                        payload = json.dumps(
                            {
                                "bulletin_no": bulletin_no,
                                "published_at": published_at,
                                "page_count": page_count,
                                "pdf_sha256": compute_content_hash(pdf_resp.content),
                                "text": extracted_text,
                                "tables": [tbl.to_dict() for tbl in tables],
                            },
                            ensure_ascii=False,
                            sort_keys=True,
                        )
                        yield RawRecord.create(
                            adapter_id=self.manifest.id,
                            slot="regulatory",
                            source_record_id=f"spk:{bulletin_no}",
                            source_url=pdf_url,
                            payload_format="pdf_text",
                            payload=payload,
                            effective_date=published_at,
                            published_at=published_at,
                            fetched_at=ts,
                        )
                    if stop_year:
                        break

    def parse_raw(self, raw: RawRecord) -> ParsedBatch:
        try:
            data: dict[str, Any] = json.loads(raw.payload)
        except json.JSONDecodeError as exc:
            raise RecordValidationError(f"SPK ham payload JSON bozuk: {exc}") from exc

        text = str(data.get("text") or "")
        if not text.strip():
            return ParsedBatch(skipped_reason="empty_pdf_text")

        bulletin_no = str(data.get("bulletin_no") or raw.source_record_id.replace("spk:", ""))
        published_at = str(data.get("published_at") or raw.published_at or "").strip()
        if not published_at:
            header = parse_bulletin_header(text)
            if header is None:
                raise RecordValidationError(f"SPK bülten tarihi bulunamadı: {bulletin_no}")
            bulletin_no, published_at = header

        cleaned = clean_spk_text(text)
        items = split_spk_items(cleaned)
        if not items:
            return ParsedBatch(skipped_reason="no_items_extracted")

        spk_entity = Entity.create(
            entity_type="institution",
            canonical_name="Sermaye Piyasası Kurulu",
            primary_code="SPK",
            created_from_raw_id=raw.id,
            created_at=raw.fetched_at,
        )
        batch = ParsedBatch(entities=[spk_entity])

        for item in items:
            excerpt = item.body[:_MAX_EXCERPT_LEN]
            item_hash = compute_content_hash(item.body)
            event = Event.create(
                event_type=item.event_type,
                title=f"SPK {bulletin_no} · {item.title}",
                summary=excerpt[:280],
                primary_entity_id=spk_entity.id,
                effective_date=published_at,
                published_at=published_at,
                fetched_at=raw.fetched_at,
                raw_record_id=raw.id,
                adapter_id=raw.adapter_id,
                source_record_id=f"{raw.source_record_id}:{item.key}",
                content_hash=item_hash,
            )
            evidence = Evidence.create(
                adapter_id=raw.adapter_id,
                source_url=raw.source_url,
                published_at=published_at,
                fetched_at=raw.fetched_at,
                raw_excerpt=excerpt,
            )
            batch.events.append(event)
            batch.evidence.append(evidence)
            batch.evidence_links.append(("event", event.id, evidence.id))

        # Structured per-row events for standard SPK tables (zero cross-row contamination).
        raw_tables = data.get("tables") or []
        for t_idx, t_dict in enumerate(raw_tables):
            if not isinstance(t_dict, dict):
                continue
            tbl = SpkTable.from_dict(t_dict)
            schema = classify_table_schema(tbl.headers)
            if schema == "generic_table":
                continue
            for r_idx, row in enumerate(tbl.rows):
                ev_type_raw, heading, expert_sum, labeled = format_spk_table_row(tbl.headers, row)
                if not labeled.strip():
                    continue
                ev_type: EventType = (
                    "regulatory_decision"
                    if ev_type_raw == "regulatory_decision"
                    else "bulletin_item"
                )
                row_hash = compute_content_hash(labeled)
                row_event = Event.create(
                    event_type=ev_type,
                    title=f"SPK {bulletin_no} · [TABLO] {heading}"[:180],
                    summary=expert_sum[:360],
                    primary_entity_id=spk_entity.id,
                    effective_date=published_at,
                    published_at=published_at,
                    fetched_at=raw.fetched_at,
                    raw_record_id=raw.id,
                    adapter_id=raw.adapter_id,
                    source_record_id=f"{raw.source_record_id}:tbl:{t_idx}:{r_idx}",
                    content_hash=row_hash,
                )
                row_evd = Evidence.create(
                    adapter_id=raw.adapter_id,
                    source_url=raw.source_url,
                    published_at=published_at,
                    fetched_at=raw.fetched_at,
                    raw_excerpt=labeled[:_MAX_EXCERPT_LEN],
                )
                batch.events.append(row_event)
                batch.evidence.append(row_evd)
                batch.evidence_links.append(("event", row_event.id, row_evd.id))

        return batch
