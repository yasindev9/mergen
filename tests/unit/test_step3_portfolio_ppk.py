"""Unit tests for Step 3: pure portfolio simulator & TCMB PPK calendar parser."""

from __future__ import annotations

from mergen.adapters.tr.tcmb_ppk.adapter import parse_ppk_year_html
from mergen.analysis.fund_metrics import TimePoint
from mergen.analysis.portfolio_sim import (
    AssetPriceSeries,
    SimulatedLotInput,
    simulate_portfolio,
)


def test_simulate_portfolio_spread_stopaj_cpi_and_breakeven() -> None:
    series = {
        "AAA": AssetPriceSeries(
            asset="AAA",
            asset_kind="fund",
            display_name="ÖRNEK HİSSE SENEDİ YOĞUN FON",
            profile_key="equity",
            points=(TimePoint("2026-06-01", 10.0), TimePoint("2026-09-01", 12.0)),
        ),
        "GOLD_GRAM": AssetPriceSeries(
            asset="GOLD_GRAM",
            asset_kind="gold_gram",
            display_name="BİST Altın (TL/gram)",
            profile_key="gold_gram",
            points=(TimePoint("2026-06-01", 4000_000.0), TimePoint("2026-09-01", 4400_000.0)),
            price_divisor=1000.0,
        ),
        "BBB": AssetPriceSeries(
            asset="BBB",
            asset_kind="fund",
            display_name="ÖRNEK PARA PİYASASI (TL) FONU",
            profile_key="money_market",
            points=(TimePoint("2026-06-01", 1.0), TimePoint("2026-09-01", 1.10)),
        ),
    }
    cpi = [TimePoint("2026-05-31", 100.0), TimePoint("2026-08-31", 110.0)]
    res = simulate_portfolio(
        [
            SimulatedLotInput("AAA", "2026-06-01", 10_000.0),
            SimulatedLotInput("GOLD_GRAM", "2026-06-01", 10_000.0, spread_pct=10.0),
            SimulatedLotInput("BBB", "2026-06-01", 10_000.0),
        ],
        series,
        cpi_points=cpi,
        include_stopaj=True,
    )
    by_asset = {x.asset: x for x in res.lots}
    # AAA: equity intensive TEFAS -> 0% stopaj, +20% nominal, +9.09% real vs 10% CPI
    assert by_asset["AAA"].stopaj_rate_pct == 0.0
    assert by_asset["AAA"].net_value_try == 12_000.0
    assert by_asset["AAA"].real_return_pct == 9.09
    # GOLD_GRAM: 10% spread eats entire +10% gain -> break-even ~0%, net == 10,000
    assert by_asset["GOLD_GRAM"].net_value_try == 10_000.0
    assert by_asset["GOLD_GRAM"].breakeven_move_pct == 0.0
    # BBB: money market individual -> 17.5% stopaj on 1,000 gain = 175 tax -> 10,825 net
    assert by_asset["BBB"].stopaj_rate_pct == 17.5
    assert by_asset["BBB"].estimated_tax_try == 175.0
    assert by_asset["BBB"].net_value_try == 10_825.0
    assert round(sum(x.weight_pct for x in res.lots), 2) == 100.0


def test_parse_ppk_year_html_extracts_dates_and_summary_label() -> None:
    sample_html = """
    <html><body>
      <table>
        <tr>
          <td><a
            href="/wps/wcm/connect/tr/tcmb+tr/main+menu/duyurular/basin/2026/duy2026-01"
          >22 Ocak 2026</a></td>
          <td>Faiz Oranlarına İlişkin Basın Duyurusu</td>
        </tr>
        <tr>
          <td><a
            href="/wps/wcm/connect/tr/tcmb+tr/main+menu/duyurular/basin/2026/duy2026-05"
          >29 Ocak 2026</a></td>
          <td>PPK Toplantı Özeti</td>
        </tr>
        <tr>
          <td><a
            href="/wps/wcm/connect/tr/tcmb+tr/main+menu/duyurular/basin/2026/duy2026-53"
          >10 Aralık 2026</a></td>
          <td><a
            href="/wps/wcm/connect/tr/tcmb+tr/main+menu/duyurular/basin/2026/duy2026-55"
          >17 Aralık 2026</a></td>
        </tr>
      </table>
    </body></html>
    """
    items = parse_ppk_year_html(sample_html, 2026)
    assert len(items) == 4
    by_slug = {it["slug"]: it for it in items}
    assert by_slug["duy2026-01"]["date"] == "2026-01-22"
    assert by_slug["duy2026-01"]["kind"] == "rate"
    assert by_slug["duy2026-05"]["date"] == "2026-01-29"
    assert by_slug["duy2026-05"]["kind"] == "summary"
    assert by_slug["duy2026-53"]["kind"] == "rate"
    assert by_slug["duy2026-55"]["kind"] == "summary"
