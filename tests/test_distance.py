"""Yesterday's rate gap is the only distance. Today's close cannot open or block it."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import numpy as np
import pytest

from m15meanrev.distance import DistanceParams, run_distance_book
from m15meanrev.load import BarSeries, DailySeries
from m15meanrev.residual import walk_forward_gaps


def test_a_future_close_does_not_change_an_earlier_gap() -> None:
    daily = _daily()
    uk, de = _curves(daily.day)
    base = walk_forward_gaps(daily, uk, de, window=8, min_observations=4, change_lag=2)
    bumped = DailySeries(day=list(daily.day), close=daily.close.copy())
    bumped.close[-1] = float(bumped.close[-1]) + 0.05
    later = walk_forward_gaps(bumped, uk, de, window=8, min_observations=4, change_lag=2)
    assert later.day == base.day
    np.testing.assert_allclose(later.gap_pips[:-1], base.gap_pips[:-1])
    assert later.gap_pips[-1] != pytest.approx(base.gap_pips[-1])
    np.testing.assert_allclose(later.fair[:-1], base.fair[:-1])


def test_the_valued_session_is_not_inside_its_own_fit() -> None:
    daily = _daily()
    uk, de = _curves(daily.day)
    base = walk_forward_gaps(daily, uk, de, window=8, min_observations=4, change_lag=2)
    trained = DailySeries(day=list(daily.day), close=daily.close.copy())
    trained.close[4] = float(trained.close[4]) * 1.2
    shifted = walk_forward_gaps(trained, uk, de, window=8, min_observations=4, change_lag=2)
    assert base.day[0] > daily.day[4]
    assert shifted.fair[-1] != pytest.approx(base.fair[-1])


def test_today_gap_is_hidden_and_a_small_or_negative_gap_does_not_trade() -> None:
    bars = _shock(0.8500, 0.004)
    own_day = _gap(date(2020, 6, 2), close=0.8600, fair=0.8500)
    assert run_distance_book(bars, own_day, _params()) == []
    small = _gap(date(2020, 6, 1), close=0.8505, fair=0.8500)
    assert run_distance_book(bars, small, _params()) == []
    cheap = _gap(date(2020, 6, 1), close=0.8400, fair=0.8500)
    assert run_distance_book(bars, cheap, _params()) == []


def test_a_rich_gap_shorts_the_excessive_bar_and_exits_toward_fair_value() -> None:
    bars = _shock(0.8500, 0.004)
    gaps = _gap(date(2020, 6, 1), close=0.8520, fair=0.8500)
    trades = run_distance_book(bars, gaps, _params())
    assert len(trades) == 1
    trade = trades[0]
    assert trade.direction == "SHORT"
    assert trade.gap_pips == pytest.approx(20.0)
    assert trade.entry_return_z >= 1.80
    assert trade.signal_time == datetime(2020, 6, 2, 12, 15, tzinfo=UTC)
    assert trade.entry_time == trade.signal_time
    assert trade.entry_price == pytest.approx(float(bars.open[10]) - 0.2 * 0.0001)
    assert "GAP" in trade.exit_reason
    assert trade.pnl_pips == pytest.approx((trade.entry_price - trade.exit_price) / 0.0001)
    from m15meanrev.residual import GapSeries

    hidden = GapSeries(
        day=[date(2020, 6, 1), date(2020, 6, 2)],
        close=np.array([0.8520, 0.9000]),
        fair=np.array([0.8500, 0.8000]),
        gap_pips=np.array([20.0, 1000.0]),
        r2=np.array([1.0, 1.0]),
    )
    again = run_distance_book(bars, hidden, _params())
    assert len(again) == 1
    assert again[0].gap_pips == pytest.approx(trade.gap_pips)
    assert again[0].signal_time == trade.signal_time
    assert again[0].pnl_pips == pytest.approx(trade.pnl_pips)
    assert again[0].exit_reason == trade.exit_reason


def test_half_a_sigma_is_rejected() -> None:
    with pytest.raises(ValueError, match="1.80"):
        DistanceParams(z_entry=0.5)


def _params() -> DistanceParams:
    return DistanceParams(n_short=8, atr_period=5)


def _gap(day: date, close: float, fair: float):
    from m15meanrev.residual import GapSeries

    return GapSeries(
        day=[day],
        close=np.array([close]),
        fair=np.array([fair]),
        gap_pips=np.array([(close - fair) / 0.0001]),
        r2=np.array([1.0]),
    )


def _daily() -> DailySeries:
    start = date(2020, 1, 1)
    days = [start + timedelta(days=offset) for offset in range(12)]
    closes = np.array([0.85 + 0.0005 * offset for offset in range(12)])
    return DailySeries(day=days, close=closes)


def _curves(days: list[date]) -> tuple[dict[date, float], dict[date, float]]:
    uk = {day: 1.0 + 0.01 * index for index, day in enumerate(days)}
    de = {day: 0.5 for day in days}
    return uk, de


def _shock(level: float, jump: float) -> BarSeries:
    closes = [level] * 9 + [level + jump, level + jump * 0.2, level - jump]
    start = datetime(2020, 6, 2, 10, 0, tzinfo=UTC)
    times = [start + timedelta(minutes=15 * index) for index in range(len(closes))]
    close = np.array(closes, dtype=np.float64)
    opened = np.concatenate([close[:1], close[:-1]])
    return BarSeries(
        time=times,
        open=opened,
        high=np.maximum(opened, close) + 1e-5,
        low=np.minimum(opened, close) - 1e-5,
        close=close,
    )
