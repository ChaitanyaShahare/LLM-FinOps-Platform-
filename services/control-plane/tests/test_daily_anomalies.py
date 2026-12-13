"""Daily spend anomaly alerts (Blueprint Table 38)."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

from app.governance.alerts_and_focus import evaluate_daily_anomalies

START = date(2026, 11, 1)


def series(values: list[str]) -> list[tuple[date, Decimal]]:
    return [(START + timedelta(days=i), Decimal(v)) for i, v in enumerate(values)]


def test_spike_above_baseline_and_dollar_floor_alerts_once() -> None:
    data = series(["10"] * 14 + ["45", "11"])
    (alert,) = evaluate_daily_anomalies("application:ops-agent", "owner", data)
    assert alert.alert_type == "daily_anomaly" and alert.dollar_impact == Decimal("35")
    assert "2026-11-15" in alert.message and "350% above" in alert.message


def test_small_or_relative_only_moves_are_noise() -> None:
    assert evaluate_daily_anomalies("s", "o", series(["10"] * 14 + ["30"])) == []  # +$20 < $25 floor
    assert evaluate_daily_anomalies("s", "o", series(["100"] * 14 + ["126"])) == []  # +26% < 30%
    assert evaluate_daily_anomalies("s", "o", series(["0"] * 14 + ["90"])) == []  # no baseline yet
    assert evaluate_daily_anomalies("s", "o", series(["10"] * 5 + ["90"])) == []  # too little history
