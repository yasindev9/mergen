"""Date window resolution (`1m`, `3m`, `6m`, `1y`, `ytd`, explicit range, `as_of`)."""

from __future__ import annotations

import calendar
from dataclasses import dataclass
from datetime import date

from mergen.domain.errors import ConfigError

_MONTH_WINDOWS: dict[str, int] = {
    "1m": 1,
    "3m": 3,
    "6m": 6,
    "1y": 12,
}


@dataclass(frozen=True)
class DateWindow:
    """Resolved inclusive [start, end] analysis window and optional `as_of` cutoff."""

    start: date
    end: date
    label: str
    as_of: date

    @property
    def start_iso(self) -> str:
        return self.start.isoformat()

    @property
    def end_iso(self) -> str:
        return self.end.isoformat()

    @property
    def as_of_iso(self) -> str:
        return self.as_of.isoformat()


def _subtract_months(anchor: date, months: int) -> date:
    total = anchor.year * 12 + (anchor.month - 1) - months
    year, zero_month = divmod(total, 12)
    month = zero_month + 1
    last_day = calendar.monthrange(year, month)[1]
    return date(year, month, min(anchor.day, last_day))


def resolve_window(
    *,
    earliest_date: date,
    latest_date: date,
    window: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    as_of: str | None = None,
) -> DateWindow:
    """Resolve CLI window shortcut or explicit dates without mutating any state."""
    if window and (date_from or date_to):
        raise ConfigError("`window` kısayolu (ör. 6m) `--from`/`--to` ile birlikte kullanılamaz.")

    resolved_as_of = date.fromisoformat(as_of) if as_of else latest_date
    anchor_end = min(latest_date, resolved_as_of)

    if date_from or date_to:
        start = date.fromisoformat(date_from) if date_from else earliest_date
        end = date.fromisoformat(date_to) if date_to else anchor_end
        if start > end:
            raise ConfigError(f"Başlangıç tarihi ({start}) bitiş tarihinden ({end}) büyük olamaz.")
        return DateWindow(start=start, end=end, label="custom", as_of=resolved_as_of)

    if not window:
        return DateWindow(
            start=min(earliest_date, anchor_end),
            end=anchor_end,
            label="all",
            as_of=resolved_as_of,
        )

    key = window.strip().lower()
    if key == "ytd":
        start = max(earliest_date, date(anchor_end.year, 1, 1))
        return DateWindow(start=start, end=anchor_end, label="ytd", as_of=resolved_as_of)

    if key in _MONTH_WINDOWS:
        months = _MONTH_WINDOWS[key]
        raw_start = _subtract_months(anchor_end, months)
        start = max(earliest_date, raw_start)
        return DateWindow(start=start, end=anchor_end, label=key, as_of=resolved_as_of)

    valid = ", ".join((*_MONTH_WINDOWS.keys(), "ytd"))
    raise ConfigError(f"Geçersiz dönem kısayolu: {window!r} (örnek: {valid})")
