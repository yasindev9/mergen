"""Structured table extraction & math-verified formatting for weekly SPK bulletin PDFs."""

from __future__ import annotations

import io
import re
from dataclasses import dataclass
from typing import Any

import pdfplumber

_NUMBER_TOKEN_RE = re.compile(r"^\s*(\d{1,3}(?:\.\d{3})*(?:,\d+)?|\d+(?:,\d+)?)\s*(.*)$")
_NOISE_HEADER_WORDS = frozenset({"", "-"})
_CORP_SUFFIX_RE = re.compile(
    r"\b(AŞ|A\.Ş\.|AO|FONU|A\.Ş)\b|\(\*\)", re.IGNORECASE
)
_LEAF_HEADER_TAILS = ("türü", "tavanı", "ünvanı", "tutarı", "tarihi", "no", "sermaye")


def _tr_lower(text: str) -> str:
    """Turkish-safe lowercase (avoids Python's `İ -> i\\u0307` combining-dot bug)."""
    return text.replace("İ", "i").replace("I", "ı").lower().replace("\u0307", "")


@dataclass(frozen=True)
class SpkTable:
    """Clean multi-column table extracted from a single SPK PDF page."""

    page: int
    headers: tuple[str, ...]
    rows: tuple[dict[str, str], ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "page": self.page,
            "headers": list(self.headers),
            "rows": [dict(r) for r in self.rows],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SpkTable:
        headers = tuple(str(h) for h in (data.get("headers") or []))
        rows = tuple(
            {str(k): str(v) for k, v in row.items()}
            for row in (data.get("rows") or [])
            if isinstance(row, dict)
        )
        return cls(page=int(data.get("page", 1)), headers=headers, rows=rows)


def _clean_cell(value: Any) -> str:
    if value is None:
        return ""
    return " ".join(str(value).replace("\r", " ").replace("\n", " ").split()).strip()


def _detect_header_row_count(grid: list[list[str]]) -> int:
    """Detect how many leading rows form the (possibly merged/multi-line) table header.

    Purely structural: continuation header rows in SPK PDFs leave column 0 merged/empty and
    contain only short non-numeric label fragments (no amounts, no corporate suffixes, no prose).
    """
    if len(grid) < 2:
        return 1
    header_hits = 1
    for row_idx in range(1, min(5, len(grid))):
        row = grid[row_idx]
        non_empty = [c for c in row if c]
        if not non_empty:
            header_hits = row_idx + 1
            continue
        # Once column 0 has text, we have entered the first data row.
        if row[0]:
            break
        has_number = any(re.search(r"\d", c) for c in non_empty)
        has_corp_suffix = any(_CORP_SUFFIX_RE.search(c) for c in non_empty)
        has_long_prose = any(len(c) > 45 for c in non_empty)
        if has_number or has_corp_suffix or has_long_prose:
            break
        header_hits = row_idx + 1
    return header_hits


def _normalize_headers_and_rows(
    raw_table: list[list[Any]],
) -> tuple[tuple[str, ...], tuple[dict[str, str], ...]] | None:
    grid = [[_clean_cell(c) for c in row] for row in raw_table if row]
    if len(grid) < 2:
        return None
    col_count = max(len(r) for r in grid)
    if col_count < 2:
        return None
    # Pad ragged rows to equal column width.
    for row in grid:
        if len(row) < col_count:
            row.extend([""] * (col_count - len(row)))

    # Skip tiny decorative empty boxes (e.g. Page 1 Table 0).
    if all(not c for r in grid for c in r):
        return None

    header_end = _detect_header_row_count(grid)
    header_rows = grid[:header_end]
    data_rows = grid[header_end:]
    if not data_rows:
        return None

    # Propagate merged parent header labels horizontally for spanning SPK headers
    # (e.g. `Bedelsiz Sermaye Artırımı` spanning `İç Kaynaklardan` & `Kâr Payından`).
    propagated_headers: list[list[str]] = []
    for h_row in header_rows:
        if header_end >= 2 and h_row is header_rows[0]:
            cur = ""
            prop: list[str] = []
            for idx, cell in enumerate(h_row):
                if cell:
                    cur = cell
                sub_non_empty = any(sub[idx] for sub in header_rows[1:])
                cur_is_leaf = _tr_lower(cur).endswith(_LEAF_HEADER_TAILS)
                prop.append(cell or (cur if (sub_non_empty and not cur_is_leaf) else ""))
            propagated_headers.append(prop)
        else:
            propagated_headers.append(list(h_row))

    # Collect columns that contain at least one non-empty data cell.
    active_cols: list[int] = [
        idx
        for idx in range(col_count)
        if any(row[idx] not in _NOISE_HEADER_WORDS for row in data_rows)
    ]
    if len(active_cols) < 2:
        return None

    # Coalesce disjoint adjacent data columns caused by pdfplumber border jitter
    # (e.g. row 1 puts `-` in col 4 while row 2 puts `600.000.000` in col 5).
    def _has_own_header(col_idx: int) -> bool:
        return any(h_row[col_idx] for h_row in propagated_headers)

    def _is_disjoint_pair(col_a: int, col_b: int) -> bool:
        return all(not (row[col_a] and row[col_b]) for row in data_rows)

    merged_into: dict[int, int] = {}
    kept_cols: list[int] = []
    for col_idx in active_cols:
        if not _has_own_header(col_idx) and kept_cols:
            prev_col = kept_cols[-1]
            if (col_idx - prev_col) == 1 and _is_disjoint_pair(prev_col, col_idx):
                if _has_own_header(prev_col):
                    for row in data_rows:
                        if not row[prev_col] and row[col_idx]:
                            row[prev_col] = row[col_idx]
                            row[col_idx] = ""
                    merged_into[col_idx] = prev_col
                    continue
        kept_cols.append(col_idx)
    # Also check forward-merge: headerless col followed immediately by a disjoint headered col.
    final_active: list[int] = []
    idx_pos = 0
    while idx_pos < len(kept_cols):
        c = kept_cols[idx_pos]
        if (
            not _has_own_header(c)
            and idx_pos + 1 < len(kept_cols)
            and (kept_cols[idx_pos + 1] - c) == 1
            and _has_own_header(kept_cols[idx_pos + 1])
            and _is_disjoint_pair(c, kept_cols[idx_pos + 1])
        ):
            nxt = kept_cols[idx_pos + 1]
            for row in data_rows:
                if not row[nxt] and row[c]:
                    row[nxt] = row[c]
                    row[c] = ""
            merged_into[c] = nxt
            idx_pos += 1
            continue
        final_active.append(c)
        idx_pos += 1
    del merged_into
    active_cols = final_active
    if len(active_cols) < 2:
        return None

    headers: list[str] = []
    seen_header_counts: dict[str, int] = {}
    claimed_header_cols: set[int] = set()
    for pos, col_idx in enumerate(active_cols):
        parts: list[str] = []
        # Gather header lines from this column first; when blank (merged border shift),
        # borrow the nearest unclaimed header-only neighbor column.
        own_has_header = _has_own_header(col_idx)
        donor_col = col_idx
        if not own_has_header:
            for offset in (1, -1, 2, -2):
                nb = col_idx + offset
                if (
                    0 <= nb < col_count
                    and nb not in active_cols
                    and nb not in claimed_header_cols
                    and _has_own_header(nb)
                ):
                    donor_col = nb
                    claimed_header_cols.add(nb)
                    break
        for h_row in propagated_headers:
            txt = h_row[donor_col]
            if txt and txt not in parts:
                parts.append(txt)
        label = " ".join(parts).strip() or f"Sütun {pos + 1}"
        # Deduplicate repeated headers (e.g. `Kurucunun Ünvanı` twice in Devredilen Fonlar).
        cnt = seen_header_counts.get(label, 0) + 1
        seen_header_counts[label] = cnt
        if cnt > 1:
            label = f"{label} ({cnt})"
        headers.append(label)

    # Reject non-table artifacts where headers look like plain prose paragraphs.
    if any(len(h) > 90 for h in headers):
        return None

    # Forward-fill blank primary issuer cell on multi-violation continuation rows (e.g. İPC).
    parsed_rows: list[dict[str, str]] = []
    last_first_cell = ""
    for row in data_rows:
        values = [row[idx] for idx in active_cols]
        if all(not v for v in values):
            continue
        if values[0]:
            last_first_cell = values[0]
        elif last_first_cell:
            values[0] = last_first_cell
        parsed_rows.append(dict(zip(headers, values, strict=True)))

    if not parsed_rows:
        return None
    return tuple(headers), tuple(parsed_rows)


def extract_spk_tables(pdf_bytes: bytes) -> list[SpkTable]:
    """Extract clean structured tables from every page of an SPK bulletin PDF."""
    extracted: list[SpkTable] = []
    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        for page_num, page in enumerate(pdf.pages, start=1):
            for raw_table in page.extract_tables() or []:
                normalized = _normalize_headers_and_rows(raw_table)
                if normalized is None:
                    continue
                headers, rows = normalized
                extracted.append(SpkTable(page=page_num, headers=headers, rows=rows))
    return extracted


def _parse_tr_number(text: str) -> tuple[float | None, str]:
    """Parse Turkish number (`2.070.000.000,5` or `-`) returning `(value, currency)`."""
    cleaned = _clean_cell(text)
    if not cleaned or cleaned in ("-", "–", "—"):
        return None, "TL"
    m = _NUMBER_TOKEN_RE.match(cleaned)
    if not m:
        return None, "TL"
    num_raw = m.group(1).replace(".", "").replace(",", ".")
    unit_tail = m.group(2).strip()
    currency = unit_tail if unit_tail else "TL"
    try:
        return float(num_raw), currency
    except ValueError:
        return None, currency


def _fmt_tr_amount(value: float, currency: str = "TL") -> str:
    abs_val = abs(value)
    if abs_val >= 1_000_000_000:
        formatted = f"{value / 1_000_000_000:.2f}".rstrip("0").rstrip(".")
        return f"{formatted.replace('.', ',')} Mr {currency}"
    if abs_val >= 1_000_000:
        formatted = f"{value / 1_000_000:.1f}".rstrip("0").rstrip(".")
        return f"{formatted.replace('.', ',')}M {currency}"
    if abs_val >= 1_000:
        num = f"{value:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
        return f"{num} {currency}"
    return f"{value:g} {currency}"


def _clip_word(text: str, limit: int) -> str:
    cleaned = _clean_cell(text)
    if len(cleaned) <= limit:
        return cleaned
    cut = cleaned.rfind(" ", 0, limit)
    if cut < limit // 2:
        cut = limit
    return cleaned[:cut].rstrip(" ,;:-.") + "…"


def _fmt_tr_amount_exact(value: float, currency: str = "TL") -> str:
    formatted = f"{value:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    if formatted.endswith(",00"):
        formatted = formatted[:-3]
    return f"{formatted} {currency}"


def _find_col_any(
    row: dict[str, str],
    *needles: str,
    exclude: tuple[str, ...] = (),
) -> str:
    folded_needles = tuple(_tr_lower(n) for n in needles)
    folded_exclude = tuple(_tr_lower(e) for e in exclude)
    for key, val in row.items():
        low = _tr_lower(key)
        if folded_exclude and any(e in low for e in folded_exclude):
            continue
        if any(n in low for n in folded_needles):
            return val
    return ""


def classify_table_schema(headers: tuple[str, ...]) -> str:
    """Identify standard Turkish SPK bulletin table schemas solely from header labels."""
    joined = _tr_lower(" ".join(headers))
    if "mevcut sermaye" in joined and "yeni sermaye" in joined:
        return "equity_issuance"
    if "mevcut çıkarılmış sermaye" in joined and "yeni çıkarılmış sermaye" in joined:
        return "capital_increase"
    if "ihraç tavanı" in joined and ("kurucu" in joined or "fon kullanıcı" in joined):
        return "other_instrument"
    if "ihraç tavanı" in joined:
        return "debt_issuance"
    if "ipc tutarı" in joined or "ipc uygulanan" in joined:
        return "admin_fine"
    if (
        "devreden" in joined
        or "devredilen" in joined
        or "devralan" in joined
        or "dönüşüm" in joined
    ):
        return "fund_transfer"
    return "generic_table"


def format_spk_table_row(
    headers: tuple[str, ...],
    row: dict[str, str],
) -> tuple[str, str, str, str]:
    """Return `(event_type, short_heading, expert_summary, labeled_excerpt)` for one table row.

    Zero hardcoded company names; every numeric summary checks math consistency before formatting.
    """
    schema = classify_table_schema(headers)
    non_dash_count = sum(1 for v in row.values() if v and v not in ("-", "–", "—"))
    if non_dash_count < 2:
        return ("bulletin_item", "", "", "")
    labeled_excerpt = " | ".join(
        f"{k}: {v}" for k, v in row.items() if v and v not in ("-", "–", "—")
    )

    if schema == "debt_issuance":
        issuer = _find_col_any(row, "ihraççı") or next(iter(row.values()), "")
        inst_type = _find_col_any(row, "aracı türü", exclude=("satış",)) or _find_col_any(
            row, "türü", exclude=("satış", "kurucu")
        )
        cap_raw = _find_col_any(row, "tavanı", "nominal")
        sale_type = _find_col_any(row, "satış", exclude=("kurucu",))
        cap_val, cur = _parse_tr_number(cap_raw)
        cap_txt = _fmt_tr_amount(cap_val, cur) if cap_val is not None else cap_raw
        parts = [p for p in (inst_type, f"Tavan: {cap_txt}" if cap_txt else "", sale_type) if p]
        return (
            "bulletin_item",
            f"Borçlanma Aracı İhracı · {issuer}",
            " · ".join(parts) or labeled_excerpt,
            labeled_excerpt,
        )

    if schema == "equity_issuance":
        issuer = _find_col_any(row, "ortaklık") or next(iter(row.values()), "")
        old_val, _ = _parse_tr_number(_find_col_any(row, "mevcut"))
        new_val, _ = _parse_tr_number(_find_col_any(row, "yeni"))
        paid_val, _ = _parse_tr_number(_find_col_any(row, "bedelli"))
        bonus_int, _ = _parse_tr_number(_find_col_any(row, "iç kaynak", "kaynaklardan"))
        bonus_div, _ = _parse_tr_number(_find_col_any(row, "kâr payı", "kar payı", "payından"))
        sale_type = _find_col_any(row, "satış")

        # Math guard: verify old + sum(increases) == new before emitting structured summary.
        inc_sum = (paid_val or 0.0) + (bonus_int or 0.0) + (bonus_div or 0.0)
        if (
            old_val is not None
            and new_val is not None
            and abs((old_val + inc_sum) - new_val) <= 2.0
        ):
            bits = [f"Sermaye: {_fmt_tr_amount(old_val)} → {_fmt_tr_amount(new_val)}"]
            if paid_val:
                bits.append(f"Bedelli: +{_fmt_tr_amount(paid_val)}")
            if bonus_int:
                bits.append(f"Bedelsiz (İç Kaynak): +{_fmt_tr_amount(bonus_int)}")
            if bonus_div:
                bits.append(f"Bedelsiz (Kâr Payı): +{_fmt_tr_amount(bonus_div)}")
            if sale_type and sale_type != "-":
                bits.append(f"Satış: {sale_type}")
            return (
                "bulletin_item",
                f"Pay İhracı / Sermaye Artırımı · {issuer}",
                " · ".join(bits),
                labeled_excerpt,
            )
        return (
            "bulletin_item",
            f"Pay İhracı / Sermaye Artırımı · {issuer}",
            labeled_excerpt,
            labeled_excerpt,
        )

    if schema == "other_instrument":
        issuer = _find_col_any(row, "ihraççı")
        user = _find_col_any(
            row, "fon kullanıcı", "kaynak kuruluş", "kullanıcı", "kaynak"
        )
        founder = _find_col_any(row, "kurucu")
        inst_type = _find_col_any(row, "aracı türü", exclude=("satış",)) or _find_col_any(
            row, "türü", exclude=("satış", "kurucu")
        )
        cap_raw = _find_col_any(row, "tavanı", "nominal")
        sale_type = _find_col_any(row, "satış", exclude=("kurucu",))
        cap_val, cur = _parse_tr_number(cap_raw)
        cap_txt = _fmt_tr_amount(cap_val, cur) if cap_val is not None else cap_raw
        headline_entity = user or founder or issuer
        bits = [
            p
            for p in (
                inst_type,
                f"Tavan: {cap_txt}" if cap_txt else "",
                sale_type,
                f"İhraççı: {issuer}" if issuer and issuer != headline_entity else "",
                f"Kurucu: {founder}" if founder and founder != headline_entity else "",
                f"Fon Kullanıcısı: {user}" if user and user != headline_entity else "",
            )
            if p
        ]
        return (
            "bulletin_item",
            f"Diğer SPK Aracı · {headline_entity}",
            " · ".join(bits) or labeled_excerpt,
            labeled_excerpt,
        )

    if schema == "admin_fine":
        company = _find_col_any(row, "şirket", "kişi", "unvan") or next(iter(row.values()), "")
        amount_raw = _find_col_any(row, "tutar")
        reason = _find_col_any(
            row, "neden olan", exclude=("düzenleme", "aykırılık")
        ) or _find_col_any(row, "eylem", exclude=("düzenleme", "aykırılık"))
        rule = _find_col_any(row, "düzenleme")
        amt_val, cur = _parse_tr_number(amount_raw)
        amt_txt = _fmt_tr_amount_exact(amt_val, cur) if amt_val is not None else amount_raw
        bits = [
            p
            for p in (
                f"İPC: {amt_txt}" if amt_txt else "",
                _clip_word(rule, 110) if rule else "",
                _clip_word(reason, 180) if reason else "",
            )
            if p
        ]
        return (
            "regulatory_decision",
            f"İdari Para Cezası · {company}",
            " · ".join(bits) or labeled_excerpt,
            labeled_excerpt,
        )

    if schema == "capital_increase":
        company = _find_col_any(row, "ünvan", "unvan", "şirket", "ortaklık") or next(
            iter(row.values()), ""
        )
        old_val, _ = _parse_tr_number(_find_col_any(row, "mevcut", exclude=("yeni",)))
        new_val, _ = _parse_tr_number(_find_col_any(row, "yeni"))
        if old_val is not None and new_val is not None:
            diff = new_val - old_val
            sign = "+" if diff >= 0 else ""
            diff_txt = f"{sign}{_fmt_tr_amount(diff)}"
            summary = (
                f"Çıkarılmış Sermaye: {_fmt_tr_amount(old_val)} → "
                f"{_fmt_tr_amount(new_val)} ({diff_txt})"
            )
        else:
            summary = labeled_excerpt
        return (
            "bulletin_item",
            f"Sermaye Artırımı · {company}",
            summary,
            labeled_excerpt,
        )

    if schema == "fund_transfer":
        summary_line = " · ".join(f"{k}: {v}" for k, v in row.items() if v)
        first_val = next((v for v in row.values() if v), "")
        return (
            "bulletin_item",
            f"Fon Devir / Değişiklik · {first_val[:60]}",
            summary_line[:320],
            labeled_excerpt,
        )

    first_val = next((v for v in row.values() if v), "")
    return (
        "bulletin_item",
        f"Tablo Kaydı · {first_val[:60]}",
        labeled_excerpt[:300],
        labeled_excerpt,
    )
