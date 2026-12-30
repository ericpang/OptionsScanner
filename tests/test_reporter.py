"""Unit tests for timestamped report naming, POP grouping layout, and write/append modes."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path

from config import ScreenerConfig
from filters import OptionsScreenerEngine
from models import StrategyType
from providers.mock_provider import MockMarketDataProvider
from reporter import build_output_path, format_report, write_report


def test_default_output_filename_uses_sgt_date_and_timestamp() -> None:
    cfg = ScreenerConfig()
    # 2026-12-30 02:05:09 UTC == 2026-12-30 10:05:09 SGT
    run_utc = datetime(2026, 12, 30, 2, 5, 9, tzinfo=timezone.utc)
    out = build_output_path(cfg.output, run_utc, display_tz="Asia/Singapore")
    assert out.parent.name == "results"
    assert out.name == "20261230_100509.txt"
    assert re.match(r"^\d{8}_\d{6}\.txt$", out.name)


def test_report_groups_strategies_in_required_order_with_disclaimer() -> None:
    cfg = ScreenerConfig()
    run_utc = datetime(2026, 12, 30, 15, 0, 0, tzinfo=timezone.utc)
    provider = MockMarketDataProvider(as_of_date=run_utc.date())
    engine = OptionsScreenerEngine(cfg, provider, macro_events=[], ticker_event_overrides={})
    result = engine.run(
        universe=["SPY", "NVDA", "AVGO"],
        strategies=[
            StrategyType.SELL_PUT,
            StrategyType.SELL_PUT_SPREAD,
            StrategyType.SELL_CALL_SPREAD,
        ],
        run_time_utc=run_utc,
    )
    text = format_report(result, cfg)

    idx_put = text.index("=== SELL PUT (Ranked by Descending POP%)")
    idx_ps = text.index("=== SELL PUT SPREAD (Ranked by Descending POP%)")
    idx_cs = text.index("=== SELL CALL SPREAD (Ranked by Descending POP%)")
    assert idx_put < idx_ps < idx_cs
    assert "UTC" in text and "SGT" in text and "ET" in text
    assert "Educational screening output only; not financial or tax advice." in text


def test_write_report_overwrite_and_append_are_idempotent(tmp_path: Path) -> None:
    target = tmp_path / "custom_report.txt"
    write_report("RUN 1\n", target, append=False)
    assert target.read_text(encoding="utf-8") == "RUN 1\n"

    write_report("RUN 2\n", target, append=False)
    assert target.read_text(encoding="utf-8") == "RUN 2\n"

    write_report("RUN 3\n", target, append=True)
    content = target.read_text(encoding="utf-8")
    assert "RUN 2" in content and "RUN 3" in content


def test_report_appends_filtered_tickers_csv_at_end() -> None:
    cfg = ScreenerConfig()
    run_utc = datetime(2026, 12, 30, 15, 0, 0, tzinfo=timezone.utc)
    provider = MockMarketDataProvider(as_of_date=run_utc.date())
    engine = OptionsScreenerEngine(cfg, provider, macro_events=[], ticker_event_overrides={})
    result = engine.run(
        universe=["SPY", "NVDA", "AVGO"],
        strategies=[
            StrategyType.SELL_PUT,
            StrategyType.SELL_PUT_SPREAD,
            StrategyType.SELL_CALL_SPREAD,
        ],
        run_time_utc=run_utc,
    )
    text = format_report(result, cfg).rstrip("\n")
    last_two = text.splitlines()[-2:]
    assert last_two[0] == "FILTERED TICKERS (3):"
    assert last_two[1] == "AVGO,NVDA,SPY"

    # Empty result case
    empty_res = engine.run(
        universe=["SPY"],
        strategies=[],
        run_time_utc=run_utc,
    )
    empty_lines = format_report(empty_res, cfg).rstrip("\n").splitlines()[-2:]
    assert empty_lines[0] == "FILTERED TICKERS (0):"
    assert empty_lines[1] == "(none)"
