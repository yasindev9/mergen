"""KAP ODA adapter: fetches public disclosures for portfolio companies from `byCriteria`."""

# Author: Yasin Durak | https://github.com/yasindev9/mergen

from __future__ import annotations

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
from mergen.domain.errors import RecordValidationError
from mergen.domain.models import Entity, Event, Evidence, RawRecord, utc_now_iso

BASE_URL = "https://www.kap.org.tr"
DIRECTORY_URL = f"{BASE_URL}/tr/bist-sirketler"
BY_CRITERIA_URL = f"{BASE_URL}/tr/api/disclosure/members/byCriteria"
_DIR_ENTRY_RE = re.compile(
    r'"mkkMemberOid":"(?P<oid>[0-9a-f]{32})","kapMemberTitle":"(?P<title>[^"]+)".*?'
    r'"stockCode":"(?P<code>[^"]+)"'
)
_BATCH_SIZE = 5


def extract_bist_directory(html: str) -> dict[str, dict[str, str]]:
    """Extract stockCode -> {oid, title} map from KAP `/tr/bist-sirketler` SSR HTML."""
    normalized = html.replace('\\"', '"')
    directory: dict[str, dict[str, str]] = {}
    for match in _DIR_ENTRY_RE.finditer(normalized):
        oid = match.group("oid").strip()
        title = match.group("title").strip()
        raw_codes = match.group("code").strip().upper()
        for part in raw_codes.split(","):
            code = part.strip()
            if code and code not in directory:
                directory[code] = {"oid": oid, "title": title}
    return directory


def _parse_kap_date(raw_date: str) -> str:
    for fmt in ("%d.%m.%Y %H:%M:%S", "%d.%m.%Y"):
        try:
            return datetime.strptime(raw_date.strip(), fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return raw_date.strip()[:10]


def _resolve_directory_entry(
    isin: str,
    candidates: list[str],
    directory: dict[str, dict[str, str]],
) -> tuple[str, dict[str, str]] | None:
    """Resolve an ISIN to a verified KAP BIST directory entry without fuzzy guesswork."""
    for cand in candidates:
        info = directory.get(cand)
        if info:
            return cand, info

    if len(isin) >= 8 and isin.startswith("TR"):
        # Turkish equity ISINs commonly embed the ticker or stem at positions 3..8.
        isin_ticker = isin[3:8]
        info = directory.get(isin_ticker)
        if info:
            return isin_ticker, info

        stem = re.sub(r"\d+$", "", isin_ticker)
        if len(stem) >= 4:
            if stem in directory:
                return stem, directory[stem]
            prefix_matches = [code for code in directory if code.startswith(stem)]
            if len(prefix_matches) == 1:
                matched = prefix_matches[0]
                return matched, directory[matched]

    # Also allow stripping trailing OCR '0' digits on candidate tickers (e.g. EUPW0 -> EUPW).
    for cand in candidates:
        trimmed = re.sub(r"0+$", "", cand)
        if len(trimmed) >= 4 and trimmed != cand:
            if trimmed in directory:
                return trimmed, directory[trimmed]
            prefix_matches = [code for code in directory if code.startswith(trimmed)]
            if len(prefix_matches) == 1:
                matched = prefix_matches[0]
                return matched, directory[matched]
    return None


def _extract_codes(item: dict[str, Any]) -> set[str]:
    codes: set[str] = set()
    for field in ("stockCodes", "relatedStocks"):
        val = item.get(field)
        if isinstance(val, str):
            for tok in val.upper().split(","):
                clean = tok.strip()
                if clean:
                    codes.add(clean)
    return codes


class KapOdaAdapter:
    """Fetches ODA disclosures scoped to the equity holdings found in fund PDRs."""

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
        self.last_resolution: dict[str, Any] | None = None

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
        del fund_code
        self.last_resolution = None
        targets = target_companies or []
        if not targets:
            if on_progress:
                on_progress("[tr_kap_oda] Bu fonda şirket hissesi (ÖDA takibi) yok, atlandı.")
            return

        seen_existing = existing_ids or set()
        ts = fetched_at or utc_now_iso()

        with PoliteHttpClient(
            rate_limit_rps=self._rate_limit_rps,
            headers={"Origin": BASE_URL, "Referer": f"{BASE_URL}/"},
            transport=self._transport,
        ) as client:
            if on_progress:
                on_progress("[tr_kap_oda] BIST şirket rehberi indiriliyor...")
            dir_resp = client.get(DIRECTORY_URL)
            directory = extract_bist_directory(dir_resp.text)

            # Resolve each ISIN to a verified KAP member OID using any candidate ticker seen.
            resolved_by_oid: dict[str, dict[str, str]] = {}
            code_to_meta: dict[str, dict[str, str]] = {}
            unresolved_isins: list[str] = []
            valid_target_count = 0
            for entry in targets:
                isin = entry.get("isin", "").strip().upper()
                candidates = [
                    c.strip().upper()
                    for c in entry.get("tickers", "").split(",")
                    if c.strip()
                ]
                if not isin:
                    continue
                valid_target_count += 1
                resolved = _resolve_directory_entry(isin, candidates, directory)
                if resolved is not None:
                    matched_ticker, info = resolved
                    meta = {"isin": isin, "ticker": matched_ticker, "title": info["title"]}
                    resolved_by_oid[info["oid"]] = meta
                    code_to_meta[matched_ticker] = meta
                else:
                    unresolved_isins.append(isin)

            self.last_resolution = {
                "target_count": valid_target_count,
                "resolved_count": len(resolved_by_oid),
                "unresolved_isins": unresolved_isins,
            }
            if unresolved_isins and on_progress:
                on_progress(
                    f"[tr_kap_oda] UYARI: {len(resolved_by_oid)}/{valid_target_count} şirket "
                    f"eşleşti; eksik ISIN: {', '.join(unresolved_isins)}"
                )

            oids = sorted(resolved_by_oid.keys())
            if not oids:
                if on_progress:
                    on_progress("[tr_kap_oda] Eşleşen KAP şirket OID'si bulunamadı.")
                return

            # Save official KAP company titles from `bist-sirketler` once per target set
            # so BIST issuers with zero ODA disclosures still upgrade out of PDF cell drift.
            dir_targets = sorted(resolved_by_oid.values(), key=lambda m: (m["isin"], m["ticker"]))
            dir_hash = hashlib.sha256(
                json.dumps(dir_targets, ensure_ascii=False, sort_keys=True).encode("utf-8")
            ).hexdigest()[:16]
            dir_rec_id = f"bist_dir:{dir_hash}"
            if dir_rec_id not in seen_existing:
                yield RawRecord.create(
                    adapter_id=self.manifest.id,
                    slot="disclosure",
                    source_record_id=dir_rec_id,
                    source_url=DIRECTORY_URL,
                    payload_format="json",
                    payload=json.dumps(
                        {"kind": "bist_directory", "targets": dir_targets},
                        ensure_ascii=False,
                        sort_keys=True,
                    ),
                    effective_date=until.isoformat(),
                    published_at=until.isoformat(),
                    fetched_at=ts,
                )

            batches = [oids[i : i + _BATCH_SIZE] for i in range(0, len(oids), _BATCH_SIZE)]
            total_batches = len(batches)
            emitted_indices: set[int] = set()
            for b_idx, oid_batch in enumerate(batches, start=1):
                if on_progress:
                    names = ", ".join(resolved_by_oid[o]["ticker"] for o in oid_batch)
                    on_progress(f"[tr_kap_oda] Grup {b_idx}/{total_batches} ({names}) sorgulanıyor")
                resp = client.post_json(
                    BY_CRITERIA_URL,
                    {
                        "fromDate": since.isoformat(),
                        "toDate": until.isoformat(),
                        "memberType": "IGS",
                        "mkkMemberOidList": oid_batch,
                        "disclosureClass": "ODA",
                    },
                )
                items = resp.json()
                if not isinstance(items, list):
                    continue

                for item in items:
                    if not isinstance(item, dict):
                        continue
                    disc_idx = item.get("disclosureIndex")
                    if not isinstance(disc_idx, int) or disc_idx in emitted_indices:
                        continue
                    emitted_indices.add(disc_idx)
                    source_rec_id = f"oda:{disc_idx}"
                    if source_rec_id in seen_existing:
                        continue

                    matched_codes = _extract_codes(item) & set(code_to_meta.keys())
                    if not matched_codes:
                        # Fallback to oid_batch only if KAP returned it directly for single oid
                        if len(oid_batch) == 1:
                            matched_codes = {resolved_by_oid[oid_batch[0]]["ticker"]}
                        else:
                            continue

                    linked_targets = [
                        code_to_meta[c] for c in sorted(matched_codes)
                    ]
                    pub_iso = _parse_kap_date(str(item.get("publishDate") or ""))
                    if pub_iso < since.isoformat() or pub_iso > until.isoformat():
                        continue

                    yield RawRecord.create(
                        adapter_id=self.manifest.id,
                        slot="disclosure",
                        source_record_id=source_rec_id,
                        source_url=f"{BASE_URL}/tr/Bildirim/{disc_idx}",
                        payload_format="json",
                        payload=json.dumps(
                            {"item": item, "targets": linked_targets},
                            ensure_ascii=False,
                            sort_keys=True,
                        ),
                        effective_date=pub_iso,
                        published_at=pub_iso,
                        fetched_at=ts,
                    )

    def parse_raw(self, raw: RawRecord) -> ParsedBatch:
        try:
            envelope: dict[str, Any] = json.loads(raw.payload)
        except json.JSONDecodeError as exc:
            raise RecordValidationError(f"KAP ÖDA ham JSON bozuk: {exc}") from exc

        if envelope.get("kind") == "bist_directory":
            dir_targets = envelope.get("targets") or []
            batch = ParsedBatch()
            for target in dir_targets:
                if not isinstance(target, dict):
                    continue
                isin = str(target.get("isin") or "").strip().upper()
                ticker = str(target.get("ticker") or "").strip().upper()
                title = str(target.get("title") or "").strip()
                if not isin or not ticker or not title:
                    continue
                batch.entities.append(
                    Entity.create(
                        entity_type="company",
                        canonical_name=title,
                        primary_code=ticker,
                        unique_key=isin,
                        created_from_raw_id=raw.id,
                        created_at=raw.fetched_at,
                    )
                )
            if not batch.entities:
                return ParsedBatch(skipped_reason="empty_directory")
            return batch

        item = envelope.get("item")
        targets = envelope.get("targets") or []
        if not isinstance(item, dict) or not isinstance(targets, list) or not targets:
            raise RecordValidationError("KAP ÖDA kaydında item veya target şirket eksik.")

        pub_date = _parse_kap_date(str(item.get("publishDate") or raw.published_at or ""))
        subject = str(item.get("subject") or "Özel Durum Açıklaması").strip()
        summary = str(item.get("summary") or subject).strip()
        kap_title = str(item.get("kapTitle") or "").strip()
        excerpt = f"[{subject}] {summary} — {kap_title}".strip()

        batch = ParsedBatch()
        evd = Evidence.create(
            adapter_id=raw.adapter_id,
            source_url=raw.source_url,
            published_at=pub_date,
            fetched_at=raw.fetched_at,
            raw_excerpt=excerpt[:2500],
        )
        batch.evidence.append(evd)

        for target in targets:
            if not isinstance(target, dict):
                continue
            isin = str(target.get("isin") or "").strip().upper()
            ticker = str(target.get("ticker") or "").strip().upper()
            title = str(target.get("title") or kap_title or ticker).strip()
            if not isin or not ticker:
                continue

            company = Entity.create(
                entity_type="company",
                canonical_name=title,
                primary_code=ticker,
                unique_key=isin,
                created_from_raw_id=raw.id,
                created_at=raw.fetched_at,
            )
            batch.entities.append(company)
            event = Event.create(
                event_type="disclosure",
                title=f"{ticker} · {summary}"[:180],
                summary=excerpt[:280],
                primary_entity_id=company.id,
                effective_date=pub_date,
                published_at=pub_date,
                fetched_at=raw.fetched_at,
                raw_record_id=raw.id,
                adapter_id=raw.adapter_id,
                source_record_id=f"{raw.source_record_id}:{isin}",
                content_hash=raw.content_hash,
            )
            batch.events.append(event)
            batch.evidence_links.append(("event", event.id, evd.id))

        if not batch.events:
            return ParsedBatch(skipped_reason="no_target_company_matched")
        return batch
