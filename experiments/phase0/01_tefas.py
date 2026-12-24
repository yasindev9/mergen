"""Faz 0 / TEFAS canlı API doğrulaması (RBH) — final.

Tüm ana TEFAS uç noktalarını (anlık bilgi, 1 yıllık fiyat, kıyas getirileri,
tarihsel AUM/yatırımcı/pay adedi ve varlık sınıfı dağılımı) standart httpx
ile doğrular. Bot/WAF aşma girişimi yoktur.
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
from rich.console import Console
from rich.table import Table

RAW_DIR = Path(__file__).resolve().parents[1] / "raw"
RAW_DIR.mkdir(parents=True, exist_ok=True)
console = Console()

BASE_API = "https://www.tefas.gov.tr/api/funds"


def main() -> None:
    headers = {
        "User-Agent": "mergen-phase0-research/0.1 (local feasibility check)",
        "Accept": "application/json, text/plain, */*",
        "Origin": "https://www.tefas.gov.tr",
        "Referer": "https://www.tefas.gov.tr/",
    }
    base_query: dict[str, Any] = {
        "fonTipi": "YAT",
        "aramaMetni": None,
        "fonTurKod": None,
        "fonGrubu": None,
        "sfonTurKod": None,
        "basTarih": "20261201",
        "bitTarih": "20261223",
        "basSira": 1,
        "bitSira": 50,
        "fonTurAciklama": None,
        "dil": "TR",
        "kurucuKod": None,
        "sira": None,
        "yon": None,
    }
    calls: list[tuple[str, str, dict[str, Any], str]] = [
        ("fonTipiGetir", "/fonTipiGetir", {"fonKodu": "RBH"}, "tefas_tipi.json"),
        (
            "fonBilgiGetir (anlık)",
            "/fonBilgiGetir",
            {"dil": "TR", "fonKodu": "RBH", "fonTipi": "YAT"},
            "tefas_bilgi.json",
        ),
        (
            "fonFiyatBilgiGetir (1y fiyat)",
            "/fonFiyatBilgiGetir",
            {"dil": "TR", "fonKodu": "RBH", "periyod": 12},
            "tefas_rbh_prices_12.json",
        ),
        (
            "fonProfilDtyGetir (1y kıyas)",
            "/fonProfilDtyGetir",
            {"dil": "TR", "fonKodu": "RBH", "periyod": 12},
            "tefas_rbh_profile_12.json",
        ),
        (
            "fonGnlBlgSiraliGetir (AUM/yatırımcı)",
            "/fonGnlBlgSiraliGetir",
            {**base_query, "fonKodu": "RBH"},
            "tefas_rbh_general_ok.json",
        ),
        (
            "dagilimSiraliGetirT (varlık dağılımı)",
            "/dagilimSiraliGetirT",
            {**base_query, "fonKod": "RBH"},
            "tefas_rbh_alloc_ok.json",
        ),
    ]

    summary: list[dict[str, Any]] = []
    with httpx.Client(headers=headers, timeout=20.0, follow_redirects=True) as client:
        for label, path, payload, out_name in calls:
            r = client.post(f"{BASE_API}{path}", json=payload)
            (RAW_DIR / out_name).write_text(r.text, encoding="utf-8")
            data = r.json() if r.status_code == 200 else {}
            items = data.get("resultList") if isinstance(data, dict) else None
            count = len(items) if isinstance(items, list) else (1 if data.get("fonTipi") else 0)
            keys = list(items[0].keys()) if isinstance(items, list) and items else list(data.keys())
            summary.append(
                {
                    "label": label,
                    "path": path,
                    "status_code": r.status_code,
                    "bytes": len(r.content),
                    "record_count": count,
                    "error": data.get("errorMessage") if isinstance(data, dict) else None,
                    "keys": keys,
                }
            )
            time.sleep(1.0)

    report_path = RAW_DIR / "tefas_report.json"
    report_path.write_text(
        json.dumps(
            {"checked_at": datetime.now(timezone.utc).isoformat(), "fund": "RBH", "results": summary},
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    table = Table(title="Faz 0 — TEFAS Final Doğrulama (RBH)")
    table.add_column("Uç Nokta")
    table.add_column("HTTP")
    table.add_column("Kayıt")
    table.add_column("Boyut")
    table.add_column("Anahtarlar")
    for s in summary:
        table.add_row(
            str(s["label"]),
            str(s["status_code"]),
            str(s["record_count"]),
            str(s["bytes"]),
            ", ".join(s["keys"][:6]),
        )
    console.print(table)
    console.print(f"[dim]Ham rapor:[/dim] {report_path}")


if __name__ == "__main__":
    main()
