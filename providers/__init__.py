"""Provider factory for decoupled market data feeds."""

from __future__ import annotations

from datetime import date

from config import ScreenerConfig
from providers.base import MarketDataProvider
from providers.mock_provider import MockMarketDataProvider
from providers.webull_provider import WebullSingaporeProvider
from providers.yfinance_fallback import YFinanceFallbackProvider


def create_provider(
    provider_name: str,
    cfg: ScreenerConfig,
    dry_run: bool = False,
    as_of_date: date | None = None,
) -> MarketDataProvider:
    """Instantiate the requested MarketDataProvider."""
    if dry_run:
        return MockMarketDataProvider(
            risk_free_rate=cfg.general.risk_free_rate,
            as_of_date=as_of_date,
        )

    key = provider_name.strip().lower()
    if key == "mock":
        return MockMarketDataProvider(
            risk_free_rate=cfg.general.risk_free_rate,
            as_of_date=as_of_date,
        )
    if key in {"webull", "webull_sg", "webull-sg"}:
        return WebullSingaporeProvider(
            cfg.webull_sg,
            risk_free_rate=cfg.general.risk_free_rate,
            ohlcv_batch_size=cfg.general.ohlcv_batch_size,
        )
    if key in {"yfinance-fallback", "yfinance_fallback", "yfinance"}:
        return YFinanceFallbackProvider(
            risk_free_rate=cfg.general.risk_free_rate,
            batch_size=cfg.general.ohlcv_batch_size,
        )

    raise ValueError(
        f"Unknown provider {provider_name!r}. Expected 'webull', 'mock', or 'yfinance-fallback'."
    )
