"""Sync orchestration: downloads unmodified records into `raw_records` only."""

# Author: Yasin Durak | https://github.com/yasindev9/mergen

from __future__ import annotations

import json
import os
import re
import time
import tomllib
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx

from mergen.adapters.base import chunk_date_ranges
from mergen.adapters.registry import load_enabled_adapters
from mergen.adapters.tr.kap.ocr import OcrRow
from mergen.adapters.tr.kap.pdr_parser import parse_pdr_rows
from mergen.config import WorkspacePaths, load_env_file
from mergen.domain.errors import ConfigError, EngineError
from mergen.domain.ids import deterministic_id
from mergen.domain.models import RunStatus, SyncRun, SyncState, utc_now_iso
from mergen.storage import (
    RawRecordRepository,
    SyncStateRepository,
    init_database,
    open_write_connection,
)


@dataclass
class AdapterSyncResult:
    adapter_id: str
    status: str  # ok | degraded | dry_run
    fetched: int = 0
    inserted: int = 0
    duplicates: int = 0
    db_total: int = 0
    last_record_date: str | None = None
    chunks: int = 1
    error_code: str | None = None
    error_message: str | None = None
    resolved_count: int | None = None
    target_count: int | None = None
    unresolved_isins: list[str] = field(default_factory=list)


@dataclass
class SyncSummary:
    run_id: str | None
    since: date
    until: date
    fund_code: str
    dry_run: bool
    results: list[AdapterSyncResult] = field(default_factory=list)

    @property
    def overall_status(self) -> str:
        if self.dry_run:
            return "dry_run"
        if any(r.status == "degraded" for r in self.results):
            return "degraded"
        return "ok"


def parse_since_arg(raw_value: str) -> date:
    """Parse `YYYY/MM`, `YYYY-MM`, or `YYYY-MM-DD` into a `date`."""
    cleaned = raw_value.strip()
    for fmt in ("%Y/%m/%d", "%Y-%m-%d", "%Y/%m", "%Y-%m"):
        try:
            dt = datetime.strptime(cleaned, fmt)
            return date(dt.year, dt.month, dt.day if "%d" in fmt else 1)
        except ValueError:
            continue
    raise ConfigError(
        f"Geçersiz başlangıç tarihi: {raw_value!r} (örnek: 2026/06 veya 2026-06-01)"
    )


def _load_workspace_config(config_path: Path) -> dict[str, Any]:
    if not config_path.exists():
        raise ConfigError(f"config.toml bulunamadı: {config_path}. Önce `mergen init` çalıştırın.")
    return tomllib.loads(config_path.read_text(encoding="utf-8"))


def _merged_env(env_path: Path | None) -> dict[str, str]:
    merged = load_env_file(env_path)
    # OS environment variables take precedence over local .env file
    for key in ("TCMB_EVDS_API_KEY",):
        if os.environ.get(key):
            merged[key] = os.environ[key]
    return merged


def _collect_target_companies_from_raw(
    raw_repo: RawRecordRepository,
    *,
    fund_code: str,
) -> list[dict[str, str]]:
    """Collect ISIN -> candidate tickers directly from raw KAP PDR records.

    Reading from raw_records lets a fresh workspace run `sync` -> `parse` in one pass
    without needing `parse` between Wave 1 (PDR) and Wave 2 (company ODA).
    """
    candidates_by_isin: dict[str, list[str]] = {}
    names_by_isin: dict[str, list[str]] = {}
    all_pdrs = []
    for status in ("pending", "parsed"):
        all_pdrs.extend(raw_repo.list_by_status(status, adapter_id="tr_kap", limit=500))

    prefix = f"pdr:{fund_code}:"
    for raw in all_pdrs:
        if not raw.source_record_id.startswith(prefix):
            continue
        try:
            payload = json.loads(raw.payload)
            ocr_rows = [
                OcrRow.from_dict(r) for r in payload.get("rows") or [] if isinstance(r, dict)
            ]
            holdings, _ = parse_pdr_rows(ocr_rows)
        except Exception:  # noqa: BLE001
            continue
        for h in holdings:
            # KAP ÖDA only tracks Turkish BIST issuers; skip foreign ISINs & non-equities.
            if not h.is_equity or not h.isin.startswith("TR"):
                continue
            bucket = candidates_by_isin.setdefault(h.isin, [])
            if h.ticker and h.ticker not in bucket:
                bucket.append(h.ticker)
            name_bucket = names_by_isin.setdefault(h.isin, [])
            if h.issuer_name and h.issuer_name not in name_bucket:
                name_bucket.append(h.issuer_name)

    return [
        {
            "isin": isin,
            "tickers": ",".join(tickers),
            "names": "|".join(names_by_isin.get(isin, [])),
        }
        for isin, tickers in sorted(candidates_by_isin.items())
    ]


_FUND_CODE_RE = re.compile(r"^[A-Z0-9]{2,6}$")


def validate_fund_code(fund_code: str) -> str:
    """Validate TEFAS fund code syntax before making any network calls."""
    cleaned = fund_code.strip().upper()
    if not _FUND_CODE_RE.match(cleaned):
        raise ConfigError(
            f"Geçersiz fon kodu: {fund_code!r}. "
            "TEFAS fon kodları 2–6 harf veya rakamdan oluşmalıdır."
        )
    return cleaned


def run_sync(
    paths: WorkspacePaths,
    *,
    since: date | None = None,
    until: date | None = None,
    fund_code: str | None = None,
    adapter_ids: list[str] | None = None,
    dry_run: bool = False,
    env_path: Path | None = None,
    transport: httpx.BaseTransport | None = None,
    on_adapter_done: Callable[[AdapterSyncResult], None] | None = None,
    on_progress: Callable[[str], None] | None = None,
) -> SyncSummary:
    """Run enabled adapters and persist raw records into SQLite `raw_records`."""
    config = _load_workspace_config(paths.config_path)
    ws_cfg = config.get("workspace", {})
    adp_cfg = config.get("adapters", {})

    configured_enabled = list(adp_cfg.get("enabled", ["tr_tefas", "tr_evds"]))
    selected_ids = adapter_ids if adapter_ids else configured_enabled
    needs_fund = any(aid in ("tr_tefas", "tr_kap", "tr_kap_oda") for aid in selected_ids)
    raw_fund = (
        fund_code
        if fund_code is not None
        else (str(ws_cfg.get("default_fund", "")) if needs_fund else "")
    )
    if raw_fund.strip():
        resolved_fund = validate_fund_code(raw_fund)
    elif needs_fund:
        raise ConfigError(
            "Hedef fon belirtilmedi. Lütfen `--fund <KOD>` yazın "
            "veya config.toml içinde `default_fund` tanımlayın."
        )
    else:
        resolved_fund = "MARKET"
    resolved_since = since or parse_since_arg(str(ws_cfg.get("default_since", "2026-06-01")))
    resolved_until = until or date.today()
    if resolved_since > resolved_until:
        raise ConfigError(
            f"Başlangıç tarihi ({resolved_since}) bitiş tarihinden ({resolved_until}) büyük olamaz."
        )

    rate_limits = {
        str(k): float(v) for k, v in (adp_cfg.get("rate_limits") or {}).items()
    }
    env_values = _merged_env(env_path)

    adapters = load_enabled_adapters(
        selected_ids,
        rate_limits=rate_limits,
        env_values=env_values,
        transport=transport,
    )
    # Guarantee Wave-1 PDR discovery runs before Wave-2 company ODA disclosures.
    adapters.sort(key=lambda a: 1 if a.manifest.id == "tr_kap_oda" else 0)
    if not adapters:
        raise ConfigError(
            f"Etkinleştirilmiş ve hazır adaptör bulunamadı: {', '.join(selected_ids)}"
        )

    summary = SyncSummary(
        run_id=None,
        since=resolved_since,
        until=resolved_until,
        fund_code=resolved_fund,
        dry_run=dry_run,
    )

    if dry_run:
        chunks = chunk_date_ranges(resolved_since, resolved_until, max_days=28)
        for adapter in adapters:
            if adapter.manifest.id == "tr_tefas":
                planned_chunks = len(chunks)
            elif adapter.manifest.id == "tr_spk":
                planned_chunks = resolved_until.year - resolved_since.year + 1
            elif adapter.manifest.id == "tr_kap":
                months = (resolved_until.year - resolved_since.year) * 12 + (
                    resolved_until.month - resolved_since.month
                )
                planned_chunks = max(1, months + 1)
            else:
                planned_chunks = 2
            res = AdapterSyncResult(
                adapter_id=adapter.manifest.id,
                status="dry_run",
                chunks=planned_chunks,
            )
            summary.results.append(res)
            if on_adapter_done:
                on_adapter_done(res)
        return summary

    init_database(paths.db_path)
    conn = open_write_connection(paths.db_path)
    try:
        raw_repo = RawRecordRepository(conn)
        state_repo = SyncStateRepository(conn)
        started_at = utc_now_iso()
        run_id = deterministic_id(
            "run",
            "sync",
            time.time_ns(),
            resolved_fund,
            resolved_since.isoformat(),
            resolved_until.isoformat(),
        )
        summary.run_id = run_id
        state_repo.start_run(
            SyncRun(
                run_id=run_id,
                command="sync",
                started_at=started_at,
                status="running",
                params_json=json.dumps(
                    {
                        "since": resolved_since.isoformat(),
                        "until": resolved_until.isoformat(),
                        "fund": resolved_fund,
                        "adapters": [a.manifest.id for a in adapters],
                    },
                    ensure_ascii=False,
                ),
            )
        )

        for adapter in adapters:
            aid = adapter.manifest.id
            res = AdapterSyncResult(adapter_id=aid, status="ok")
            prev_state = state_repo.get_state(aid)
            existing_ids = raw_repo.list_source_record_ids(aid)
            targets = (
                _collect_target_companies_from_raw(raw_repo, fund_code=resolved_fund)
                if aid == "tr_kap_oda"
                else None
            )
            try:
                for raw_record in adapter.fetch_raw(
                    since=resolved_since,
                    until=resolved_until,
                    fund_code=resolved_fund,
                    fetched_at=started_at,
                    existing_ids=existing_ids,
                    on_progress=on_progress,
                    target_companies=targets,
                ):
                    conn.execute("BEGIN IMMEDIATE;")
                    if raw_repo.upsert(raw_record):
                        res.inserted += 1
                    else:
                        res.duplicates += 1
                    conn.execute("COMMIT;")
                    res.fetched += 1
                    if raw_record.effective_date and (
                        res.last_record_date is None
                        or raw_record.effective_date > res.last_record_date
                    ):
                        res.last_record_date = raw_record.effective_date

                prev_last = prev_state.last_record_date if prev_state else None
                merged_last = (
                    max(prev_last, res.last_record_date)
                    if prev_last and res.last_record_date
                    else (res.last_record_date or prev_last)
                )
                res.last_record_date = merged_last
                res.db_total = raw_repo.count_distinct_records(aid)

                resolution = getattr(adapter, "last_resolution", None)
                warn_code: str | None = None
                warn_msg: str | None = None
                if isinstance(resolution, dict):
                    res.resolved_count = int(resolution.get("resolved_count", 0))
                    res.target_count = int(resolution.get("target_count", 0))
                    raw_missing = resolution.get("unresolved_isins") or []
                    res.unresolved_isins = [str(item) for item in raw_missing if item]
                    if res.unresolved_isins:
                        warn_code = "unresolved_isin"
                        warn_msg = (
                            f"{res.resolved_count}/{res.target_count} şirket eşleşti; "
                            f"eksik: {', '.join(res.unresolved_isins)}"
                        )

                state_repo.upsert_state(
                    SyncState(
                        adapter_id=aid,
                        last_cursor=resolved_until.isoformat(),
                        last_success_at=utc_now_iso(),
                        last_record_date=merged_last,
                        avg_batch_count=float(res.fetched),
                        health_status="ok",
                        last_error_code=warn_code,
                        last_error_message=warn_msg,
                    )
                )
            except EngineError as exc:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                res.status = "degraded"
                res.error_code = exc.code
                res.error_message = exc.message
                res.db_total = raw_repo.count_distinct_records(aid)
                state_repo.upsert_state(
                    SyncState(
                        adapter_id=aid,
                        last_cursor=prev_state.last_cursor if prev_state else None,
                        last_success_at=prev_state.last_success_at if prev_state else None,
                        last_record_date=prev_state.last_record_date if prev_state else None,
                        avg_batch_count=prev_state.avg_batch_count if prev_state else None,
                        health_status="degraded",
                        last_error_code=exc.code,
                        last_error_message=exc.message,
                    )
                )
            summary.results.append(res)
            if on_adapter_done:
                on_adapter_done(res)
            # If TEFAS confirmed the fund does not exist, abort remaining adapters immediately.
            if aid == "tr_tefas" and res.error_code == "fund_not_found":
                break

        final_status: RunStatus = "degraded" if summary.overall_status == "degraded" else "ok"
        state_repo.finish_run(
            run_id,
            status=final_status,
            finished_at=utc_now_iso(),
            summary_json=json.dumps(
                [r.__dict__ for r in summary.results],
                ensure_ascii=False,
            ),
        )
    finally:
        conn.close()

    return summary


def get_fund_smart_since(paths: WorkspacePaths, fund_code: str) -> date | None:
    """Return `last_date - 5 days` for an already-synced fund so tail updates stay fast."""
    if not paths.db_path.exists():
        return None
    from mergen.pipeline.workspace_service import list_funds

    target = fund_code.strip().upper()
    for item in list_funds(paths):
        if item.code.upper() == target and item.last_date:
            try:
                return date.fromisoformat(item.last_date) - timedelta(days=5)
            except ValueError:
                return None
    return None


def run_sync_all_existing(
    paths: WorkspacePaths,
    *,
    until: date | None = None,
    dry_run: bool = False,
    env_path: Path | None = None,
    transport: httpx.BaseTransport | None = None,
    on_adapter_done: Callable[[AdapterSyncResult], None] | None = None,
    on_progress: Callable[[str], None] | None = None,
) -> list[SyncSummary]:
    """Incrementally refresh every synced fund plus shared EVDS/SPK feeds once."""
    if not paths.db_path.exists():
        raise ConfigError(
            "Veritabanı bulunamadı. İlk kurulum için: init, ardından sync <YYYY/MM> --fund <KOD>."
        )
    from mergen.pipeline.workspace_service import list_funds

    funds = list_funds(paths)
    if not funds:
        raise ConfigError(
            "Henüz kayıtlı fon yok. İlk indirme için: sync 2026/06 --fund <KOD>."
        )

    config = _load_workspace_config(paths.config_path)
    ws_cfg = config.get("workspace", {})
    adp_cfg = config.get("adapters", {})
    default_since = parse_since_arg(str(ws_cfg.get("default_since", "2026-06-01")))
    all_enabled = list(adp_cfg.get("enabled", ["tr_tefas", "tr_evds"]))
    fund_only_adapters = [a for a in all_enabled if a not in ("tr_evds", "tr_spk")]
    end_d = until or date.today()

    summaries: list[SyncSummary] = []
    for idx, fund in enumerate(funds):
        start_d = default_since
        if fund.last_date:
            try:
                start_d = date.fromisoformat(fund.last_date) - timedelta(days=5)
            except ValueError:
                start_d = default_since
        start_d = min(start_d, end_d)
        if on_progress:
            on_progress(
                f"[sync] {idx + 1}/{len(funds)} {fund.code} güncelleniyor "
                f"({start_d.isoformat()} → {end_d.isoformat()})..."
            )
        chosen = all_enabled if idx == 0 else fund_only_adapters
        summaries.append(
            run_sync(
                paths,
                since=start_d,
                until=end_d,
                fund_code=fund.code,
                adapter_ids=chosen,
                dry_run=dry_run,
                env_path=env_path,
                transport=transport,
                on_adapter_done=on_adapter_done,
                on_progress=on_progress,
            )
        )
    return summaries
