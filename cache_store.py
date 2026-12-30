"""SQLite local cache for OHLCV bars, rolling daily IV snapshots, and stock fundamentals."""

from __future__ import annotations

import os
import sqlite3
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Sequence

from models import OHLCVBar


class MarketCacheStore:
    """Lightweight stdlib sqlite3 cache (avoids pyarrow/Parquet dependency on Windows).

    Defense-in-depth: rows with `source == 'mock'` are never persisted to an on-disk
    database, and live read queries exclude `source = 'mock'` by default.
    """

    def __init__(self, db_path: str | Path = "cache/market_cache.db") -> None:
        self.db_path = Path(db_path)
        self._is_memory = str(self.db_path) == ":memory:"
        if not self._is_memory:
            os.makedirs(self.db_path.parent, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path))
        self._init_schema()

    def _allow_write(self, source: str) -> bool:
        if not self._is_memory and source.strip().lower() == "mock":
            return False
        return True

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
                    source TEXT NOT NULL DEFAULT 'unknown',
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (ticker, interval, bar_date)
                )
                """
            )
            # Safe migration for pre-existing databases created before `source` column existed
            cols = {
                row[1]
                for row in self._conn.execute("PRAGMA table_info(ohlcv_bars)").fetchall()
            }
            if "source" not in cols:
                self._conn.execute(
                    "ALTER TABLE ohlcv_bars ADD COLUMN source TEXT NOT NULL DEFAULT 'unknown'"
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
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS stock_fundamentals (
                    ticker TEXT PRIMARY KEY,
                    market_cap_usd REAL NOT NULL,
                    source TEXT NOT NULL,
                    updated_at TEXT NOT NULL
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
        source: str = "unknown",
    ) -> None:
        if not bars or not self._allow_write(source):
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
                source,
                now_iso,
            )
            for bar in bars
        ]
        with self._conn:
            self._conn.executemany(
                """
                INSERT INTO ohlcv_bars
                    (ticker, interval, bar_date, open, high, low, close, volume, source, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(ticker, interval, bar_date) DO UPDATE SET
                    open = excluded.open,
                    high = excluded.high,
                    low = excluded.low,
                    close = excluded.close,
                    volume = excluded.volume,
                    source = excluded.source,
                    updated_at = excluded.updated_at
                """,
                rows,
            )

    def get_ohlcv(
        self,
        ticker: str,
        limit: int = 300,
        interval: str = "1d",
        exclude_mock: bool = True,
    ) -> list[OHLCVBar]:
        sym = ticker.upper().strip()
        if exclude_mock:
            cur = self._conn.execute(
                """
                SELECT bar_date, open, high, low, close, volume
                FROM ohlcv_bars
                WHERE ticker = ? AND interval = ? AND LOWER(source) != 'mock'
                ORDER BY bar_date DESC
                LIMIT ?
                """,
                (sym, interval, int(limit)),
            )
        else:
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

    def get_latest_bar_date(
        self,
        ticker: str,
        interval: str = "1d",
        exclude_mock: bool = True,
    ) -> date | None:
        sym = ticker.upper().strip()
        if exclude_mock:
            cur = self._conn.execute(
                """
                SELECT MAX(bar_date)
                FROM ohlcv_bars
                WHERE ticker = ? AND interval = ? AND LOWER(source) != 'mock'
                """,
                (sym, interval),
            )
        else:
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
        if not self._allow_write(source):
            return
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

    def get_iv_history(
        self,
        ticker: str,
        limit: int = 252,
        exclude_mock: bool = True,
    ) -> list[float]:
        """Return chronological list of cached ATM IV decimals (up to limit days)."""
        sym = ticker.upper().strip()
        if exclude_mock:
            cur = self._conn.execute(
                """
                SELECT atm_iv
                FROM iv_snapshots
                WHERE ticker = ? AND LOWER(source) != 'mock'
                ORDER BY snap_date DESC
                LIMIT ?
                """,
                (sym, int(limit)),
            )
        else:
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

    def upsert_market_cap(self, ticker: str, market_cap_usd: float, source: str) -> None:
        if not self._allow_write(source):
            return
        now_iso = datetime.now(timezone.utc).isoformat()
        sym = ticker.upper().strip()
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO stock_fundamentals (ticker, market_cap_usd, source, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(ticker) DO UPDATE SET
                    market_cap_usd = excluded.market_cap_usd,
                    source = excluded.source,
                    updated_at = excluded.updated_at
                """,
                (sym, float(market_cap_usd), source, now_iso),
            )

    def get_market_cap(
        self,
        ticker: str,
        max_age_days: int = 7,
        exclude_mock: bool = True,
    ) -> float | None:
        sym = ticker.upper().strip()
        if exclude_mock:
            cur = self._conn.execute(
                """
                SELECT market_cap_usd, updated_at
                FROM stock_fundamentals
                WHERE ticker = ? AND LOWER(source) != 'mock'
                """,
                (sym,),
            )
        else:
            cur = self._conn.execute(
                """
                SELECT market_cap_usd, updated_at
                FROM stock_fundamentals
                WHERE ticker = ?
                """,
                (sym,),
            )
        row = cur.fetchone()
        if not row:
            return None
        try:
            updated = datetime.fromisoformat(str(row[1]))
            if updated.tzinfo is None:
                updated = updated.replace(tzinfo=timezone.utc)
            if datetime.now(timezone.utc) - updated > timedelta(days=max(0, max_age_days)):
                return None
        except ValueError:
            return None
        return float(row[0])
