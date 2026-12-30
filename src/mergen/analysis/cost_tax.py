"""Pure cost, inflation-adjusted (real) return, and dated withholding-tax (`stopaj`) helpers.

Zero SQLite access, zero network, zero tax/investment advice.
Stopaj entries are strictly dated reference metadata citing official Turkish Presidential Decrees.
"""

from __future__ import annotations

from dataclasses import dataclass

from mergen.analysis.fund_metrics import TimePoint

STOPAJ_AS_OF_DATE = "2026-09-05"
STOPAJ_DISCLAIMER_TR = (
    "Referans mevzuat bilgisidir; alış tarihine ve yatırımcı türüne göre değişebilir, "
    "vergi/yatırım tavsiyesi değildir."
)


@dataclass(frozen=True)
class StopajReference:
    """Dated statutory withholding-tax (`stopaj`) reference for a fund category."""

    category_key: str
    label_tr: str
    rate_pct: float
    decree_ref: str
    effective_from: str
    note_tr: str


@dataclass(frozen=True)
class FundCostContext:
    """Fund management fee, official KAP benchmark, stopaj reference, and CPI real return."""

    mgmt_fee_annual_pct: float | None = None
    mgmt_fee_daily_pct: float | None = None
    official_benchmark: str | None = None
    fee_source_url: str | None = None
    stopaj: StopajReference | None = None
    cpi_series_code: str | None = None
    cpi_from_date: str | None = None
    cpi_to_date: str | None = None
    cpi_period_pct: float | None = None
    real_return_pct: float | None = None
    cost_note: str | None = None


def compute_real_return_pct(nominal_pct: float, inflation_pct: float) -> float | None:
    """Fisher formula: `((1 + nominal/100) / (1 + inflation/100) - 1) * 100`."""
    denom = 1.0 + (inflation_pct / 100.0)
    if denom <= 0:
        return None
    return (((1.0 + (nominal_pct / 100.0)) / denom) - 1.0) * 100.0


def compute_cpi_period_return(
    cpi_points: list[TimePoint],
    *,
    start_date: str,
    end_date: str,
) -> tuple[str | None, str | None, float | None]:
    """Compute monthly CPI % change across `[start_date, end_date]` without interpolation."""
    if len(cpi_points) < 2:
        return None, None, None
    ordered = sorted(
        {p.effective_date: p.value for p in cpi_points if p.value > 0}.items()
    )
    if len(ordered) < 2:
        return None, None, None

    # Anchor start to the latest CPI print <= start_date (or earliest available inside window).
    before_or_on_start = [item for item in ordered if item[0] <= start_date]
    start_pt = before_or_on_start[-1] if before_or_on_start else ordered[0]
    in_end = [item for item in ordered if item[0] <= end_date]
    if not in_end:
        return None, None, None
    end_pt = in_end[-1]
    if end_pt[0] <= start_pt[0] or start_pt[1] <= 0:
        return None, None, None
    pct = ((end_pt[1] / start_pt[1]) - 1.0) * 100.0
    return start_pt[0], end_pt[0], pct


def resolve_stopaj_reference(
    *,
    fund_name: str,
    profile_key: str,
    is_tefas_traded: bool | None = None,
) -> StopajReference:
    """Return dated statutory individual-investor stopaj reference for a Turkish fund."""
    upper = fund_name.upper()
    is_equity_intensive = (
        "HİSSE SENEDİ YOĞUN" in upper
        or "HISSE SENEDI YOGUN" in upper
        or profile_key in ("participation_equity", "equity")
    )
    is_free_fund = "SERBEST" in upper
    is_gsyf_gyf = (
        "GİRİŞİM SERMAYESİ" in upper
        or "GIRISIM SERMAYESI" in upper
        or "GAYRİMENKUL YATIRIM FONU" in upper
        or "GAYRIMENKUL YATIRIM FONU" in upper
    )

    if is_gsyf_gyf:
        return StopajReference(
            category_key="gsyf_gyf",
            label_tr="GSYF / GYF (2 yıl+ elde tutmada %0; öncesi %17,5)",
            rate_pct=17.5,
            decree_ref="GVK Geçici 67 · CB Kararı 10041",
            effective_from="2025-07-09",
            note_tr=STOPAJ_DISCLAIMER_TR,
        )

    if is_equity_intensive:
        # CB Kararı 11107 (2026-03-27): non-TEFAS free equity-intensive funds lost 0% exemption.
        if is_free_fund and is_tefas_traded is False:
            return StopajReference(
                category_key="equity_non_tefas_free",
                label_tr="TEFAS dışı serbest hisse yoğun (bireysel)",
                rate_pct=17.5,
                decree_ref="CB Kararı 11107 (RG 2026-03-27)",
                effective_from="2026-03-27",
                note_tr=STOPAJ_DISCLAIMER_TR,
            )
        return StopajReference(
            category_key="equity_tefas",
            label_tr="Hisse senedi yoğun (TEFAS, bireysel)",
            rate_pct=0.0,
            decree_ref="GVK Geçici 67",
            effective_from="2025-07-09",
            note_tr=(
                "TEFAS dışı serbest hisse yoğun fonlarda CB 11107 ile %17,5 olabilir. "
                + STOPAJ_DISCLAIMER_TR
            ),
        )

    if profile_key == "money_market":
        return StopajReference(
            category_key="money_market_individual",
            label_tr="Para piyasası (bireysel; kurumsalda CB 11734 ile %10)",
            rate_pct=17.5,
            decree_ref="CB Kararı 10041 / 11734",
            effective_from="2025-07-09",
            note_tr=STOPAJ_DISCLAIMER_TR,
        )

    return StopajReference(
        category_key="standard_individual",
        label_tr="Standart fon (bireysel · 09.07.2025+ alımlar)",
        rate_pct=17.5,
        decree_ref="CB Kararı 10041 (RG 2025-07-09)",
        effective_from="2025-07-09",
        note_tr=STOPAJ_DISCLAIMER_TR,
    )
