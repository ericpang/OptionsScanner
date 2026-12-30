"""CLI integration tests."""

from __future__ import annotations

import re
from pathlib import Path

import main


def test_cli_dry_run_creates_timestamped_report(tmp_path: Path, monkeypatch) -> None:
    results_dir = tmp_path / "results"
    cache_db = tmp_path / "cache" / "test.db"
    cfg_path = tmp_path / "config.ini"
    cfg_path.write_text(
        f"""
[general]
default_universe = SPY,QQQ,NVDA,AVGO
default_strategies = sell_put,sell_put_spread,sell_call_spread
default_provider = mock
account_equity = 100000.0
cache_db_path = {cache_db.as_posix()}
events_file = events_calendar.json

[output]
results_dir = {results_dir.as_posix()}
date_pattern = %Y%m%d
timestamp_pattern = %H%M%S
filename_pattern = {{date}}_{{timestamp}}.txt
write_mode = overwrite
""",
        encoding="utf-8",
    )

    rc = main.main(
        [
            "--config",
            str(cfg_path),
            "--dry-run",
            "--universe",
            "SPY,QQQ,NVDA,AVGO",
        ]
    )
    assert rc == 0
    files = list(results_dir.glob("*.txt"))
    assert len(files) == 1
    assert re.match(r"^\d{8}_\d{6}\.txt$", files[0].name)
    text = files[0].read_text(encoding="utf-8")
    assert "=== SELL PUT" in text
    assert "=== SELL PUT SPREAD" in text
    assert "=== SELL CALL SPREAD" in text
    assert "Educational screening output only" in text


def test_dry_run_never_writes_to_disk_cache(tmp_path: Path) -> None:
    results_dir = tmp_path / "results"
    cache_db = tmp_path / "cache" / "prod_cache.db"
    cfg_path = tmp_path / "config.ini"
    cfg_path.write_text(
        f"""
[general]
default_universe = AAPL,MSFT
default_provider = mock
cache_db_path = {cache_db.as_posix()}
events_file = events_calendar.json

[output]
results_dir = {results_dir.as_posix()}
filename_pattern = {{date}}_{{timestamp}}.txt
""",
        encoding="utf-8",
    )
    rc = main.main(["--config", str(cfg_path), "--dry-run"])
    assert rc == 0
    assert not cache_db.exists()


def test_cache_store_blocks_mock_writes_to_disk_and_excludes_mock_reads(tmp_path: Path) -> None:
    from datetime import date
    from cache_store import MarketCacheStore
    from models import OHLCVBar

    db_path = tmp_path / "test_cache.db"
    bar_mock = OHLCVBar(date(2026, 12, 30), 100.0, 101.0, 99.0, 100.0, 1_000_000.0)
    bar_real = OHLCVBar(date(2026, 12, 29), 340.0, 345.0, 339.0, 343.4, 40_000_000.0)

    with MarketCacheStore(db_path) as store:
        store.upsert_ohlcv("AAPL", [bar_mock], source="mock")
        store.record_iv_snapshot("AAPL", date(2026, 12, 30), 0.25, 0.20, 100.0, "mock")
        store.upsert_market_cap("AAPL", 999.0, "mock")
        assert store.get_ohlcv("AAPL", exclude_mock=False) == []
        assert store.get_iv_history("AAPL", exclude_mock=False) == []
        assert store.get_market_cap("AAPL", exclude_mock=False) is None

        # Simulate a legacy polluted row written directly via SQL and confirm live reads ignore it
        with store._conn:
            store._conn.execute(
                """
                INSERT INTO ohlcv_bars (ticker, interval, bar_date, open, high, low, close, volume, source, updated_at)
                VALUES ('AAPL', '1d', '2026-12-30', 100, 101, 99, 100, 1000000, 'mock', '2026-12-30T00:00:00+00:00')
                """
            )
        store.upsert_ohlcv("AAPL", [bar_real], source="yfinance_fallback")
        assert store.get_latest_bar_date("AAPL", exclude_mock=True) == date(2026, 12, 29)
        assert [b.close for b in store.get_ohlcv("AAPL", exclude_mock=True)] == [343.4]
