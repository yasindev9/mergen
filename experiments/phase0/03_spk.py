"""Faz 0 / SPK haftalık bülten PDF testi.

SPK bülten arşiv sayfasından en güncel PDF bağlantısını bulur, indirir ve
pdfplumber ile ilk 3 sayfanın metin/Türkçe karakter kalitesini kontrol eder.
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urljoin

import httpx
import pdfplumber
from rich.console import Console
from selectolax.lexbor import LexborHTMLParser as HTMLParser

RAW_DIR = Path(__file__).resolve().parents[1] / "raw"
RAW_DIR.mkdir(parents=True, exist_ok=True)
console = Console()

CANDIDATE_PAGES = [
    "https://spk.gov.tr/spk-bultenleri/2026-yili-spk-bultenleri",
    "https://spk.gov.tr/spk-bultenleri/2025-yili-spk-bultenleri",
]


def find_latest_pdf_url(client: httpx.Client) -> tuple[str | None, list[str], dict[str, object]]:
    """Aday bülten sayfalarından PDF bağlantılarını çıkarır."""
    attempts: list[dict[str, object]] = []
    for page_url in CANDIDATE_PAGES:
        try:
            resp = client.get(page_url)
            tree = HTMLParser(resp.text)
            pdf_links: list[str] = []
            for node in tree.css("a[href]"):
                href = node.attributes.get("href") or ""
                lower_href = href.lower()
                if lower_href.endswith(".pdf") and "/data/" in lower_href and ("2026-" in lower_href or "2025-" in lower_href):
                    pdf_links.append(urljoin(page_url, href))
            attempts.append(
                {
                    "page_url": page_url,
                    "status_code": resp.status_code,
                    "length": len(resp.content),
                    "pdf_count": len(pdf_links),
                }
            )
            if resp.status_code == 200 and pdf_links:
                return page_url, pdf_links, {"attempts": attempts}
            time.sleep(1.0)
        except httpx.HTTPError as exc:
            attempts.append({"page_url": page_url, "error": f"{type(exc).__name__}: {exc}"})
    return None, [], {"attempts": attempts}


def main() -> None:
    headers = {
        "User-Agent": "mergen-phase0-research/0.1 (local feasibility check)",
        "Accept": "text/html, application/pdf;q=0.9, */*;q=0.8",
    }
    report: dict[str, object] = {
        "checked_at": datetime.now(timezone.utc).isoformat(),
    }

    with httpx.Client(headers=headers, timeout=30.0, follow_redirects=True) as client:
        page_url, pdf_links, meta = find_latest_pdf_url(client)
        report.update(meta)
        report["selected_page"] = page_url
        report["found_pdf_count"] = len(pdf_links)
        report["sample_pdf_links"] = pdf_links[:5]

        if not pdf_links:
            console.print("[yellow]SPK PDF bağlantısı bulunamadı.[/yellow]")
            console.print(meta)
        else:
            target_pdf = pdf_links[0]
            time.sleep(1.5)
            pdf_resp = client.get(target_pdf)
            pdf_path = RAW_DIR / "spk_latest_sample.pdf"
            pdf_path.write_bytes(pdf_resp.content)
            report["downloaded_pdf_url"] = target_pdf
            report["downloaded_pdf_status"] = pdf_resp.status_code
            report["downloaded_pdf_bytes"] = len(pdf_resp.content)

            if pdf_resp.status_code == 200 and pdf_resp.content[:4] == b"%PDF":
                extracted_parts: list[str] = []
                total_pages = 0
                with pdfplumber.open(pdf_path) as pdf:
                    total_pages = len(pdf.pages)
                    for idx, page in enumerate(pdf.pages[:3], start=1):
                        text = page.extract_text() or ""
                        extracted_parts.append(f"=== SAYFA {idx} ===\n{text}\n")
                full_sample = "\n".join(extracted_parts)
                txt_path = RAW_DIR / "spk_sample_text.txt"
                txt_path.write_text(full_sample, encoding="utf-8")

                turkish_chars_found = [ch for ch in "çğıİöşüÇĞÖŞÜ" if ch in full_sample]
                report["pdf_pages"] = total_pages
                report["extracted_chars_first_3_pages"] = len(full_sample)
                report["turkish_chars_found"] = "".join(turkish_chars_found)
                report["sample_text_path"] = str(txt_path)

                console.print(
                    f"[green]SPK PDF indirildi ve ayrıştırıldı:[/green] {total_pages} sayfa, "
                    f"ilk 3 sayfada {len(full_sample)} karakter."
                )
                console.print(f"Türkçe karakter kontrolü: {''.join(turkish_chars_found)}")
                console.print(f"İlk 300 karakter:\n{full_sample[:300]}")
            else:
                console.print(
                    f"[red]Beklenen PDF dönmedi:[/red] HTTP {pdf_resp.status_code}, "
                    f"boyut={len(pdf_resp.content)}"
                )

    report_path = RAW_DIR / "spk_report.json"
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    console.print(f"[dim]Ham rapor kaydedildi:[/dim] {report_path}")


if __name__ == "__main__":
    main()
