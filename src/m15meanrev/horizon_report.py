"""Later-sample score for the frozen five-session book."""

from __future__ import annotations

import csv
from collections import Counter, defaultdict
from pathlib import Path

from m15meanrev.horizon import LATER_SAMPLE_FROM, HorizonTrade
from m15meanrev.load import BarSeries
from m15meanrev.metrics import summarize

NO_LOOKAHEAD = (
    "不含未来函数。价差 z 只用更早的价差；当天 bar 只用上一对齐交易日的价差。"
    "M15 收益 z 含当前已收盘 bar，成交在下一根开盘。出场日是入场所用价差之后的第五个对齐交易日。"
)


def write_horizon_report(
    path: Path,
    trades_path: Path,
    trades: list[HorizonTrade],
    later: list[HorizonTrade],
    bars: BarSeries,
    *,
    title: str = "# EURGBP 五段持仓：极端利率价差 + M15 确认",
    rule: str = (
        "上一交易日价差 ≥ 12 pip，且相对更早价差的 z ≥ 1.5，M15 收益 z ≥ 1.80 才做空。"
        "负价差不开多。止损 40 pip。往返成本是 1.2 pip 点差加每边 0.2 pip 滑点。"
    ),
) -> str:
    earlier = [trade for trade in trades if trade.signal_time.date() < LATER_SAMPLE_FROM]
    first = bars.time[0].date()
    last = bars.time[-1].date()
    lines = [
        title,
        "",
        f"**{NO_LOOKAHEAD}**",
        "",
        "门槛在看后段结果之前冻结。设计样本只用 2023-01-01 之前的价差衰减：",
        "1 个对齐交易日的毛衰减盖不住 1.6 pip 成本，已有的下一档期限是 5 个对齐交易日。",
        rule,
        "",
        f"- M15：{len(bars.time)} 根，{bars.time[0].isoformat()} → {bars.time[-1].isoformat()}",
        "",
        "## 后段",
        "",
        _table(summarize(later, LATER_SAMPLE_FROM, last)),
        "",
        _reasons(later),
        "",
        _years(trades),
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


def _table(summary) -> str:
    def num(value: float | None) -> str:
        return "—" if value is None else f"{value:.2f}"

    def pct(value: float | None) -> str:
        return "—" if value is None else f"{100 * value:.1f}%"

    rows = (
        ("交易次数", str(summary.trades)),
        ("胜率", pct(summary.win_rate)),
        ("平均盈亏（点）", num(summary.avg_pnl)),
        ("盈亏比", num(summary.payoff)),
        ("最大回撤（点）", num(summary.max_drawdown_pips)),
        ("净盈亏（点）", num(summary.net_pips)),
        ("平均持仓（分钟）", num(summary.avg_hold)),
    )
    lines = ["| 指标 | 值 |", "| --- | --- |"]
    lines.extend(f"| {name} | {value} |" for name, value in rows)
    return "\n".join(lines)


def _years(trades: list[HorizonTrade]) -> str:
    buckets: dict[int, list[HorizonTrade]] = defaultdict(list)
    for trade in trades:
        buckets[trade.signal_time.year].append(trade)
    lines = [
        "按信号年份。",
        "",
        "| 年 | 笔数 | 平均盈亏（点） | 净盈亏（点） |",
        "| --- | --- | --- | --- |",
    ]
    for year in sorted(buckets):
        pnl = [trade.pnl_pips for trade in buckets[year]]
        lines.append(f"| {year} | {len(pnl)} | {sum(pnl) / len(pnl):.2f} | {sum(pnl):.2f} |")
    return "\n".join(lines)


def _reasons(trades: list[HorizonTrade]) -> str:
    counts = Counter(trade.exit_reason for trade in trades)
    if not counts:
        return "没有成交。"
    body = "，".join(f"{reason} {count} 笔" for reason, count in sorted(counts.items()))
    return f"出场原因：{body}。"


def _write_trades(path: Path, trades: list[HorizonTrade]) -> None:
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
                "residual_z",
            ]
        )
        for trade in trades:
            writer.writerow(
                [
                    trade.signal_time.strftime("%Y-%m-%dT%H:%M:%S+00:00"),
                    trade.entry_time.strftime("%Y-%m-%dT%H:%M:%S+00:00"),
                    trade.exit_time.strftime("%Y-%m-%dT%H:%M:%S+00:00"),
                    trade.direction,
                    f"{trade.entry_price:.6f}",
                    f"{trade.exit_price:.6f}",
                    trade.hold_minutes,
                    f"{trade.pnl_pips:.4f}",
                    trade.exit_reason,
                    f"{trade.entry_return_z:.6f}",
                    f"{trade.gap_pips:.4f}",
                    f"{trade.residual_z:.6f}",
                ]
            )
