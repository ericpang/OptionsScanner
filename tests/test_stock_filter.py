"""Unit and integration tests for the S&P 500 large-cap EMA-bounce stock filter."""

from __future__ import annotations

import math
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import main
from config import ScreenerConfig, StockFilterConfig
from filters import OptionsScreenerEngine
from indicators import calc_ema, calc_ema_series, calc_rsi
from models import MarketEvent, OHLCVBar, StrategyType
from providers.mock_provider import MockMarketDataProvider
from reporter import format_report
from stock_filter import evaluate_stock_technicals, run_stock_filter


def _make_bullish_bounce_bars(count: int = 240, spot: float = 200.0) -> list[OHLCVBar]:
    """Build deterministic bars: uptrend (EMA50 > EMA200), pullback to EMA20/50, 3 bullish candles."""
    d0 = date(2026, 1, 1)
    closes: list[float] = [spot * 0.78]
    for i in range(1, count):
        if i < count - 12:
            drift = 0.00105
            osc = 0.005 * math.sin(i * 0.85) + 0.004 * math.cos(i * 1.47)
            closes.append(closes[-1] * math.exp(drift + osc))
        elif i < count - 3:
            closes.append(closes[-1] * 0.9945)
        else:
            closes.append(closes[-1] * 1.0085)

    scale = spot / closes[-1]
    closes = [c * scale for c in closes]
    bars: list[OHLCVBar] = []
    for i, c in enumerate(closes):
        prev = closes[i - 1] if i > 0 else c
        if i >= count - 3:
            o, lo, hi, vol = c * 0.994, c * 0.991, c * 1.002, 3_500_000.0
        elif i >= count - 5:
            o, lo, hi, vol = prev, min(prev, c) * 0.992, max(prev, c) * 1.004, 3_000_000.0
        else:
            o, lo, hi, vol = prev, min(prev, c) * 0.995, max(prev, c) * 1.005, 3_000_000.0
        bars.append(OHLCVBar(d0 + timedelta(days=i), o, hi, lo, c, vol))
    return bars


def test_calc_ema_series_and_rsi() -> None:
    closes = [100.0 + i * 0.5 + math.sin(i) for i in range(220)]
    series = calc_ema_series(closes, 200)
    assert len(series) == len(closes)
    assert series[198] is None
    assert series[199] is not None
    assert series[-1] is not None
    assert math.isclose(series[-1], calc_ema(closes, 200), rel_tol=1e-12)

    rsi_up = calc_rsi([100.0 + i for i in range(30)], period=14)
    assert rsi_up is not None and rsi_up > 95.0
    rsi_dn = calc_rsi([200.0 - i for i in range(30)], period=14)
    assert rsi_dn is not None and rsi_dn < 5.0


def test_stock_filter_passes_clean_ema_bounce_and_checks_market_cap_lazily() -> None:
    class SpyProvider(MockMarketDataProvider):
        def __init__(self) -> None:
            super().__init__(as_of_date=date(2026, 12, 30))
            self.mcap_calls: list[str] = []

        def get_market_cap(self, ticker: str) -> float | None:
            self.mcap_calls.append(ticker.upper())
            if ticker.upper() == "BIG":
                return 250_000_000_000.0
            if ticker.upper() == "SMALL":
                return 40_000_000_000.0
            return 300_000_000_000.0

    spy = SpyProvider()
    cfg = ScreenerConfig()
    good_bars = _make_bullish_bounce_bars()
    bad_bars = [
        OHLCVBar(b.date, b.open, b.high, b.low, b.close, b.volume)
        for b in good_bars
    ]
    # Make last candle bearish so technical check fails before get_market_cap()
    last = bad_bars[-1]
    bad_bars[-1] = OHLCVBar(last.date, last.close * 1.02, last.high, last.low, last.close, last.volume)

    cands, rejs, scanned = run_stock_filter(
        tickers=["BIG", "SMALL", "BADTECH", "SPY"],
        bars_map={"BIG": good_bars, "SMALL": good_bars, "BADTECH": bad_bars, "SPY": good_bars},
        cfg=cfg,
        provider=spy,
        cache=None,
        as_of_date=date(2026, 12, 30),
    )
    assert scanned == 3  # SPY skipped (index/ETF)
    assert [c.ticker for c in cands] == ["BIG"]
    assert "BADTECH" not in spy.mcap_calls  # lazy market cap lookup
    assert any(r.ticker == "SMALL" and r.reason_code == "MARKET_CAP_UNDER_MIN" for r in rejs)
    assert any(r.ticker == "BADTECH" and r.reason_code == "NOT_3_BULLISH_CANDLES" for r in rejs)


def test_stock_filter_rejects_below_ema200_extended_rsi_and_earnings() -> None:
    cfg = StockFilterConfig()
    # Below EMA 200
    falling = [
        OHLCVBar(date(2026, 1, 1) + timedelta(days=i), 200.0 - i * 0.3, 201.0 - i * 0.3, 199.0 - i * 0.3, 200.0 - i * 0.3, 2_000_000.0)
        for i in range(230)
    ]
    _, rej = evaluate_stock_technicals("DOWN", falling, cfg)
    assert rej is not None and rej.reason_code == "STOCK_BELOW_EMA_200"

    # Extended far above all EMAs (not bouncing near EMA)
    rocket = [
        OHLCVBar(date(2026, 1, 1) + timedelta(days=i), 100.0 + i * 1.5, 102.0 + i * 1.5, 100.0 + i * 1.5, 101.2 + i * 1.5, 2_000_000.0)
        for i in range(230)
    ]
    _, rej2 = evaluate_stock_technicals("ROCKET", rocket, cfg)
    assert rej2 is not None and rej2.reason_code == "NOT_BOUNCING_NEAR_EMA"

    # Imminent earnings within 14d blocks otherwise-valid stock
    good_bars = _make_bullish_bounce_bars()
    as_of = date(2026, 12, 30)
    earn_overrides = {"AAPL": [MarketEvent(as_of + timedelta(days=7), "EARNINGS", "AAPL", "Q1")]}
    cands, rejs, _ = run_stock_filter(
        tickers=["AAPL"],
        bars_map={"AAPL": good_bars},
        cfg=ScreenerConfig(),
        provider=MockMarketDataProvider(as_of_date=as_of),
        cache=None,
        as_of_date=as_of,
        ticker_event_overrides=earn_overrides,
    )
    assert cands == []
    assert any(r.reason_code == "STOCK_EARNINGS_SOON" for r in rejs)


def test_stock_filter_renders_below_options_scanner() -> None:
    cfg = ScreenerConfig()
    run_utc = datetime(2026, 12, 30, 15, 0, tzinfo=timezone.utc)
    provider = MockMarketDataProvider(as_of_date=run_utc.date())
    engine = OptionsScreenerEngine(cfg, provider, macro_events=[], ticker_event_overrides={})
    res = engine.run(
        universe=["SPY", "NVDA", "AAPL", "MSFT", "SMALLCAP"],
        strategies=[StrategyType.SELL_PUT, StrategyType.SELL_PUT_SPREAD, StrategyType.SELL_CALL_SPREAD],
        run_time_utc=run_utc,
    )
    assert {s.ticker for s in res.stock_candidates} == {"AAPL", "MSFT"}
    text = format_report(res, cfg)
    idx_calls = text.index("=== SELL CALL SPREAD")
    idx_stocks = text.index("3. S&P 500 STOCKS FILTER")
    idx_audit = text.index("4. AUDIT / REJECTION SUMMARY")
    assert idx_calls < idx_stocks < idx_audit
    assert "FILTERED STOCKS (2):" in text
    assert "AAPL,MSFT" in text


def test_cli_stocks_only_skips_option_chains(tmp_path: Path) -> None:
    results_dir = tmp_path / "results"
    cache_db = tmp_path / "cache" / "test.db"
    cfg_path = tmp_path / "config.ini"
    cfg_path.write_text(
        f"""
[general]
default_universe = AAPL,MSFT,SMALLCAP
default_provider = mock
cache_db_path = {cache_db.as_posix()}
events_file = events_calendar.json

[output]
results_dir = {results_dir.as_posix()}
filename_pattern = {{date}}_{{timestamp}}.txt

[stock_filter]
enabled = true
min_market_cap_usd = 100000000000
""",
        encoding="utf-8",
    )
    rc = main.main(["--config", str(cfg_path), "--dry-run", "--stocks-only"])
    assert rc == 0
    files = list(results_dir.glob("*.txt"))
    assert len(files) == 1
    content = files[0].read_text(encoding="utf-8")
    assert "3. S&P 500 STOCKS FILTER" in content
    assert "AAPL,MSFT" in content
