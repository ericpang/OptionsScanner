"""Unit tests for WebullSingaporeProvider wired to the local Webull OpenAPI SDK."""

from __future__ import annotations

from datetime import date, datetime, timezone
from types import SimpleNamespace

import pytest

from config import WebullSGConfig
from models import MarketEvent, OHLCVBar
from providers.base import ProviderAuthError
from providers.webull_provider import WebullSingaporeProvider, _RateLimiter, _normalize_endpoint_host


class _FakeResponse:
    def __init__(self, status_code: int, payload):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        return self._payload


class _FakeDataClient:
    def __init__(self) -> None:
        self.contract_pages: list[dict] = []
        self.contract_calls: list[dict] = []
        self.snapshot_batches: list[list[str]] = []
        self.bars_response = _FakeResponse(200, {})
        self.earnings_response = _FakeResponse(200, [])
        self.dividend_response = _FakeResponse(200, [])

        self.instrument = SimpleNamespace(list_option_contracts=self._list_contracts)
        self.option_market_data = SimpleNamespace(get_option_snapshot=self._get_snapshot)
        self.market_data = SimpleNamespace(get_batch_history_bar=self._get_batch_bars)
        self.fundamentals = SimpleNamespace(
            get_earnings_calendar=lambda sym, cat: self.earnings_response,
            get_dividend_calendar=lambda sym, cat: self.dividend_response,
        )

    def _list_contracts(self, **kwargs):
        self.contract_calls.append(kwargs)
        key = kwargs.get("pagination_key")
        idx = int(key) if key is not None else 0
        if idx < len(self.contract_pages):
            return _FakeResponse(200, self.contract_pages[idx])
        return _FakeResponse(200, {"data": []})

    def _get_snapshot(self, symbols, category):
        assert category == "US_OPTION"
        assert len(symbols) <= 20
        self.snapshot_batches.append(list(symbols))
        return _FakeResponse(
            200,
            {
                "data": [
                    {
                        "symbol": sym,
                        "bid_price": "1.20",
                        "ask_price": "1.26",
                        "volume": "850",
                        "position": "2400",
                        "implied_volatility": "0.28",
                        "delta": "-0.18",
                        "gamma": "0.02",
                        "theta": "-0.05",
                        "vega": "0.11",
                    }
                    for sym in symbols
                ]
            },
        )

    def _get_batch_bars(self, **kwargs):
        return self.bars_response


def test_normalize_endpoint_host_strips_scheme_and_path() -> None:
    assert _normalize_endpoint_host("https://api.webull.com.sg/") == "api.webull.com.sg"
    assert _normalize_endpoint_host("http://api.webull.com.sg/foo") == "api.webull.com.sg"
    assert _normalize_endpoint_host("api.webull.com.sg") == "api.webull.com.sg"


def test_missing_credentials_raise_provider_auth_error() -> None:
    cfg = WebullSGConfig(app_key="", app_secret="")
    with pytest.raises(ProviderAuthError):
        WebullSingaporeProvider(cfg)


def test_get_option_chain_paginates_filters_and_chunks_snapshots() -> None:
    fake = _FakeDataClient()
    as_of = date(2026, 12, 30)

    # Create 25 tradable contracts across 2 pages + 1 non-tradable + 1 out-of-DTE
    page1_items = [
        {
            "symbol": f"AAPL270108P{180 + i:05d}000",
            "expiration_date": "2027-01-08",  # DTE=9
            "option_type": "PUT",
            "strike_price": str(180 + i),
            "tradable_status": "OC",
        }
        for i in range(15)
    ]
    page1_items.append(
        {
            "symbol": "AAPL270108P00175000",
            "expiration_date": "2027-01-08",
            "option_type": "PUT",
            "strike_price": "175",
            "tradable_status": "NT",  # non-tradable -> must skip
        }
    )
    page2_items = [
        {
            "symbol": f"AAPL270108P{195 + i:05d}000",
            "expiration_date": "2027-01-08",  # DTE=9
            "option_type": "PUT",
            "strike_price": str(195 + i),
            "tradable_status": "OC",
        }
        for i in range(10)
    ]
    page2_items.append(
        {
            "symbol": "AAPL270319P00190000",
            "expiration_date": "2027-03-19",  # DTE=79 -> outside [5, 14]
            "option_type": "PUT",
            "strike_price": "190",
            "tradable_status": "OC",
        }
    )
    fake.contract_pages = [
        {"data": page1_items, "pagination_key": "1"},
        {"data": page2_items},
    ]

    cfg = WebullSGConfig(option_snapshot_batch_size=20, option_snapshot_rpm=6000)
    provider = WebullSingaporeProvider(cfg, data_client=fake, rate_limiter=_RateLimiter(6000))
    provider._spot_cache["AAPL"] = 200.0

    chain = provider.get_option_chain("AAPL", min_dte=5, max_dte=14, as_of_date=as_of)

    assert len(fake.contract_calls) == 2
    assert len(fake.snapshot_batches) == 2
    assert len(fake.snapshot_batches[0]) == 20
    assert len(fake.snapshot_batches[1]) == 5
    assert len(chain) == 25
    c0 = chain[0]
    assert c0.bid == 1.20
    assert c0.ask == 1.26
    assert c0.volume == 850
    assert c0.open_interest == 2400
    assert c0.iv == 0.28
    assert c0.delta == -0.18


def test_get_ohlcv_bulk_parses_webull_bars_and_falls_back_on_error() -> None:
    fake = _FakeDataClient()
    fake.bars_response = _FakeResponse(
        200,
        {
            "data": [
                {
                    "symbol": "AAPL",
                    "bars": [
                        # 2026-12-30 15:00:00 UTC == 2026-12-30 10:00:00 EST
                        {"time": int(datetime(2026, 12, 30, 15, 0, tzinfo=timezone.utc).timestamp() * 1000), "open": "210.0", "high": "212.5", "low": "209.0", "close": "211.5", "volume": "50000000"},
                        {"time": "2026-12-29", "open": "208.0", "high": "210.5", "low": "207.0", "close": "210.0", "volume": "48000000"},
                    ],
                }
            ]
        },
    )
    cfg = WebullSGConfig(use_yfinance_ohlcv_fallback=False)
    provider = WebullSingaporeProvider(cfg, data_client=fake)
    bulk = provider.get_ohlcv_bulk(["AAPL"], lookback_days=20)
    assert "AAPL" in bulk
    assert len(bulk["AAPL"]) == 2
    assert bulk["AAPL"][0].date == date(2026, 12, 29)
    assert bulk["AAPL"][1].close == 211.5
    assert provider._spot_cache["AAPL"] == 211.5

    # Test fallback on HTTP error when enabled
    fake.bars_response = _FakeResponse(403, {"message": "forbidden"})
    cfg_fb = WebullSGConfig(use_yfinance_ohlcv_fallback=True)
    provider_fb = WebullSingaporeProvider(cfg_fb, data_client=fake)
    expected_bar = OHLCVBar(date(2026, 12, 29), 100.0, 102.0, 99.0, 101.0, 1_000_000.0)
    provider_fb._ohlcv_fallback.get_ohlcv_bulk = lambda syms, lookback_days=300: {"MSFT": [expected_bar]}  # type: ignore[method-assign]
    out_fb = provider_fb.get_ohlcv_bulk(["MSFT"])
    assert out_fb["MSFT"] == [expected_bar]
    assert provider_fb.warnings


def test_get_ticker_events_parses_earnings_and_dividends() -> None:
    fake = _FakeDataClient()
    fake.earnings_response = _FakeResponse(
        200,
        {
            "data": [
                {"report_date": "2026-10-29", "eps_actual": "1.64"},  # past -> skip
                {"report_date": "2027-01-28", "eps_actual": None},  # upcoming -> keep
            ]
        },
    )
    fake.dividend_response = _FakeResponse(
        200,
        {"data": [{"ex_dividend_date": "2027-02-07"}]},
    )
    provider = WebullSingaporeProvider(WebullSGConfig(use_yfinance_ohlcv_fallback=False), data_client=fake)
    events = provider.get_ticker_events("AAPL")
    assert len(events) == 2
    assert (events[0].event_type, events[0].event_date) == ("EARNINGS", date(2027, 1, 28))
    assert (events[1].event_type, events[1].event_date) == ("EX_DIVIDEND", date(2027, 2, 7))


def test_get_ticker_events_merges_yfinance_earnings_when_webull_earnings_missing() -> None:
    fake = _FakeDataClient()
    fake.earnings_response = _FakeResponse(403, {"message": "not subscribed"})
    fake.dividend_response = _FakeResponse(
        200,
        {"data": [{"ex_dividend_date": "2027-02-07"}]},
    )
    provider = WebullSingaporeProvider(WebullSGConfig(use_yfinance_ohlcv_fallback=True), data_client=fake)
    provider._ohlcv_fallback.get_ticker_events = lambda sym: [  # type: ignore[method-assign]
        MarketEvent(date(2027, 1, 29), "EARNINGS", sym, "yfinance calendar"),
        MarketEvent(date(2027, 2, 7), "EX_DIVIDEND", sym, "yfinance calendar"),
    ]
    events = provider.get_ticker_events("AAPL")
    assert {(e.event_type, e.event_date) for e in events} == {
        ("EX_DIVIDEND", date(2027, 2, 7)),
        ("EARNINGS", date(2027, 1, 29)),
    }


def test_option_snapshot_403_trips_circuit_breaker() -> None:
    from providers.base import ProviderError

    fake = _FakeDataClient()
    as_of = date(2026, 12, 30)
    fake.contract_pages = [
        {
            "data": [
                {
                    "symbol": "AAPL270129P00300000",
                    "expiration_date": "2027-01-29",
                    "option_type": "PUT",
                    "strike_price": "300",
                    "tradable_status": "OC",
                }
            ]
        }
    ]
    snap_calls = 0

    def _forbidden_snapshot(symbols, category):
        nonlocal snap_calls
        snap_calls += 1
        return _FakeResponse(403, {"error_code": "MARKET_DATA_NOT_SUBSCRIBED"})

    fake.option_market_data = SimpleNamespace(get_option_snapshot=_forbidden_snapshot)
    provider = WebullSingaporeProvider(
        WebullSGConfig(option_snapshot_rpm=6000),
        data_client=fake,
        rate_limiter=_RateLimiter(6000),
    )

    with pytest.raises(ProviderError, match="US_OPTION_NOT_SUBSCRIBED"):
        provider.get_option_chain("AAPL", 21, 50, as_of)
    # Second ticker must fail fast without hitting list_option_contracts or get_option_snapshot again
    with pytest.raises(ProviderError, match="US_OPTION_NOT_SUBSCRIBED"):
        provider.get_option_chain("MSFT", 21, 50, as_of)
    assert snap_calls == 1
    assert len(fake.contract_calls) == 1
    assert any("US_OPTION" in w for w in provider.warnings)


def test_stock_bars_403_trips_circuit_breaker_and_routes_to_fallback() -> None:
    fake = _FakeDataClient()
    bar_calls = 0

    def _forbidden_bars(**kwargs):
        nonlocal bar_calls
        bar_calls += 1
        return _FakeResponse(403, {"error_code": "MARKET_DATA_NOT_SUBSCRIBED"})

    fake.market_data = SimpleNamespace(get_batch_history_bar=_forbidden_bars)
    provider = WebullSingaporeProvider(
        WebullSGConfig(bars_batch_size=1, use_yfinance_ohlcv_fallback=True),
        data_client=fake,
    )
    sample = OHLCVBar(date(2026, 12, 29), 100.0, 102.0, 99.0, 101.0, 1_000_000.0)
    provider._ohlcv_fallback.get_ohlcv_bulk = lambda syms, lookback_days=300: {s: [sample] for s in syms}  # type: ignore[method-assign]

    out = provider.get_ohlcv_bulk(["AAPL", "MSFT", "AVGO"])
    assert bar_calls == 1  # subsequent chunks bypassed Webull immediately
    assert set(out.keys()) == {"AAPL", "MSFT", "AVGO"}
    assert provider.warnings
