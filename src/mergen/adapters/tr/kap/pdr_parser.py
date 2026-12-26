"""Coordinate-aware parser and math validator for KAP monthly PDR tables."""

from __future__ import annotations

import re
from dataclasses import dataclass

from mergen.adapters.tr.kap.ocr import OcrRow
from mergen.domain.errors import RecordValidationError

_ISIN_RE = re.compile(r"(?<![A-Z])(?P<isin>TR[A-Z0-9]{10})(?![A-Z0-9])")
_NUMBER_RE = re.compile(r"^-?\d[\d.,]*$")
_TICKER_SPLIT_RE = re.compile(r"^(?P<ticker>[A-Z0-9]{3,6})\s+(?P<rest>.+)$")
_TICKER_ONLY_RE = re.compile(r"^[A-Z0-9]{3,6}$")
_DATE_TOKEN_RE = re.compile(r"\d{2}/\d{2}/\d{2,4}")
_NOISE_NAME_RE = re.compile(r"^[-/]+$|^TL$|^USD$|^EUR$")

# Normalized horizontal column boundaries validated against RBH PDR page 2 (width=2105px).
_TOTAL_VALUE_X = (0.785, 0.880)
_GROUP_PCT_X = (0.880, 0.916)
_TOTAL_PCT_X = (0.916, 0.955)
_FTD_PCT_X = (0.955, 1.001)


@dataclass(frozen=True)
class PdrHolding:
    """Single ISIN-bearing holding row extracted from Section III of a PDR PDF."""

    section: str  # A_PAY | GY | C_KIRA | GYS | OTHER
    is_equity: bool
    ticker: str
    issuer_name: str
    isin: str
    total_value_try: float | None
    group_pct: float | None
    total_pct: float | None
    ftd_pct: float
    purchase_date: str | None
    raw_line: str


def _is_valid_isin(isin: str) -> bool:
    """Validate an ISIN using the ISO 6166 Luhn mod-10 check digit."""
    if len(isin) != 12 or not isin.isalnum():
        return False
    digits = "".join(str(ord(ch) - 55) if ch.isalpha() else ch for ch in isin)
    total = 0
    for i, ch in enumerate(reversed(digits)):
        num = int(ch)
        if i % 2 == 1:
            num *= 2
            if num > 9:
                num -= 9
        total += num
    return total % 10 == 0


def _repair_isin_ocr(isin: str) -> str:
    """Repair a single `0<->O` / `1<->I` OCR typo in the issuer prefix via ISO 6166."""
    if len(isin) != 12 or _is_valid_isin(isin):
        return isin
    swaps = {"0": "O", "O": "0", "1": "I", "I": "1"}
    matches: set[str] = set()
    # Restrict `0<->O` / `1<->I` swaps to issuer prefix positions 2..6 (positions 7..11 are serial).
    for pos in range(2, 7):
        alt = swaps.get(isin[pos])
        if alt is None:
            continue
        candidate = isin[:pos] + alt + isin[pos + 1 :]
        if _is_valid_isin(candidate):
            matches.add(candidate)
    return next(iter(matches)) if len(matches) == 1 else isin


def _parse_number(text: str) -> float | None:
    """Parse OCR number tokens formatted as `54,490,989.32` or `9.05`."""
    cleaned = text.strip().replace(" ", "")
    if not cleaned or not _NUMBER_RE.match(cleaned):
        return None
    # PDR numbers use US thousands comma + dot decimal (`54,490,989.32`).
    # Handle rare Turkish comma-decimal fallback if no dot is present.
    if "," in cleaned and "." in cleaned:
        if cleaned.rfind(".") > cleaned.rfind(","):
            normalized = cleaned.replace(",", "")
        else:
            normalized = cleaned.replace(".", "").replace(",", ".")
    elif "," in cleaned:
        # Single comma followed by <=2 digits indicates decimal separator
        parts = cleaned.split(",")
        if len(parts) == 2 and len(parts[1]) <= 2:
            normalized = cleaned.replace(",", ".")
        else:
            normalized = cleaned.replace(",", "")
    else:
        normalized = cleaned
    try:
        return float(normalized)
    except ValueError:
        return None


def _detect_section(line_text: str, current_section: str) -> str:
    compact = line_text.upper().replace(" ", "")
    if "A.PAY" in compact or compact == "APAY":
        return "A_PAY"
    if "C.KIRA" in compact or "KIRASERTIF" in compact and "C." in compact:
        return "C_KIRA"
    if "GYS" in compact and "TOPLAM" not in compact and len(compact) <= 6:
        return "GYS"
    if compact == "GY" or compact.startswith("GY"):
        if "TOPLAM" not in compact and len(compact) <= 4:
            return "GY"
    if "KATHES" in compact or "KATILMAHES" in compact:
        return "KATHES"
    return current_section


def _extract_ticker_and_name(left_texts: list[str], isin: str) -> tuple[str, str]:
    """Split ticker and issuer name even when OCR merges them into one box."""
    filtered = [t.strip() for t in left_texts if t.strip() and not _NOISE_NAME_RE.match(t.strip())]
    if not filtered:
        return isin[3:8], isin

    first = filtered[0]
    rest_parts = filtered[1:]

    if _TICKER_ONLY_RE.match(first):
        return first, " ".join(rest_parts).strip() or first

    split_match = _TICKER_SPLIT_RE.match(first)
    if split_match:
        ticker = split_match.group("ticker")
        name = " ".join([split_match.group("rest"), *rest_parts]).strip()
        return ticker, name

    # Common OCR quirk on RBH PDR: `ALBRKALBARAKATURK` or `ALCTLTELETAS`
    # Turkish equity ISINs start with `TRE`/`TRA`/`TRD` followed by the issuer stem.
    isin_stem = re.sub(r"\d+", "", isin[3:8])
    if len(isin_stem) >= 3:
        compact_first = first.upper()
        for tlen in (5, 4, 6):
            if len(compact_first) > tlen:
                cand = compact_first[:tlen]
                # Exact stem prefix match (`ALBRK` shares `ALB` with `ALBK`)
                if cand[:3] == isin_stem[:3] and cand.isalpha():
                    tail = first[tlen:].strip()
                    name = " ".join([tail, *rest_parts]).strip()
                    return cand, name or cand

    return isin[3:8], " ".join(filtered).strip()


def _pick_column_number(row: OcrRow, x_range: tuple[float, float]) -> float | None:
    lo, hi = x_range
    candidates: list[float] = []
    for cell in row.cells:
        if lo <= cell.x_ratio < hi:
            val = _parse_number(cell.text)
            if val is not None:
                candidates.append(val)
    return candidates[-1] if candidates else None


def parse_pdr_rows(rows: list[OcrRow]) -> tuple[list[PdrHolding], dict[str, float]]:
    """Parse Section III holding rows from positioned OCR/text rows.

    Returns (holdings, group_totals) where `group_totals` captures parsed summary
    rows such as `A.Grup Toplam` for mathematical cross-validation.
    """
    ordered_rows = sorted(rows, key=lambda r: (r.page, r.y_ratio))
    in_section_iii = False
    section = "A_PAY"
    holdings: list[PdrHolding] = []
    group_totals: dict[str, float] = {}

    for idx, row in enumerate(ordered_rows):
        joined = " ".join(c.text for c in row.cells).strip()
        upper_compact = joined.upper().replace(" ", "")

        if "III-FON" in upper_compact or "PORTFOYDEGERITABLOSU" in upper_compact:
            in_section_iii = True
            continue
        if in_section_iii and (
            "IV-FON" in upper_compact or "TOPLAMDEGERTABLOSU" in upper_compact
        ):
            break
        if not in_section_iii:
            continue

        section = _detect_section(joined, section)

        if "GRUPTOPLAM" in upper_compact or "FONPORTFOYDEGER" in upper_compact:
            ftd_val = _pick_column_number(row, _FTD_PCT_X)
            if ftd_val is not None and "A.GRUP" in upper_compact:
                group_totals["A_PAY_FTD"] = ftd_val
            elif ftd_val is not None and "C.GRUP" in upper_compact:
                group_totals["C_KIRA_FTD"] = ftd_val
            continue

        # Locate an ISIN token in the row
        isin_cell_idx: int | None = None
        isin_code: str | None = None
        for c_idx, cell in enumerate(row.cells):
            m = _ISIN_RE.search(cell.text.upper().replace(" ", ""))
            if m:
                isin_cell_idx = c_idx
                isin_code = _repair_isin_ocr(m.group("isin"))
                break
        if isin_code is None or isin_cell_idx is None:
            continue

        # Skip header/total rows defensively
        if "ISINKODU" in upper_compact:
            continue

        left_cells = [
            c.text
            for c in row.cells[:isin_cell_idx]
            if c.x_ratio < 0.19 and not _NOISE_NAME_RE.match(c.text.strip())
        ]
        # Merge adjacent name continuation lines directly above/below in the issuer column
        name_above: list[str] = []
        if idx > 0 and ordered_rows[idx - 1].page == row.page:
            prev = ordered_rows[idx - 1]
            prev_gap = row.y_ratio - prev.y_ratio
            prev_text = " ".join(c.text for c in prev.cells)
            prev_upper = prev_text.upper().replace(" ", "")
            prev_is_ending = prev_upper.endswith(("A.S.", "A.S", "T.A.S.", "TIC.AS", "TIC.A.S."))
            if (
                prev_gap <= 0.018
                and not prev_is_ending
                and not _ISIN_RE.search(prev_upper)
            ):
                prev_name = [
                    c.text.strip()
                    for c in prev.cells
                    if 0.055 <= c.x_ratio < 0.175
                    and "IHRACCI" not in c.text.upper()
                    and "PAY" not in c.text.upper()
                ]
                if prev_name and len(prev.cells) <= 2:
                    name_above = prev_name

        name_below: list[str] = []
        if idx + 1 < len(ordered_rows) and ordered_rows[idx + 1].page == row.page:
            nxt = ordered_rows[idx + 1]
            nxt_gap = nxt.y_ratio - row.y_ratio
            nxt_text = " ".join(c.text for c in nxt.cells)
            if nxt_gap <= 0.018 and not _ISIN_RE.search(nxt_text.upper().replace(" ", "")):
                nxt_name = [
                    c.text.strip()
                    for c in nxt.cells
                    if 0.055 <= c.x_ratio < 0.175
                    and "TOPLAM" not in nxt_text.upper()
                    and "GRUP" not in nxt_text.upper()
                ]
                if nxt_name and len(nxt.cells) <= 2:
                    name_below = nxt_name

        ticker, base_name = _extract_ticker_and_name(left_cells, isin_code)
        full_name_parts = [p for p in (*name_above, base_name, *name_below) if p]
        issuer_name = " ".join(full_name_parts).strip() or ticker
        # Avoid accidentally duplicating ticker inside issuer_name
        issuer_name = re.sub(r"\s+", " ", issuer_name)

        total_val = _pick_column_number(row, _TOTAL_VALUE_X)
        group_pct = _pick_column_number(row, _GROUP_PCT_X)
        total_pct = _pick_column_number(row, _TOTAL_PCT_X)
        ftd_pct = _pick_column_number(row, _FTD_PCT_X)
        if ftd_pct is None:
            # Fallback to the rightmost numeric token on the row if x drifted slightly.
            nums = [
                (c.x_ratio, _parse_number(c.text))
                for c in row.cells
                if c.x_ratio >= 0.88 and _parse_number(c.text) is not None
            ]
            if nums and nums[-1][1] is not None:
                ftd_pct = nums[-1][1]
        if ftd_pct is None:
            raise RecordValidationError(f"FTD (%) bulunamadı: {isin_code} ({joined[:80]})")

        if ftd_pct < 0 or ftd_pct > 100:
            raise RecordValidationError(f"Geçersiz FTD (%) ({isin_code}): {ftd_pct}")
        if total_val is not None and total_val < 0:
            raise RecordValidationError(f"Negatif Toplam Değer ({isin_code}): {total_val}")

        date_match = _DATE_TOKEN_RE.search(joined)
        purchase_date = date_match.group(0) if date_match else None

        holdings.append(
            PdrHolding(
                section=section,
                is_equity=section in ("A_PAY", "GY"),
                ticker=ticker,
                issuer_name=issuer_name,
                isin=isin_code,
                total_value_try=total_val,
                group_pct=group_pct,
                total_pct=total_pct,
                ftd_pct=ftd_pct,
                purchase_date=purchase_date,
                raw_line=joined[:300],
            )
        )

    return holdings, group_totals


def validate_pdr_holdings(
    holdings: list[PdrHolding],
    group_totals: dict[str, float],
) -> None:
    """Reject silently broken OCR results using mathematical sum checks."""
    if not holdings:
        raise RecordValidationError("PDR tablosundan hiç ISIN'li pozisyon çıkarılamadı.")

    total_ftd = sum(h.ftd_pct for h in holdings)
    if total_ftd <= 0 or total_ftd > 105.0:
        raise RecordValidationError(
            f"PDR pozisyon FTD (%) toplamı mantıksız aralıkta: {total_ftd:.2f}"
        )

    if "A_PAY_FTD" in group_totals:
        equity_a_sum = sum(h.ftd_pct for h in holdings if h.section == "A_PAY")
        expected = group_totals["A_PAY_FTD"]
        if abs(equity_a_sum - expected) > 2.5:
            raise RecordValidationError(
                f"A.Pay OCR toplamı ({equity_a_sum:.2f}%) "
                f"rapor alt toplamıyla ({expected:.2f}%) uyuşmuyor."
            )

    if "C_KIRA_FTD" in group_totals:
        kira_sum = sum(h.ftd_pct for h in holdings if h.section == "C_KIRA")
        expected_kira = group_totals["C_KIRA_FTD"]
        if abs(kira_sum - expected_kira) > 1.5:
            raise RecordValidationError(
                f"C.Kira OCR toplamı ({kira_sum:.2f}%) "
                f"rapor alt toplamıyla ({expected_kira:.2f}%) uyuşmuyor."
            )
