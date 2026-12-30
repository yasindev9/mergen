"""Manifest loader and built-in adapter registry."""

from __future__ import annotations

from pathlib import Path

import httpx
import yaml
from pydantic import ValidationError

from mergen.adapters.base import AdapterManifest, BaseAdapter
from mergen.adapters.tr.evds.adapter import EvdsAdapter
from mergen.adapters.tr.kap.adapter import KapPdrAdapter
from mergen.adapters.tr.kap_oda.adapter import KapOdaAdapter
from mergen.adapters.tr.spk.adapter import SpkAdapter
from mergen.adapters.tr.tcmb_ppk.adapter import TcmbPpkAdapter
from mergen.adapters.tr.tefas.adapter import TefasAdapter
from mergen.domain.errors import ConfigError, ManifestError

SUPPORTED_SCHEMA_VERSION = "1.0"


def load_manifest(path: Path) -> AdapterManifest:
    """Safely parse and validate an adapter manifest.yaml file."""
    if not path.exists():
        raise ManifestError(f"Manifest dosyası bulunamadı: {path}")
    try:
        raw_data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ManifestError(f"Manifest YAML okunamadı ({path}): {exc}") from exc

    try:
        manifest = AdapterManifest.model_validate(raw_data)
    except ValidationError as exc:
        raise ManifestError(f"Manifest geçersiz ({path}): {exc}") from exc

    if manifest.schema_version != SUPPORTED_SCHEMA_VERSION:
        raise ManifestError(
            f"Uyumsuz schema_version ({manifest.id}): "
            f"{manifest.schema_version} != {SUPPORTED_SCHEMA_VERSION}"
        )
    return manifest


def discover_builtin_manifests() -> dict[str, AdapterManifest]:
    """Return manifests for all currently implemented built-in adapters."""
    paths = (
        TefasAdapter.manifest_path(),
        EvdsAdapter.manifest_path(),
        SpkAdapter.manifest_path(),
        KapPdrAdapter.manifest_path(),
        KapOdaAdapter.manifest_path(),
        TcmbPpkAdapter.manifest_path(),
    )
    manifests: dict[str, AdapterManifest] = {}
    for path in paths:
        manifest = load_manifest(path)
        if manifest.id in manifests:
            raise ConfigError(f"Çakışan adaptör kimliği: {manifest.id}")
        manifests[manifest.id] = manifest
    return manifests


def load_enabled_adapters(
    enabled_ids: list[str],
    *,
    rate_limits: dict[str, float] | None = None,
    env_values: dict[str, str] | None = None,
    transport: httpx.BaseTransport | None = None,
) -> list[BaseAdapter]:
    """Instantiate built-in adapters matching enabled_ids (ignores unimplemented IDs cleanly)."""
    manifests = discover_builtin_manifests()
    limits = rate_limits or {}
    env = env_values or {}
    adapters: list[BaseAdapter] = []

    for adapter_id in enabled_ids:
        manifest = manifests.get(adapter_id)
        if manifest is None:
            continue
        rate_limit = limits.get(adapter_id)
        if adapter_id == "tr_tefas":
            adapters.append(
                TefasAdapter(manifest, rate_limit_rps=rate_limit, transport=transport)
            )
        elif adapter_id == "tr_evds":
            adapters.append(
                EvdsAdapter(
                    manifest,
                    api_key=env.get("TCMB_EVDS_API_KEY"),
                    rate_limit_rps=rate_limit,
                    transport=transport,
                )
            )
        elif adapter_id == "tr_spk":
            adapters.append(
                SpkAdapter(manifest, rate_limit_rps=rate_limit, transport=transport)
            )
        elif adapter_id == "tr_kap":
            adapters.append(
                KapPdrAdapter(manifest, rate_limit_rps=rate_limit, transport=transport)
            )
        elif adapter_id == "tr_kap_oda":
            adapters.append(
                KapOdaAdapter(manifest, rate_limit_rps=rate_limit, transport=transport)
            )
        elif adapter_id == "tr_tcmb_ppk":
            adapters.append(
                TcmbPpkAdapter(manifest, rate_limit_rps=rate_limit, transport=transport)
            )
    return adapters
