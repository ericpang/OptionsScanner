"""S&P 500 large-cap EMA-bounce swing stock filter.

Conditions enforced (all configurable under `[stock_filter]` in `config.ini`):
1. Market cap >= $100B (lazily fetched & SQLite-cached ONLY for technical survivors).
2. Price >= EMA 200.
3. Price bouncing up near EMA 20, EMA 50, or EMA 200 (recent pullback touched/approached
   the EMA within band and current close reclaimed it without being overextended).
4. Last N (default 3) daily candles are bullish (`close > open`) with upward follow-through.
5. Recommended quality filters: EMA50 >= EMA200 (structural uptrend), RSI(14) in [45, 70],
   20d avg volume >= 1M, bounce volume ratio >= 0.85, and no earnings within 14 days.
"""

from __future__ import annotations

import math
from datetime import date, timedelta
from typing import Any, Sequence

from cache_store import MarketCacheStore
from config import ScreenerConfig, StockFilterConfig
from indicators import calc_ema_series, calc_rsi
from models import MarketEvent, OHLCVBar, RejectionRecord, StockCandidate
from providers.base import MarketDataProvider


def _compute_quality_score(
    dist_from_ema_pct: float,
    max_dist_pct: float,
    change_3d_pct: float,
    bounce_vol_ratio: float,
    rsi_14: float,
    market_cap_usd: float,
) -> float:
    """Compute a 0..100 composite score favoring clean, liquid large-cap EMA bounces."""
    # Proximity tightness (0..25): closer to EMA = better risk/reward entry
    prox_frac = max(0.0, 1.0 - (dist_from_ema_pct / max(max_dist_pct, 1e-6)))
    prox_score = 25.0 * prox_frac

    # 3-day bounce momentum (0..20): healthy 1%..6% bounce scores highest
    mom_score = max(0.0, min(20.0, (change_3d_pct / 5.0) * 20.0))

    # Volume confirmation (0..20): 0.85x -> ~8, 1.25x+ -> 20
    vol_score = max(0.0, min(20.0, ((bounce_vol_ratio - 0.5) / 0.75) * 20.0))

    # RSI centrality (0..20): peak around RSI 57 (constructive momentum, not overbought)
    rsi_score = max(0.0, 20.0 - abs(rsi_14 - 57.0) * 1.1)

    # Market-cap strength (0..15): $100B -> ~3, $1T+ -> 15 (log scale)
    log_cap = math.log10(max(market_cap_usd, 1.0))
    cap_score = max(0.0, min(15.0, (log_cap - 10.8) / (12.2 - 10.8) * 15.0))

    return round(min(100.0, prox_score + mom_score + vol_score + rsi_score + cap_score), 1)


def evaluate_stock_technicals(
    ticker: str,
    bars: Sequence[OHLCVBar],
    cfg: StockFilterConfig,
) -> tuple[dict[str, Any] | None, RejectionRecord | None]:
    """Evaluate all OHLCV-only stock filter conditions (zero network calls)."""
    n_bull = max(1, cfg.bullish_candles_count)
    ema_periods = sorted(set(cfg.bounce_emas) | {20, 50, 200})
    min_bars = max(max(ema_periods), cfg.rsi_period + 2, cfg.bounce_lookback_days + 2, 21)

    if len(bars) < min_bars:
        return None, RejectionRecord(
            "STOCK_FILTER", ticker, "STOCK", "STOCK_INSUFFICIENT_BARS",
            f"bars={len(bars)} < {min_bars}",
        )

    closes = [b.close for b in bars]
    spot = closes[-1]

    ema_map: dict[int, list[float | None]] = {
        p: calc_ema_series(closes, p) for p in ema_periods
    }
    ema_20 = ema_map[20][-1]
    ema_50 = ema_map[50][-1]
    ema_200 = ema_map[200][-1]
    if ema_20 is None or ema_50 is None or ema_200 is None:
        return None, RejectionRecord(
            "STOCK_FILTER", ticker, "STOCK", "STOCK_INSUFFICIENT_BARS",
            "Could not compute EMA 20/50/200",
        )

    # Condition 2: price >= EMA 200
    if spot < ema_200:
        return None, RejectionRecord(
            "STOCK_FILTER", ticker, "STOCK", "STOCK_BELOW_EMA_200",
            f"close={spot:.2f} < EMA200={ema_200:.2f}",
        )

    # Condition 4: last N daily candles are bullish
    last_n = bars[-n_bull:]
    if not all(b.close > b.open for b in last_n):
        return None, RejectionRecord(
            "STOCK_FILTER", ticker, "STOCK", "NOT_3_BULLISH_CANDLES",
            f"Not all last {n_bull} daily candles closed above open",
        )
    if n_bull >= 2 and last_n[-1].close <= last_n[-2].close:
        return None, RejectionRecord(
            "STOCK_FILTER", ticker, "STOCK", "NOT_3_BULLISH_CANDLES",
            f"Last close {last_n[-1].close:.2f} <= prior close {last_n[-2].close:.2f}",
        )
    if last_n[-1].close <= last_n[0].open:
        return None, RejectionRecord(
            "STOCK_FILTER", ticker, "STOCK", "NOT_3_BULLISH_CANDLES",
            f"Last close {last_n[-1].close:.2f} <= candle-{n_bull} open {last_n[0].open:.2f}",
        )
    if cfg.require_strict_higher_closes:
        if any(last_n[i].close <= last_n[i - 1].close for i in range(1, len(last_n))):
            return None, RejectionRecord(
                "STOCK_FILTER", ticker, "STOCK", "NOT_3_BULLISH_CANDLES",
                f"Last {n_bull} closes are not strictly ascending",
            )

    # Condition 3: price bouncing up near EMA 20, EMA 50, or EMA 200
    lb = max(1, min(cfg.bounce_lookback_days, len(bars)))
    matched: list[tuple[int, float, float]] = []  # (period, ema_now, dist_pct)
    for period in sorted(set(cfg.bounce_emas)):
        series = ema_map.get(period)
        if not series or series[-1] is None:
            continue
        e_now = series[-1]
        if e_now <= 0:
            continue
        # Recent pullback touched/approached the EMA within [below_pct, above_pct]
        touched = False
        for idx in range(len(bars) - lb, len(bars)):
            e_i = series[idx]
            if e_i is None or e_i <= 0:
                continue
            low_i = bars[idx].low
            if e_i * (1.0 - cfg.ema_bounce_below_pct) <= low_i <= e_i * (1.0 + cfg.ema_bounce_above_pct):
                touched = True
                break
        if not touched:
            continue
        # Current close reclaimed the EMA and is not yet overextended
        if e_now <= spot <= e_now * (1.0 + cfg.max_distance_above_ema_pct):
            dist_pct = (spot - e_now) / e_now * 100.0
            matched.append((period, e_now, dist_pct))

    if not matched:
        return None, RejectionRecord(
            "STOCK_FILTER", ticker, "STOCK", "NOT_BOUNCING_NEAR_EMA",
            f"close={spot:.2f} not bouncing near EMA {','.join(str(p) for p in cfg.bounce_emas)}",
        )

    # Recommended filter: institutional liquidity
    avg_vol_20d = sum(b.volume for b in bars[-20:]) / 20.0
    if avg_vol_20d < cfg.min_avg_volume:
        return None, RejectionRecord(
            "STOCK_FILTER", ticker, "STOCK", "STOCK_LOW_VOLUME",
            f"avg_vol_20d={avg_vol_20d:,.0f} < {cfg.min_avg_volume:,.0f}",
        )

    # Recommended filter: bounce volume confirmation (only enforced when threshold > 0)
    bounce_vol_avg = sum(b.volume for b in last_n) / len(last_n)
    bounce_vol_ratio = bounce_vol_avg / avg_vol_20d if avg_vol_20d > 0 else 0.0
    if cfg.min_bounce_volume_ratio > 0 and bounce_vol_ratio < cfg.min_bounce_volume_ratio:
        return None, RejectionRecord(
            "STOCK_FILTER", ticker, "STOCK", "WEAK_BOUNCE_VOLUME",
            f"vol_ratio={bounce_vol_ratio:.2f} < {cfg.min_bounce_volume_ratio:.2f}",
        )

    # Recommended filter: structural uptrend (EMA 50 >= EMA 200)
    if cfg.require_ema50_above_ema200 and ema_50 < ema_200:
        return None, RejectionRecord(
            "STOCK_FILTER", ticker, "STOCK", "EMA50_BELOW_EMA200",
            f"EMA50={ema_50:.2f} < EMA200={ema_200:.2f}",
        )

    # Recommended filter: constructive RSI momentum (not dead, not overbought)
    rsi_14 = calc_rsi(closes, cfg.rsi_period)
    if rsi_14 is None or not (cfg.rsi_min <= rsi_14 <= cfg.rsi_max):
        rsi_str = f"{rsi_14:.1f}" if rsi_14 is not None else "N/A"
        return None, RejectionRecord(
            "STOCK_FILTER", ticker, "STOCK", "RSI_OUT_OF_RANGE",
            f"RSI({cfg.rsi_period})={rsi_str} not in [{cfg.rsi_min:.0f}, {cfg.rsi_max:.0f}]",
        )

    # Pick the closest matched EMA as primary metric; join all matched labels for display
    matched.sort(key=lambda t: t[2])
    primary_period, primary_ema, primary_dist_pct = matched[0]
    bounce_label = "/".join(f"EMA{p}" for p, _, _ in sorted(matched, key=lambda t: t[0]))
    change_3d_pct = ((spot - last_n[0].open) / last_n[0].open * 100.0) if last_n[0].open > 0 else 0.0

    return {
        "ticker": ticker.upper(),
        "price": spot,
        "bounce_ema_label": bounce_label,
        "bounce_ema_period": primary_period,
        "bounce_ema_value": primary_ema,
        "dist_from_ema_pct": primary_dist_pct,
        "ema_20": ema_20,
        "ema_50": ema_50,
        "ema_200": ema_200,
        "change_3d_pct": change_3d_pct,
        "rsi_14": rsi_14,
        "avg_volume_20d": avg_vol_20d,
        "bounce_volume_ratio": bounce_vol_ratio,
    }, None


def run_stock_filter(
    tickers: Sequence[str],
    bars_map: dict[str, list[OHLCVBar]],
    cfg: ScreenerConfig,
    provider: MarketDataProvider,
    cache: MarketCacheStore | None,
    as_of_date: date,
    ticker_event_overrides: dict[str, list[MarketEvent]] | None = None,
    cached_events_map: dict[str, list[MarketEvent]] | None = None,
) -> tuple[list[StockCandidate], list[RejectionRecord], int]:
    """Run S&P 500 stock filter reusing Pass-1 OHLCV bars.

    Fetches market cap (and earnings when not already loaded) ONLY for tickers
    that survive all OHLCV technical & candle checks.
    """
    sf = cfg.stock_filter
    overrides = ticker_event_overrides or {}
    pre_events = cached_events_map or {}
    candidates: list[StockCandidate] = []
    rejections: list[RejectionRecord] = []
    scanned = 0

    for raw_ticker in tickers:
        ticker = raw_ticker.upper().strip()
        if not ticker or cfg.is_index_or_etf(ticker):
            continue
        scanned += 1
        bars = bars_map.get(ticker)
        if not bars:
            rejections.append(
                RejectionRecord("STOCK_FILTER", ticker, "STOCK", "STOCK_NO_OHLCV", "No OHLCV bars available")
            )
            continue

        snap, rej = evaluate_stock_technicals(ticker, bars, sf)
        if rej is not None or snap is None:
            if rej is not None:
                rejections.append(rej)
            continue

        # Condition 1: market cap >= min_market_cap_usd (SQLite cached; fetched only for survivors)
        mcap: float | None = None
        if cache is not None:
            mcap = cache.get_market_cap(
                ticker,
                max_age_days=sf.market_cap_cache_ttl_days,
                exclude_mock=(provider.name != "mock"),
            )
        if mcap is None:
            mcap = provider.get_market_cap(ticker)
            if mcap is not None and mcap > 0 and cache is not None:
                cache.upsert_market_cap(ticker, mcap, provider.name)

        if mcap is None or mcap <= 0:
            rejections.append(
                RejectionRecord(
                    "STOCK_FILTER", ticker, "STOCK", "MISSING_MARKET_CAP",
                    "Market cap unavailable from provider",
                )
            )
            continue
        if mcap < sf.min_market_cap_usd:
            rejections.append(
                RejectionRecord(
                    "STOCK_FILTER", ticker, "STOCK", "MARKET_CAP_UNDER_MIN",
                    f"mkt_cap=${mcap/1e9:.1f}B < ${sf.min_market_cap_usd/1e9:.0f}B",
                )
            )
            continue

        # Recommended filter: avoid entering swing right before earnings
        notes: list[str] = []
        if sf.block_earnings_within_days > 0:
            cutoff = as_of_date + timedelta(days=sf.block_earnings_within_days)
            ev_list = list(pre_events.get(ticker, []))
            if ticker not in pre_events:
                try:
                    ev_list.extend(provider.get_ticker_events(ticker))
                except Exception:
                    pass
            ev_list.extend(overrides.get(ticker, []))
            blocking_earn = next(
                (
                    ev
                    for ev in ev_list
                    if ev.event_type.upper() == "EARNINGS" and as_of_date <= ev.event_date <= cutoff
                ),
                None,
            )
            if blocking_earn is not None:
                rejections.append(
                    RejectionRecord(
                        "STOCK_FILTER", ticker, "STOCK", "STOCK_EARNINGS_SOON",
                        f"EARNINGS on {blocking_earn.event_date.isoformat()} (within {sf.block_earnings_within_days}d)",
                    )
                )
                continue

        if snap["bounce_volume_ratio"] >= 1.2:
            notes.append("VOL_SURGE")
        elif snap["bounce_volume_ratio"] < 0.70:
            notes.append("LOW_VOL")
        if snap["ema_20"] >= snap["ema_50"] >= snap["ema_200"]:
            notes.append("EMA_STACKED")
        if mcap >= 500_000_000_000.0:
            notes.append("MEGA_CAP")

        score = _compute_quality_score(
            dist_from_ema_pct=snap["dist_from_ema_pct"],
            max_dist_pct=sf.max_distance_above_ema_pct * 100.0,
            change_3d_pct=snap["change_3d_pct"],
            bounce_vol_ratio=snap["bounce_volume_ratio"],
            rsi_14=snap["rsi_14"],
            market_cap_usd=mcap,
        )
        candidates.append(
            StockCandidate(
                ticker=ticker,
                price=snap["price"],
                market_cap_usd=mcap,
                bounce_ema_label=snap["bounce_ema_label"],
                bounce_ema_value=snap["bounce_ema_value"],
                dist_from_ema_pct=snap["dist_from_ema_pct"],
                ema_20=snap["ema_20"],
                ema_50=snap["ema_50"],
                ema_200=snap["ema_200"],
                change_3d_pct=snap["change_3d_pct"],
                rsi_14=snap["rsi_14"],
                avg_volume_20d=snap["avg_volume_20d"],
                bounce_volume_ratio=snap["bounce_volume_ratio"],
                quality_score=score,
                notes=tuple(notes),
            )
        )

    candidates.sort(key=lambda c: (-c.quality_score, -c.market_cap_usd, c.ticker))
    return candidates, rejections, scanned
