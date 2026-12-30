"""Coordinate-aware parser and math validator for KAP monthly PDR tables."""

from __future__ import annotations

import re
from dataclasses import dataclass

from mergen.adapters.tr.kap.ocr import OcrRow
from mergen.domain.errors import RecordValidationError

# International ISO 6166 ISIN (12 alnum chars, validated via Luhn mod-10 check digit)
_ISIN_RE = re.compile(r"(?<![A-Z])(?P<isin>[A-Z]{2}[A-Z0-9]{9}[0-9O])(?![A-Z0-9])")
_CODE_TOKEN_RE = re.compile(r"^[A-Z0-9][A-Z0-9.\-]{1,15}$")
_NUMBER_RE = re.compile(r"^-?\d[\d.,]*$")
_TICKER_SPLIT_RE = re.compile(r"^(?P<ticker>[A-Z0-9]{2,6})\s+(?P<rest>.+)$")
_TICKER_ONLY_RE = re.compile(r"^[A-Z0-9]{2,6}$")
_IGNORE_SHORT_TICKERS = frozenset(
    {"US", "TR", "GB", "DE", "IE", "KY", "NL", "FR", "CH", "JP", "CA", "TL", "NO", "AT", "IN"}
)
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
        # Single comma with !=3 trailing digits is a Turkish decimal comma (`9,80`, `22,191720`).
        parts = cleaned.split(",")
        if len(parts) == 2 and len(parts[1]) != 3:
            normalized = cleaned.replace(",", ".")
        else:
            normalized = cleaned.replace(",", "")
    else:
        normalized = cleaned
    try:
        return float(normalized)
    except ValueError:
        return None


_NON_EQUITY_ISIN_PREFIXES = ("TRT", "TRF", "TRB", "TRD", "TRN", "TRS", "TRY")


def _find_valid_isin(text: str) -> str | None:
    """Return first valid ISIN in `text` (strict ISO 6166 for foreign, OCR-tolerant for `TR`)."""
    upper = text.upper().replace(" ", "")
    for m in _ISIN_RE.finditer(upper):
        raw = m.group("isin")
        if raw.startswith("TR"):
            # Preserve OCR-tolerant Turkish ISINs (e.g. sukuk serial typos on scanned PDRs).
            return _repair_isin_ocr(raw)
        if _is_valid_isin(raw):
            return raw
    return None


def _is_non_equity_instrument(section: str, code: str) -> bool:
    if section not in ("A_PAY", "GY"):
        return True
    if code.startswith(_NON_EQUITY_ISIN_PREFIXES):
        return True
    # Darphane gold certificate (`ALTIN.S1`) or synthetic non-ISIN codes are not equities.
    if code.startswith("ALTIN") or "." in code or not _ISIN_RE.fullmatch(code):
        return True
    # Strict ISO 6166 check digit for foreign equities; keep OCR-tolerant `TR` ISINs visible.
    if not code.startswith("TR") and not _is_valid_isin(code):
        return True
    return False


_TR_FOLD = str.maketrans(
    {
        "İ": "I",
        "ı": "I",
        "i": "I",
        "Ş": "S",
        "ş": "S",
        "Ğ": "G",
        "ğ": "G",
        "Ç": "C",
        "ç": "C",
        "Ö": "O",
        "ö": "O",
        "Ü": "U",
        "ü": "U",
    }
)


def _fold_compact(text: str) -> str:
    return text.translate(_TR_FOLD).upper().replace(" ", "")


def _detect_section(line_text: str, current_section: str) -> str:
    compact = _fold_compact(line_text)
    if (
        "A.PAY" in compact
        or "HISSEYABANCI" in compact
        or "YABANCIHISSE" in compact
        or compact in ("APAY", "HISSESENETLERI", "PAYLAR")
    ):
        return "A_PAY"
    if any(
        tok in compact
        for tok in (
            "BORCLANMASENETLERI",
            "DEVLETTAHVILI",
            "FINANSMANBONOSU",
            "OZELSEKTORTAHVILI",
            "HAZINEBONOSU",
        )
    ):
        return "B_BORC"
    if "C.KIRA" in compact or ("KIRASERTIF" in compact and "C." in compact):
        return "C_KIRA"
    if "E.ALTIN" in compact or "KIYMETLIMADEN" in compact:
        return "E_METAL"
    if "TERSREPO" in compact or "TAKASBANK" in compact:
        return "TERS_REPO"
    if "G.DIGER" in compact or "DIGERVARLIKLAR" in compact:
        return "OTHER"
    if "G.8" in compact or ("YATIRIMFON" in compact and "TOPLAM" not in compact):
        return "FON"
    if "G.4" in compact or "G.9" in compact or "KATILIMHES" in compact or "KATHES" in compact:
        return "KATHES"
    if "GYS" in compact and "TOPLAM" not in compact and len(compact) <= 6:
        return "GYS"
    if compact.startswith("GY") and "TOPLAM" not in compact and len(compact) <= 4:
        return "GY"
    if compact == "MEVDUAT":
        return "KATHES"
    return current_section


def aggregate_pdr_holdings(holdings: list[PdrHolding]) -> list[PdrHolding]:
    """Sum duplicate ISIN purchase lots within one monthly PDR snapshot."""
    grouped: dict[str, list[PdrHolding]] = {}
    for h in holdings:
        grouped.setdefault(h.isin, []).append(h)

    aggregated: list[PdrHolding] = []
    for isin, lots in grouped.items():
        if len(lots) == 1:
            aggregated.append(lots[0])
            continue
        first = lots[0]
        total_vals = [lot.total_value_try for lot in lots if lot.total_value_try is not None]
        grp_vals = [lot.group_pct for lot in lots if lot.group_pct is not None]
        tot_pct_vals = [lot.total_pct for lot in lots if lot.total_pct is not None]
        aggregated.append(
            PdrHolding(
                section=first.section,
                is_equity=any(lot.is_equity for lot in lots),
                ticker=first.ticker,
                issuer_name=first.issuer_name,
                isin=isin,
                total_value_try=round(sum(total_vals), 2) if total_vals else None,
                group_pct=round(sum(grp_vals), 4) if grp_vals else None,
                total_pct=round(sum(tot_pct_vals), 4) if tot_pct_vals else None,
                ftd_pct=round(sum(lot.ftd_pct for lot in lots), 4),
                purchase_date=first.purchase_date,
                raw_line=f"{len(lots)} lot toplamı | {first.raw_line[:260]}",
            )
        )
    return aggregated


def _extract_ticker_and_name(left_texts: list[str], isin: str) -> tuple[str, str]:
    """Split ticker and issuer name even when OCR merges them into one box."""
    filtered = [t.strip() for t in left_texts if t.strip() and not _NOISE_NAME_RE.match(t.strip())]
    if not filtered:
        return isin[3:8], isin

    first = filtered[0]
    rest_parts = filtered[1:]

    if _TICKER_ONLY_RE.match(first) and first not in _IGNORE_SHORT_TICKERS:
        return first, " ".join(rest_parts).strip() or first

    split_match = _TICKER_SPLIT_RE.match(first)
    if split_match and split_match.group("ticker") not in _IGNORE_SHORT_TICKERS:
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
    legacy_val_x: float | None = None
    legacy_oran_x: float | None = None

    for idx, row in enumerate(ordered_rows):
        joined = " ".join(c.text for c in row.cells).strip()
        upper_compact = _fold_compact(joined)

        if (
            "III-FON" in upper_compact
            or "3-FON" in upper_compact
            or "3.FON" in upper_compact
            or "PORTFOYDEGERITABLOSU" in upper_compact
        ):
            in_section_iii = True
            continue
        if in_section_iii and (
            "IV-FON" in upper_compact
            or "4-FON" in upper_compact
            or "4.FON" in upper_compact
            or "TOPLAMDEGERTABLOSU" in upper_compact
            or "TOPLAMDEGERITABLOSU" in upper_compact
            or "PORTFOYGECMISI" in upper_compact
        ):
            break
        if not in_section_iii:
            continue

        # Detect legacy KAP PDR column layout (`İhraçcı | Nominal | Rayiç Değer | Oran (%)`).
        if "RAYIC" in upper_compact and "ORAN" in upper_compact:
            for c in row.cells:
                cf = _fold_compact(c.text)
                if cf == "RAYIC":
                    legacy_val_x = c.x_ratio
                elif cf.startswith("ORAN") and 0.55 <= c.x_ratio < 0.80:
                    legacy_oran_x = c.x_ratio
            section = _detect_section(joined, section)
            continue

        section = _detect_section(joined, section)

        if "GRUPTOPLAM" in upper_compact or "FONPORTFOYDEGER" in upper_compact:
            ftd_val = _pick_column_number(row, _FTD_PCT_X)
            if ftd_val is not None and "A.GRUP" in upper_compact:
                group_totals["A_PAY_FTD"] = ftd_val
            elif ftd_val is not None and "C.GRUP" in upper_compact:
                group_totals["C_KIRA_FTD"] = ftd_val
            continue

        # Skip headers, totals, and page footers before attempting row code extraction.
        if (
            "ISINKODU" in upper_compact
            or "TOPLAMI" in upper_compact
            or upper_compact.startswith("SAYFANO")
        ):
            continue

        # Handle legacy `Rayiç Değer | Oran (%)` rows cleanly when that header was detected.
        if legacy_oran_x is not None:
            ftd_leg = _pick_column_number(row, (legacy_oran_x - 0.03, legacy_oran_x + 0.06))
            if ftd_leg is None or ftd_leg < -100 or ftd_leg > 100:
                continue
            code_found = _find_valid_isin(joined)
            leg_synth = False
            if code_found is None:
                for c in row.cells:
                    if 0.14 <= c.x_ratio < 0.25:
                        tok = c.text.strip().upper().split("-", 1)[0]
                        if (
                            _CODE_TOKEN_RE.match(tok)
                            and any(ch.isalpha() for ch in tok)
                            and tok not in ("TL", "USD", "EUR", "GBP", "TRY")
                            and not _NUMBER_RE.match(tok)
                        ):
                            code_found = tok
                            leg_synth = True
                            break
            if code_found is None:
                continue
            val_lo = (legacy_val_x - 0.06) if legacy_val_x is not None else (legacy_oran_x - 0.16)
            val_leg = _pick_column_number(row, (val_lo, legacy_oran_x - 0.015))
            issuer_parts = [
                c.text.strip()
                for c in row.cells
                if 0.26 <= c.x_ratio < 0.43 and not _NOISE_NAME_RE.match(c.text.strip())
            ]
            leg_name = " ".join(issuer_parts).strip() or code_found
            leg_ticker = code_found[:12] if leg_synth else (code_found[3:8])
            date_m = _DATE_TOKEN_RE.search(joined)
            leg_sec = section
            if "ALTIN" in upper_compact or "SGOLD" in upper_compact:
                leg_sec = "E_METAL"
            elif "KIRA" in _fold_compact(joined) or code_found.startswith("TRD"):
                leg_sec = "C_KIRA"
            holdings.append(
                PdrHolding(
                    section=leg_sec,
                    is_equity=not _is_non_equity_instrument(leg_sec, code_found),
                    ticker=leg_ticker,
                    issuer_name=leg_name,
                    isin=code_found,
                    total_value_try=val_leg,
                    group_pct=None,
                    total_pct=ftd_leg,
                    ftd_pct=ftd_leg,
                    purchase_date=date_m.group(0) if date_m else None,
                    raw_line=joined[:300],
                )
            )
            continue

        # Locate a validated ISO 6166 ISIN token (domestic `TR...` or foreign `US...`, `KY...`).
        isin_cell_idx: int | None = None
        isin_code: str | None = None
        is_synthetic_code = False
        for c_idx, cell in enumerate(row.cells):
            found = _find_valid_isin(cell.text)
            if found:
                isin_cell_idx = c_idx
                isin_code = found
                break

        # Fallback for ISIN-less certificates, physical gold bars, funds, and deposits
        # (e.g., `ALTIN.S1`, `SGOLD995`, `ZGOLD.F`, `GLDTR.F`, `3AyaKadarVD-A`) on rows
        # that carry right-hand percentage columns — only when no adjacent line holds an ISIN
        # so wrapped equity lines (`AMZN`, `THYAO`, `ANT`) are never double-counted.
        has_right_nums = any(
            c.x_ratio >= 0.85 and _parse_number(c.text) is not None for c in row.cells
        )
        if isin_code is None and has_right_nums:
            neighbor_has_isin = False
            for d_off in (-2, -1, 1, 2):
                nb_i = idx + d_off
                if not (0 <= nb_i < len(ordered_rows)):
                    continue
                nb_r = ordered_rows[nb_i]
                if nb_r.page != row.page or abs(nb_r.y_ratio - row.y_ratio) > 0.03:
                    continue
                if any(_find_valid_isin(nc.text) for nc in nb_r.cells):
                    neighbor_has_isin = True
                    break
            if not neighbor_has_isin:
                for c_idx, cell in enumerate(row.cells):
                    if 0.09 <= cell.x_ratio < 0.19:
                        raw_tok = cell.text.strip().upper()
                        allowed_sec = section in ("E_METAL", "KATHES", "FON")
                        is_known_shape = raw_tok.startswith("ALTIN") or raw_tok.endswith(".F")
                        if (
                            (allowed_sec or is_known_shape)
                            and _CODE_TOKEN_RE.match(raw_tok)
                            and any(ch.isalpha() for ch in raw_tok)
                            and raw_tok
                            not in ("TL", "USD", "EUR", "GBP", "TRY", "GRUP", "ARA", "PAY")
                            and not _NUMBER_RE.match(raw_tok)
                        ):
                            isin_cell_idx = c_idx
                            isin_code = raw_tok
                            is_synthetic_code = True
                            break

        if isin_code is None or isin_cell_idx is None:
            continue

        # Digital PDFs sometimes wrap long issuer names so the ISIN sits on a line
        # below/above the numeric row. Borrow numbers + ticker from the nearest neighbor
        # on the same page that carries right-hand percentages and has no ISIN of its own.
        source_num_row = row
        if not has_right_nums:
            already_parsed_same_isin = False
            for direction in (-1, 1):
                found_nb = False
                for dist in range(1, 12):
                    nb_idx = idx + (direction * dist)
                    if not (0 <= nb_idx < len(ordered_rows)):
                        break
                    nb = ordered_rows[nb_idx]
                    if nb.page != row.page or abs(nb.y_ratio - row.y_ratio) > 0.09:
                        break
                    nb_joined = _fold_compact(" ".join(c.text for c in nb.cells))
                    # Never cross a total boundary or another security's ISIN row.
                    # If the neighbor already carries this same ISIN AND its own numbers
                    # (e.g. `<ISIN>_Rep.`), skip this wrapped continuation line to avoid
                    # double-counting the exact same lot.
                    if "TOPLAM" in nb_joined:
                        break
                    nb_isins = set()
                    for nb_c in nb.cells:
                        nb_hit = _find_valid_isin(nb_c.text)
                        if nb_hit:
                            nb_isins.add(nb_hit)
                    if nb_isins and nb_isins != {isin_code}:
                        break
                    if any(
                        c.x_ratio >= 0.85 and _parse_number(c.text) is not None
                        for c in nb.cells
                    ):
                        if nb_isins == {isin_code}:
                            already_parsed_same_isin = True
                        else:
                            source_num_row = nb
                        found_nb = True
                        break
                if found_nb:
                    break
            if already_parsed_same_isin:
                continue

        if is_synthetic_code:
            # In templates like Ziraat's PDF, ticker sits at x~0.12 and issuer sits at x~0.20..0.28.
            ticker = isin_code[:12]
            right_name = [
                c.text.strip()
                for c in row.cells[isin_cell_idx + 1 :]
                if 0.18 <= c.x_ratio < 0.28 and not _NOISE_NAME_RE.match(c.text.strip())
            ]
            # Also collect wrapped issuer words on the next line (x~0.20..0.28).
            if idx + 1 < len(ordered_rows) and ordered_rows[idx + 1].page == row.page:
                nxt = ordered_rows[idx + 1]
                nxt_txt = " ".join(c.text for c in nxt.cells)
                if (
                    (nxt.y_ratio - row.y_ratio) <= 0.018
                    and not _find_valid_isin(nxt_txt)
                    and "TOPLAM" not in _fold_compact(nxt_txt)
                    and "GRUP" not in _fold_compact(nxt_txt)
                    and not any(
                        c.x_ratio >= 0.85 and _parse_number(c.text) is not None
                        for c in nxt.cells
                    )
                ):
                    right_name.extend(
                        c.text.strip()
                        for c in nxt.cells
                        if 0.18 <= c.x_ratio < 0.28
                        and not _NOISE_NAME_RE.match(c.text.strip())
                    )
            issuer_name = re.sub(r"\s+", " ", " ".join(right_name)).strip() or ticker
        else:
            left_cells = [
                c.text
                for c in row.cells[:isin_cell_idx]
                if c.x_ratio < 0.19 and not _NOISE_NAME_RE.match(c.text.strip())
            ]
            if source_num_row is not row:
                nb_left = [
                    c.text
                    for c in source_num_row.cells
                    if c.x_ratio < 0.19 and not _NOISE_NAME_RE.match(c.text.strip())
                ]
                # Keep the ticker/start of name from the anchor numeric row before wrapped tokens.
                left_cells = [*nb_left, *left_cells]
            # Merge adjacent name continuation lines directly above/below in the issuer column
            name_above: list[str] = []
            if idx > 0 and ordered_rows[idx - 1].page == row.page:
                prev = ordered_rows[idx - 1]
                prev_gap = row.y_ratio - prev.y_ratio
                prev_text = " ".join(c.text for c in prev.cells)
                prev_upper = prev_text.upper().replace(" ", "")
                prev_is_ending = prev_upper.endswith(
                    ("A.S.", "A.S", "T.A.S.", "TIC.AS", "TIC.A.S.")
                )
                if (
                    prev_gap <= 0.018
                    and not prev_is_ending
                    and _find_valid_isin(prev_upper) is None
                ):
                    prev_name = [
                        c.text.strip()
                        for c in prev.cells
                        if 0.055 <= c.x_ratio < 0.175
                        and "IHRACCI" not in _fold_compact(c.text)
                        and "PAY" not in _fold_compact(c.text)
                    ]
                    if prev_name and len(prev.cells) <= 2:
                        name_above = prev_name

            name_below: list[str] = []
            if idx + 1 < len(ordered_rows) and ordered_rows[idx + 1].page == row.page:
                nxt = ordered_rows[idx + 1]
                nxt_gap = nxt.y_ratio - row.y_ratio
                nxt_text = " ".join(c.text for c in nxt.cells)
                if nxt_gap <= 0.018 and _find_valid_isin(nxt_text) is None:
                    nxt_name = [
                        c.text.strip()
                        for c in nxt.cells
                        if 0.055 <= c.x_ratio < 0.175
                        and "TOPLAM" not in _fold_compact(nxt_text)
                        and "GRUP" not in _fold_compact(nxt_text)
                    ]
                    if nxt_name and len(nxt.cells) <= 2:
                        name_below = nxt_name

            ticker, base_name = _extract_ticker_and_name(left_cells, isin_code)
            full_name_parts = [p for p in (*name_above, base_name, *name_below) if p]
            issuer_name = " ".join(full_name_parts).strip() or ticker
            # Avoid accidentally duplicating ticker inside issuer_name
            issuer_name = re.sub(r"\s+", " ", issuer_name)
            # Strip recurring PDF subsection prefix on foreign equity lines (e.g. `GY US MSFT`).
            issuer_name = re.sub(r"^(?:GY|GYS)\s+US\s+", "", issuer_name).strip() or ticker

        total_val = _pick_column_number(source_num_row, _TOTAL_VALUE_X)
        group_pct = _pick_column_number(source_num_row, _GROUP_PCT_X)
        total_pct = _pick_column_number(source_num_row, _TOTAL_PCT_X)
        ftd_pct = _pick_column_number(source_num_row, _FTD_PCT_X)
        if ftd_pct is None:
            # Fallback to the rightmost numeric token on the row if x drifted slightly
            # (digital KAP templates place FTD% around x=0.93..0.944 instead of x=0.962).
            nums = [
                (c.x_ratio, _parse_number(c.text))
                for c in source_num_row.cells
                if c.x_ratio >= 0.86 and _parse_number(c.text) is not None
            ]
            if nums and nums[-1][1] is not None:
                ftd_pct = nums[-1][1]
        if ftd_pct is None:
            raise RecordValidationError(f"FTD (%) bulunamadı: {isin_code} ({joined[:80]})")

        # Individual purchase/pending-settlement sell lots (e.g. T+2 month-end sale)
        # may carry negative quantities/percentages before ISIN-level lot netting.
        if ftd_pct < -100 or ftd_pct > 100:
            raise RecordValidationError(f"Geçersiz FTD (%) ({isin_code}): {ftd_pct}")

        num_joined = " ".join(c.text for c in source_num_row.cells).strip()
        date_match = _DATE_TOKEN_RE.search(f"{joined} {num_joined}")
        purchase_date = date_match.group(0) if date_match else None
        is_equity = not _is_non_equity_instrument(section, isin_code)

        holdings.append(
            PdrHolding(
                section=section,
                is_equity=is_equity,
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

    # Allow net short / repo liability legs used by leveraged & serbest funds
    # while still catching impossible OCR magnitudes; total_ftd must stay near 100%.
    netted_ftd: dict[str, float] = {}
    for h in holdings:
        netted_ftd[h.isin] = netted_ftd.get(h.isin, 0.0) + h.ftd_pct
    for isin, net_pct in netted_ftd.items():
        if net_pct < -100.05 or net_pct > 200.05:
            raise RecordValidationError(
                f"ISIN netleştirme sonrası geçersiz FTD (%) ({isin}): {net_pct:.2f}"
            )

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
