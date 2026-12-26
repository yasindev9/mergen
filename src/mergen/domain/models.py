"""Core Pydantic v2 domain models aligned with 03_DATA_SCHEMA.md."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from mergen.domain.ids import compute_content_hash, deterministic_id, normalize_name_tr

SlotName = Literal["disclosure", "fund_data", "regulatory", "eod_market"]
PayloadFormat = Literal["json", "html", "text", "csv_row", "pdf_text"]
ParseStatus = Literal["pending", "parsed", "rejected", "skipped"]
EntityType = Literal[
    "fund",
    "company",
    "person",
    "institution",
    "index",
    "security",
    "macro_series",
]
MatchMethod = Literal["exact_code", "rule", "rapidfuzz", "manual_review"]
ReviewStatus = Literal["pending", "approved", "rejected"]
EventType = Literal[
    "disclosure",
    "portfolio_report",
    "regulatory_decision",
    "bulletin_item",
]
RelationType = Literal["HOLDS", "MANAGED_BY", "ISSUED_BY", "DECISION_ON", "MENTIONS"]
EdgeScope = Literal["snapshot", "delta"]
SubjectType = Literal["entity", "edge"]
PriceAdjustment = Literal["raw", "split_adjusted", "total_return", "not_applicable"]
MetricStatus = Literal["ok", "not_applicable", "skipped"]
HealthStatus = Literal["ok", "degraded", "stale", "never_run"]
RunStatus = Literal["running", "ok", "degraded", "failed"]


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format."""
    return datetime.now(UTC).isoformat(timespec="seconds")


class _FrozenModel(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class RawRecord(_FrozenModel):
    """Unmodified record downloaded by `mergen sync`."""

    id: str
    adapter_id: str = Field(min_length=1)
    slot: SlotName
    source_record_id: str = Field(min_length=1)
    content_hash: str = Field(min_length=16)
    source_url: str = Field(min_length=1)
    effective_date: str | None = None
    published_at: str | None = None
    fetched_at: str = Field(min_length=1)
    payload_format: PayloadFormat
    payload: str
    parse_status: ParseStatus = "pending"
    parse_error_code: str | None = None
    parse_error_msg: str | None = None
    supersedes_id: str | None = None

    @classmethod
    def create(
        cls,
        *,
        adapter_id: str,
        slot: SlotName,
        source_record_id: str,
        source_url: str,
        payload_format: PayloadFormat,
        payload: str,
        fetched_at: str | None = None,
        effective_date: str | None = None,
        published_at: str | None = None,
        supersedes_id: str | None = None,
    ) -> RawRecord:
        digest = compute_content_hash(payload)
        return cls(
            id=deterministic_id("raw", adapter_id, source_record_id, digest),
            adapter_id=adapter_id,
            slot=slot,
            source_record_id=source_record_id,
            content_hash=digest,
            source_url=source_url,
            effective_date=effective_date,
            published_at=published_at,
            fetched_at=fetched_at or utc_now_iso(),
            payload_format=payload_format,
            payload=payload,
            supersedes_id=supersedes_id,
        )


class Entity(_FrozenModel):
    """Tracked actor or instrument (fund, company, person, index, etc.)."""

    id: str
    entity_type: EntityType
    canonical_name: str = Field(min_length=1)
    normalized_name: str = Field(min_length=1)
    primary_code: str | None = None
    country: str = "TR"
    created_from_raw_id: str | None = None
    created_at: str = Field(min_length=1)

    @classmethod
    def create(
        cls,
        *,
        entity_type: EntityType,
        canonical_name: str,
        primary_code: str | None = None,
        unique_key: str | None = None,
        country: str = "TR",
        created_from_raw_id: str | None = None,
        created_at: str | None = None,
    ) -> Entity:
        norm_name = normalize_name_tr(canonical_name)
        clean_code = primary_code.strip().upper() if primary_code else None
        key = unique_key.strip().upper() if unique_key else (clean_code or norm_name)
        return cls(
            id=deterministic_id("ent", entity_type, country.upper(), key),
            entity_type=entity_type,
            canonical_name=canonical_name.strip(),
            normalized_name=norm_name,
            primary_code=clean_code,
            country=country.upper(),
            created_from_raw_id=created_from_raw_id,
            created_at=created_at or utc_now_iso(),
        )


class EntityAlias(_FrozenModel):
    """Reversible link from a source entity to its canonical entity."""

    id: str
    source_entity_id: str
    canonical_entity_id: str
    alias_text: str = Field(min_length=1)
    match_method: MatchMethod
    match_score: float | None = Field(default=None, ge=0.0, le=1.0)
    is_active: bool = True
    created_at: str = Field(min_length=1)

    @classmethod
    def create(
        cls,
        *,
        source_entity_id: str,
        canonical_entity_id: str,
        alias_text: str,
        match_method: MatchMethod,
        match_score: float | None = None,
        created_at: str | None = None,
    ) -> EntityAlias:
        return cls(
            id=deterministic_id(
                "ali",
                source_entity_id,
                canonical_entity_id,
                match_method,
                alias_text.strip().upper(),
            ),
            source_entity_id=source_entity_id,
            canonical_entity_id=canonical_entity_id,
            alias_text=alias_text.strip(),
            match_method=match_method,
            match_score=match_score,
            created_at=created_at or utc_now_iso(),
        )


class EntityReview(_FrozenModel):
    """Ambiguous entity match waiting for manual approval or rejection."""

    id: str
    left_entity_id: str
    right_entity_id: str
    match_method: str
    match_score: float = Field(ge=0.0, le=1.0)
    status: ReviewStatus = "pending"
    decided_at: str | None = None
    note: str | None = None


class Event(_FrozenModel):
    """Dated official occurrence (disclosure, PDR, SPK item, etc.)."""

    id: str
    event_type: EventType
    title: str = Field(min_length=1)
    summary: str | None = None
    primary_entity_id: str | None = None
    effective_date: str | None = None
    published_at: str = Field(min_length=1)
    fetched_at: str = Field(min_length=1)
    raw_record_id: str = Field(min_length=1)
    supersedes_id: str | None = None

    @classmethod
    def create(
        cls,
        *,
        event_type: EventType,
        title: str,
        published_at: str,
        fetched_at: str,
        raw_record_id: str,
        adapter_id: str,
        source_record_id: str,
        content_hash: str,
        summary: str | None = None,
        primary_entity_id: str | None = None,
        effective_date: str | None = None,
        supersedes_id: str | None = None,
    ) -> Event:
        return cls(
            id=deterministic_id("evt", adapter_id, source_record_id, content_hash),
            event_type=event_type,
            title=title.strip(),
            summary=summary,
            primary_entity_id=primary_entity_id,
            effective_date=effective_date,
            published_at=published_at,
            fetched_at=fetched_at,
            raw_record_id=raw_record_id,
            supersedes_id=supersedes_id,
        )


class Edge(_FrozenModel):
    """Factual, time-bounded structural relationship between two entities."""

    id: str
    src_entity_id: str = Field(min_length=1)
    dst_entity_id: str = Field(min_length=1)
    relation_type: RelationType
    valid_from: str = Field(min_length=1)
    valid_to: str | None = None
    published_at: str = Field(min_length=1)
    fetched_at: str = Field(min_length=1)
    source_scope: EdgeScope
    raw_record_id: str = Field(min_length=1)

    @classmethod
    def create(
        cls,
        *,
        src_entity_id: str,
        dst_entity_id: str,
        relation_type: RelationType,
        valid_from: str,
        published_at: str,
        fetched_at: str,
        source_scope: EdgeScope,
        raw_record_id: str,
        evidence_scope: str = "",
        valid_to: str | None = None,
    ) -> Edge:
        return cls(
            id=deterministic_id(
                "edg",
                src_entity_id,
                dst_entity_id,
                relation_type,
                valid_from,
                evidence_scope,
            ),
            src_entity_id=src_entity_id,
            dst_entity_id=dst_entity_id,
            relation_type=relation_type,
            valid_from=valid_from,
            valid_to=valid_to,
            published_at=published_at,
            fetched_at=fetched_at,
            source_scope=source_scope,
            raw_record_id=raw_record_id,
        )


class Observation(_FrozenModel):
    """Numeric measurement attached to an entity or structural edge."""

    id: str
    subject_type: SubjectType
    subject_id: str = Field(min_length=1)
    metric_name: str = Field(min_length=1)
    value_num: float
    unit: str = Field(min_length=1)
    currency: str | None = None
    price_adjustment: PriceAdjustment = "not_applicable"
    effective_date: str = Field(min_length=1)
    published_at: str = Field(min_length=1)
    fetched_at: str = Field(min_length=1)
    raw_record_id: str = Field(min_length=1)

    @classmethod
    def create(
        cls,
        *,
        subject_type: SubjectType,
        subject_id: str,
        metric_name: str,
        value_num: float,
        unit: str,
        effective_date: str,
        published_at: str,
        fetched_at: str,
        raw_record_id: str,
        source_record_id: str,
        currency: str | None = None,
        price_adjustment: PriceAdjustment = "not_applicable",
    ) -> Observation:
        return cls(
            id=deterministic_id(
                "obs",
                subject_type,
                subject_id,
                metric_name,
                effective_date,
                source_record_id,
            ),
            subject_type=subject_type,
            subject_id=subject_id,
            metric_name=metric_name,
            value_num=value_num,
            unit=unit,
            currency=currency,
            price_adjustment=price_adjustment,
            effective_date=effective_date,
            published_at=published_at,
            fetched_at=fetched_at,
            raw_record_id=raw_record_id,
        )


class Evidence(_FrozenModel):
    """Source provenance linking processed records back to an original excerpt."""

    id: str
    adapter_id: str = Field(min_length=1)
    source_url: str = Field(min_length=1)
    published_at: str = Field(min_length=1)
    fetched_at: str = Field(min_length=1)
    raw_excerpt: str = Field(min_length=1)
    content_hash: str = Field(min_length=16)

    @classmethod
    def create(
        cls,
        *,
        adapter_id: str,
        source_url: str,
        published_at: str,
        fetched_at: str,
        raw_excerpt: str,
    ) -> Evidence:
        excerpt_hash = compute_content_hash(raw_excerpt)
        return cls(
            id=deterministic_id("evd", adapter_id, source_url, published_at, excerpt_hash),
            adapter_id=adapter_id,
            source_url=source_url,
            published_at=published_at,
            fetched_at=fetched_at,
            raw_excerpt=raw_excerpt,
            content_hash=excerpt_hash,
        )


class DerivedMetric(_FrozenModel):
    """Computed statistic, graph, or ML metric stored separately from edges."""

    id: str
    entity_id: str | None = None
    metric_name: str = Field(min_length=1)
    status: MetricStatus
    value_num: float | None = None
    value_json: str | None = None
    reason: str | None = None
    suggested_alt: str | None = None
    method: str = Field(min_length=1)
    window_start: str | None = None
    window_end: str | None = None
    as_of: str = Field(min_length=1)
    params_json: str = "{}"
    lineage_json: str = "[]"
    computed_at: str = Field(min_length=1)
    sync_run_id: str | None = None


class SyncState(_FrozenModel):
    """Per-adapter synchronization health and cursor state."""

    adapter_id: str = Field(min_length=1)
    last_cursor: str | None = None
    last_success_at: str | None = None
    last_record_date: str | None = None
    avg_batch_count: float | None = None
    health_status: HealthStatus = "never_run"
    last_error_code: str | None = None
    last_error_message: str | None = None


class SyncRun(_FrozenModel):
    """Execution log entry for sync, parse, or analyze commands."""

    run_id: str
    command: Literal["sync", "parse", "analyze"]
    started_at: str
    finished_at: str | None = None
    status: RunStatus
    params_json: str
    summary_json: str | None = None
