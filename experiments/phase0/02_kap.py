"""Faz 0 / KAP erişilebilirlik testi (RBH).

RBH'nin KAP 'fon-bilgileri/genel' sayfasını indirir; sayfa içinde ISIN, kurucu,
KAP bildirimleri ve Portföy Dağılım Raporu (PDR) bağlantılarını arar.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path

import httpx
from rich.console import Console
from selectolax.lexbor import LexborHTMLParser

RAW_DIR = Path(__file__).resolve().parents[1] / "raw"
RAW_DIR.mkdir(parents=True, exist_ok=True)
console = Console()

KAP_FUND_URL = (
    "https://www.kap.org.tr/tr/fon-bilgileri/genel/"
    "rbh-albaraka-portfoy-katilim-hisse-senedi-fonu-hisse-senedi-yogun-fon"
)


def main() -> None:
    headers = {
        "User-Agent": "mergen-phase0-research/0.1 (local feasibility check)",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    }
    with httpx.Client(headers=headers, timeout=25.0, follow_redirects=True) as client:
        resp = client.get(KAP_FUND_URL)
        resp_notif = client.get(
            "https://www.kap.org.tr/tr/fon-bilgileri/bildirimler/"
            "rbh-albaraka-portfoy-katilim-hisse-senedi-fonu-hisse-senedi-yogun-fon"
        )
        resp_sample = client.get("https://www.kap.org.tr/tr/Bildirim/1679781")

    html_path = RAW_DIR / "kap_rbh_genel.html"
    html_path.write_text(resp.text, encoding="utf-8")
    (RAW_DIR / "kap_rbh_bildirimler.html").write_text(resp_notif.text, encoding="utf-8")
    (RAW_DIR / "kap_bildirim_1679781.html").write_text(resp_sample.text, encoding="utf-8")

    tree = LexborHTMLParser(resp.text)
    title = tree.css_first("title").text(strip=True) if tree.css_first("title") else ""
    body_text = tree.body.text(separator=" ", strip=True) if tree.body else ""
    lower = resp.text.lower()

    isin_matches = sorted(set(re.findall(r"\bTR[A-Z0-9]{10}\b", resp.text)))
    bildirim_links = sorted(set(re.findall(r"/tr/Bildirim/\d+", resp.text)))
    pdf_links = sorted(
        set(re.findall(r"https?://[^\s\"']+\.pdf|/tr/api/file/download/[^\s\"']+", resp.text))
    )

    report = {
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "url": str(resp.url),
        "status_code": resp.status_code,
        "bytes": len(resp.content),
        "title": title,
        "has_rbh": "rbh" in lower,
        "has_albaraka": "albaraka" in lower,
        "has_portfoy_dagilim": "portföy dağılım" in lower or "portfoy dagilim" in lower,
        "isin_candidates": isin_matches[:10],
        "bildirim_link_count": len(bildirim_links),
        "sample_bildirim_links": bildirim_links[:10],
        "file_download_count": len(pdf_links),
        "sample_file_downloads": pdf_links[:10],
        "body_preview": body_text[:600],
        "saved_html": str(html_path),
    }

    report_path = RAW_DIR / "kap_report.json"
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    console.print(f"[bold]KAP fon sayfası:[/bold] HTTP {resp.status_code}, {len(resp.content)} B")
    console.print(f"Başlık: {title}")
    console.print(
        f"RBH={report['has_rbh']} | Albaraka={report['has_albaraka']} | "
        f"PDR={report['has_portfoy_dagilim']} | ISIN={isin_matches[:3]}"
    )
    console.print(f"Bildirim linki: {len(bildirim_links)} | PDF/Dosya linki: {len(pdf_links)}")
    notif_links = sorted(set(re.findall(r"/tr/Bildirim/\d+", resp_notif.text)))
    sample_downloads = sorted(
        set(
            re.findall(
                r"/tr/api/file/download/[A-Za-z0-9]+|https?://[^\s\"'<>]+\.pdf",
                resp_sample.text,
            )
        )
    )
    console.print(
        f"Bildirimler sekmesi: HTTP {resp_notif.status_code} ({len(resp_notif.content)} B), "
        f"PDR={'portföy dağılım' in resp_notif.text.lower()}, link={len(notif_links)}"
    )
    console.print(
        f"Örnek Bildirim 1679781: HTTP {resp_sample.status_code} ({len(resp_sample.content)} B), "
        f"ek_link={sample_downloads[:5]}"
    )
    if bildirim_links:
        console.print(f"Örnek bildirim: {bildirim_links[:3]}")
    console.print(f"[dim]Ham rapor kaydedildi:[/dim] {report_path}")


if __name__ == "__main__":
    main()
