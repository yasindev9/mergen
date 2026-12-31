"""Pure, read-only multi-asset portfolio / DCA / spread / net / real return simulator.

Zero SQLite access, zero network, zero persistence of personal data, zero investment advice.
"""

from __future__ import annotations

from dataclasses import dataclass

from mergen.analysis.cost_tax import (
    STOPAJ_DISCLAIMER_TR,
    StopajReference,
    compute_cpi_period_return,
    compute_real_return_pct,
    resolve_stopaj_reference,
)
from mergen.analysis.fund_metrics import TimePoint


@dataclass(frozen=True)
class SimulatedLotInput:
    """Single user-supplied purchase lot (never stored in SQLite)."""

    asset: str  # fund code (e.g. "FUND1") OR "GOLD_GRAM" | "USD" | "EUR"
    purchase_date: str  # YYYY-MM-DD
    amount_try: float
    spread_pct: float = 0.0
    is_tefas_traded: bool | None = None


@dataclass(frozen=True)
class AssetPriceSeries:
    """Price series resolved read-only from SQLite for one simulated asset."""

    asset: str
    asset_kind: str  # fund | gold_gram | usd | eur
    display_name: str
    profile_key: str
    points: tuple[TimePoint, ...]
    price_divisor: float = 1.0  # e.g. 1000.0 to convert TL/kg gold into TL/gram


@dataclass(frozen=True)
class SimulatedLotResult:
    """Deterministic gross, tax-adjusted (reference), real, and break-even metrics for one lot."""

    asset: str
    asset_kind: str
    display_name: str
    purchase_date: str
    buy_price_date: str
    latest_price_date: str
    amount_try: float
    spread_pct: float
    buy_price_raw: float
    buy_price_effective: float
    units: float
    latest_price: float
    gross_value_try: float
    gross_return_pct: float
    stopaj_rate_pct: float
    stopaj_decree_ref: str
    estimated_tax_try: float
    net_value_try: float
    net_gain_try: float
    net_return_pct: float
    cpi_period_pct: float | None
    real_return_pct: float | None
    breakeven_move_pct: float
    """Signed raw-price % move from current price to cost (negative = profit cushion)."""
    weight_pct: float


@dataclass(frozen=True)
class PortfolioSimulationReport:
    """Aggregated multi-asset simulation summary (neutral math only)."""

    as_of: str | None
    total_cost_try: float
    total_gross_value_try: float
    total_estimated_tax_try: float
    total_net_value_try: float
    total_net_gain_try: float
    total_net_return_pct: float
    portfolio_cpi_pct: float | None
    portfolio_real_return_pct: float | None
    total_breakeven_move_pct: float
    lots: tuple[SimulatedLotResult, ...]
    warnings: tuple[str, ...]
    disclaimer: str = STOPAJ_DISCLAIMER_TR
    notes: tuple[str, ...] = (
        "breakeven_move_pct: pozitif değer maliyete dönüş için gereken artışı, "
        "negatif değer maliyet üzerindeki güvenlik payını (kâr tamponu) gösterir.",
        "portfolio_cpi_pct: çoklu tarihli alımlarda en erken alış tarihinden "
        "en son gözlem tarihine kadarki kümülatif TÜFE değişimini yansıtır.",
    )


def _pick_price(
    ordered: list[TimePoint],
    target_date: str,
) -> tuple[TimePoint, bool]:
    """Pick latest positive point `<= target_date` (fallback: earliest positive)."""
    on_or_before = [p for p in ordered if p.effective_date <= target_date]
    if on_or_before:
        return on_or_before[-1], False
    return ordered[0], True


def simulate_portfolio(
    lots: list[SimulatedLotInput],
    series_map: dict[str, AssetPriceSeries],
    *,
    cpi_points: list[TimePoint] | None = None,
    include_stopaj: bool = True,
    as_of: str | None = None,
) -> PortfolioSimulationReport:
    """Simulate a user-supplied multi-asset/DCA basket without mutating any DB state."""
    warnings: list[str] = []
    interim: list[SimulatedLotResult] = []
    cpi_list = cpi_points or []
    earliest_used: str | None = None
    latest_used: str | None = None

    for lot in lots:
        key = lot.asset.strip().upper()
        if lot.amount_try <= 0:
            warnings.append(f"{key}: tutar pozitif olmadığı için atlandı ({lot.amount_try}).")
            continue
        if lot.spread_pct < 0 or lot.spread_pct >= 100:
            warnings.append(f"{key}: geçersiz makas %{lot.spread_pct} (0..99 arası olmalı).")
            continue
        s = series_map.get(key)
        if s is None or not s.points:
            warnings.append(f"{key}: yerel DB'de fiyat serisi bulunamadı.")
            continue

        positives = sorted(
            (
                TimePoint(p.effective_date, p.value / s.price_divisor)
                for p in s.points
                if p.value > 0
                and (as_of is None or p.effective_date <= as_of[:10])
            ),
            key=lambda p: p.effective_date,
        )
        if not positives:
            warnings.append(f"{key}: geçerli pozitif fiyat bulunamadı.")
            continue

        buy_pt, fell_forward = _pick_price(positives, lot.purchase_date)
        if fell_forward:
            warnings.append(
                f"{key}: {lot.purchase_date} öncesi fiyat yok; en erken tarih "
                f"{buy_pt.effective_date} kullanıldı."
            )
        lat_pt = positives[-1]

        buy_eff = buy_pt.value * (1.0 + lot.spread_pct / 100.0)
        units = lot.amount_try / buy_eff
        gross_val = units * lat_pt.value
        gross_gain = gross_val - lot.amount_try
        gross_ret = (gross_gain / lot.amount_try) * 100.0

        stopaj_rate = 0.0
        decree_ref = "Yok (spot kıymet / makaslı alım)"
        if include_stopaj and s.asset_kind == "fund":
            ref: StopajReference = resolve_stopaj_reference(
                fund_name=s.display_name,
                profile_key=s.profile_key,
                is_tefas_traded=lot.is_tefas_traded,
            )
            stopaj_rate = ref.rate_pct
            decree_ref = ref.decree_ref
        est_tax = max(0.0, gross_gain) * (stopaj_rate / 100.0)
        net_val = gross_val - est_tax
        net_gain = net_val - lot.amount_try
        net_ret = (net_gain / lot.amount_try) * 100.0

        # Current move required on the asset price for gross value to equal original cost.
        breakeven_move = ((lot.amount_try / gross_val) - 1.0) * 100.0 if gross_val > 0 else 0.0

        _, _, lot_cpi = compute_cpi_period_return(
            cpi_list, start_date=buy_pt.effective_date, end_date=lat_pt.effective_date
        )
        lot_real = compute_real_return_pct(net_ret, lot_cpi) if lot_cpi is not None else None

        if earliest_used is None or buy_pt.effective_date < earliest_used:
            earliest_used = buy_pt.effective_date
        if latest_used is None or lat_pt.effective_date > latest_used:
            latest_used = lat_pt.effective_date

        interim.append(
            SimulatedLotResult(
                asset=key,
                asset_kind=s.asset_kind,
                display_name=s.display_name,
                purchase_date=lot.purchase_date,
                buy_price_date=buy_pt.effective_date,
                latest_price_date=lat_pt.effective_date,
                amount_try=round(lot.amount_try, 2),
                spread_pct=lot.spread_pct,
                buy_price_raw=buy_pt.value,
                buy_price_effective=buy_eff,
                units=units,
                latest_price=lat_pt.value,
                gross_value_try=round(gross_val, 2),
                gross_return_pct=round(gross_ret, 2),
                stopaj_rate_pct=stopaj_rate,
                stopaj_decree_ref=decree_ref,
                estimated_tax_try=round(est_tax, 2),
                net_value_try=round(net_val, 2),
                net_gain_try=round(net_gain, 2),
                net_return_pct=round(net_ret, 2),
                cpi_period_pct=round(lot_cpi, 2) if lot_cpi is not None else None,
                real_return_pct=round(lot_real, 2) if lot_real is not None else None,
                breakeven_move_pct=round(breakeven_move, 2),
                weight_pct=0.0,
            )
        )

    tot_cost = sum(x.amount_try for x in interim)
    tot_gross = sum(x.gross_value_try for x in interim)
    tot_tax = sum(x.estimated_tax_try for x in interim)
    tot_net = sum(x.net_value_try for x in interim)
    tot_gain = tot_net - tot_cost
    tot_net_ret = (tot_gain / tot_cost) * 100.0 if tot_cost > 0 else 0.0
    tot_be = ((tot_cost / tot_gross) - 1.0) * 100.0 if tot_gross > 0 else 0.0

    weighted_lots = tuple(
        SimulatedLotResult(
            **{
                **x.__dict__,
                "weight_pct": round((x.net_value_try / tot_net) * 100.0, 2) if tot_net > 0 else 0.0,
            }
        )
        for x in interim
    )

    p_cpi: float | None = None
    p_real: float | None = None
    if earliest_used and latest_used:
        _, _, p_cpi = compute_cpi_period_return(
            cpi_list, start_date=earliest_used, end_date=latest_used
        )
        if p_cpi is not None:
            p_real = compute_real_return_pct(tot_net_ret, p_cpi)

    return PortfolioSimulationReport(
        as_of=latest_used or as_of,
        total_cost_try=round(tot_cost, 2),
        total_gross_value_try=round(tot_gross, 2),
        total_estimated_tax_try=round(tot_tax, 2),
        total_net_value_try=round(tot_net, 2),
        total_net_gain_try=round(tot_gain, 2),
        total_net_return_pct=round(tot_net_ret, 2),
        portfolio_cpi_pct=round(p_cpi, 2) if p_cpi is not None else None,
        portfolio_real_return_pct=round(p_real, 2) if p_real is not None else None,
        total_breakeven_move_pct=round(tot_be, 2),
        lots=weighted_lots,
        warnings=tuple(warnings),
    )
