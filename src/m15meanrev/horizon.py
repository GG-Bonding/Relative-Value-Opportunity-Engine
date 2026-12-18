"""Five-session short of an extended rate gap, confirmed by one excessive M15 bar.

Frozen from the pre-2023 design sample and from thresholds that already existed:
- previous aligned session's gap >= 12 pips
- that gap's z-score versus earlier gaps only is >= 1.5 (lookback 252, at least 60)
- closed M15 return z, N=32, >= 1.80 confirms the bar and does not set direction
- a negative gap or a negative return z does not open a long
- exit at the open of the fifth later aligned session, the engine's forward horizon of 5
- a 40 pip loss also exits, as does the pre-event flatten
- signal on the closed bar, fill on the next open
- 1.2 pip spread plus 0.2 pip slippage on each side
The 1-session fade on the design sample did not clear that cost. Five sessions is the
next horizon in the existing forward list. The 2023-01-01 sample is scored after this freeze.
"""

from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass
from datetime import UTC, date, datetime

import numpy as np

from m15meanrev.backtest import _entry_windows, _flatten_before_event, _open_time, entry_fill, exit_fill
from m15meanrev.load import BarSeries
from m15meanrev.residual import GapSeries, residual_z
from m15meanrev.signals import align_previous_trading_day, blacklist_mask, rolling_return_z, session_mask

PIP = 0.0001
LATER_SAMPLE_FROM = date(2023, 1, 1)


@dataclass(frozen=True)
class HorizonParams:
    z_entry: float = 1.80
    n_short: int = 32
    min_gap_pips: float = 12.0
    residual_z_entry: float = 1.5
    residual_min_history: int = 60
    residual_lookback: int = 252
    hold_sessions: int = 5
    stop_pips: float = 40.0
    spread_pips: float = 1.2
    slippage_pips: float = 0.2
    pip: float = PIP
    session_start_minute: int = 7 * 60
    session_end_minute: int = 15 * 60
    bar_minutes: int = 15

    def __post_init__(self) -> None:
        if self.z_entry < 1.80:
            raise ValueError("Z_entry must be at least 1.80")
        if self.n_short < 2 or self.min_gap_pips <= 0 or self.residual_z_entry <= 0:
            raise ValueError("confirmation and gap gates must be positive")
        if self.residual_min_history < 2 or self.residual_lookback < 2:
            raise ValueError("residual history must cover at least two gaps")
        if self.hold_sessions < 1 or self.stop_pips <= 0:
            raise ValueError("hold and stop must be positive")
        if self.spread_pips < 0 or self.slippage_pips < 0 or self.pip <= 0:
            raise ValueError("costs must be non-negative and pip must be positive")
        if self.bar_minutes <= 0:
            raise ValueError("bar_minutes must be positive")
        if not (0 <= self.session_start_minute < self.session_end_minute <= 24 * 60):
            raise ValueError("session must be a non-empty UTC minute range")


@dataclass(frozen=True)
class HorizonTrade:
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
    residual_z: float


@dataclass
class _Position:
    signal_index: int
    fill_index: int
    entry_time: datetime
    entry_price: float
    return_z: float
    gap_pips: float
    residual_z: float
    target_day: date
    target_price: float | None = None
    entry_rate: float | None = None
    exit_fill_index: int | None = None
    exit_reason: str | None = None


@dataclass
class _Armed:
    signal_index: int
    fill_index: int
    return_z: float
    gap_pips: float
    residual_z: float
    target_day: date


def run_horizon_book(
    bars: BarSeries,
    gaps: GapSeries,
    params: HorizonParams | None = None,
    events: tuple[datetime, ...] = (),
) -> list[HorizonTrade]:
    """Replay the frozen five-session book. Today's gap is invisible to today's bars."""
    chosen = params or HorizonParams()
    times = [stamp.astimezone(UTC) for stamp in bars.time]
    opens = np.asarray(bars.open, dtype=np.float64)
    closes = np.asarray(bars.close, dtype=np.float64)
    z_return = rolling_return_z(closes, chosen.n_short)
    z_gap = residual_z(gaps.gap_pips, min_history=chosen.residual_min_history, lookback=chosen.residual_lookback)
    bar_dates = [stamp.date() for stamp in times]
    gap_index = align_previous_trading_day(bar_dates, gaps.day, np.arange(len(gaps.day), dtype=np.float64))
    gap_pips = align_previous_trading_day(bar_dates, gaps.day, gaps.gap_pips)
    gap_z = align_previous_trading_day(bar_dates, gaps.day, z_gap)
    tradable = session_mask(times, chosen.session_start_minute, chosen.session_end_minute)
    windows = _entry_windows((), events)
    blocked = blacklist_mask(times, windows)
    open_times = [_open_time(stamp, chosen.bar_minutes) for stamp in times]
    fill_blocked = blacklist_mask(open_times, windows)
    event_times = tuple(sorted(stamp.astimezone(UTC) for stamp in events))
    spread = chosen.spread_pips * chosen.pip
    slippage = chosen.slippage_pips * chosen.pip
    trades: list[HorizonTrade] = []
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
                    armed.residual_z,
                    armed.target_day,
                )
            armed = None
        if (
            position is not None
            and position.exit_fill_index is None
            and bar_dates[index] >= position.target_day
        ):
            trades.append(
                _trade(times, opens, closes, position, index, spread, slippage, chosen, at_open=True, reason="HORIZON")
            )
            position = None
            continue
        if position is not None and position.exit_fill_index is None and index >= position.fill_index:
            reasons = _exit_reasons(
                position,
                float(closes[index]),
                bar_dates[index],
                open_times[index + 1] if index + 1 < count else None,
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
        score = float(gap_z[index])
        previous = float(gap_index[index])
        if not (np.isfinite(z_value) and np.isfinite(gap) and np.isfinite(score) and np.isfinite(previous)):
            continue
        if gap < chosen.min_gap_pips or score < chosen.residual_z_entry or z_value < chosen.z_entry:
            continue
        target_index = int(previous) + chosen.hold_sessions
        if target_index >= len(gaps.day):
            continue
        armed = _Armed(index, index + 1, z_value, gap, score, gaps.day[target_index])
    return trades


def run_open_book(
    bars: BarSeries,
    gaps: GapSeries,
    params: HorizonParams | None = None,
    events: tuple[datetime, ...] = (),
    rates: dict[date, float] | None = None,
    convergence_fraction: float = 0.30,
    rate_invalidation: float = 0.25,
) -> list[HorizonTrade]:
    """Enter at the next session open after the gap day itself printed an excessive bar.

    The 1.80 return z is known at that day's close. Take profit is 30% of the way from
    that close toward fair value. A short is also closed when UK2Y-DE2Y has narrowed by
    0.25 since entry, using only a curve already published by 18:00 London. The 40 pip
    stop and the five-session horizon stay.
    """
    chosen = params or HorizonParams()
    times = [stamp.astimezone(UTC) for stamp in bars.time]
    opens = np.asarray(bars.open, dtype=np.float64)
    closes = np.asarray(bars.close, dtype=np.float64)
    z_return = rolling_return_z(closes, chosen.n_short)
    z_gap = residual_z(gaps.gap_pips, min_history=chosen.residual_min_history, lookback=chosen.residual_lookback)
    bar_dates = [stamp.date() for stamp in times]
    gap_index = align_previous_trading_day(bar_dates, gaps.day, np.arange(len(gaps.day), dtype=np.float64))
    gap_pips = align_previous_trading_day(bar_dates, gaps.day, gaps.gap_pips)
    gap_z = align_previous_trading_day(bar_dates, gaps.day, z_gap)
    tradable = session_mask(times, chosen.session_start_minute, chosen.session_end_minute)
    windows = _entry_windows((), events)
    blocked = blacklist_mask(times, windows)
    open_times = [_open_time(stamp, chosen.bar_minutes) for stamp in times]
    event_times = tuple(sorted(stamp.astimezone(UTC) for stamp in events))
    gap_slot = {day: index for index, day in enumerate(gaps.day)}
    confirmed = np.zeros(len(gaps.day), dtype=bool)
    confirm_z = np.full(len(gaps.day), np.nan)
    confirm_at = np.full(len(gaps.day), -1, dtype=int)
    for index, day in enumerate(bar_dates):
        slot = gap_slot.get(day)
        if slot is None or not bool(tradable[index]):
            continue
        z_value = float(z_return[index])
        if np.isfinite(z_value) and z_value >= chosen.z_entry and not bool(confirmed[slot]):
            confirmed[slot] = True
            confirm_z[slot] = z_value
            confirm_at[slot] = index
    first_session: dict[date, int] = {}
    for index, day in enumerate(bar_dates):
        if day not in first_session and bool(tradable[index]):
            first_session[day] = index
    spread = chosen.spread_pips * chosen.pip
    slippage = chosen.slippage_pips * chosen.pip
    rate_clock, rate_levels = _published_rates(rates)
    trades: list[HorizonTrade] = []
    position: _Position | None = None
    count = len(times)
    for index in range(count):
        if position is not None and position.exit_fill_index == index:
            trades.append(_trade(times, opens, closes, position, index, spread, slippage, chosen, at_open=True))
            position = None
            continue
        if position is not None and bar_dates[index] >= position.target_day:
            trades.append(
                _trade(times, opens, closes, position, index, spread, slippage, chosen, at_open=True, reason="HORIZON")
            )
            position = None
            continue
        if position is not None and index >= position.fill_index:
            nxt = open_times[index + 1] if index + 1 < count else None
            reasons: list[str] = []
            if float(closes[index]) - position.entry_price >= chosen.stop_pips * chosen.pip:
                reasons.append("STOP")
            if position.target_price is not None and float(closes[index]) <= position.target_price:
                reasons.append("GAP")
            latest = _latest_rate(times[index], rate_clock, rate_levels)
            if _rate_invalid(position.entry_rate, latest, rate_invalidation):
                reasons.append("RATE")
            if nxt is not None and _flatten_before_event(position.entry_time, nxt, event_times):
                reasons.append("EVENT")
            if reasons and index + 1 < count:
                position.exit_fill_index = index + 1
                position.exit_reason = "+".join(reasons)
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
        if index != first_session.get(bar_dates[index]) or bool(blocked[index]):
            continue
        previous = float(gap_index[index])
        gap = float(gap_pips[index])
        score = float(gap_z[index])
        if not (np.isfinite(previous) and np.isfinite(gap) and np.isfinite(score)):
            continue
        slot = int(previous)
        if slot < 0 or slot >= len(gaps.day) or not bool(confirmed[slot]):
            continue
        if gap < chosen.min_gap_pips or score < chosen.residual_z_entry:
            continue
        target_index = slot + chosen.hold_sessions
        if target_index >= len(gaps.day):
            continue
        signal_index = int(confirm_at[slot])
        gap_day = gaps.day[slot]
        yesterday_close = float(gaps.close[slot])
        fair = float(gaps.fair[slot])
        position = _Position(
            signal_index,
            index,
            open_times[index],
            entry_fill("SHORT", float(opens[index]), spread, slippage, "bid"),
            float(confirm_z[slot]),
            gap,
            score,
            gaps.day[target_index],
            target_price=fair + (1.0 - convergence_fraction) * (yesterday_close - fair),
            entry_rate=None if rates is None else rates.get(gap_day),
        )
    return trades


def _published_rates(rates: dict[date, float] | None) -> tuple[list[datetime], list[float]]:
    if not rates:
        return [], []
    from forward.official_rates import _known_at

    ordered = sorted(rates)
    return [_known_at(day) for day in ordered], [float(rates[day]) for day in ordered]


def _latest_rate(when: datetime, known_at: list[datetime], levels: list[float]) -> float | None:
    if not known_at:
        return None
    pos = bisect_right(known_at, when) - 1
    if pos < 0:
        return None
    return levels[pos]


def _rate_invalid(entry_rate: float | None, current: float | None, threshold: float) -> bool:
    """A short is invalidated when UK2Y-DE2Y has narrowed by more than the threshold."""
    if entry_rate is None or current is None:
        return False
    return current - entry_rate < -threshold


def later_trades(trades: list[HorizonTrade], start: date = LATER_SAMPLE_FROM) -> list[HorizonTrade]:
    return [trade for trade in trades if trade.signal_time.date() >= start]


def _exit_reasons(
    position: _Position,
    close: float,
    bar_day: date,
    next_open: datetime | None,
    events: tuple[datetime, ...],
    params: HorizonParams,
) -> list[str]:
    del bar_day
    reasons: list[str] = []
    if close - position.entry_price >= params.stop_pips * params.pip:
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
    params: HorizonParams,
    *,
    at_open: bool,
    reason: str | None = None,
) -> HorizonTrade:
    raw = float(opens[index] if at_open else closes[index])
    exit_price = exit_fill("SHORT", raw, spread, slippage, "bid")
    exit_time = _open_time(times[index], params.bar_minutes) if at_open else times[index]
    return HorizonTrade(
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
        residual_z=position.residual_z,
    )
