"""SQLite local cache for OHLCV bars and rolling daily IV snapshots."""

from __future__ import annotations

import os
import sqlite3
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Sequence

from models import OHLCVBar


class MarketCacheStore:
    """Lightweight stdlib sqlite3 cache (avoids pyarrow/Parquet dependency on Windows)."""

    def __init__(self, db_path: str | Path = "cache/market_cache.db") -> None:
        self.db_path = Path(db_path)
        if str(self.db_path) != ":memory:":
            os.makedirs(self.db_path.parent, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path))
        self._init_schema()

    def _init_schema(self) -> None:
        with self._conn:
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS ohlcv_bars (
                    ticker TEXT NOT NULL,
                    interval TEXT NOT NULL,
                    bar_date TEXT NOT NULL,
                    open REAL NOT NULL,
                    high REAL NOT NULL,
                    low REAL NOT NULL,
                    close REAL NOT NULL,
                    volume REAL NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (ticker, interval, bar_date)
                )
                """
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS iv_snapshots (
                    ticker TEXT NOT NULL,
                    snap_date TEXT NOT NULL,
                    atm_iv REAL NOT NULL,
                    rv_20d REAL NOT NULL,
                    spot REAL NOT NULL,
                    source TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (ticker, snap_date)
                )
                """
            )

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> "MarketCacheStore":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def upsert_ohlcv(
        self,
        ticker: str,
        bars: Sequence[OHLCVBar],
        interval: str = "1d",
    ) -> None:
        if not bars:
            return
        now_iso = datetime.now(timezone.utc).isoformat()
        sym = ticker.upper().strip()
        rows = [
            (
                sym,
                interval,
                bar.date.isoformat(),
                float(bar.open),
                float(bar.high),
                float(bar.low),
                float(bar.close),
                float(bar.volume),
                now_iso,
            )
            for bar in bars
        ]
        with self._conn:
            self._conn.executemany(
                """
                INSERT INTO ohlcv_bars
                    (ticker, interval, bar_date, open, high, low, close, volume, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(ticker, interval, bar_date) DO UPDATE SET
                    open = excluded.open,
                    high = excluded.high,
                    low = excluded.low,
                    close = excluded.close,
                    volume = excluded.volume,
                    updated_at = excluded.updated_at
                """,
                rows,
            )

    def get_ohlcv(
        self,
        ticker: str,
        limit: int = 300,
        interval: str = "1d",
    ) -> list[OHLCVBar]:
        sym = ticker.upper().strip()
        cur = self._conn.execute(
            """
            SELECT bar_date, open, high, low, close, volume
            FROM ohlcv_bars
            WHERE ticker = ? AND interval = ?
            ORDER BY bar_date DESC
            LIMIT ?
            """,
            (sym, interval, int(limit)),
        )
        rows = cur.fetchall()
        rows.reverse()
        return [
            OHLCVBar(
                date=date.fromisoformat(r[0]),
                open=float(r[1]),
                high=float(r[2]),
                low=float(r[3]),
                close=float(r[4]),
                volume=float(r[5]),
            )
            for r in rows
        ]

    def get_latest_bar_date(self, ticker: str, interval: str = "1d") -> date | None:
        sym = ticker.upper().strip()
        cur = self._conn.execute(
            """
            SELECT MAX(bar_date)
            FROM ohlcv_bars
            WHERE ticker = ? AND interval = ?
            """,
            (sym, interval),
        )
        row = cur.fetchone()
        if not row or not row[0]:
            return None
        return date.fromisoformat(str(row[0]))

    def record_iv_snapshot(
        self,
        ticker: str,
        snap_date: date,
        atm_iv: float,
        rv_20d: float,
        spot: float,
        source: str,
    ) -> None:
        now_iso = datetime.now(timezone.utc).isoformat()
        sym = ticker.upper().strip()
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO iv_snapshots
                    (ticker, snap_date, atm_iv, rv_20d, spot, source, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(ticker, snap_date) DO UPDATE SET
                    atm_iv = excluded.atm_iv,
                    rv_20d = excluded.rv_20d,
                    spot = excluded.spot,
                    source = excluded.source,
                    updated_at = excluded.updated_at
                """,
                (sym, snap_date.isoformat(), float(atm_iv), float(rv_20d), float(spot), source, now_iso),
            )

    def get_iv_history(self, ticker: str, limit: int = 252) -> list[float]:
        """Return chronological list of cached ATM IV decimals (up to limit days)."""
        sym = ticker.upper().strip()
        cur = self._conn.execute(
            """
            SELECT atm_iv
            FROM iv_snapshots
            WHERE ticker = ?
            ORDER BY snap_date DESC
            LIMIT ?
            """,
            (sym, int(limit)),
        )
        rows = cur.fetchall()
        rows.reverse()
        return [float(r[0]) for r in rows]
