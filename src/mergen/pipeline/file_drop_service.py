"""Transactional `file_drop` import service (commit DB & file_drop_log BEFORE moving files)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Literal

from mergen.adapters.file_drop import (
    discover_drop_files,
    move_file_after_commit,
    parse_drop_file,
    validate_drop_adapter_id,
)
from mergen.config import WorkspacePaths
from mergen.domain.errors import ConfigError, RecordValidationError
from mergen.domain.models import SlotName, utc_now_iso
from mergen.storage import RawRecordRepository, open_write_connection

DropStatus = Literal["imported", "skipped_duplicate", "failed"]


@dataclass(frozen=True)
class FileDropItemResult:
    filename: str
    sha256: str
    status: DropStatus
    records_inserted: int
    records_filtered: int
    moved_to: str | None = None
    error_message: str | None = None


@dataclass(frozen=True)
class FileDropSummary:
    adapter_id: str
    import_dir: Path
    imported_files: int
    skipped_duplicates: int
    failed_files: int
    records_inserted: int
    records_filtered: int
    items: tuple[FileDropItemResult, ...]


def import_file_drop(
    paths: WorkspacePaths,
    adapter_id: str,
    *,
    slot: SlotName = "eod_market",
    since: date | None = None,
    until: date | None = None,
) -> FileDropSummary:
    """Import dropped files from `<workspace>/imports/<adapter_id>/` safely and idempotently."""
    if not paths.db_path.exists():
        raise ConfigError(
            f"Veritabanı bulunamadı: {paths.db_path}. Önce `mergen init` çalıştırın."
        )
    clean_adapter = validate_drop_adapter_id(adapter_id)
    import_dir = paths.imports_dir / clean_adapter
    processed_dir = import_dir / "processed"
    failed_dir = import_dir / "failed"

    candidates = discover_drop_files(import_dir)
    if not candidates:
        return FileDropSummary(
            adapter_id=clean_adapter,
            import_dir=import_dir,
            imported_files=0,
            skipped_duplicates=0,
            failed_files=0,
            records_inserted=0,
            records_filtered=0,
            items=(),
        )

    results: list[FileDropItemResult] = []
    imported_files = 0
    skipped_duplicates = 0
    failed_files = 0
    total_inserted = 0
    total_filtered = 0

    conn = open_write_connection(paths.db_path)
    try:
        raw_repo = RawRecordRepository(conn)
        for cand in candidates:
            existing = conn.execute(
                "SELECT status FROM file_drop_log WHERE file_sha256 = ?",
                (cand.sha256,),
            ).fetchone()
            if existing is not None:
                skipped_duplicates += 1
                results.append(
                    FileDropItemResult(
                        filename=cand.filename,
                        sha256=cand.sha256,
                        status="skipped_duplicate",
                        records_inserted=0,
                        records_filtered=0,
                    )
                )
                continue

            now = utc_now_iso()
            try:
                parsed = parse_drop_file(
                    cand,
                    adapter_id=clean_adapter,
                    slot=slot,
                    since=since,
                    until=until,
                    fetched_at=now,
                )
            except RecordValidationError as exc:
                conn.execute("BEGIN IMMEDIATE;")
                conn.execute(
                    """
                    INSERT OR IGNORE INTO file_drop_log
                        (file_sha256, adapter_id, filename, status, error_message, processed_at)
                    VALUES (?, ?, ?, 'failed', ?, ?)
                    """,
                    (cand.sha256, clean_adapter, cand.filename, exc.message, now),
                )
                conn.execute("COMMIT;")
                dest = move_file_after_commit(cand, failed_dir)
                failed_files += 1
                results.append(
                    FileDropItemResult(
                        filename=cand.filename,
                        sha256=cand.sha256,
                        status="failed",
                        records_inserted=0,
                        records_filtered=0,
                        moved_to=str(dest),
                        error_message=exc.message,
                    )
                )
                continue

            # Commit raw_records + file_drop_log FIRST; move the file only after commit succeeds.
            conn.execute("BEGIN IMMEDIATE;")
            try:
                inserted = sum(1 for rec in parsed.records if raw_repo.upsert(rec))
                conn.execute(
                    """
                    INSERT INTO file_drop_log
                        (file_sha256, adapter_id, filename, status, error_message, processed_at)
                    VALUES (?, ?, ?, 'ok', NULL, ?)
                    """,
                    (cand.sha256, clean_adapter, cand.filename, now),
                )
                conn.execute("COMMIT;")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise

            dest = move_file_after_commit(cand, processed_dir)
            imported_files += 1
            total_inserted += inserted
            total_filtered += parsed.filtered_out
            results.append(
                FileDropItemResult(
                    filename=cand.filename,
                    sha256=cand.sha256,
                    status="imported",
                    records_inserted=inserted,
                    records_filtered=parsed.filtered_out,
                    moved_to=str(dest),
                )
            )
    finally:
        conn.close()

    return FileDropSummary(
        adapter_id=clean_adapter,
        import_dir=import_dir,
        imported_files=imported_files,
        skipped_duplicates=skipped_duplicates,
        failed_files=failed_files,
        records_inserted=total_inserted,
        records_filtered=total_filtered,
        items=tuple(results),
    )
