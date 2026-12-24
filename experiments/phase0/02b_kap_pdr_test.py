"""Faz 0 / KAP RBH Portföy Dağılım Raporu (PDR) 365 günlük liste + ek PDF testi."""

from __future__ import annotations

import json
import re
import time
from pathlib import Path

import httpx
import pdfplumber
from rich.console import Console
from rich.table import Table

RAW_DIR = Path(__file__).resolve().parents[1] / "raw"
RAW_DIR.mkdir(parents=True, exist_ok=True)
console = Console()

PDR_LIST_URL = (
    "https://www.kap.org.tr/tr/api/disclosure/filter/FILTERYFBF/"
    "4028328d65442dfb0165b3cb827867e4/8aca490d502e34b801502e380044002b/365"
)


def main() -> None:
    headers = {
        "User-Agent": "mergen-phase0-research/0.1 (local feasibility check)",
        "Accept": "application/json, text/html, application/pdf;q=0.9, */*;q=0.8",
    }
    with httpx.Client(headers=headers, timeout=25.0, follow_redirects=True) as client:
        # 1) Son 365 günlük PDR listesi
        r_list = client.get(PDR_LIST_URL)
        list_path = RAW_DIR / "kap_rbh_pdr_365.json"
        list_path.write_text(r_list.text, encoding="utf-8")

        if r_list.status_code != 200:
            console.print(f"[red]KAP PDR listesi HTTP {r_list.status_code}[/red]")
            return

        items = r_list.json()
        table = Table(title=f"KAP RBH PDR Listesi (365 gün · toplam {len(items)} rapor)")
        table.add_column("Index")
        table.add_column("Yayın Tarihi")
        table.add_column("Dönem")
        table.add_column("Ek")
        table.add_column("Özet")

        latest_index: int | None = None
        for row in items:
            basic = row.get("disclosureBasic", {})
            idx = basic.get("disclosureIndex")
            if latest_index is None and isinstance(idx, int):
                latest_index = idx
            table.add_row(
                str(idx),
                str(basic.get("publishDate")),
                f"{basic.get('year')}-{basic.get('donem')}",
                str(basic.get("attachmentCount")),
                str(basic.get("summary")),
            )
        console.print(table)

        if latest_index is None:
            return

        # 2) En güncel PDR bildirim sayfasını çek ve ek/PDF linkini bul
        time.sleep(1.5)
        detail_url = f"https://www.kap.org.tr/tr/Bildirim/{latest_index}"
        r_det = client.get(detail_url)
        det_path = RAW_DIR / f"kap_pdr_{latest_index}.html"
        det_path.write_text(r_det.text, encoding="utf-8")

        dl_links = sorted(
            set(
                re.findall(
                    r"/tr/api/file/download/[A-Za-z0-9]+|https?://www\.kap\.org\.tr/tr/api/file/download/[A-Za-z0-9]+",
                    r_det.text,
                )
            )
        )
        console.print(
            f"\n[cyan]Bildirim {latest_index}:[/cyan] HTTP {r_det.status_code} "
            f"({len(r_det.content)} B), ek linkleri: {dl_links}"
        )

        # 3) Ek dosya varsa indir ve PDF ise pdfplumber ile ilk 2 sayfayı çıkar
        if dl_links:
            dl_url = dl_links[0]
            if dl_url.startswith("/"):
                dl_url = f"https://www.kap.org.tr{dl_url}"
            time.sleep(1.5)
            r_file = client.get(dl_url)
            ct = r_file.headers.get("content-type", "")
            cd = r_file.headers.get("content-disposition", "")
            console.print(
                f"[green]Ek indirildi:[/green] HTTP {r_file.status_code}, {len(r_file.content)} B, "
                f"Content-Type={ct}, Disposition={cd}"
            )
            if r_file.content[:4] == b"%PDF":
                pdf_path = RAW_DIR / f"kap_pdr_{latest_index}.pdf"
                pdf_path.write_bytes(r_file.content)
                with pdfplumber.open(pdf_path) as pdf:
                    console.print(f"PDF sayfa sayısı: {len(pdf.pages)}")
                    sample_parts: list[str] = []
                    table_count = 0
                    for p_idx, page in enumerate(pdf.pages[:3], start=1):
                        txt = page.extract_text() or ""
                        tables = page.extract_tables() or []
                        table_count += len(tables)
                        sample_parts.append(f"=== SAYFA {p_idx} (tablo={len(tables)}) ===\n{txt}\n")
                    out_txt = RAW_DIR / f"kap_pdr_{latest_index}_text.txt"
                    out_txt.write_text("\n".join(sample_parts), encoding="utf-8")
                    console.print(
                        f"İlk 3 sayfada çıkarılan tablo sayısı: [bold]{table_count}[/bold], "
                        f"metin: {out_txt}"
                    )
                    console.print("\n[dim]İlk 500 karakter:[/dim]\n" + "\n".join(sample_parts)[:500])


if __name__ == "__main__":
    main()
