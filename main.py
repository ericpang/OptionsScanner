"""CLI entrypoint for the Weekly Options Income Screener."""

from __future__ import annotations

import argparse
import sys
from dataclasses import replace
from datetime import datetime, timezone
from typing import Sequence

from cache_store import MarketCacheStore
from config import load_config, parse_universe
from filters import OptionsScreenerEngine
from models import parse_strategies
from providers import create_provider
from providers.base import ProviderError
from reporter import build_output_path, export_csv, export_json, format_report, write_report


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Weekly Options Income Screener (Sell Put, Sell Put Spread, Sell Call Spread)"
    )
    parser.add_argument(
        "--config",
        default="config.ini",
        help="Path to INI configuration file (default: config.ini)",
    )
    parser.add_argument(
        "--universe",
        default=None,
        help="Set to 'sp500', comma-separated tickers, or path to .txt/.csv (overrides config.ini)",
    )
    parser.add_argument(
        "--refresh-sp500",
        action="store_true",
        help="Force-refresh cached S&P 500 constituent list from Wikipedia",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Optional max number of tickers to scan from the resolved universe",
    )
    parser.add_argument(
        "--top-n",
        type=int,
        default=None,
        help="Max candidates displayed per strategy table in text report (0 = show all)",
    )
    parser.add_argument(
        "--no-cache",
        action="store_true",
        help="Bypass SQLite OHLCV freshness cache and re-download bars",
    )
    parser.add_argument(
        "--no-stock-filter",
        action="store_true",
        help="Disable the S&P 500 large-cap EMA-bounce stock filter",
    )
    parser.add_argument(
        "--stocks-only",
        action="store_true",
        help="Run only the S&P 500 stock filter (skip option-chain API calls)",
    )
    parser.add_argument(
        "--strategies",
        default=None,
        help="Comma-separated subset of: sell_put,sell_put_spread,sell_call_spread",
    )
    parser.add_argument(
        "--provider",
        choices=["webull", "mock", "yfinance-fallback"],
        default=None,
        help="Market data provider (overrides config.ini)",
    )
    parser.add_argument(
        "--account-equity",
        type=float,
        default=None,
        help="Account equity in USD for max-loss and CSP notional caps",
    )
    parser.add_argument(
        "--dte-min",
        type=int,
        default=None,
        help="Override minimum DTE (calendar days) for all strategies",
    )
    parser.add_argument(
        "--dte-max",
        type=int,
        default=None,
        help="Override maximum DTE (calendar days) for all strategies",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Run using deterministic mock option chains without live API credentials",
    )
    parser.add_argument(
        "--events-file",
        default=None,
        help="Override path to events_calendar.json",
    )
    parser.add_argument(
        "--output",
        default=None,
        help="Explicit report output path (default: results/YYYYMMDD_HHMMSS.txt)",
    )
    parser.add_argument(
        "--append",
        action="store_true",
        help="Append to output file instead of overwriting",
    )
    parser.add_argument(
        "--export-csv",
        default=None,
        help="Optional path to export qualified candidates as CSV",
    )
    parser.add_argument(
        "--export-json",
        default=None,
        help="Optional path to export qualified candidates as JSON",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        cfg = load_config(args.config)
    except Exception as exc:
        print(f"[ERROR] Failed to load config: {exc}", file=sys.stderr)
        return 2

    general_updates = {}
    if args.account_equity is not None:
        if args.account_equity <= 0:
            print("[ERROR] --account-equity must be positive.", file=sys.stderr)
            return 2
        general_updates["account_equity"] = args.account_equity
    if args.events_file is not None:
        general_updates["events_file"] = args.events_file
    if general_updates:
        cfg = replace(cfg, general=replace(cfg.general, **general_updates))
    if args.top_n is not None:
        cfg = replace(
            cfg,
            output=replace(cfg.output, report_top_n_per_strategy=max(0, args.top_n)),
        )
    if args.dte_min is not None or args.dte_max is not None:
        s1_updates = {}
        new_min = args.dte_min if args.dte_min is not None else cfg.stage1.sell_put_dte_min
        new_max = args.dte_max if args.dte_max is not None else cfg.stage1.sell_put_dte_max
        if new_min < 0 or new_max < new_min:
            print(
                f"[ERROR] Invalid DTE range [{new_min}, {new_max}]: require 0 <= dte_min <= dte_max.",
                file=sys.stderr,
            )
            return 2
        if args.dte_min is not None:
            s1_updates["sell_put_dte_min"] = args.dte_min
            s1_updates["spread_dte_min"] = args.dte_min
        if args.dte_max is not None:
            s1_updates["sell_put_dte_max"] = args.dte_max
            s1_updates["spread_dte_max"] = args.dte_max
        cfg = replace(cfg, stage1=replace(cfg.stage1, **s1_updates))

    try:
        raw_universe = (
            args.universe if args.universe is not None else cfg.general.default_universe
        )
        # Allow default_universe = ("SP500",) from config.ini to trigger S&P 500 loader
        if (
            isinstance(raw_universe, tuple)
            and len(raw_universe) == 1
            and raw_universe[0].lower() in {"sp500", "s&p500", "s&p 500"}
        ):
            raw_universe = raw_universe[0]
        universe = parse_universe(
            raw_universe,
            cfg=cfg,
            force_refresh_sp500=args.refresh_sp500,
        )
    except Exception as exc:
        print(f"[ERROR] Failed to resolve universe: {exc}", file=sys.stderr)
        return 1

    if args.limit is not None:
        if args.limit <= 0:
            print("[ERROR] --limit must be positive.", file=sys.stderr)
            return 2
        universe = universe[: args.limit]
    if not universe:
        print("[ERROR] Universe is empty.", file=sys.stderr)
        return 2

    try:
        strategies = parse_strategies(
            args.strategies if args.strategies is not None else cfg.general.default_strategies
        )
    except ValueError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 2
    if not strategies:
        print("[ERROR] No strategies selected.", file=sys.stderr)
        return 2

    provider_name = args.provider or cfg.general.default_provider
    run_time_utc = datetime.now(timezone.utc)

    try:
        provider = create_provider(provider_name, cfg, dry_run=args.dry_run)
    except ProviderError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1
    except ValueError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 2

    # Never persist --dry-run / mock provider data into the live disk cache
    cache_target = (
        ":memory:"
        if (args.dry_run or provider.name == "mock")
        else cfg.general.cache_db_path
    )
    with MarketCacheStore(cache_target) as cache:
        engine = OptionsScreenerEngine(cfg=cfg, provider=provider, cache=cache)
        result = engine.run(
            universe=universe,
            strategies=strategies,
            run_time_utc=run_time_utc,
            use_cache=not args.no_cache,
            run_options=not args.stocks_only,
            run_stock_filter_flag=(False if args.no_stock_filter else (True if args.stocks_only else None)),
        )

    report_text = format_report(result, cfg)
    output_path = build_output_path(
        cfg.output,
        run_time_utc,
        display_tz=cfg.general.display_timezone,
        override_path=args.output,
    )
    append_mode = args.append or (cfg.output.write_mode == "append" and args.output is not None)
    write_report(report_text, output_path, append=append_mode)

    if args.export_csv:
        export_csv(result, args.export_csv)
    if args.export_json:
        export_json(result, args.export_json)

    total_qualified = sum(len(v) for v in result.candidates_by_strategy.values())
    print(f"Scan complete ({result.provider_name}). Qualified options candidates: {total_qualified}")
    for st in result.strategies:
        print(f"  - {st.display_name}: {len(result.candidates_by_strategy.get(st, []))}")
    if result.stock_scanned_count > 0 or result.stock_candidates:
        print(f"  - S&P 500 Stock Filter: {len(result.stock_candidates)} / {result.stock_scanned_count}")
    print(f"Report saved to: {output_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
