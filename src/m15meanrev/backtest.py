"""One short position. The signal is a closed M15 bar; the fill is the next open.

Daily price z only filters whether a short is allowed. It is never a long signal.
The bar that fills an exit cannot open another trade.
"""

from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal

import numpy as np

from m15meanrev.load import BarSeries, DailySeries, daily_from_m15
from m15meanrev.signals import (
    align_previous_trading_day,
    blacklist_mask,
    daily_price_z,
    rolling_atr,
    rolling_return_z,
    session_mask,
)

ShortFilter = Literal["loose", "strict", "off"]
PriceSide = Literal["bid", "mid"]
PIP = 0.0001
_EVENT_PAD = timedelta(minutes=30)


@dataclass(frozen=True)
class StrategyParams:
    """The book is fixed to the short-only EURGBP specification.

    `z_entry` stays at or above 1.80. A 0.50 return-z gate is rejected.
    `allow_long` defaults to false. Turning it on still requires a return z
    at or below `-z_entry`. A negative daily price z does not open a long.
    """

    z_entry: float = 1.80
    z_exit: float = 0.4
    n_short: int = 32
    t_max_minutes: int = 60
    price_z_window: int = 60
    atr_period: int = 20
    atr_mult: float = 1.2
    spread_pips: float = 1.2
    slippage_pips: float = 0.2
    pip: float = PIP
    short_filter: ShortFilter = "loose"
    allow_long: bool = False
    session_start_minute: int = 7 * 60
    session_end_minute: int = 15 * 60
    price_side: PriceSide = "bid"
    bar_minutes: int = 15

    def __post_init__(self) -> None:
        if self.z_entry < 1.80:
            raise ValueError("Z_entry must be at least 1.80; 0.50 is not an entry threshold")
        if not self.z_exit < self.z_entry:
            raise ValueError("z_exit must be below Z_entry")
        if self.n_short < 2:
            raise ValueError("N_short must be at least 2")
        if self.t_max_minutes <= 0:
            raise ValueError("T_max must be positive")
        if self.price_z_window < 2:
            raise ValueError("price z window must be at least 2")
        if self.atr_period < 1 or self.atr_mult <= 0:
            raise ValueError("ATR period and multiple must be positive")
        if self.spread_pips < 0 or self.slippage_pips < 0 or self.pip <= 0:
            raise ValueError("spread and slippage must be non-negative and pip must be positive")
        if self.short_filter not in {"loose", "strict", "off"}:
            raise ValueError("short_filter must be loose, strict, or off")
        if self.allow_long is not True and self.allow_long is not False:
            raise ValueError("allow_long must be a boolean")
        if self.price_side not in {"bid", "mid"}:
            raise ValueError("price_side must be bid or mid")
        if self.bar_minutes <= 0:
            raise ValueError("bar_minutes must be positive")
        if not (0 <= self.session_start_minute < self.session_end_minute <= 24 * 60):
            raise ValueError("session must be a non-empty UTC minute range inside a day")


@dataclass(frozen=True)
class Trade:
    entry_time: datetime
    exit_time: datetime
    direction: str
    entry_price: float
    exit_price: float
    hold_minutes: int
    pnl_pips: float
    exit_reason: str
    entry_return_z: float
    entry_price_z60: float | None
    signal_time: datetime


@dataclass
class _Position:
    direction: str
    signal_index: int
    fill_index: int
    entry_time: datetime
    entry_price: float
    return_z: float
    price_z: float | None
    exit_fill_index: int | None = None
    exit_reason: str | None = None


@dataclass
class _Armed:
    direction: str
    signal_index: int
    fill_index: int
    return_z: float
    price_z: float | None


def run_backtest(
    bars: BarSeries,
    daily: DailySeries | None = None,
    params: StrategyParams | None = None,
    blacklist: tuple[tuple[datetime, datetime], ...] = (),
    return_z: np.ndarray | None = None,
    events: tuple[datetime, ...] = (),
) -> list[Trade]:
    """Replay the book. A missing daily series is the last M15 close of each UTC date.

    `blacklist` blocks new entries on a half-open window. `events` blocks entries
    for 30 minutes on either side and flattens a position once the next open
    would no longer be before that pre-event window. Neither one reads a future price.
    """
    chosen = params or StrategyParams()
    clock = daily if daily is not None else daily_from_m15(bars)
    times = [stamp.astimezone(UTC) for stamp in bars.time]
    opens = np.asarray(bars.open, dtype=np.float64)
    highs = np.asarray(bars.high, dtype=np.float64)
    lows = np.asarray(bars.low, dtype=np.float64)
    closes = np.asarray(bars.close, dtype=np.float64)
    z_return = rolling_return_z(closes, chosen.n_short) if return_z is None else np.asarray(return_z, dtype=np.float64)
    if len(z_return) != len(times):
        raise ValueError("return z length does not match the bars")
    atr = rolling_atr(highs, lows, closes, chosen.atr_period)
    z_daily = daily_price_z(np.asarray(clock.close, dtype=np.float64), chosen.price_z_window)
    z_filter = align_previous_trading_day([stamp.date() for stamp in times], clock.day, z_daily)
    tradable = session_mask(times, chosen.session_start_minute, chosen.session_end_minute)
    windows = _entry_windows(blacklist, events)
    blocked = blacklist_mask(times, windows)
    open_times = [_open_time(stamp, chosen.bar_minutes) for stamp in times]
    fill_blocked = blacklist_mask(open_times, windows)
    event_times = tuple(sorted(stamp.astimezone(UTC) for stamp in events))
    spread = chosen.spread_pips * chosen.pip
    slippage = chosen.slippage_pips * chosen.pip
    trades: list[Trade] = []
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
                    armed.direction,
                    armed.signal_index,
                    index,
                    open_times[index],
                    entry_fill(armed.direction, float(opens[index]), spread, slippage, chosen.price_side),
                    armed.return_z,
                    armed.price_z,
                )
            armed = None
        if position is not None and position.exit_fill_index is None and index >= position.fill_index:
            next_open = open_times[index + 1] if index + 1 < count else None
            reasons = _exit_reasons(
                position,
                float(closes[index]),
                float(z_return[index]),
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
        if not np.isfinite(z_value):
            continue
        price_z = float(z_filter[index])
        known_z = price_z if np.isfinite(price_z) else None
        if z_value >= chosen.z_entry and _allow_short(known_z, chosen.short_filter):
            armed = _Armed("SHORT", index, index + 1, z_value, known_z)
        elif chosen.allow_long and z_value <= -chosen.z_entry:
            armed = _Armed("LONG", index, index + 1, z_value, known_z)
    return trades


def _allow_short(price_z: float | None, mode: ShortFilter) -> bool:
    """Loose: previous-day price z must be known and below 0. Strict: below -1.

    Missing z does not become zero. Off skips the location filter and still does not
    turn a negative price z into a long.
    """
    if mode == "off":
        return True
    if price_z is None:
        return False
    if mode == "strict":
        return price_z < -1.0
    return price_z < 0.0


def _exit_reasons(
    position: _Position,
    close: float,
    z_value: float,
    atr: float,
    close_time: datetime,
    next_open: datetime | None,
    events: tuple[datetime, ...],
    params: StrategyParams,
) -> list[str]:
    reasons: list[str] = []
    if position.direction == "SHORT" and np.isfinite(z_value) and z_value <= params.z_exit:
        reasons.append("Z_EXIT")
    elif position.direction == "LONG" and np.isfinite(z_value) and z_value >= -params.z_exit:
        reasons.append("Z_EXIT")
    if close_time - position.entry_time >= timedelta(minutes=params.t_max_minutes):
        reasons.append("TIME")
    if np.isfinite(atr):
        adverse = close - position.entry_price if position.direction == "SHORT" else position.entry_price - close
        if adverse >= params.atr_mult * atr:
            reasons.append("STOP")
    if next_open is not None and _flatten_before_event(position.entry_time, next_open, events):
        reasons.append("EVENT")
    return reasons


def _flatten_before_event(entry_time: datetime, next_open: datetime, events: tuple[datetime, ...]) -> bool:
    """True when the next open is no longer strictly before an event's pre-window.

    The event must still be after the entry. Prices inside the window are not read.
    """
    if not events:
        return False
    first_after_entry = bisect_right(events, entry_time)
    last_in_reach = bisect_right(events, next_open + _EVENT_PAD)
    return last_in_reach > first_after_entry


def _entry_windows(
    blacklist: tuple[tuple[datetime, datetime], ...],
    events: tuple[datetime, ...],
) -> tuple[tuple[datetime, datetime], ...]:
    windows = list(blacklist)
    for stamp in events:
        utc = stamp.astimezone(UTC)
        windows.append((utc - _EVENT_PAD, utc + _EVENT_PAD))
    return tuple(windows)


def _trade(
    times: list[datetime],
    opens: np.ndarray,
    closes: np.ndarray,
    position: _Position,
    index: int,
    spread: float,
    slippage: float,
    params: StrategyParams,
    *,
    at_open: bool,
    reason: str | None = None,
) -> Trade:
    exit_raw = float(opens[index] if at_open else closes[index])
    exit_price = exit_fill(position.direction, exit_raw, spread, slippage, params.price_side)
    exit_time = _open_time(times[index], params.bar_minutes) if at_open else times[index]
    if position.direction == "SHORT":
        pnl_pips = (position.entry_price - exit_price) / params.pip
    else:
        pnl_pips = (exit_price - position.entry_price) / params.pip
    return Trade(
        entry_time=position.entry_time,
        exit_time=exit_time,
        direction=position.direction,
        entry_price=position.entry_price,
        exit_price=exit_price,
        hold_minutes=_minutes(position.entry_time, exit_time),
        pnl_pips=pnl_pips,
        exit_reason=reason or position.exit_reason or "END_OF_SAMPLE",
        entry_return_z=position.return_z,
        entry_price_z60=position.price_z,
        signal_time=times[position.signal_index],
    )


def entry_fill(direction: str, price: float, spread: float, slippage: float, price_side: PriceSide) -> float:
    """Bid tape: sell the bid, buy the ask. Slippage is adverse on that side."""
    if price_side == "bid":
        if direction == "SHORT":
            return price - slippage
        return price + spread + slippage
    half = spread / 2.0
    if direction == "SHORT":
        return price - half - slippage
    return price + half + slippage


def exit_fill(direction: str, price: float, spread: float, slippage: float, price_side: PriceSide) -> float:
    if price_side == "bid":
        if direction == "SHORT":
            return price + spread + slippage
        return price - slippage
    half = spread / 2.0
    if direction == "SHORT":
        return price + half + slippage
    return price - half - slippage


def _open_time(close_time: datetime, bar_minutes: int) -> datetime:
    return close_time - timedelta(minutes=bar_minutes)


def _minutes(start: datetime, end: datetime) -> int:
    return int(round((end - start).total_seconds() / 60.0))
