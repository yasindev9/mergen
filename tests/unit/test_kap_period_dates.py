"""Unit tests for KAP PDR monthly (`AB`) and weekly (`HB`) period resolution."""

from __future__ import annotations

from mergen.adapters.tr.kap.adapter import _period_end_date


def test_kap_period_end_date_handles_monthly_and_iso_weekly() -> None:
    # Monthly (`AB`) reports resolve to month-end.
    assert _period_end_date(2026, 7, "AB") == "2026-07-31"
    assert _period_end_date(2026, 2, "AB") == "2026-02-28"

    # Weekly (`HB`) reports use ISO week numbers (even when donem <= 12 or > 12!).
    assert _period_end_date(2026, 35, "HB") == "2026-08-28"
    assert _period_end_date(2026, 34, "HB") == "2026-08-21"
    assert _period_end_date(2026, 4, "HB") == "2026-01-23"  # NOT April 30!

    # Unknown / out-of-range period codes return None safely instead of crashing.
    assert _period_end_date(2026, 35, "AB") is None
    assert _period_end_date(2026, 99, "HB") is None
