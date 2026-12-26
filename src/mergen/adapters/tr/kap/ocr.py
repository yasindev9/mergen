"""PDF wrapper cleanup and text/coordinate OCR extraction for KAP PDR PDFs."""

from __future__ import annotations

import io
import os
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import numpy as np
import pdfplumber

from mergen.domain.errors import RecordValidationError

_OCR_ENGINE: Any = None
_OCR_BORDER_PAD = 40


def _optimal_intra_threads() -> int:
    """Cap ONNX intra-op threads to avoid hyperthread/E-core spin contention."""
    cpu_count = os.cpu_count() or 4
    return max(1, min(6, cpu_count // 2))


def _get_ocr_engine() -> Any:
    """Lazily load and reuse the tuned RapidOCR ONNX engine across pages and PDFs."""
    global _OCR_ENGINE
    if _OCR_ENGINE is None:
        from rapidocr_onnxruntime import RapidOCR

        # Benchmarked on RBH Nov 2026 PDR (16 logical CPUs): disabling 180-deg
        # orientation cls, capping intra-op threads at 6, rec_batch_num=2, and a
        # 40px white border cut OCR from 71.32s -> 11.69s (~6.1x) while recovering
        # edge rows like LMKDC (35/35 exact, 0 diffs).
        _OCR_ENGINE = RapidOCR(
            use_cls=False,
            intra_op_num_threads=_optimal_intra_threads(),
            rec_batch_num=2,
        )
    return _OCR_ENGINE


def _pad_white_border(img: np.ndarray, pad: int) -> np.ndarray:
    """Add white padding so DBNet detects text hugging page edges."""
    if pad <= 0:
        return img
    pad_width = ((pad, pad), (pad, pad), (0, 0)) if img.ndim == 3 else ((pad, pad), (pad, pad))
    return np.pad(img, pad_width, mode="constant", constant_values=255)


def _group_ocr_items(
    result: list[Any],
    *,
    page_num: int,
    orig_height: int,
    orig_width: int,
    pad: int = 0,
) -> list[OcrRow]:
    """Shift coordinates back from padded image space and group cells into rows."""
    items: list[tuple[float, float, str, float]] = []
    for box, text, score in result or []:
        xs = [float(pt[0]) - pad for pt in box]
        ys = [float(pt[1]) - pad for pt in box]
        items.append((sum(ys) / 4.0, max(0.0, min(xs)), str(text).strip(), float(score)))
    items.sort(key=lambda t: (t[0], t[1]))

    y_tol = max(10.0, orig_height * 0.0085)
    grouped: list[tuple[float, list[OcrCell]]] = []
    for cy, x_min, text, score in items:
        if not text:
            continue
        x_ratio = min(1.0, max(0.0, x_min / orig_width))
        cell = OcrCell(x_ratio=x_ratio, text=text, score=score)
        if grouped and abs(cy - grouped[-1][0]) <= y_tol:
            grouped[-1][1].append(cell)
        else:
            grouped.append((cy, [cell]))

    return [
        OcrRow(
            page=page_num,
            y_ratio=min(1.0, max(0.0, cy / orig_height)),
            cells=tuple(sorted(cells, key=lambda c: c.x_ratio)),
        )
        for cy, cells in grouped
    ]


@dataclass(frozen=True)
class OcrCell:
    """Single recognized text fragment with horizontal position ratio in [0, 1]."""

    x_ratio: float
    text: str
    score: float


@dataclass(frozen=True)
class OcrRow:
    """Text cells grouped onto a single horizontal row."""

    page: int
    y_ratio: float
    cells: tuple[OcrCell, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "page": self.page,
            "y_ratio": round(self.y_ratio, 4),
            "cells": [
                {"x": round(c.x_ratio, 4), "t": c.text, "s": round(c.score, 3)}
                for c in self.cells
            ],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> OcrRow:
        cells = tuple(
            OcrCell(x_ratio=float(c["x"]), text=str(c["t"]), score=float(c.get("s", 1.0)))
            for c in (data.get("cells") or [])
        )
        return cls(page=int(data["page"]), y_ratio=float(data.get("y_ratio", 0.0)), cells=cells)


def strip_java_pdf_wrapper(data: bytes) -> bytes:
    """Extract clean PDF bytes from KAP's Java-serialized `byte[]` download response."""
    start = data.find(b"%PDF-")
    if start == -1:
        raise RecordValidationError("İndirilen KAP eki geçerli bir PDF içermiyor.")
    eof = data.rfind(b"%%EOF")
    if eof > start:
        return data[start : eof + 5]
    return data[start:]


def _extract_digital_rows(pdf_bytes: bytes) -> tuple[int, list[OcrRow]]:
    """Try native text extraction first so digital PDFs bypass OCR entirely."""
    rows: list[OcrRow] = []
    total_chars = 0
    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        page_count = len(pdf.pages)
        for p_idx, page in enumerate(pdf.pages, start=1):
            text = page.extract_text() or ""
            total_chars += len(text.strip())
            words = page.extract_words(keep_blank_chars=False, use_text_flow=False) or []
            if not words:
                continue
            width = float(page.width) or 1.0
            height = float(page.height) or 1.0
            grouped: list[tuple[float, list[OcrCell]]] = []
            for w in sorted(words, key=lambda item: (float(item["top"]), float(item["x0"]))):
                cy = (float(w["top"]) + float(w["bottom"])) / 2.0
                cell = OcrCell(x_ratio=float(w["x0"]) / width, text=str(w["text"]), score=1.0)
                if grouped and abs(cy - grouped[-1][0]) <= 6.0:
                    grouped[-1][1].append(cell)
                else:
                    grouped.append((cy, [cell]))
            for cy, cells in grouped:
                rows.append(
                    OcrRow(
                        page=p_idx,
                        y_ratio=cy / height,
                        cells=tuple(sorted(cells, key=lambda c: c.x_ratio)),
                    )
                )
    if total_chars < 150:
        return page_count, []
    return page_count, rows


def _extract_ocr_rows(
    pdf_bytes: bytes,
    *,
    scale: float = 2.0,
    on_progress: Callable[[str], None] | None = None,
) -> tuple[int, list[OcrRow]]:
    """Render each page with pypdfium2 and run local rapidocr-onnxruntime."""
    try:
        import pypdfium2 as pdfium

        engine = _get_ocr_engine()
    except ImportError as exc:
        raise RecordValidationError(
            "Görsel PDR PDF'i için `[parse-ocr]` (rapidocr-onnxruntime) kurulu olmalıdır."
        ) from exc

    doc = pdfium.PdfDocument(pdf_bytes)
    try:
        page_count = len(doc)
        rows: list[OcrRow] = []
        # Most KAP PDR PDFs start Section III on page 1 or page 2; scan page 2 first,
        # then page 1 if Section III wasn't on page 2, before touching later pages.
        order = [1, 0, *range(2, page_count)] if page_count > 1 else [0]
        found_section_iii = False
        saw_section_iv = False
        for p_idx in order:
            if p_idx == 0 and found_section_iii:
                continue
            if on_progress:
                on_progress(f"OCR sayfa {p_idx + 1}/{page_count}")
            page = doc[p_idx]
            bitmap = page.render(scale=scale)
            orig_img = np.array(bitmap.to_pil())
            height, width = orig_img.shape[0], orig_img.shape[1]
            padded_img = _pad_white_border(orig_img, _OCR_BORDER_PAD)
            result, _ = engine(padded_img, use_cls=False)

            candidate_rows = _group_ocr_items(
                result or [],
                page_num=p_idx + 1,
                orig_height=height,
                orig_width=width,
                pad=_OCR_BORDER_PAD,
            )
            page_rows: list[OcrRow] = []
            hit_section_iv = False
            for row in candidate_rows:
                joined = " ".join(c.text for c in row.cells).upper()
                joined_compact = joined.replace(" ", "")
                if (
                    "III-FON" in joined_compact
                    or "PORTFOYDEGERITABLOSU" in joined_compact
                    or "A.PAY" in joined_compact
                ):
                    found_section_iii = True
                if (
                    "IV-FON" in joined_compact
                    or "1V-FON" in joined_compact
                    or "TOPLAMDEGERTABLOSU" in joined_compact
                ) or (found_section_iii and "FONTOPLAMDEGER" in joined_compact):
                    hit_section_iv = True
                page_rows.append(row)

            rows.extend(page_rows)
            saw_section_iv = saw_section_iv or hit_section_iv
            if saw_section_iv and found_section_iii:
                break
        rows.sort(key=lambda r: (r.page, r.y_ratio))
        return page_count, rows
    finally:
        doc.close()


def extract_pdr_rows(
    pdf_bytes: bytes,
    *,
    on_progress: Callable[[str], None] | None = None,
) -> tuple[str, int, list[OcrRow]]:
    """Extract positioned rows using native text first, falling back to local OCR."""
    page_count, digital_rows = _extract_digital_rows(pdf_bytes)
    if digital_rows:
        return "pdfplumber", page_count, digital_rows
    ocr_pages, ocr_rows = _extract_ocr_rows(pdf_bytes, on_progress=on_progress)
    return "rapidocr", ocr_pages, ocr_rows
