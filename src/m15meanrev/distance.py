"""Short only when yesterday's rate gap can pay the cost, and this bar is excessive.

Frozen before the later-sample score:
- previous aligned session's (close - rate fair value) >= 12 pips
- that fair value is fit without the session being valued
- closed M15 return z, N=32, >= 1.80 confirms the bar; it does not set direction
- a negative gap does not open a long
- exit at 30% of the way from yesterday's close toward fair value, else 60 minutes,
  else a loss of 1.2 * ATR20, else the pre-event flatten
- signal on the closed bar, fill on the next open
- round trip is a 1.2 pip spread plus 0.2 pip slippage each side
The 2023-01-01 later sample is the only score that can accept the book.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

import numpy as np

from m15meanrev.backtest import (
    _entry_windows,
    _flatten_before_event,
    _open_time,
    entry_fill,
    exit_fill,
)
from m15meanrev.load import BarSeries
from m15meanrev.residual import GapSeries
from m15meanrev.signals import (
    align_previous_trading_day,
    blacklist_mask,
    rolling_atr,
    rolling_return_z,
    session_mask,
)

PIP = 0.0001
LATER_SAMPLE_FROM = date(2023, 1, 1)


@dataclass(frozen=True)
class DistanceParams:
    z_entry: float = 1.80
    n_short: int = 32
    min_gap_pips: float = 12.0
    convergence_fraction: float = 0.30
    t_max_minutes: int = 60
    atr_period: int = 20
    atr_mult: float = 1.2
    spread_pips: float = 1.2
    slippage_pips: float = 0.2
    pip: float = PIP
    session_start_minute: int = 7 * 60
    session_end_minute: int = 15 * 60
    bar_minutes: int = 15

    def __post_init__(self) -> None:
        if self.z_entry < 1.80:
            raise ValueError("Z_entry must be at least 1.80")
        if self.n_short < 2 or self.min_gap_pips <= 0:
            raise ValueError("window and minimum gap must be usable")
        if not 0 < self.convergence_fraction < 1:
            raise ValueError("convergence fraction must be between 0 and 1")
        if self.t_max_minutes <= 0 or self.atr_period < 1 or self.atr_mult <= 0:
            raise ValueError("hold and ATR stop must be positive")
        if self.spread_pips < 0 or self.slippage_pips < 0 or self.pip <= 0:
            raise ValueError("costs must be non-negative and pip must be positive")
        if self.bar_minutes <= 0:
            raise ValueError("bar_minutes must be positive")
        if not (0 <= self.session_start_minute < self.session_end_minute <= 24 * 60):
            raise ValueError("session must be a non-empty UTC minute range")


@dataclass(frozen=True)
class DistanceTrade:
    entry_time: datetime
    exit_time: datetime
    signal_time: datetime
    direction: str
    entry_price: float
    exit_price: float
    hold_minutes: int
    pnl_pips: float
    exit_reason: str
    entry_return_z: float
    gap_pips: float
    target_price: float


@dataclass
class _Position:
    signal_index: int
    fill_index: int
    entry_time: datetime
    entry_price: float
    return_z: float
    gap_pips: float
    target_price: float
    exit_fill_index: int | None = None
    exit_reason: str | None = None


@dataclass
class _Armed:
    signal_index: int
    fill_index: int
    return_z: float
    gap_pips: float
    target_price: float


def run_distance_book(
    bars: BarSeries,
    gaps: GapSeries,
    params: DistanceParams | None = None,
    events: tuple[datetime, ...] = (),
) -> list[DistanceTrade]:
    """Replay the frozen book. Today's gap is invisible to today's bars."""
    chosen = params or DistanceParams()
    times = [stamp.astimezone(UTC) for stamp in bars.time]
    opens = np.asarray(bars.open, dtype=np.float64)
    highs = np.asarray(bars.high, dtype=np.float64)
    lows = np.asarray(bars.low, dtype=np.float64)
    closes = np.asarray(bars.close, dtype=np.float64)
    z_return = rolling_return_z(closes, chosen.n_short)
    atr = rolling_atr(highs, lows, closes, chosen.atr_period)
    gap_pips = align_previous_trading_day([stamp.date() for stamp in times], gaps.day, gaps.gap_pips)
    previous_close = align_previous_trading_day([stamp.date() for stamp in times], gaps.day, gaps.close)
    previous_fair = align_previous_trading_day([stamp.date() for stamp in times], gaps.day, gaps.fair)
    tradable = session_mask(times, chosen.session_start_minute, chosen.session_end_minute)
    windows = _entry_windows((), events)
    blocked = blacklist_mask(times, windows)
    open_times = [_open_time(stamp, chosen.bar_minutes) for stamp in times]
    fill_blocked = blacklist_mask(open_times, windows)
    event_times = tuple(sorted(stamp.astimezone(UTC) for stamp in events))
    spread = chosen.spread_pips * chosen.pip
    slippage = chosen.slippage_pips * chosen.pip
    trades: list[DistanceTrade] = []
    position: _Position | None = None
    armed: _Armed | None = None
    count = len(times)
    for index in range(count):
        if position is not None and position.exit_fill_index == index:
            trades.append(_trade(times, opens, closes, position, index, spread, slippage, chosen, at_open=True))
            position = None
            continue
        if armed is not None:
            if armed.fill_index == index and position is None and not bool(fill_blocked[index]):
                position = _Position(
                    armed.signal_index,
                    index,
                    open_times[index],
                    entry_fill("SHORT", float(opens[index]), spread, slippage, "bid"),
                    armed.return_z,
                    armed.gap_pips,
                    armed.target_price,
                )
            armed = None
        if position is not None and position.exit_fill_index is None and index >= position.fill_index:
            next_open = open_times[index + 1] if index + 1 < count else None
            reasons = _exit_reasons(
                position,
                float(closes[index]),
                float(atr[index]),
                times[index],
                next_open,
                event_times,
                chosen,
            )
            if reasons:
                if index + 1 < count:
                    position.exit_fill_index = index + 1
                    position.exit_reason = "+".join(reasons)
                else:
                    trades.append(
                        _trade(
                            times,
                            opens,
                            closes,
                            position,
                            index,
                            spread,
                            slippage,
                            chosen,
                            at_open=False,
                            reason="+".join(reasons),
                        )
                    )
                    position = None
                continue
            if index == count - 1:
                trades.append(
                    _trade(
                        times,
                        opens,
                        closes,
                        position,
                        index,
                        spread,
                        slippage,
                        chosen,
                        at_open=False,
                        reason="END_OF_SAMPLE",
                    )
                )
                position = None
                continue
        if position is not None or index + 1 >= count:
            continue
        if not bool(tradable[index]) or bool(blocked[index]) or bool(fill_blocked[index + 1]):
            continue
        z_value = float(z_return[index])
        gap = float(gap_pips[index])
        yesterday_close = float(previous_close[index])
        fair = float(previous_fair[index])
        if not (np.isfinite(z_value) and np.isfinite(gap) and np.isfinite(yesterday_close) and np.isfinite(fair)):
            continue
        if gap < chosen.min_gap_pips or z_value < chosen.z_entry:
            continue
        target = _target(yesterday_close, fair, chosen.convergence_fraction)
        if float(closes[index]) <= target:
            continue
        armed = _Armed(index, index + 1, z_value, gap, target)
    return trades


def later_trades(trades: list[DistanceTrade], start: date = LATER_SAMPLE_FROM) -> list[DistanceTrade]:
    """Entries whose signal falls on or after the frozen later-sample date."""
    return [trade for trade in trades if trade.signal_time.date() >= start]


def _target(yesterday_close: float, fair: float, fraction: float) -> float:
    """Price that has closed `fraction` of yesterday's gap toward fair value."""
    return fair + (1.0 - fraction) * (yesterday_close - fair)


def _exit_reasons(
    position: _Position,
    close: float,
    atr: float,
    close_time: datetime,
    next_open: datetime | None,
    events: tuple[datetime, ...],
    params: DistanceParams,
) -> list[str]:
    reasons: list[str] = []
    if close <= position.target_price:
        reasons.append("GAP")
    if close_time - position.entry_time >= timedelta(minutes=params.t_max_minutes):
        reasons.append("TIME")
    if np.isfinite(atr) and close - position.entry_price >= params.atr_mult * atr:
        reasons.append("STOP")
    if next_open is not None and _flatten_before_event(position.entry_time, next_open, events):
        reasons.append("EVENT")
    return reasons


def _trade(
    times: list[datetime],
    opens: np.ndarray,
    closes: np.ndarray,
    position: _Position,
    index: int,
    spread: float,
    slippage: float,
    params: DistanceParams,
    *,
    at_open: bool,
    reason: str | None = None,
) -> DistanceTrade:
    raw = float(opens[index] if at_open else closes[index])
    exit_price = exit_fill("SHORT", raw, spread, slippage, "bid")
    exit_time = _open_time(times[index], params.bar_minutes) if at_open else times[index]
    return DistanceTrade(
        entry_time=position.entry_time,
        exit_time=exit_time,
        signal_time=times[position.signal_index],
        direction="SHORT",
        entry_price=position.entry_price,
        exit_price=exit_price,
        hold_minutes=int(round((exit_time - position.entry_time).total_seconds() / 60.0)),
        pnl_pips=(position.entry_price - exit_price) / params.pip,
        exit_reason=reason or position.exit_reason or "END_OF_SAMPLE",
        entry_return_z=position.return_z,
        gap_pips=position.gap_pips,
        target_price=position.target_price,
    )
