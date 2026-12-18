"""rv commands. EURGBP only."""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from api.service import EngineService
from data.laboratory import build_laboratory
from data.store import PitStore
from domain.config import EngineConfig, load_config
from domain.errors import UnsupportedPairError
from domain.models import require_eurgbp
from evaluation.report import write_v1_report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="rv")
    argv = _flags_before_command(list(sys.argv[1:] if argv is None else argv))
    parser.add_argument("--db", default="data/normalized/eurgbp.duckdb")
    parser.add_argument("--config", default="configs/eurgbp.toml")
    sub = parser.add_subparsers(dest="command", required=True)

    ingest = sub.add_parser("ingest")
    ingest.add_argument("--laboratory", action="store_true")
    ingest.add_argument("--jin10", action="store_true")

    sub.add_parser("validate-data")
    for name in (
        "snapshot",
        "factors",
        "mechanisms",
        "expectations",
        "fair-value",
        "regime",
        "alpha-health",
        "opportunity",
        "signal",
        "explain",
        "backtest",
    ):
        command = sub.add_parser(name)
        command.add_argument("pair")
    sub.add_parser("opportunities")
    sub.add_parser("replay")
    sub.add_parser("experiments")
    sub.add_parser("compare-models")
    report_command = sub.add_parser("research-report")
    report_command.add_argument("--output", default="artifacts/v1-research-report.md")
    forward = sub.add_parser("forward")
    forward.add_argument("--mode", choices=["shadow", "paper", "live"], required=True)
    forward.add_argument("--tick", required=True)
    forward.add_argument("--rates", required=True)
    forward.add_argument("--events")
    forward.add_argument("--fair-value", dest="fair_value", type=float)
    automatic = sub.add_parser("round")
    automatic.add_argument("--mode", choices=["shadow", "paper", "live"], default="shadow")
    automatic.add_argument("--log", default="data/forward/rounds.jsonl")
    automatic.add_argument("--terminal", default=None)
    automatic.add_argument("--fair-value", dest="fair_value", type=float)
    watch = sub.add_parser("watch")
    watch.add_argument("--mode", choices=["shadow", "paper", "live"], default="shadow")
    watch.add_argument("--log", default="data/forward/rounds.jsonl")
    watch.add_argument("--terminal", default=None)
    watch.add_argument("--fair-value", dest="fair_value", type=float)
    watch.add_argument("--interval", type=float, default=60.0)
    watch.add_argument("--trade", action="store_true")
    watch.add_argument("--lots", type=float, default=0.01)
    desk = sub.add_parser("desk")
    desk.add_argument("--log", default="data/forward/rounds.jsonl")
    desk.add_argument("--host", default="127.0.0.1")
    desk.add_argument("--port", type=int, default=8780)

    m15_fetch = sub.add_parser("m15-fetch")
    m15_fetch.add_argument("--start-year", type=int, default=2020)
    m15_fetch.add_argument("--end-year", type=int, default=2025)
    m15_fetch.add_argument("--out-dir", default="data/m15")
    m15 = sub.add_parser("m15-backtest")
    m15.add_argument("--m15", required=True)
    m15.add_argument("--daily")
    m15.add_argument("--output", default="artifacts/m15-meanrev-report.md")
    m15.add_argument("--trades", default="artifacts/m15-meanrev-trades.csv")
    m15.add_argument("--z-entry", type=float, default=1.8)
    m15.add_argument("--z-exit", type=float, default=0.4)
    m15.add_argument("--n-short", type=int, default=32)
    m15.add_argument("--t-max", type=int, default=60)
    m15.add_argument("--spread-pips", type=float, default=1.2)
    m15.add_argument("--slippage-pips", type=float, default=0.2)
    m15.add_argument("--short-filter", choices=["loose", "strict", "off"], default="loose")
    m15.add_argument("--allow-long", action="store_true")
    m15.add_argument("--price-side", choices=["bid", "mid"], default="bid")
    m15.add_argument("--session-start", default="07:00")
    m15.add_argument("--session-end", default="15:00")
    m15.add_argument("--timestamp-is-open", action="store_true")
    m15.add_argument("--source", default="")
    m15.add_argument("--events", default="", help="CSV of release_time_utc,currency,event,timing")
    distance = sub.add_parser("m15-distance")
    distance.add_argument("--m15", required=True)
    distance.add_argument("--output", default="artifacts/m15-distance-report.md")
    distance.add_argument("--trades", default="artifacts/m15-distance-trades.csv")
    distance.add_argument("--events", default="configs/uk-ez-releases.csv")
    horizon = sub.add_parser("m15-horizon")
    horizon.add_argument("--m15", required=True)
    horizon.add_argument("--output", default="artifacts/m15-horizon-report.md")
    horizon.add_argument("--trades", default="artifacts/m15-horizon-trades.csv")
    horizon.add_argument("--events", default="configs/uk-ez-releases.csv")
    opened = sub.add_parser("m15-open")
    opened.add_argument("--m15", required=True)
    opened.add_argument("--output", default="artifacts/m15-open-rate-report.md")
    opened.add_argument("--trades", default="artifacts/m15-open-rate-trades.csv")
    opened.add_argument("--events", default="configs/uk-ez-releases.csv")

    args = parser.parse_args(argv)
    if args.command == "mechanisms":
        return _mechanisms(args.pair)
    if args.command == "m15-fetch":
        return _m15_fetch(args)
    if args.command == "m15-backtest":
        return _m15_backtest(args)
    if args.command == "m15-distance":
        return _m15_distance(args)
    if args.command == "m15-horizon":
        return _m15_horizon(args)
    if args.command == "m15-open":
        return _m15_open(args)
    config = load_config(Path(args.config))
    if args.command == "ingest":
        if args.laboratory and args.jin10:
            print("choose one ingest source: --laboratory or --jin10", file=sys.stderr)
            return 2
        if not args.laboratory and not args.jin10:
            print("V1 ingest accepts --laboratory or --jin10.", file=sys.stderr)
            return 2
        path = Path(args.db)
        path.parent.mkdir(parents=True, exist_ok=True)
        store = PitStore(path)
        try:
            if args.laboratory:
                build_laboratory(store, config)
                print(json.dumps({"db": str(path), "rows": store.count("market_observations")}))
            else:
                _load_local_env()
                from data.jin10_client import Jin10Client, Jin10Error, mcp_url_from_env, token_from_env
                from data.jin10_ingest import ingest_jin10

                try:
                    client = Jin10Client(token_from_env(), mcp_url_from_env())
                except Jin10Error as exc:
                    print(str(exc), file=sys.stderr)
                    return 2
                try:
                    report = ingest_jin10(store, client)
                except Jin10Error as exc:
                    print(str(exc), file=sys.stderr)
                    return 2
                finally:
                    client.close()
                report["db"] = str(path)
                print(json.dumps(report, ensure_ascii=False))
        finally:
            store.close()
        return 0
    if args.command == "research-report":
        write_v1_report(Path(args.db), Path(args.output), config)
        print(args.output)
        return 0
    if args.command == "forward":
        return _forward(args, config)
    if args.command == "round":
        return _round(args, config)
    if args.command == "watch":
        return _watch(args, config)
    if args.command == "desk":
        return _desk(args)
    if not Path(args.db).exists():
        print(f"no store at {args.db}. Run rv ingest --laboratory first.", file=sys.stderr)
        return 2
    store = PitStore(args.db)
    service = EngineService(store, config)
    try:
        return _dispatch(service, args)
    finally:
        store.close()


def _forward(args: argparse.Namespace, config: EngineConfig) -> int:
    from datetime import datetime

    from domain.errors import DataValidationError, PointInTimeError
    from domain.timeutil import UTC
    from forward.cycle import ForwardBook, run_forward
    from forward.events import load_events
    from forward.mt5 import load_mt5_tick
    from forward.rates import load_rates

    path = Path(args.db)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        tick = load_mt5_tick(args.tick)
        rates = load_rates(args.rates)
        events = load_events(args.events) if args.events else []
        store = PitStore(path)
        try:
            result = run_forward(
                store,
                config,
                args.mode,
                ForwardBook(tick=tick, rates=rates, events=events),
                ingested_at=datetime.now(tz=UTC),
                fair_value=args.fair_value,
            )
        finally:
            store.close()
    except (DataValidationError, PointInTimeError, OSError, json.JSONDecodeError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False))
    if args.mode == "live":
        return 2
    return 0


def _round(args: argparse.Namespace, config: EngineConfig) -> int:
    from datetime import datetime

    from domain.timeutil import UTC
    from forward.collect import load_round_inputs
    from forward.round import run_round

    _load_local_env()
    path = Path(args.db)
    path.parent.mkdir(parents=True, exist_ok=True)
    ingested = datetime.now(tz=UTC)
    inputs = load_round_inputs(args.terminal, ingested)
    store = PitStore(path)
    try:
        result = run_round(
            store,
            config,
            args.mode,
            inputs,
            ingested_at=ingested,
            fair_value=args.fair_value,
            log_path=Path(args.log),
        )
    finally:
        store.close()
    print(json.dumps(result, ensure_ascii=False))
    if args.mode == "live":
        return 2
    return 0


def _watch(args: argparse.Namespace, config: EngineConfig) -> int:
    from forward.live_value import caching_rate_value
    from forward.watch import watch_loop

    _load_local_env()
    path = Path(args.db)
    path.parent.mkdir(parents=True, exist_ok=True)
    if args.interval <= 0:
        print("interval must be positive", file=sys.stderr)
        return 2
    if args.trade and args.mode != "live":
        print("--trade requires --mode live", file=sys.stderr)
        return 2
    if args.trade and args.lots <= 0:
        print("lots must be positive", file=sys.stderr)
        return 2
    trader = _trader(args) if args.trade else None
    reconfigure = getattr(sys.stdout, "reconfigure", None)
    if reconfigure is not None:
        try:
            reconfigure(encoding="utf-8")
        except (AttributeError, OSError):
            pass
    store = PitStore(path)
    try:
        return watch_loop(
            store,
            config,
            args.mode,
            terminal=args.terminal,
            fair_value=args.fair_value,
            log_path=Path(args.log),
            interval_seconds=args.interval,
            quote_fair_value=None if args.fair_value is not None else caching_rate_value(args.terminal, config),
            trader=trader,
        )
    except KeyboardInterrupt:
        return 0
    finally:
        store.close()


def _trader(args: argparse.Namespace) -> Callable[[Any, str], dict[str, Any]]:
    from forward.orders import align_eurgbp

    order_log = Path(args.log).with_name("orders.jsonl")

    def send(decision: Any, assessment: str) -> dict[str, Any]:
        return align_eurgbp(
            args.terminal,
            decision if isinstance(decision, str) else None,
            assessment,
            args.lots,
            order_log,
        )

    return send


def _desk(args: argparse.Namespace) -> int:
    import uvicorn

    from api.desk import create_desk_app

    if args.port < 1 or args.port > 65535:
        print("port must be between 1 and 65535", file=sys.stderr)
        return 2
    print(f"http://{args.host}:{args.port}/")
    uvicorn.run(create_desk_app(Path(args.log)), host=args.host, port=args.port, log_level="info")
    return 0


def _load_local_env() -> None:
    """Fill missing Jin10 settings from a local .env. Existing variables win."""
    path = Path(".env")
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def _flags_before_command(argv: list[str]) -> list[str]:
    """`--db` and `--config` are accepted before or after the subcommand."""
    flags = {"--db", "--config"}
    pulled: list[str] = []
    rest: list[str] = []
    index = 0
    while index < len(argv):
        token = argv[index]
        if token in flags and index + 1 < len(argv):
            pulled.extend([token, argv[index + 1]])
            index += 2
        else:
            rest.append(token)
            index += 1
    return pulled + rest


def _mechanisms(pair: str) -> int:
    try:
        require_eurgbp(pair)
    except UnsupportedPairError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    from mechanisms.registry import registry

    print(json.dumps([item.model_dump(mode="json") for item in registry()], indent=2))
    return 0


def _dispatch(service: EngineService, args: argparse.Namespace) -> int:
    pair = getattr(args, "pair", "EURGBP")
    try:
        if pair:
            require_eurgbp(pair)
    except UnsupportedPairError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    if args.command == "validate-data":
        print(json.dumps(service.validate(), indent=2))
    elif args.command == "factors" or args.command == "snapshot":
        print(json.dumps(service.factors(), indent=2, default=str))
    elif args.command == "expectations":
        print(json.dumps(service.expectations(), indent=2, default=str))
    elif args.command == "fair-value":
        print(json.dumps(service.fair_value(), indent=2, default=str))
    elif args.command == "regime":
        print(json.dumps(service.regime(), indent=2))
    elif args.command == "alpha-health":
        print(json.dumps(service.mechanism_state(), indent=2, default=str))
    elif args.command == "signal":
        print(json.dumps(service.fair_value(), indent=2, default=str))
    elif args.command in {"opportunity", "opportunities", "explain"}:
        opportunity = service.current_opportunity()
        print(json.dumps(opportunity.model_dump(mode="json"), indent=2, default=str))
    elif args.command == "backtest":
        from datetime import datetime

        from backtest.engine import run_backtest
        from domain.timeutil import UTC

        result = run_backtest(
            service.store,
            service.config,
            datetime(2014, 1, 1, tzinfo=UTC),
            service.latest_as_of(),
        )
        print(json.dumps(result.run.model_dump(mode="json"), indent=2, default=str))
    elif args.command == "replay":
        print(json.dumps({"note": "Re-run rv backtest EURGBP. The run hash must match the saved hash."}))
    elif args.command == "experiments":
        print(json.dumps({"registry": "artifacts/experiments.jsonl"}))
    elif args.command == "compare-models":
        print(json.dumps({"champion": "eurgbp-rolling-ridge-v1", "note": "See the V1 research report."}))
    else:
        print(f"unknown command {args.command}", file=sys.stderr)
        return 2
    return 0


def _m15_fetch(args: argparse.Namespace) -> int:
    from m15meanrev.histdata import fetch_m15

    m15_path, daily_path = fetch_m15(args.start_year, args.end_year, Path(args.out_dir))
    print(json.dumps({"m15": str(m15_path), "daily": str(daily_path)}))
    return 0


def _m15_backtest(args: argparse.Namespace) -> int:
    from m15meanrev.backtest import StrategyParams
    from m15meanrev.load import daily_from_m15, load_bars, load_daily
    from m15meanrev.report import sample_info, write_report

    bars = load_bars(Path(args.m15), timestamp_is_open=args.timestamp_is_open)
    daily = load_daily(Path(args.daily)) if args.daily else daily_from_m15(bars)
    source = args.source
    if not source:
        sidecar = Path(args.m15).parent / "source.txt"
        source = sidecar.read_text(encoding="utf-8").strip() if sidecar.exists() else args.m15
    note = "CSV 的 datetime 是 M15 收盘。无时区的值按 UTC。"
    if args.timestamp_is_open:
        note = "CSV 的 datetime 是 M15 开盘，读取时已加 15 分钟作为收盘。"
    params = StrategyParams(
        z_entry=args.z_entry,
        z_exit=args.z_exit,
        n_short=args.n_short,
        t_max_minutes=args.t_max,
        spread_pips=args.spread_pips,
        slippage_pips=args.slippage_pips,
        short_filter=args.short_filter,
        allow_long=args.allow_long,
        price_side=args.price_side,
        session_start_minute=_clock_minute(args.session_start),
        session_end_minute=_clock_minute(args.session_end),
    )
    from m15meanrev.calendar import describe_calendar, entry_windows, load_events

    blacklist = entry_windows(())
    calendar_note = ""
    if args.events:
        releases = load_events(Path(args.events))
        blacklist = entry_windows(release.time for release in releases)
        calendar_note = describe_calendar(Path(args.events))
    output = Path(args.output)
    write_report(
        bars,
        daily,
        output,
        Path(args.trades),
        sample_info(bars, source, note),
        params,
        blacklist,
        calendar_note,
        events=tuple(release.time for release in releases) if args.events else (),
    )
    print(output)
    return 0


def _m15_distance(args: argparse.Namespace) -> int:
    import pickle
    from datetime import UTC

    import httpx

    from forward.official_rates import download_de2y, download_uk2y_history
    from m15meanrev.calendar import load_events
    from m15meanrev.distance import DistanceParams, later_trades, run_distance_book
    from m15meanrev.distance_report import write_distance_report
    from m15meanrev.load import daily_from_m15, load_bars
    from m15meanrev.residual import walk_forward_gaps

    bars = load_bars(Path(args.m15))
    cache = Path("/tmp/eurgbp-rates")
    uk_path = cache / "uk2y.pkl"
    de_path = cache / "de2y.pkl"
    if uk_path.exists() and de_path.exists():
        uk = pickle.loads(uk_path.read_bytes())
        de = pickle.loads(de_path.read_bytes())
    else:
        with httpx.Client(
            timeout=180.0,
            follow_redirects=True,
            headers={"User-Agent": "relative-value-engine"},
        ) as client:
            uk = download_uk2y_history(client)
            de = download_de2y(client)
    gaps = walk_forward_gaps(daily_from_m15(bars), uk, de)
    events = tuple(release.time.astimezone(UTC) for release in load_events(Path(args.events))) if args.events else ()
    trades = run_distance_book(bars, gaps, DistanceParams(), events)
    text = write_distance_report(Path(args.output), Path(args.trades), trades, later_trades(trades), bars, gaps)
    print(text)
    return 0


def _m15_horizon(args: argparse.Namespace) -> int:
    import pickle
    from datetime import UTC

    import httpx

    from forward.official_rates import download_de2y, download_uk2y_history
    from m15meanrev.calendar import load_events
    from m15meanrev.horizon import HorizonParams, later_trades, run_horizon_book
    from m15meanrev.horizon_report import write_horizon_report
    from m15meanrev.load import daily_from_m15, load_bars
    from m15meanrev.residual import walk_forward_gaps

    bars = load_bars(Path(args.m15))
    uk, de = _rate_curves(httpx, pickle, download_uk2y_history, download_de2y)
    gaps = walk_forward_gaps(daily_from_m15(bars), uk, de)
    events = tuple(release.time.astimezone(UTC) for release in load_events(Path(args.events))) if args.events else ()
    trades = run_horizon_book(bars, gaps, HorizonParams(), events)
    text = write_horizon_report(Path(args.output), Path(args.trades), trades, later_trades(trades), bars)
    print(text)
    return 0


def _m15_open(args: argparse.Namespace) -> int:
    import pickle
    from datetime import UTC

    import httpx

    from forward.official_rates import download_de2y, download_uk2y_history
    from m15meanrev.calendar import load_events
    from m15meanrev.horizon import HorizonParams, later_trades, run_open_book
    from m15meanrev.horizon_report import write_horizon_report
    from m15meanrev.load import daily_from_m15, load_bars
    from m15meanrev.residual import walk_forward_gaps

    bars = load_bars(Path(args.m15))
    uk, de = _rate_curves(httpx, pickle, download_uk2y_history, download_de2y)
    gaps = walk_forward_gaps(daily_from_m15(bars), uk, de)
    rates = {day: float(uk[day]) - float(de[day]) for day in gaps.day if day in uk and day in de}
    events = tuple(release.time.astimezone(UTC) for release in load_events(Path(args.events))) if args.events else ()
    trades = run_open_book(bars, gaps, HorizonParams(), events, rates=rates)
    text = write_horizon_report(
        Path(args.output),
        Path(args.trades),
        trades,
        later_trades(trades),
        bars,
        title="# EURGBP 五段持仓：30% 止盈，利差收窄认错",
        rule=(
            "入场与上一本相同：价差日已有 M15 收益 z ≥ 1.80，下一时段开盘做空，"
            "价差 ≥ 12 pip，价差 z ≥ 1.5。负价差不开多。"
            "止盈是价差收回 30%。UK2Y−DE2Y 比进场时收窄超过 0.25 个点，下一根开盘认错。"
            "曲线要到伦敦 18:00 才算已知。40 pip 止损和第五个对齐交易日仍在。"
            "往返成本是 1.2 pip 点差加每边 0.2 pip 滑点。"
        ),
    )
    print(text)
    return 0


def _rate_curves(httpx, pickle, download_uk, download_de):
    cache = Path("/tmp/eurgbp-rates")
    uk_path = cache / "uk2y.pkl"
    de_path = cache / "de2y.pkl"
    if uk_path.exists() and de_path.exists():
        return pickle.loads(uk_path.read_bytes()), pickle.loads(de_path.read_bytes())
    with httpx.Client(
        timeout=180.0,
        follow_redirects=True,
        headers={"User-Agent": "relative-value-engine"},
    ) as client:
        return download_uk(client), download_de(client)


def _clock_minute(value: str) -> int:
    hour, minute = value.split(":")
    total = int(hour) * 60 + int(minute)
    if not 0 <= total <= 24 * 60:
        raise ValueError(f"bad clock {value}")
    return total


if __name__ == "__main__":
    raise SystemExit(main())
