"""Later-sample score for the frozen rate-gap book. The earlier sample is printed and not used."""

from __future__ import annotations

import csv
from collections import Counter
from datetime import datetime
from pathlib import Path

import numpy as np

from m15meanrev.distance import LATER_SAMPLE_FROM, DistanceTrade
from m15meanrev.load import BarSeries
from m15meanrev.metrics import summarize
from m15meanrev.residual import GapSeries

NO_LOOKAHEAD = (
    "不含未来函数。公允价值只用被估值日之前的对齐交易日拟合；"
    "当天 bar 只用上一对齐交易日的价差。M15 收益 z 含当前已收盘 bar，成交在下一根开盘。"
)


def write_distance_report(
    path: Path,
    trades_path: Path,
    trades: list[DistanceTrade],
    later: list[DistanceTrade],
    bars: BarSeries,
    gaps: GapSeries,
) -> str:
    earlier = [trade for trade in trades if trade.signal_time.date() < LATER_SAMPLE_FROM]
    first = bars.time[0].date()
    last = bars.time[-1].date()
    lines = [
        "# EURGBP 利率价差距离 + M15 确认",
        "",
        f"**{NO_LOOKAHEAD}**",
        "",
        "门槛在看后段结果之前冻结：上一交易日价差 ≥ 12 pip，收益 z ≥ 1.80，只做空，",
        "出场为目标价（昨日收盘向公允价值收回 30%）、60 分钟、1.2×ATR20，或事件前平仓。",
        f"后段从 {LATER_SAMPLE_FROM.isoformat()} 起。此前的成交只列出来，不拿来改门槛。",
        "",
        f"- M15：{len(bars.time)} 根，{bars.time[0].isoformat()} → {bars.time[-1].isoformat()}",
        f"- 有价差的对齐日：{len(gaps.day)}，"
        + (f"{gaps.day[0].isoformat()} → {gaps.day[-1].isoformat()}" if gaps.day else "无"),
        _gap_line(gaps),
        "",
        "## 后段",
        "",
        _table(summarize(later, LATER_SAMPLE_FROM, last)),
        "",
        _reasons(later),
        "",
        "## 后段之前",
        "",
        _table(summarize(earlier, first, LATER_SAMPLE_FROM)),
        "",
        _reasons(earlier),
        "",
        f"全部 {len(trades)} 笔在 `{trades_path.as_posix()}`。",
        "",
    ]
    text = "\n".join(lines)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    _write_trades(trades_path, trades)
    return text


def _gap_line(gaps: GapSeries) -> str:
    if len(gaps.gap_pips) == 0:
        return "- 价差：没有可用的对齐日。"
    values = gaps.gap_pips
    return (
        f"- 价差（点）：均值 {float(values.mean()):.1f}，中位数 {float(np.median(values)):.1f}，"
        f"≥12 的交易日占 {100 * float((values >= 12).mean()):.1f}%。"
    )


def _table(summary) -> str:
    rows = (
        ("交易次数", str(summary.trades)),
        ("胜率", "—" if summary.win_rate is None else f"{100 * summary.win_rate:.1f}%"),
        ("平均盈亏（点）", "—" if summary.avg_pnl is None else f"{summary.avg_pnl:.2f}"),
        ("盈亏比", "—" if summary.payoff is None else f"{summary.payoff:.2f}"),
        ("最大回撤（点）", f"{summary.max_drawdown_pips:.2f}"),
        ("净盈亏（点）", f"{summary.net_pips:.2f}"),
        ("平均持仓（分钟）", "—" if summary.avg_hold is None else f"{summary.avg_hold:.2f}"),
    )
    lines = ["| 指标 | 值 |", "| --- | --- |"]
    lines.extend(f"| {name} | {value} |" for name, value in rows)
    return "\n".join(lines)


def _reasons(trades: list[DistanceTrade]) -> str:
    counts = Counter(trade.exit_reason for trade in trades)
    if not counts:
        return "没有成交。"
    body = "，".join(f"{reason} {count} 笔" for reason, count in sorted(counts.items()))
    return f"出场原因：{body}。"


def _write_trades(path: Path, trades: list[DistanceTrade]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(
            [
                "signal_time",
                "entry_time",
                "exit_time",
                "direction",
                "entry_price",
                "exit_price",
                "hold_minutes",
                "pnl_pips",
                "exit_reason",
                "entry_return_z",
                "gap_pips",
                "target_price",
            ]
        )
        for trade in trades:
            writer.writerow(
                [
                    _stamp(trade.signal_time),
                    _stamp(trade.entry_time),
                    _stamp(trade.exit_time),
                    trade.direction,
                    f"{trade.entry_price:.6f}",
                    f"{trade.exit_price:.6f}",
                    trade.hold_minutes,
                    f"{trade.pnl_pips:.4f}",
                    trade.exit_reason,
                    f"{trade.entry_return_z:.6f}",
                    f"{trade.gap_pips:.4f}",
                    f"{trade.target_price:.6f}",
                ]
            )


def _stamp(value: datetime) -> str:
    return value.strftime("%Y-%m-%dT%H:%M:%S+00:00")
