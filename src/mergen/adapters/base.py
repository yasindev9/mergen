"""Base adapter protocol, manifest schema, and parsed batch containers."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field

from mergen.domain.models import (
    Edge,
    Entity,
    EntityAlias,
    Event,
    Evidence,
    Observation,
    RawRecord,
    SlotName,
)

AdapterMode = Literal["api", "http_fetch", "file_drop"]


class AdapterManifest(BaseModel):
    """Validated manifest.yaml declaration for an adapter plugin."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str = Field(min_length=1)
    slots: list[SlotName] = Field(min_length=1)
    adapter_version: str = Field(min_length=1)
    schema_version: str = Field(min_length=1)
    entrypoint: str = Field(min_length=1)
    mode: AdapterMode
    source_name: str = Field(min_length=1)
    source_base_url: str = Field(min_length=1)
    rate_limit_rps: float = Field(gt=0)
    supports_incremental: bool = True
    required_env_vars: list[str] = Field(default_factory=list)
    optional_extras: list[str] = Field(default_factory=list)
    license_notes: str = ""


@dataclass
class ParsedBatch:
    """Processed domain objects extracted from a single RawRecord."""

    entities: list[Entity] = field(default_factory=list)
    aliases: list[EntityAlias] = field(default_factory=list)
    events: list[Event] = field(default_factory=list)
    edges: list[Edge] = field(default_factory=list)
    observations: list[Observation] = field(default_factory=list)
    evidence: list[Evidence] = field(default_factory=list)
    evidence_links: list[tuple[str, str, str]] = field(default_factory=list)
    snapshot_src_entity_id: str | None = None
    snapshot_date: str | None = None
    skipped_reason: str | None = None


class BaseAdapter(Protocol):
    """Contract implemented by every source adapter (no direct SQLite access)."""

    manifest: AdapterManifest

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
    ) -> Iterator[RawRecord]: ...

    def parse_raw(self, raw: RawRecord) -> ParsedBatch: ...


def chunk_date_ranges(since: date, until: date, *, max_days: int = 28) -> list[tuple[date, date]]:
    """Split an inclusive [since, until] window into chunks of at most max_days."""
    if since > until:
        return []
    if max_days < 1:
        raise ValueError("max_days must be >= 1")

    chunks: list[tuple[date, date]] = []
    cursor = since
    step = timedelta(days=max_days - 1)
    while cursor <= until:
        chunk_end = min(cursor + step, until)
        chunks.append((cursor, chunk_end))
        cursor = chunk_end + timedelta(days=1)
    return chunks
