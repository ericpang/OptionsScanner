"""Abstract market data provider interface and shared exceptions."""

from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import date
from typing import Sequence

from models import MarketEvent, OHLCVBar, OptionContract


class ProviderError(RuntimeError):
    """Base error for market data provider failures."""


class ProviderAuthError(ProviderError):
    """Raised when required broker API credentials or entitlements are missing."""


class ProviderNotConfiguredError(ProviderError):
    """Raised when a stubbed/entitlement-gated endpoint is invoked without live wiring."""


class MarketDataProvider(ABC):
    """Decoupled interface for OHLCV history, live option chains, and ticker events."""

    name: str = "base"
    is_live_chain_safe: bool = False

    def __init__(self) -> None:
        self.warnings: list[str] = []

    @abstractmethod
    def get_ohlcv(self, ticker: str, lookback_days: int = 300) -> list[OHLCVBar]:
        """Return chronological daily OHLCV bars."""

    def get_ohlcv_bulk(
        self,
        tickers: Sequence[str],
        lookback_days: int = 300,
    ) -> dict[str, list[OHLCVBar]]:
        """Fetch OHLCV bars for multiple tickers; per-ticker errors are skipped cleanly."""
        out: dict[str, list[OHLCVBar]] = {}
        for ticker in tickers:
            sym = ticker.upper().strip()
            try:
                bars = self.get_ohlcv(sym, lookback_days=lookback_days)
                if bars:
                    out[sym] = bars
            except ProviderError:
                continue
        return out

    @abstractmethod
    def get_spot_price(self, ticker: str) -> float:
        """Return latest spot/close price for the underlying ticker."""

    @abstractmethod
    def get_option_chain(
        self,
        ticker: str,
        min_dte: int,
        max_dte: int,
        as_of_date: date,
    ) -> list[OptionContract]:
        """Return option contracts with expiration DTE inside [min_dte, max_dte]."""

    @abstractmethod
    def get_ticker_events(self, ticker: str) -> list[MarketEvent]:
        """Return known ticker-specific events (EARNINGS, EX_DIVIDEND)."""

    def get_market_cap(self, ticker: str) -> float | None:
        """Return underlying market capitalization in USD, or None if unavailable/ETF."""
        return None
