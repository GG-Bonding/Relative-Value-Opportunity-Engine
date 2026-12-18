"""The five-session book uses yesterday's residual z and cannot see today's gap."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import numpy as np
import pytest

from m15meanrev.horizon import HorizonParams, run_horizon_book, run_open_book
from m15meanrev.load import BarSeries
from m15meanrev.residual import GapSeries, residual_z


def test_residual_z_ignores_later_gaps() -> None:
    gaps = np.array([1.0, 2.0, 1.5, 2.5, 1.2, 8.0, 1.0], dtype=np.float64)
    base = residual_z(gaps, min_history=4, lookback=4)
    changed = gaps.copy()
    changed[-1] = 50.0
    later = residual_z(changed, min_history=4, lookback=4)
    np.testing.assert_allclose(base[:-1], later[:-1], equal_nan=True)
    assert later[-1] != pytest.approx(base[-1])
    assert np.isnan(base[:4]).all()


def test_extended_gap_holds_until_the_fifth_later_session() -> None:
    gaps = _gaps()
    bars = _bars()
    trades = run_horizon_book(bars, gaps, _params())
    assert len(trades) == 1
    trade = trades[0]
    assert trade.direction == "SHORT"
    assert trade.gap_pips == pytest.approx(30.0)
    assert trade.residual_z >= 1.5
    assert trade.entry_return_z >= 1.80
    assert trade.exit_reason == "HORIZON"
    assert trade.exit_time == datetime(2020, 6, 14, 23, 45, tzinfo=UTC)
    assert trade.pnl_pips == pytest.approx((trade.entry_price - trade.exit_price) / 0.0001)


def test_a_mild_or_negative_gap_does_not_open_a_long() -> None:
    mild = _gaps()
    mild_pips = mild.gap_pips.copy()
    mild_pips[5] = 3.0
    mild = GapSeries(mild.day, mild.close, mild.fair, mild_pips, mild.r2)
    assert run_horizon_book(_bars(), mild, _params()) == []
    cheap = _gaps()
    cheap_pips = -np.abs(cheap.gap_pips)
    cheap = GapSeries(cheap.day, cheap.close, cheap.fair, cheap_pips, cheap.r2)
    down = _bars(jump=-0.004)
    assert run_horizon_book(down, cheap, _params()) == []


def test_open_book_uses_the_gap_day_confirmation_and_the_next_session_open() -> None:
    gaps = _gaps()
    bars = _span(datetime(2020, 6, 8, 10, 0, tzinfo=UTC), datetime(2020, 6, 15, 12, 0, tzinfo=UTC))
    # The excessive bar is on the gap day. The entry day is flat.
    bars.close[9] = 0.854
    bars.open[10] = 0.854
    trades = run_open_book(bars, gaps, _params())
    assert len(trades) == 1
    trade = trades[0]
    assert trade.direction == "SHORT"
    assert trade.gap_pips == pytest.approx(30.0)
    assert trade.signal_time.date().isoformat() == "2020-06-08"
    assert trade.entry_time == datetime(2020, 6, 9, 6, 45, tzinfo=UTC)
    assert trade.exit_reason == "HORIZON"
    assert trade.entry_return_z >= 1.80
    flat = _span(datetime(2020, 6, 8, 10, 0, tzinfo=UTC), datetime(2020, 6, 15, 12, 0, tzinfo=UTC))
    assert run_open_book(flat, gaps, _params()) == []


def test_narrower_rate_spread_invalidates_the_short_only_after_it_is_published() -> None:
    gaps = _gaps()
    bars = _span(datetime(2020, 6, 8, 10, 0, tzinfo=UTC), datetime(2020, 6, 15, 12, 0, tzinfo=UTC))
    bars.close[9] = 0.854
    bars.open[10] = 0.854
    rates = {day: 1.0 for day in gaps.day}
    rates[date(2020, 6, 9)] = 0.6
    trades = run_open_book(bars, gaps, _params(), rates=rates)
    assert len(trades) == 1
    assert "RATE" in trades[0].exit_reason
    assert trades[0].entry_time == datetime(2020, 6, 9, 6, 45, tzinfo=UTC)
    assert trades[0].exit_time >= datetime(2020, 6, 9, 17, 0, tzinfo=UTC)


def test_thirty_percent_of_the_gap_takes_profit() -> None:
    gaps = _gaps()
    bars = _span(datetime(2020, 6, 8, 10, 0, tzinfo=UTC), datetime(2020, 6, 15, 12, 0, tzinfo=UTC))
    bars.close[9] = 0.854
    bars.open[10] = 0.854
    entry_at = datetime(2020, 6, 9, 7, 0, tzinfo=UTC)
    for index, stamp in enumerate(bars.time):
        if stamp > entry_at:
            bars.close[index] = 0.848
            bars.open[index] = 0.848
    trades = run_open_book(bars, gaps, _params())
    assert len(trades) == 1
    assert trades[0].exit_reason == "GAP"
    assert trades[0].exit_time < datetime(2020, 6, 10, tzinfo=UTC)


def test_open_book_stop_exits_before_the_horizon() -> None:
    gaps = _gaps()
    bars = _span(datetime(2020, 6, 8, 10, 0, tzinfo=UTC), datetime(2020, 6, 15, 12, 0, tzinfo=UTC))
    bars.close[9] = 0.854
    bars.open[10] = 0.854
    # The session after entry trades 50 pips higher and stays there.
    entry_at = datetime(2020, 6, 9, 7, 0, tzinfo=UTC)
    for index, stamp in enumerate(bars.time):
        if stamp > entry_at:
            bars.close[index] = 0.90
            bars.open[index] = 0.90
    trades = run_open_book(bars, gaps, _params())
    assert len(trades) == 1
    assert "STOP" in trades[0].exit_reason
    assert trades[0].exit_time < datetime(2020, 6, 15, tzinfo=UTC)


def test_stop_exits_before_the_horizon() -> None:
    bars = _bars(jump=0.004, after=0.86)
    trades = run_horizon_book(bars, _gaps(), _params())
    assert len(trades) == 1
    assert trades[0].exit_reason == "STOP"
    assert trades[0].exit_time < datetime(2020, 6, 15, tzinfo=UTC)


def _params() -> HorizonParams:
    return HorizonParams(n_short=8, residual_min_history=4, residual_lookback=8)


def _gaps() -> GapSeries:
    days = _weekdays(date(2020, 6, 1), 12)
    # Index 5 is the gap the next session can see. History before it varies, then jumps.
    pips = np.array([1.0, 2.0, 1.5, 2.5, 1.2, 30.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0])
    close = np.full(12, 0.85)
    fair = close - pips * 0.0001
    return GapSeries(days, close, fair, pips, np.ones(12))


def _weekdays(start: date, count: int) -> list[date]:
    days: list[date] = []
    cursor = start
    while len(days) < count:
        if cursor.weekday() < 5:
            days.append(cursor)
        cursor += timedelta(days=1)
    return days


def _span(start: datetime, end: datetime) -> BarSeries:
    times: list[datetime] = []
    cursor = start
    while cursor <= end:
        times.append(cursor)
        cursor += timedelta(minutes=15)
    close = np.full(len(times), 0.85)
    opened = np.concatenate([close[:1], close[:-1]])
    return BarSeries(
        time=times,
        open=opened,
        high=np.maximum(opened, close),
        low=np.minimum(opened, close),
        close=close,
    )


def _bars(jump: float = 0.004, after: float | None = None) -> BarSeries:
    # Tuesday 9 June 2020 is the session after the extended gap. Horizon date is 15 June.
    start = datetime(2020, 6, 9, 10, 0, tzinfo=UTC)
    end = datetime(2020, 6, 15, 8, 0, tzinfo=UTC)
    times: list[datetime] = []
    cursor = start
    while cursor <= end:
        times.append(cursor)
        cursor += timedelta(minutes=15)
    closes = [0.85] * len(times)
    closes[9] = 0.85 + jump
    if after is not None:
        for index in range(10, len(closes)):
            closes[index] = after
    close = np.array(closes, dtype=np.float64)
    opened = np.concatenate([close[:1], close[:-1]])
    return BarSeries(
        time=times,
        open=opened,
        high=np.maximum(opened, close),
        low=np.minimum(opened, close),
        close=close,
    )
