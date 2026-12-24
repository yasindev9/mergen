"""Faz 0 / TCMB EVDS erişilebilirlik testi (BIST 100 serisi).

API anahtarı lokal .env dosyasından veya TCMB_EVDS_API_KEY ortam değişkeninden
okunur; hiçbir zaman konsola veya rapora yazdırılmaz.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path

import httpx
from rich.console import Console

PROJECT_ROOT = Path(__file__).resolve().parents[2]
RAW_DIR = Path(__file__).resolve().parents[1] / "raw"
RAW_DIR.mkdir(parents=True, exist_ok=True)
console = Console()


def load_env_key(key_name: str) -> str | None:
    """Ortam değişkeninden veya proje kökündeki .env dosyasından anahtar okur."""
    value = os.environ.get(key_name)
    if value:
        return value.strip()

    env_path = PROJECT_ROOT / ".env"
    if not env_path.exists():
        return None
    for line in env_path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        k, v = stripped.split("=", 1)
        if k.strip() == key_name:
            return v.strip().strip('"').strip("'")
    return None


def main() -> None:
    api_key = load_env_key("TCMB_EVDS_API_KEY")
    report_path = RAW_DIR / "evds_report.json"

    if not api_key:
        report = {
            "checked_at": datetime.now(timezone.utc).isoformat(),
            "status": "skipped",
            "reason": "TCMB_EVDS_API_KEY bulunamadı (.env veya ortam değişkeni gerekli).",
            "how_to_enable": "https://evds3.tcmb.gov.tr/ adresinden ücretsiz anahtar alıp "
            "c:\\projects\\mergen\\.env içine TCMB_EVDS_API_KEY=... satırını ekleyin.",
        }
        report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        console.print(
            "[yellow]SKIPPED:[/yellow] TCMB_EVDS_API_KEY bulunamadı. "
            "Anahtarı lokal .env dosyasına ekleyip bu betiği tekrar çalıştırabilirsiniz."
        )
        return

    endpoints = [
        "https://evds3.tcmb.gov.tr/igmevdsms-dis/series=TP.MK.F.BILESIK.TUM&startDate=01-11-2026&endDate=23-12-2026&type=json",
        "https://evds2.tcmb.gov.tr/service/evds/series=TP.MK.F.BILESIK.TUM&startDate=01-11-2026&endDate=23-12-2026&type=json",
    ]
    results: list[dict[str, object]] = []
    headers = {"key": api_key, "Accept": "application/json"}

    with httpx.Client(headers=headers, timeout=20.0, follow_redirects=True) as client:
        for url in endpoints:
            try:
                resp = client.get(url)
                item_count = 0
                sample_items: list[object] = []
                if resp.status_code == 200 and "json" in resp.headers.get("content-type", "").lower():
                    data = resp.json()
                    items = data.get("items", []) if isinstance(data, dict) else []
                    item_count = len(items)
                    sample_items = items[:5]
                    if items:
                        raw_data_path = RAW_DIR / "evds_xu100_sample.json"
                        raw_data_path.write_text(
                            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
                        )
                results.append(
                    {
                        "url": url,
                        "status_code": resp.status_code,
                        "content_type": resp.headers.get("content-type", ""),
                        "item_count": item_count,
                        "sample_items": sample_items,
                    }
                )
            except httpx.HTTPError as exc:
                results.append({"url": url, "error": f"{type(exc).__name__}: {exc}"})

    report = {
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "status": "ok",
        "results": results,
    }
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    console.print("[green]EVDS testi tamamlandı.[/green]")
    console.print(f"[dim]Ham rapor kaydedildi:[/dim] {report_path}")


if __name__ == "__main__":
    main()
