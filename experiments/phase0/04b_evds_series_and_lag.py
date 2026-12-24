"""EVDS3 BIST/Katılım seri adlarını kontrol eder ve RBH ile lag=0 vs lag=1 korelasyonunu ölçer."""

from __future__ import annotations

import json
import math
import os
from datetime import datetime
from pathlib import Path

import httpx
from rich.console import Console
from rich.table import Table

PROJECT_ROOT = Path(__file__).resolve().parents[2]
RAW_DIR = Path(__file__).resolve().parents[1] / "raw"
console = Console()


def load_env_key(key_name: str) -> str | None:
    val = os.environ.get(key_name)
    if val:
        return val.strip()
    env_path = PROJECT_ROOT / ".env"
    if not env_path.exists():
        return None
    for line in env_path.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        if k.strip() == key_name:
            return v.strip().strip('"').strip("'")
    return None


def pearson(xs: list[float], ys: list[float]) -> float:
    n = len(xs)
    mx = sum(xs) / n
    my = sum(ys) / n
    num = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    dx = math.sqrt(sum((x - mx) ** 2 for x in xs))
    dy = math.sqrt(sum((y - my) ** 2 for y in ys))
    return num / (dx * dy) if dx and dy else 0.0


def main() -> None:
    api_key = load_env_key("TCMB_EVDS_API_KEY")
    evds_series: dict[str, float] = {}
    evds_path = RAW_DIR / "evds_xu100_sample.json"
    if evds_path.exists():
        items = json.loads(evds_path.read_text(encoding="utf-8")).get("items", [])
        for row in items:
            raw_val = row.get("TP_MK_F_BILESIK_TUM")
            if raw_val in (None, ""):
                continue
            dt = datetime.strptime(row["Tarih"], "%d-%m-%Y").strftime("%Y-%m-%d")
            evds_series[dt] = float(raw_val)

    # Seri grubunu ve Katılım Endeksi varlığını EVDS3 metadata uç noktasından kontrol et
    if api_key:
        headers = {"key": api_key, "Accept": "application/json"}
        with httpx.Client(headers=headers, timeout=20.0, follow_redirects=True) as c:
            for label, url in (
                (
                    "Borsa İstanbul seri listesi (bie_mkbrgn)",
                    "https://evds3.tcmb.gov.tr/igmevdsms-dis/serieList/type=json&code=bie_mkbrgn",
                ),
                (
                    "TP.MK.F.BILESIK metadata",
                    "https://evds3.tcmb.gov.tr/igmevdsms-dis/serieList/type=json&code=TP.MK.F.BILESIK.TUM",
                ),
                (
                    "Kategoriler (mode=0)",
                    "https://evds3.tcmb.gov.tr/igmevdsms-dis/categories/type=json",
                ),
            ):
                r = c.get(url)
                console.print(f"[cyan]{label}:[/cyan] HTTP {r.status_code} ({len(r.content)} B)")
                if r.status_code == 200 and "json" in r.headers.get("content-type", "").lower():
                    data = r.json()
                    if isinstance(data, list):
                        (RAW_DIR / f"evds_meta_{label.split()[0].lower().replace('.', '_')}.json").write_text(
                            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
                        )
                        if "categories" in url:
                            hits = [
                                d for d in data
                                if any(w in json.dumps(d, ensure_ascii=False).lower() for w in ("borsa", "katılım", "katilim", "menkul", "endeks"))
                            ]
                            for h in hits[:10]:
                                console.print(f"  Kategori: {h}")
                        else:
                            for d in data:
                                console.print(f"  Seri: {d.get('SERIE_CODE')} | {d.get('SERIE_NAME')} | freq={d.get('FREQUENCY_STR')} | end={d.get('END_DATE')}")

    # RBH günlük getirilerini hesapla
    rbh_path = RAW_DIR / "tefas_rbh_prices_12.json"
    if not (rbh_path.exists() and evds_series):
        console.print("[yellow]Korelasyon için RBH veya EVDS verisi eksik.[/yellow]")
        return

    rbh_items = json.loads(rbh_path.read_text(encoding="utf-8")).get("resultList", [])
    rbh_prices = {r["tarih"]: float(r["fiyat"]) for r in rbh_items if r.get("fiyat") is not None}

    evds_dates = sorted(evds_series.keys())
    evds_ret = {
        evds_dates[i]: (evds_series[evds_dates[i]] / evds_series[evds_dates[i - 1]]) - 1.0
        for i in range(1, len(evds_dates))
    }
    rbh_dates = sorted(rbh_prices.keys())
    rbh_ret = {
        rbh_dates[i]: (rbh_prices[rbh_dates[i]] / rbh_prices[rbh_dates[i - 1]]) - 1.0
        for i in range(1, len(rbh_dates))
    }

    # lag=0: aynı gün RBH vs EVDS; lag=1: ertesi iş günü RBH vs önceki iş günü EVDS
    # lag=-1: önceki iş günü RBH vs bugünkü EVDS (kontrol için)
    table = Table(title="Faz 0 — RBH vs EVDS (TP.MK.F.BILESIK.TUM) Gecikme (Lag) Testi")
    table.add_column("Hizalama")
    table.add_column("Ortak Gün Sayısı")
    table.add_column("Pearson Korelasyon")
    lag_results: dict[str, dict[str, object]] = {}

    for lag in (-1, 0, 1, 2):
        xs: list[float] = []
        ys: list[float] = []
        for idx, d in enumerate(evds_dates):
            if d not in evds_ret:
                continue
            target_idx = idx + lag
            if 0 <= target_idx < len(evds_dates):
                rd = evds_dates[target_idx]
                if rd in rbh_ret:
                    xs.append(evds_ret[d])
                    ys.append(rbh_ret[rd])
        corr = pearson(xs, ys) if len(xs) >= 5 else 0.0
        label = (
            "lag=0 (aynı gün)"
            if lag == 0
            else f"lag={lag:+d} (RBH {lag:+d} iş günü)"
        )
        table.add_row(label, str(len(xs)), f"{corr:.4f}")
        lag_results[f"lag_{lag}"] = {"n": len(xs), "pearson": round(corr, 4)}

    console.print(table)
    out = RAW_DIR / "lag_test_report.json"
    out.write_text(
        json.dumps(
            {
                "evds_series": "TP.MK.F.BILESIK.TUM",
                "evds_range": [evds_dates[0], evds_dates[-1]],
                "evds_count": len(evds_dates),
                "rbh_count": len(rbh_dates),
                "lag_results": lag_results,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    console.print(f"[dim]Lag raporu kaydedildi:[/dim] {out}")


if __name__ == "__main__":
    main()
