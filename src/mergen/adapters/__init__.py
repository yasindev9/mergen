"""Adapter contracts, manifests, and registry helpers."""

from mergen.adapters.base import (
    AdapterManifest,
    BaseAdapter,
    ParsedBatch,
    chunk_date_ranges,
)
from mergen.adapters.http import PoliteHttpClient, redact_secrets
from mergen.adapters.registry import load_enabled_adapters, load_manifest

__all__ = [
    "AdapterManifest",
    "BaseAdapter",
    "ParsedBatch",
    "PoliteHttpClient",
    "chunk_date_ranges",
    "load_enabled_adapters",
    "load_manifest",
    "redact_secrets",
]
