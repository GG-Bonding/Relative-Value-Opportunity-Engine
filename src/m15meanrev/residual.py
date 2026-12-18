"""Walk-forward EURGBP gap from UK2Y minus DE2Y.

The fit on session t uses earlier aligned sessions only. Session t's own close
enters the gap, so a bar on t must not read it. Own-price momentum is not a
feature. A missing rate is skipped, not filled with zero.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date

import numpy as np

from m15meanrev.load import DailySeries
from models.linear import fit_linear, predict_row

FEATURES = ("rate_level", "rate_change_20d")
CHANGE_LAG = 20


@dataclass(frozen=True)
class GapSeries:
    day: list[date]
    close: np.ndarray
    fair: np.ndarray
    gap_pips: np.ndarray
    r2: np.ndarray

    def __post_init__(self) -> None:
        count = len(self.day)
        if not (len(self.close) == len(self.fair) == len(self.gap_pips) == len(self.r2) == count):
            raise ValueError("gap columns have different lengths")
        previous: date | None = None
        for day in self.day:
            if previous is not None and day <= previous:
                raise ValueError("gap dates must be strictly increasing")
            previous = day


def residual_z(gap_pips: np.ndarray, *, min_history: int = 60, lookback: int = 252) -> np.ndarray:
    """Z-score of each gap against earlier gaps only. The current gap is not in its own history."""
    if min_history < 2 or lookback < 2:
        raise ValueError("residual z history must cover at least two gaps")
    z = np.full(len(gap_pips), np.nan)
    for index in range(len(gap_pips)):
        history = gap_pips[:index]
        history = history[np.isfinite(history)]
        if len(history) < min_history:
            continue
        sample = history[-lookback:]
        deviation = float(sample.std(ddof=1))
        if deviation < 1e-12 or not np.isfinite(gap_pips[index]):
            continue
        z[index] = (float(gap_pips[index]) - float(sample.mean())) / deviation
    return z


def walk_forward_gaps(
    daily: DailySeries,
    uk: dict[date, float],
    de: dict[date, float],
    *,
    window: int = 504,
    min_observations: int = 252,
    ridge_alpha: float = 1.0,
    change_lag: int = CHANGE_LAG,
    pip: float = 0.0001,
) -> GapSeries:
    """One gap per aligned session. Training rows are strictly earlier sessions."""
    if change_lag < 1 or window < 1 or min_observations < 3 or pip <= 0:
        raise ValueError("gap window, lag, and pip must be usable")
    if ridge_alpha < 0:
        raise ValueError("ridge alpha must be non-negative")
    close_at = {day: float(price) for day, price in zip(daily.day, daily.close, strict=True)}
    days = [day for day in daily.day if day in uk and day in de and close_at[day] > 0]
    closes = np.array([close_at[day] for day in days], dtype=np.float64)
    level = np.array([float(uk[day]) - float(de[day]) for day in days], dtype=np.float64)
    names = list(FEATURES)
    out_day: list[date] = []
    out_close: list[float] = []
    out_fair: list[float] = []
    out_gap: list[float] = []
    out_r2: list[float] = []
    count = len(days)
    for index in range(change_lag, count):
        candidates = list(range(change_lag, index))
        if len(candidates) < min_observations:
            continue
        train = np.asarray(candidates[-window:], dtype=int)
        lagged = train - change_lag
        features = np.column_stack([level[train], level[train] - level[lagged]])
        target = np.log(closes[train])
        fit = fit_linear(features, target, names, ridge_alpha)
        if fit is None:
            continue
        current = np.array([level[index], level[index] - level[index - change_lag]], dtype=np.float64)
        log_fair, _contributions = predict_row(fit, current, names)
        if not math.isfinite(log_fair):
            continue
        fair = float(math.exp(log_fair))
        out_day.append(days[index])
        out_close.append(float(closes[index]))
        out_fair.append(fair)
        out_gap.append((float(closes[index]) - fair) / pip)
        out_r2.append(fit.r2)
    return GapSeries(
        day=out_day,
        close=np.asarray(out_close, dtype=np.float64),
        fair=np.asarray(out_fair, dtype=np.float64),
        gap_pips=np.asarray(out_gap, dtype=np.float64),
        r2=np.asarray(out_r2, dtype=np.float64),
    )
