"""Report formatting, timestamped file persistence, and optional CSV/JSON exports."""

from __future__ import annotations

import csv
import json
import os
from collections import Counter, defaultdict
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from config import OutputConfig, ScreenerConfig
from models import STRATEGY_DISPLAY_ORDER, Candidate, ScanResult, StockCandidate, StrategyType

DISCLAIMER = "Educational screening output only; not financial or tax advice."


def build_output_path(
    out_cfg: OutputConfig,
    run_time_utc: datetime,
    display_tz: str = "Asia/Singapore",
    override_path: str | Path | None = None,
) -> Path:
    """Resolve output report path (default: results/YYYYMMDD_HHMMSS.txt in display_tz)."""
    if override_path is not None:
        return Path(override_path)
    local_dt = run_time_utc.astimezone(ZoneInfo(display_tz))
    date_str = local_dt.strftime(out_cfg.date_pattern)
    ts_str = local_dt.strftime(out_cfg.timestamp_pattern)
    filename = out_cfg.filename_pattern.format(date=date_str, timestamp=ts_str)
    return Path(out_cfg.results_dir) / filename


def _fmt_strikes(c: Candidate) -> str:
    short_s = f"{c.short_strike:g}"
    if c.long_strike is None:
        return f"{short_s}P"
    opt = "C" if c.strategy == StrategyType.SELL_CALL_SPREAD else "P"
    return f"{short_s}/{c.long_strike:g}{opt}"


def _format_candidate_table(candidates: list[Candidate]) -> list[str]:
    if not candidates:
        return ["  (No qualifying candidates)"]

    headers = [
        ("Ticker", 6, "<"),
        ("Exp", 10, "<"),
        ("DTE", 3, ">"),
        ("Strikes", 12, "<"),
        ("POP%", 6, ">"),
        ("Delta", 6, ">"),
        ("IV%", 5, ">"),
        ("RV20%", 5, ">"),
        ("IV-RV", 6, ">"),
        ("IVR%", 6, ">"),
        ("Bid/Ask/Mid", 17, ">"),
        ("Sprd%", 6, ">"),
        ("Credit", 6, ">"),
        ("Width", 5, ">"),
        ("Cr/W", 5, ">"),
        ("MaxLoss", 9, ">"),
        ("ROC%", 6, ">"),
        ("Notes", 20, "<"),
    ]
    header_line = "  " + " ".join(f"{name:{align}{w}}" for name, w, align in headers)
    sep_line = "  " + "-" * (len(header_line) - 2)
    lines = [header_line, sep_line]

    for c in candidates:
        ivr_str = f"{c.ivr:.1f}{'*' if c.ivr_is_proxy else ''}"
        quote_str = f"{c.bid:.2f}/{c.ask:.2f}/{c.mid:.2f}"
        width_str = f"{c.width:g}" if c.width is not None else "-"
        crw_str = f"{c.credit_to_width:.2f}" if c.credit_to_width is not None else "-"
        notes_str = ",".join(c.notes) if c.notes else "-"
        row_vals = [
            (c.ticker, 6, "<"),
            (c.expiration.isoformat(), 10, "<"),
            (str(c.dte), 3, ">"),
            (_fmt_strikes(c), 12, "<"),
            (f"{c.pop:.1f}", 6, ">"),
            (f"{c.short_delta:.3f}", 6, ">"),
            (f"{c.iv * 100:.1f}", 5, ">"),
            (f"{c.rv_20d * 100:.1f}", 5, ">"),
            (f"{c.iv_minus_rv_pts:+.1f}", 6, ">"),
            (ivr_str, 6, ">"),
            (quote_str, 17, ">"),
            (f"{c.spread_pct:.1f}", 6, ">"),
            (f"{c.credit:.2f}", 6, ">"),
            (width_str, 5, ">"),
            (crw_str, 5, ">"),
            (f"${c.max_loss:,.0f}", 9, ">"),
            (f"{c.est_roc:.2f}", 6, ">"),
            (notes_str, 20, "<"),
        ]
        lines.append("  " + " ".join(f"{val:{align}{w}}" for val, w, align in row_vals))
    return lines


def _format_stock_table(candidates: list[StockCandidate]) -> list[str]:
    if not candidates:
        return ["  (No qualifying stocks)"]

    headers = [
        ("Ticker", 6, "<"),
        ("Price", 8, ">"),
        ("MktCap$B", 8, ">"),
        ("BounceEMA", 13, "<"),
        ("Dist%", 6, ">"),
        ("EMA20", 8, ">"),
        ("EMA50", 8, ">"),
        ("EMA200", 8, ">"),
        ("3dChg%", 7, ">"),
        ("RSI14", 5, ">"),
        ("VolRat", 6, ">"),
        ("Score", 5, ">"),
        ("Notes", 24, "<"),
    ]
    header_line = "  " + " ".join(f"{name:{align}{w}}" for name, w, align in headers)
    sep_line = "  " + "-" * (len(header_line) - 2)
    lines = [header_line, sep_line]

    for s in candidates:
        notes_str = ",".join(s.notes) if s.notes else "-"
        row_vals = [
            (s.ticker, 6, "<"),
            (f"{s.price:.2f}", 8, ">"),
            (f"{s.market_cap_usd / 1e9:,.0f}", 8, ">"),
            (s.bounce_ema_label, 13, "<"),
            (f"{s.dist_from_ema_pct:+.1f}", 6, ">"),
            (f"{s.ema_20:.2f}", 8, ">"),
            (f"{s.ema_50:.2f}", 8, ">"),
            (f"{s.ema_200:.2f}", 8, ">"),
            (f"{s.change_3d_pct:+.1f}", 7, ">"),
            (f"{s.rsi_14:.1f}", 5, ">"),
            (f"{s.bounce_volume_ratio:.2f}", 6, ">"),
            (f"{s.quality_score:.1f}", 5, ">"),
            (notes_str, 24, "<"),
        ]
        lines.append("  " + " ".join(f"{val:{align}{w}}" for val, w, align in row_vals))
    return lines


def format_report(result: ScanResult, cfg: ScreenerConfig) -> str:
    """Render full text report grouped by strategy and ranked by descending POP%."""
    sgt_dt = result.run_time_utc.astimezone(ZoneInfo(cfg.general.display_timezone))
    et_dt = result.run_time_utc.astimezone(ZoneInfo(cfg.general.market_timezone))
    s1 = cfg.stage1
    s2 = cfg.stage2

    lines: list[str] = []
    lines.append("=" * 120)
    lines.append("WEEKLY OPTIONS INCOME SCREENER REPORT")
    lines.append("=" * 120)
    lines.append(f"Run Timestamp (UTC) : {result.run_time_utc.strftime('%Y-%m-%d %H:%M:%S UTC')}")
    lines.append(f"Run Timestamp (SGT) : {sgt_dt.strftime('%Y-%m-%d %H:%M:%S %Z')} ({cfg.general.display_timezone})")
    lines.append(f"Run Timestamp (ET)  : {et_dt.strftime('%Y-%m-%d %H:%M:%S %Z')} ({cfg.general.market_timezone})")
    lines.append(f"Provider            : {result.provider_name}")
    if result.latest_ohlcv_date is not None:
        lines.append(f"Latest Price Date   : {result.latest_ohlcv_date.isoformat()}")
    if len(result.universe) > 15:
        preview = ", ".join(result.universe[:10])
        rem = len(result.universe) - 10
        lines.append(f"Universe ({len(result.universe):>3})      : {preview}, ... (+{rem} more)")
    else:
        lines.append(f"Universe ({len(result.universe):>3})      : {', '.join(result.universe)}")
    lines.append(f"Account Equity      : ${cfg.general.account_equity:,.2f}")
    lines.append(
        f"Active Thresholds   : DTE=[{s1.sell_put_dte_min}..{s1.sell_put_dte_max}d] | NoEarningsToDTE={s1.block_earnings} | "
        f"VolEdge diff>={s1.vol_edge_diff_min:.1f}pts ({s1.vol_edge_mode}) "
        f"ratio>={s1.vol_edge_ratio_min:.2f} | IVR [{s1.ivr_min:.0f}..{s1.ivr_max:.0f}%] "
        f"(high_spread={s1.allow_high_ivr_for_spreads}) | EMA={s1.ema_period} | ADX_cap={s1.max_adx_bearish_for_puts:.0f}"
    )
    lines.append(
        f"Stage-2 Thresholds  : Cr/W>={s2.min_credit_to_width:.2f} | Pricing={s2.credit_pricing_mode} "
        f"(haircut={s2.slippage_haircut:.2f}) | SpreadMaxLoss<={s2.max_spread_loss_pct*100:.1f}% | "
        f"CSPNotional<={s2.max_csp_notional_pct*100:.0f}% | EMx={s2.expected_move_multiplier:.2f}"
    )
    if result.provider_warnings:
        lines.append("-" * 120)
        for w in result.provider_warnings:
            lines.append(f"[WARNING] {w}")

    lines.append("")
    lines.append("1. SUMMARY COUNTS")
    lines.append("-" * 60)
    lines.append(
        f"  Stage-1A OHLCV Pre-Filter Survivors: {result.stage1a_survivor_count} / {len(result.universe)}"
    )
    lines.append(f"  {'Strategy':<20} {'Scanned':>8} {'Stage1 Pass':>12} {'Qualified':>10}")
    for st in STRATEGY_DISPLAY_ORDER:
        if st not in result.strategies:
            continue
        passed = result.stage1_passed_counts.get(st, 0)
        qualified = len(result.candidates_by_strategy.get(st, []))
        lines.append(f"  {st.display_name:<20} {len(result.universe):>8} {passed:>12} {qualified:>10}")

    lines.append("")
    lines.append("2. RANKED CANDIDATES (Grouped by Strategy, Descending POP%)")
    lines.append("   Note: '*' next to IVR% indicates 1-year HV percentile fallback (IVR_PROXY).")
    top_n = cfg.output.report_top_n_per_strategy
    for st in STRATEGY_DISPLAY_ORDER:
        if st not in result.strategies:
            continue
        cands = result.candidates_by_strategy.get(st, [])
        shown = cands[:top_n] if (top_n > 0 and len(cands) > top_n) else cands
        lines.append("")
        suffix = f" (showing top {len(shown)} of {len(cands)}; use --top-n 0 or --export-csv for all)" if len(shown) < len(cands) else ""
        lines.append(f"=== {st.display_name.upper()} (Ranked by Descending POP%) [{len(cands)} candidate(s)]{suffix} ===")
        lines.extend(_format_candidate_table(shown))

    if cfg.stock_filter.enabled or result.stock_candidates or result.stock_scanned_count > 0:
        sf = cfg.stock_filter
        emas_str = "/".join(f"EMA{p}" for p in sf.bounce_emas)
        earn_note = f"NoEarnings<={sf.block_earnings_within_days}d" if sf.block_earnings_within_days > 0 else "NoEarnGate=Off"
        vol_note = f"VolRat>={sf.min_bounce_volume_ratio:.2f}" if sf.min_bounce_volume_ratio > 0 else "VolRat=Advisory"
        lines.append("")
        lines.append("=" * 120)
        lines.append("3. S&P 500 STOCKS FILTER (Large-Cap Bullish EMA Bounce — Ranked by Quality Score)")
        lines.append(
            f"   Rules: MktCap>=${sf.min_market_cap_usd/1e9:.0f}B | Price>=EMA200 | Bounce near {emas_str} | "
            f"{sf.bullish_candles_count} Bullish Candles | EMA50>=EMA200={sf.require_ema50_above_ema200} | "
            f"RSI [{sf.rsi_min:.0f}..{sf.rsi_max:.0f}] | {vol_note} | {earn_note}"
        )
        lines.append(
            f"   Scanned (non-ETF): {result.stock_scanned_count} | Qualified: {len(result.stock_candidates)}"
        )
        lines.append("=" * 120)
        sf_top = sf.report_top_n
        sf_shown = (
            result.stock_candidates[:sf_top]
            if (sf_top > 0 and len(result.stock_candidates) > sf_top)
            else result.stock_candidates
        )
        if len(sf_shown) < len(result.stock_candidates):
            lines.append(f"  (showing top {len(sf_shown)} of {len(result.stock_candidates)})")
        lines.extend(_format_stock_table(sf_shown))
        if result.stock_rejections:
            sf_counts: Counter[str] = Counter()
            sf_samples: dict[str, set[str]] = defaultdict(set)
            for rec in result.stock_rejections:
                sf_counts[rec.reason_code] += 1
                sf_samples[rec.reason_code].add(rec.ticker)
            lines.append("")
            lines.append("  Stock Filter Top Rejections:")
            for code, cnt in sf_counts.most_common(8):
                samples = ", ".join(sorted(sf_samples[code])[:6])
                lines.append(f"    {code:<28} {cnt:>4}  {samples}")
        stock_tickers = sorted({s.ticker for s in result.stock_candidates})
        lines.append("")
        lines.append(f"  FILTERED STOCKS ({len(stock_tickers)}):")
        lines.append(f"  {','.join(stock_tickers) if stock_tickers else '(none)'}")

    lines.append("")
    lines.append("4. AUDIT / REJECTION SUMMARY (Options)")
    lines.append("-" * 80)
    if not result.rejections:
        lines.append("  No rejections recorded.")
    else:
        counts: Counter[tuple[str, str]] = Counter()
        sample_tickers: dict[tuple[str, str], set[str]] = defaultdict(set)
        for rec in result.rejections:
            key = (rec.stage, rec.reason_code)
            counts[key] += 1
            sample_tickers[key].add(rec.ticker)
        lines.append(f"  {'Stage':<8} {'Reason Code':<32} {'Count':>6}  Sample Tickers")
        for (stage, code), cnt in counts.most_common(15):
            samples = ", ".join(sorted(sample_tickers[(stage, code)])[:6])
            lines.append(f"  {stage:<8} {code:<32} {cnt:>6}  {samples}")

    lines.append("")
    lines.append("-" * 120)
    lines.append(f"DISCLAIMER: {DISCLAIMER}")
    lines.append("=" * 120)
    filtered_tickers = sorted({c.ticker for c in _flatten_candidates(result)})
    lines.append("")
    lines.append(f"FILTERED TICKERS ({len(filtered_tickers)}):")
    lines.append(",".join(filtered_tickers) if filtered_tickers else "(none)")
    return "\n".join(lines) + "\n"


def write_report(content: str, output_path: Path, append: bool = False) -> Path:
    """Persist report safely, creating parent directories if missing."""
    os.makedirs(output_path.parent if str(output_path.parent) else ".", exist_ok=True)
    if append and output_path.is_file() and output_path.stat().st_size > 0:
        with output_path.open("a", encoding="utf-8") as f:
            f.write("\n" + content)
    else:
        output_path.write_text(content, encoding="utf-8")
    return output_path


def _flatten_candidates(result: ScanResult) -> list[Candidate]:
    rows: list[Candidate] = []
    for st in STRATEGY_DISPLAY_ORDER:
        rows.extend(result.candidates_by_strategy.get(st, []))
    return rows


def export_csv(result: ScanResult, path: str | Path) -> Path:
    out = Path(path)
    os.makedirs(out.parent if str(out.parent) else ".", exist_ok=True)
    cands = _flatten_candidates(result)
    fieldnames = [
        "ticker", "strategy", "expiration", "dte", "short_strike", "long_strike",
        "pop", "short_delta", "iv", "rv_20d", "iv_minus_rv_pts", "ivr", "ivr_is_proxy",
        "bid", "ask", "mid", "spread_pct", "credit", "width", "credit_to_width",
        "max_loss", "est_roc", "annualized_roc", "expected_move", "breakeven", "notes",
    ]
    with out.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for c in cands:
            row = asdict(c)
            row["strategy"] = c.strategy.value
            row["expiration"] = c.expiration.isoformat()
            row["notes"] = ",".join(c.notes)
            writer.writerow(row)
    return out


def export_json(result: ScanResult, path: str | Path) -> Path:
    out = Path(path)
    os.makedirs(out.parent if str(out.parent) else ".", exist_ok=True)
    payload = {
        "run_time_utc": result.run_time_utc.isoformat(),
        "provider_name": result.provider_name,
        "provider_warnings": result.provider_warnings,
        "universe": result.universe,
        "stage1_passed_counts": {k.value: v for k, v in result.stage1_passed_counts.items()},
        "stock_candidates": [
            {**asdict(s), "notes": list(s.notes)}
            for s in result.stock_candidates
        ],
        "candidates_by_strategy": {
            st.value: [
                {
                    **asdict(c),
                    "strategy": c.strategy.value,
                    "expiration": c.expiration.isoformat(),
                    "notes": list(c.notes),
                }
                for c in result.candidates_by_strategy.get(st, [])
            ]
            for st in STRATEGY_DISPLAY_ORDER
            if st in result.strategies
        },
        "disclaimer": DISCLAIMER,
    }
    out.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return out
