"""Pure file_drop reader/normalizer (no SQLite access; pipeline owns DB commits & moves)."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import re
import shutil
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

from mergen.domain.errors import ConfigError, RecordValidationError
from mergen.domain.models import PayloadFormat, RawRecord, SlotName, utc_now_iso

SUPPORTED_DROP_SUFFIXES: tuple[str, ...] = (".csv", ".json", ".xlsx", ".pdf")
_VALID_ADAPTER_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_DATE_KEYS = (
    "effective_date",
    "published_at",
    "date",
    "tarih",
    "yayin_tarihi",
    "islem_tarihi",
    "period_end",
)
_ISO_DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})")
_TR_DATE_RE = re.compile(r"^(\d{2})\.(\d{2})\.(\d{4})")


@dataclass(frozen=True)
class DropCandidate:
    """One file discovered inside `<workspace>/imports/<adapter_id>/`."""

    path: Path
    filename: str
    sha256: str


@dataclass(frozen=True)
class DropParseResult:
    """Extracted RawRecord rows from a single drop file before DB commit."""

    records: list[RawRecord]
    filtered_out: int


def validate_drop_adapter_id(adapter_id: str) -> str:
    """Validate adapter_id slug to prevent path traversal under `imports/`."""
    clean = adapter_id.strip().lower()
    if not _VALID_ADAPTER_ID_RE.match(clean):
        raise ConfigError(
            f"Geçersiz adaptör adı: {adapter_id!r}. "
            "Yalnızca küçük harf, rakam, '_' ve '-' kullanın."
        )
    return clean


def discover_drop_files(import_dir: Path) -> list[DropCandidate]:
    """Scan `<import_dir>` sorted by filename, skipping subdirectories and hidden files."""
    if not import_dir.exists():
        return []
    items: list[DropCandidate] = []
    for entry in sorted(import_dir.iterdir(), key=lambda p: p.name.lower()):
        if not entry.is_file():
            continue
        if entry.name.startswith("."):
            continue
        if entry.suffix.lower() not in SUPPORTED_DROP_SUFFIXES:
            continue
        digest = hashlib.sha256(entry.read_bytes()).hexdigest()
        items.append(DropCandidate(path=entry, filename=entry.name, sha256=digest))
    return items


def _normalize_date_str(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, date):
        return value.isoformat()
    text = str(value).strip()
    if not text:
        return None
    m_iso = _ISO_DATE_RE.match(text)
    if m_iso:
        try:
            return date(int(m_iso.group(1)), int(m_iso.group(2)), int(m_iso.group(3))).isoformat()
        except ValueError:
            return None
    m_tr = _TR_DATE_RE.match(text)
    if m_tr:
        try:
            return date(int(m_tr.group(3)), int(m_tr.group(2)), int(m_tr.group(1))).isoformat()
        except ValueError:
            return None
    return None


def _extract_dates_from_row(row: dict[str, Any]) -> tuple[str | None, str | None]:
    lowered = {str(k).strip().lower(): v for k, v in row.items()}
    eff: str | None = None
    pub: str | None = None
    for key in _DATE_KEYS:
        if key not in lowered:
            continue
        parsed = _normalize_date_str(lowered[key])
        if parsed is None:
            continue
        if key in ("published_at", "yayin_tarihi"):
            pub = pub or parsed
        else:
            eff = eff or parsed
    if eff is None and pub is not None:
        eff = pub
    if pub is None and eff is not None:
        pub = eff
    return eff, pub


def _in_window(record_date: str | None, *, since: date | None, until: date | None) -> bool:
    if since is None and until is None:
        return True
    if record_date is None:
        return True
    try:
        parsed = date.fromisoformat(record_date[:10])
    except ValueError:
        return True
    if since is not None and parsed < since:
        return False
    if until is not None and parsed > until:
        return False
    return True


def _rows_from_csv(data: bytes, filename: str) -> list[dict[str, Any]]:
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise RecordValidationError(
            f"CSV dosyası UTF-8 olarak okunamadı ({filename}): {exc}"
        ) from exc
    sample = text[:2048]
    delimiter = ","
    if sample.count(";") > sample.count(","):
        delimiter = ";"
    reader = csv.DictReader(io.StringIO(text), delimiter=delimiter)
    if not reader.fieldnames:
        raise RecordValidationError(f"CSV başlık satırı bulunamadı: {filename}")
    rows: list[dict[str, Any]] = []
    for raw_row in reader:
        if not any(str(v or "").strip() for v in raw_row.values()):
            continue
        cleaned = {
            str(k).strip(): (v.strip() if isinstance(v, str) else v)
            for k, v in raw_row.items()
            if k is not None
        }
        rows.append(cleaned)
    return rows


def _rows_from_json(data: bytes, filename: str) -> list[dict[str, Any]]:
    try:
        text = data.decode("utf-8-sig")
        obj = json.loads(text)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RecordValidationError(f"JSON okunamadı ({filename}): {exc}") from exc
    if isinstance(obj, list):
        if not all(isinstance(item, dict) for item in obj):
            raise RecordValidationError(
                f"JSON dizisindeki tüm öğeler nesne (dict) olmalıdır: {filename}"
            )
        return obj
    if isinstance(obj, dict):
        if isinstance(obj.get("records"), list):
            items = obj["records"]
            if not all(isinstance(item, dict) for item in items):
                raise RecordValidationError(
                    f"`records` içindeki tüm öğeler nesne olmalıdır: {filename}"
                )
            return items
        return [obj]
    raise RecordValidationError(
        f"Desteklenmeyen JSON kökü ({type(obj).__name__}): {filename}"
    )


def _rows_from_xlsx(path: Path, filename: str) -> list[dict[str, Any]]:
    try:
        import openpyxl  # type: ignore[import-untyped]
    except ImportError as exc:
        raise RecordValidationError(
            f"`.xlsx` okumak için opsiyonel `openpyxl` paketi gerekli: {filename}"
        ) from exc
    try:
        wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
        ws = wb.active
        if ws is None:
            wb.close()
            raise RecordValidationError(f"Excel dosyasında etkin sayfa bulunamadı: {filename}")
        all_rows = list(ws.iter_rows(values_only=True))
        wb.close()
    except RecordValidationError:
        raise
    except Exception as exc:
        raise RecordValidationError(f"Excel dosyası okunamadı ({filename}): {exc}") from exc
    if not all_rows:
        return []
    headers = [str(c).strip() if c is not None else f"col_{i}" for i, c in enumerate(all_rows[0])]
    out: list[dict[str, Any]] = []
    for values in all_rows[1:]:
        if not any(v is not None and str(v).strip() != "" for v in values):
            continue
        row: dict[str, Any] = {}
        for idx, head in enumerate(headers):
            val = values[idx] if idx < len(values) else None
            row[head] = val.isoformat() if isinstance(val, date) else val
        out.append(row)
    return out


def _text_from_pdf(path: Path, filename: str) -> list[dict[str, Any]]:
    try:
        import pdfplumber
    except ImportError as exc:
        raise RecordValidationError(
            f"`.pdf` okumak için opsiyonel `pdfplumber` paketi gerekli: {filename}"
        ) from exc
    try:
        with pdfplumber.open(path) as pdf:
            pages = [(page.extract_text() or "").strip() for page in pdf.pages]
    except Exception as exc:
        raise RecordValidationError(f"PDF okunamadı ({filename}): {exc}") from exc
    full_text = "\n\n".join(p for p in pages if p)
    if not full_text:
        raise RecordValidationError(f"PDF içinde çıkarılabilir metin bulunamadı: {filename}")
    return [{"filename": filename, "page_count": len(pages), "text": full_text}]


def parse_drop_file(
    candidate: DropCandidate,
    *,
    adapter_id: str,
    slot: SlotName,
    since: date | None = None,
    until: date | None = None,
    fetched_at: str | None = None,
) -> DropParseResult:
    """Parse a dropped `.csv`, `.json`, `.xlsx`, or `.pdf` file into `RawRecord` items."""
    suffix = candidate.path.suffix.lower()
    raw_bytes = candidate.path.read_bytes()
    payload_format: PayloadFormat
    if suffix == ".csv":
        rows = _rows_from_csv(raw_bytes, candidate.filename)
        payload_format = "csv_row"
    elif suffix == ".json":
        rows = _rows_from_json(raw_bytes, candidate.filename)
        payload_format = "json"
    elif suffix == ".xlsx":
        rows = _rows_from_xlsx(candidate.path, candidate.filename)
        payload_format = "csv_row"
    elif suffix == ".pdf":
        rows = _text_from_pdf(candidate.path, candidate.filename)
        payload_format = "pdf_text"
    else:
        raise RecordValidationError(f"Desteklenmeyen dosya uzantısı: {candidate.filename}")

    ts = fetched_at or utc_now_iso()
    records: list[RawRecord] = []
    filtered_out = 0
    for idx, row in enumerate(rows, start=1):
        eff, pub = _extract_dates_from_row(row)
        check_date = pub or eff
        if not _in_window(check_date, since=since, until=until):
            filtered_out += 1
            continue
        payload = (
            str(row.get("text", ""))
            if payload_format == "pdf_text"
            else json.dumps(row, ensure_ascii=False, sort_keys=True)
        )
        records.append(
            RawRecord.create(
                adapter_id=adapter_id,
                slot=slot,
                source_record_id=f"drop:{candidate.sha256[:12]}:{idx}",
                source_url=f"file_drop://{adapter_id}/{candidate.filename}#row={idx}",
                payload_format=payload_format,
                payload=payload,
                fetched_at=ts,
                effective_date=eff,
                published_at=pub,
            )
        )
    return DropParseResult(records=records, filtered_out=filtered_out)


def move_file_after_commit(candidate: DropCandidate, target_dir: Path) -> Path:
    """Move a drop file into `processed/` or `failed/` safely without overwriting."""
    target_dir.mkdir(parents=True, exist_ok=True)
    dest = target_dir / candidate.filename
    if dest.exists():
        dest = target_dir / f"{candidate.sha256[:8]}_{candidate.filename}"
    shutil.move(str(candidate.path), str(dest))
    return dest
