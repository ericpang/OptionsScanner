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
