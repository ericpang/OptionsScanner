"""Tests for S&P 500 universe loader, Yahoo symbol normalization, and Stage-1A skip guarantee."""

from __future__ import annotations

from datetime import date, datetime, timezone
from pathlib import Path

import main
from config import ScreenerConfig
from filters import OptionsScreenerEngine
from models import StrategyType
from providers.mock_provider import MockMarketDataProvider
from providers.yfinance_fallback import _normalize_yf_symbol
from universe import load_sp500_tickers, parse_sp500_html


def test_parse_sp500_html_extracts_symbols_including_dot_classes() -> None:
    rows = [
        f"<tr><td>T{i:03d}</td><td>Company {i}</td></tr>" for i in range(400)
    ]
    rows[0] = "<tr><td>BRK.B</td><td>Berkshire Hathaway</td></tr>"
    rows[1] = "<tr><td>BF.B</td><td>Brown-Forman</td></tr>"
    rows[2] = "<tr><td>AAPL</td><td>Apple Inc.</td></tr>"
    html = (
        '<table id="constituents" class="wikitable">'
        "<tr><th>Symbol</th><th>Security</th></tr>"
        + "".join(rows)
        + "</table>"
    )
    tickers = parse_sp500_html(html)
    assert len(tickers) == 400
    assert tickers[:3] == ["BRK.B", "BF.B", "AAPL"]


def test_load_sp500_tickers_uses_fresh_cache_without_network(tmp_path: Path, monkeypatch) -> None:
    cache_file = tmp_path / "sp500_tickers.txt"
    sample = [f"SYM{i:03d}" for i in range(420)]
    cache_file.write_text("\n".join(sample) + "\n", encoding="utf-8")

    def _fail_get(*args, **kwargs):
        raise AssertionError("Should not hit network when cache is fresh!")

    monkeypatch.setattr("universe.requests.get", _fail_get)
    loaded = load_sp500_tickers(cache_path=cache_file, ttl_days=7, force_refresh=False)
    assert loaded == sample


def test_yfinance_symbol_normalization() -> None:
    assert _normalize_yf_symbol("BRK.B") == "BRK-B"
    assert _normalize_yf_symbol("bf.b") == "BF-B"
    assert _normalize_yf_symbol("SPX") == "^SPX"
    assert _normalize_yf_symbol("AAPL") == "AAPL"


def test_stage1a_prefilter_skips_option_chain_calls_for_failing_tickers() -> None:
    class SpyMockProvider(MockMarketDataProvider):
        def __init__(self, as_of_date: date) -> None:
            super().__init__(as_of_date=as_of_date)
            self.chain_calls: list[str] = []

        def get_option_chain(self, ticker: str, min_dte: int, max_dte: int, as_of_date: date):
            self.chain_calls.append(ticker.upper())
            return super().get_option_chain(ticker, min_dte, max_dte, as_of_date)

    as_of = date(2026, 12, 30)
    spy = SpyMockProvider(as_of_date=as_of)
    cfg = ScreenerConfig()
    engine = OptionsScreenerEngine(cfg, spy, macro_events=[], ticker_event_overrides={})

    # NVDA is below EMA200 -> MUST fail Stage-1A for SELL_PUT and NEVER hit get_option_chain
    res = engine.run(
        universe=["SPY", "NVDA"],
        strategies=[StrategyType.SELL_PUT],
        run_time_utc=datetime(2026, 12, 30, 15, 0, tzinfo=timezone.utc),
    )
    assert "NVDA" not in spy.chain_calls
    assert "SPY" in spy.chain_calls
    assert res.stage1a_survivor_count == 1
    assert any(
        r.ticker == "NVDA" and r.reason_code == "BELOW_EMA_200"
        for r in res.rejections
    )


def test_cli_dry_run_sp500_limit_with_cached_constituents(tmp_path: Path) -> None:
    sp500_file = tmp_path / "sp500_tickers.txt"
    tickers = ["SPY", "QQQ", "NVDA", "AVGO"] + [f"MOCK{i:03d}" for i in range(420)]
    sp500_file.write_text("\n".join(tickers) + "\n", encoding="utf-8")

    results_dir = tmp_path / "results"
    cache_db = tmp_path / "cache" / "test.db"
    cfg_path = tmp_path / "config.ini"
    cfg_path.write_text(
        f"""
[general]
default_universe = sp500
default_strategies = sell_put,sell_put_spread,sell_call_spread
default_provider = mock
account_equity = 100000.0
cache_db_path = {cache_db.as_posix()}
events_file = events_calendar.json
sp500_cache_file = {sp500_file.as_posix()}
sp500_cache_ttl_days = 7

[output]
results_dir = {results_dir.as_posix()}
date_pattern = %Y%m%d
timestamp_pattern = %H%M%S
filename_pattern = {{date}}_{{timestamp}}.txt
write_mode = overwrite
report_top_n_per_strategy = 5
""",
        encoding="utf-8",
    )

    rc = main.main(["--config", str(cfg_path), "--dry-run", "--limit", "10"])
    assert rc == 0
    files = list(results_dir.glob("*.txt"))
    assert len(files) == 1
    text = files[0].read_text(encoding="utf-8")
    assert "Stage-1A OHLCV Pre-Filter Survivors:" in text
