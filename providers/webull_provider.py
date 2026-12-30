"""Webull Singapore OpenAPI provider wired to the official local Python SDK.

Uses `webull.core.client.ApiClient` and `webull.data.data_client.DataClient`:
- Stock historical bars : `data_client.market_data.get_batch_history_bar`
- Option contract list  : `data_client.instrument.list_option_contracts`
- Option live snapshots : `data_client.option_market_data.get_option_snapshot` (max 20/req, 60 rpm)
- Earnings / Dividends  : `data_client.fundamentals.get_earnings_calendar` /
                          `get_dividend_calendar`

Note: Live US options data via Webull Singapore OpenAPI requires an approved App Key/Secret
(`.env`) and active OPRA Real-Time Non-Display market data entitlement on the API App Key.
"""

from __future__ import annotations

import logging
import math
import os
import sys
import threading
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Sequence
from zoneinfo import ZoneInfo

from config import WebullSGConfig
from models import MarketEvent, OHLCVBar, OptionContract
from providers.base import (
    MarketDataProvider,
    ProviderAuthError,
    ProviderError,
    ProviderNotConfiguredError,
)
from providers.yfinance_fallback import YFinanceFallbackProvider

_US_ET = ZoneInfo("America/New_York")
_SDK_DIR = Path(__file__).resolve().parent.parent / "webull-openapi-python-sdk-main"
_MAX_CONTRACT_PAGES = 20


def _ensure_webull_importable() -> None:
    try:
        import webull  # noqa: F401
        return
    except ImportError:
        if _SDK_DIR.is_dir() and str(_SDK_DIR) not in sys.path:
            sys.path.insert(0, str(_SDK_DIR))


def _normalize_endpoint_host(raw: str) -> str:
    """Strip http(s):// prefix and trailing slashes so SDK Response does not double-prefix."""
    host = raw.strip()
    if host.lower().startswith("https://"):
        host = host[8:]
    elif host.lower().startswith("http://"):
        host = host[7:]
    host = host.split("/", 1)[0].strip()
    return host


def _safe_float(val: Any, default: float | None = None) -> float | None:
    if val is None or val == "":
        return default
    try:
        f = float(val)
        return default if (math.isnan(f) or math.isinf(f)) else f
    except (TypeError, ValueError):
        return default


def _safe_int(val: Any, default: int = 0) -> int:
    f = _safe_float(val, default=None)
    return default if f is None else int(f)


def _parse_date(val: Any) -> date | None:
    if val is None or val == "":
        return None
    if isinstance(val, datetime):
        return val.astimezone(_US_ET).date() if val.tzinfo else val.date()
    if isinstance(val, date):
        return val
    # Numeric epoch timestamp (ms or s)
    if isinstance(val, (int, float)):
        ts = float(val)
        if ts > 1e11:
            ts /= 1000.0
        if ts > 1e8:
            return datetime.fromtimestamp(ts, tz=timezone.utc).astimezone(_US_ET).date()
        return None
    s = str(val).strip()
    if not s:
        return None
    if s.isdigit():
        return _parse_date(int(s))
    try:
        return date.fromisoformat(s[:10])
    except ValueError:
        pass
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return dt.astimezone(_US_ET).date() if dt.tzinfo else dt.date()
    except ValueError:
        return None


def _unwrap_payload(payload: Any) -> Any:
    """Unwrap common Webull response envelopes (`data`, `result`, etc.)."""
    if isinstance(payload, dict):
        for key in ("data", "result", "items", "list"):
            if key in payload and payload[key] is not None:
                return payload[key]
    return payload


def _parse_bars_list(raw_bars: Sequence[Any], lookback_days: int) -> list[OHLCVBar]:
    bars: list[OHLCVBar] = []
    for item in raw_bars:
        if not isinstance(item, dict):
            continue
        bar_dt = _parse_date(
            item.get("time")
            or item.get("timestamp")
            or item.get("trade_time")
            or item.get("date")
        )
        close_px = _safe_float(item.get("close"))
        if bar_dt is None or close_px is None or close_px <= 0:
            continue
        open_px = _safe_float(item.get("open"), close_px)
        high_px = _safe_float(item.get("high"), close_px)
        low_px = _safe_float(item.get("low"), close_px)
        vol = max(0.0, _safe_float(item.get("volume"), 0.0) or 0.0)
        bars.append(
            OHLCVBar(
                date=bar_dt,
                open=float(open_px),
                high=float(high_px),
                low=float(low_px),
                close=float(close_px),
                volume=float(vol),
            )
        )
    # Deduplicate by date preserving latest record and sort chronologically
    by_date: dict[date, OHLCVBar] = {b.date: b for b in bars}
    ordered = [by_date[d] for d in sorted(by_date)]
    return ordered[-lookback_days:] if len(ordered) > lookback_days else ordered


class _RateLimiter:
    """Thread-safe minimum-interval rate limiter."""

    def __init__(self, requests_per_minute: int) -> None:
        rpm = max(1, int(requests_per_minute))
        self._min_interval = 60.0 / rpm
        self._lock = threading.Lock()
        self._next_allowed = 0.0

    def acquire(self) -> None:
        with self._lock:
            now = time.monotonic()
            wait = self._next_allowed - now
            if wait > 0:
                time.sleep(wait)
                now = time.monotonic()
            self._next_allowed = now + self._min_interval


class _WebullSGClientAdapter:
    """Thread-safe lazy initializer around the official Webull OpenAPI SDK `DataClient`."""

    def __init__(self, cfg: WebullSGConfig, data_client: Any | None = None) -> None:
        self.cfg = cfg
        self._data_client = data_client
        self._init_lock = threading.Lock()

    def validate_credentials(self) -> None:
        if self._data_client is not None:
            return
        if not self.cfg.app_key or not self.cfg.app_secret:
            raise ProviderAuthError(
                "Webull Singapore OpenAPI credentials are missing. Set WEBULL_SG_APP_KEY "
                "and WEBULL_SG_APP_SECRET in your .env file (see .env.example), or run "
                "with --dry-run / --provider mock."
            )

    def get_data_client(self) -> Any:
        if self._data_client is not None:
            return self._data_client
        with self._init_lock:
            if self._data_client is not None:
                return self._data_client
            self.validate_credentials()
            _ensure_webull_importable()
            try:
                from webull.core.client import ApiClient
                from webull.data.data_client import DataClient
            except ImportError as exc:
                raise ProviderNotConfiguredError(
                    "Webull OpenAPI Python SDK could not be imported. Install it with "
                    "`pip install -e ./webull-openapi-python-sdk-main`, or run with --dry-run."
                ) from exc

            api_client = ApiClient(
                self.cfg.app_key,
                self.cfg.app_secret,
                self.cfg.region_id,
                timeout=self.cfg.timeout_seconds,
                auto_retry=True,
                token_check_duration_seconds=self.cfg.token_check_timeout_seconds,
            )
            host = _normalize_endpoint_host(self.cfg.api_endpoint)
            if host:
                api_client.add_endpoint(self.cfg.region_id, host)

            if self.cfg.token_dir:
                os.makedirs(self.cfg.token_dir, exist_ok=True)
                api_client.set_token_dir(self.cfg.token_dir)

            # Configure INFO file logger BEFORE DataClient init so token & API diagnostics
            # are captured in cache/webull_data_sdk.log (SDK desensitizes tokens automatically).
            if self.cfg.sdk_log_file:
                log_path = Path(self.cfg.sdk_log_file)
                os.makedirs(log_path.parent if str(log_path.parent) else ".", exist_ok=True)
                api_client.set_file_logger(path=str(log_path), log_level=logging.INFO)

            # Surface 2FA token-verification polling directly to stderr so the CLI never
            # appears silently frozen while waiting for Webull app/portal approval.
            init_log = logging.getLogger("webull.core.http.initializer")
            init_log.setLevel(logging.INFO)
            if not any(isinstance(h, logging.StreamHandler) and getattr(h, "stream", None) is sys.stderr for h in init_log.handlers):
                sh = logging.StreamHandler(sys.stderr)
                sh.setLevel(logging.INFO)
                sh.setFormatter(logging.Formatter("[Webull Auth] %(message)s"))
                init_log.addHandler(sh)
            # Keep propagation enabled so the parent file logger also records auth events.

            print(
                f"[Webull SG] Initializing OpenAPI client (region={self.cfg.region_id}, "
                f"host={host or 'default'}) — if 2FA token approval is enabled on your "
                f"Webull SG account, approve it on the Webull app/portal now.",
                file=sys.stderr,
                flush=True,
            )
            self._data_client = DataClient(api_client)
            print("[Webull SG] Client authenticated and ready.", file=sys.stderr, flush=True)
            return self._data_client


class WebullSingaporeProvider(MarketDataProvider):
    """Primary broker data provider backed by the official Webull OpenAPI Python SDK (`sg`)."""

    name = "webull_sg"
    is_live_chain_safe = True

    def __init__(
        self,
        cfg: WebullSGConfig,
        risk_free_rate: float = 0.0425,
        ohlcv_batch_size: int = 50,
        data_client: Any | None = None,
        rate_limiter: _RateLimiter | None = None,
    ) -> None:
        super().__init__()
        self.cfg = cfg
        self._adapter = _WebullSGClientAdapter(cfg, data_client=data_client)
        self._snapshot_limiter = rate_limiter or _RateLimiter(cfg.option_snapshot_rpm)
        self._contracts_limiter = rate_limiter or _RateLimiter(cfg.option_snapshot_rpm)
        self._ohlcv_fallback = (
            YFinanceFallbackProvider(risk_free_rate=risk_free_rate, batch_size=ohlcv_batch_size)
            if cfg.use_yfinance_ohlcv_fallback
            else None
        )
        self._spot_cache: dict[str, float] = {}
        self._bars_unsubscribed = False
        self._options_unsubscribed = False
        self._warned_keys: set[str] = set()
        self._warn_lock = threading.Lock()
        # Validate eagerly so missing keys fail fast with actionable setup instructions.
        self._adapter.validate_credentials()

    def _warn_once(self, message: str, key: str = "ohlcv_fallback") -> None:
        with self._warn_lock:
            if key not in self._warned_keys:
                self._warned_keys.add(key)
                self.warnings.append(message)

    @staticmethod
    def _is_unsubscribed_error(exc: Exception | int | str) -> bool:
        if isinstance(exc, int):
            return exc == 403
        text = str(exc).upper()
        return "MARKET_DATA_NOT_SUBSCRIBED" in text or "HTTP STATUS: 403" in text or "HTTP 403" in text

    def _parse_batch_bars_response(
        self,
        payload: Any,
        chunk: list[str],
        lookback_days: int,
    ) -> dict[str, list[OHLCVBar]]:
        out: dict[str, list[OHLCVBar]] = {}
        body = _unwrap_payload(payload)

        # Shape 1: {"AAPL": [...], "MSFT": [...]}
        if isinstance(body, dict):
            # Could also be a single-symbol payload like {"symbol": "AAPL", "bars": [...]}
            if "symbol" in body and any(k in body for k in ("bars", "result", "data", "kline")):
                sym = str(body["symbol"]).upper().strip()
                bar_list = body.get("bars") or body.get("result") or body.get("data") or body.get("kline") or []
                if isinstance(bar_list, list):
                    parsed = _parse_bars_list(bar_list, lookback_days)
                    if parsed:
                        out[sym] = parsed
                return out
            for key, val in body.items():
                sym = str(key).upper().strip()
                if isinstance(val, list):
                    parsed = _parse_bars_list(val, lookback_days)
                    if parsed:
                        out[sym] = parsed
                elif isinstance(val, dict):
                    bar_list = val.get("bars") or val.get("data") or val.get("result") or []
                    if isinstance(bar_list, list):
                        parsed = _parse_bars_list(bar_list, lookback_days)
                        if parsed:
                            out[sym] = parsed
            return out

        # Shape 2: [{"symbol": "AAPL", "bars": [...]}, ...] OR flat bar list for 1 symbol
        if isinstance(body, list):
            if body and isinstance(body[0], dict) and any(k in body[0] for k in ("bars", "kline", "result")):
                for entry in body:
                    if not isinstance(entry, dict):
                        continue
                    sym = str(entry.get("symbol", "")).upper().strip()
                    bar_list = entry.get("bars") or entry.get("kline") or entry.get("result") or []
                    if sym and isinstance(bar_list, list):
                        parsed = _parse_bars_list(bar_list, lookback_days)
                        if parsed:
                            out[sym] = parsed
            elif len(chunk) == 1:
                parsed = _parse_bars_list(body, lookback_days)
                if parsed:
                    out[chunk[0]] = parsed

        return out

    def get_ohlcv_bulk(
        self,
        tickers: Sequence[str],
        lookback_days: int = 300,
    ) -> dict[str, list[OHLCVBar]]:
        canonical_list = list(dict.fromkeys(t.upper().strip() for t in tickers if t.strip()))
        if not canonical_list:
            return {}

        out: dict[str, list[OHLCVBar]] = {}
        missing: list[str] = []
        count_str = str(min(max(lookback_days, 1), 1200))
        batch_sz = max(1, self.cfg.bars_batch_size)

        try:
            dc = self._adapter.get_data_client()
        except ProviderError:
            if self._ohlcv_fallback is not None:
                self._warn_once(
                    "Webull SG DataClient unavailable for OHLCV; fell back to yfinance for historical bars."
                )
                return self._ohlcv_fallback.get_ohlcv_bulk(canonical_list, lookback_days=lookback_days)
            raise

        print(
            f"[Webull SG] Fetching daily OHLCV bars for {len(canonical_list)} ticker(s)...",
            file=sys.stderr,
            flush=True,
        )
        for start in range(0, len(canonical_list), batch_sz):
            chunk = canonical_list[start : start + batch_sz]
            if self._bars_unsubscribed:
                if self._ohlcv_fallback is not None:
                    missing.extend(chunk)
                    continue
                raise ProviderError("STOCK_NOT_SUBSCRIBED: Webull SG stock quotes not subscribed")
            try:
                resp = dc.market_data.get_batch_history_bar(
                    symbols=chunk,
                    category="US_STOCK",
                    timespan="D",
                    count=count_str,
                    adjust_type="AFTER_ADJ",
                )
                status = getattr(resp, "status_code", 0)
                if status != 200:
                    if status == 403:
                        self._bars_unsubscribed = True
                    raise ProviderError(f"get_batch_history_bar HTTP {status}")
                parsed_chunk = self._parse_batch_bars_response(resp.json(), chunk, lookback_days)
                for sym, bars in parsed_chunk.items():
                    out[sym] = bars
                    self._spot_cache[sym] = bars[-1].close
                for sym in chunk:
                    if sym not in parsed_chunk:
                        missing.append(sym)
            except Exception as exc:
                if self._is_unsubscribed_error(exc):
                    self._bars_unsubscribed = True
                if self._ohlcv_fallback is not None:
                    self._warn_once(
                        f"Webull SG stock bars request fell back to yfinance ({exc}). "
                        "Live option chains remain strictly on Webull SG.",
                        key="ohlcv_fallback",
                    )
                    missing.extend(chunk)
                else:
                    raise ProviderError(f"Webull SG get_batch_history_bar failed: {exc}") from exc

        if missing and self._ohlcv_fallback is not None:
            fb_missing = list(dict.fromkeys(missing))
            fb_bars = self._ohlcv_fallback.get_ohlcv_bulk(fb_missing, lookback_days=lookback_days)
            for sym, bars in fb_bars.items():
                out[sym] = bars
                self._spot_cache[sym] = bars[-1].close

        return out

    def get_ohlcv(self, ticker: str, lookback_days: int = 300) -> list[OHLCVBar]:
        sym = ticker.upper().strip()
        bulk = self.get_ohlcv_bulk([sym], lookback_days=lookback_days)
        bars = bulk.get(sym)
        if not bars:
            raise ProviderError(f"No OHLCV bars returned for {sym}")
        return bars

    def get_spot_price(self, ticker: str) -> float:
        sym = ticker.upper().strip()
        if sym in self._spot_cache:
            return self._spot_cache[sym]
        bars = self.get_ohlcv(sym, lookback_days=5)
        return bars[-1].close

    def _list_option_contracts(
        self,
        dc: Any,
        ticker: str,
        min_dte: int,
        max_dte: int,
        as_of_date: date,
    ) -> list[dict[str, Any]]:
        start_str = (as_of_date + timedelta(days=max(0, min_dte))).isoformat()
        end_str = (as_of_date + timedelta(days=max(0, max_dte))).isoformat()
        spot = self._spot_cache.get(ticker)
        strike_gte = round(spot * (1.0 - self.cfg.strike_band_pct), 2) if spot else None
        strike_lte = round(spot * (1.0 + self.cfg.strike_band_pct), 2) if spot else None

        contracts: list[dict[str, Any]] = []
        pagination_key: str | None = None

        for _ in range(_MAX_CONTRACT_PAGES):
            self._contracts_limiter.acquire()
            resp = dc.instrument.list_option_contracts(
                category="US_OPTION",
                underlying_symbols=ticker,
                status="LISTING",
                start_date=start_str,
                end_date=end_str,
                strike_price_gte=strike_gte,
                strike_price_lte=strike_lte,
                pagination_key=pagination_key,
            )
            if getattr(resp, "status_code", 0) != 200:
                raise ProviderError(
                    f"list_option_contracts HTTP {getattr(resp, 'status_code', 'err')} for {ticker}"
                )
            payload = resp.json()
            items = _unwrap_payload(payload)
            if isinstance(items, dict):
                # Some v3 responses nest list inside `items` or `contracts`
                items = (
                    items.get("contracts")
                    or items.get("items")
                    or items.get("data")
                    or items.get("list")
                    or []
                )
            if not isinstance(items, list) or not items:
                break

            for meta in items:
                if not isinstance(meta, dict):
                    continue
                tradable = str(meta.get("tradable_status", "OC")).upper().strip()
                if tradable and tradable != "OC":
                    continue
                sym = str(meta.get("symbol", "")).strip()
                exp_dt = _parse_date(meta.get("expiration_date") or meta.get("expiration"))
                strike = _safe_float(meta.get("strike_price") or meta.get("strike"))
                if not sym or exp_dt is None or strike is None or strike <= 0:
                    continue
                dte = (exp_dt - as_of_date).days
                if not (min_dte <= dte <= max_dte):
                    continue
                contracts.append(
                    {
                        "symbol": sym,
                        "expiration": exp_dt,
                        "dte": dte,
                        "option_type": (
                            "P"
                            if str(meta.get("option_type", "")).upper().startswith("P")
                            else "C"
                        ),
                        "strike": float(strike),
                    }
                )

            next_key = (
                payload.get("pagination_key")
                or payload.get("next_pagination_key")
                if isinstance(payload, dict)
                else None
            )
            if not next_key:
                break
            pagination_key = str(next_key)

        return contracts

    def _fetch_option_snapshots(
        self,
        dc: Any,
        occ_symbols: list[str],
        ticker: str = "",
    ) -> dict[str, dict[str, Any]]:
        snaps: dict[str, dict[str, Any]] = {}
        batch_sz = max(1, min(20, self.cfg.option_snapshot_batch_size))
        total_batches = math.ceil(len(occ_symbols) / batch_sz) if occ_symbols else 0
        for b_idx, start in enumerate(range(0, len(occ_symbols), batch_sz), start=1):
            if self._options_unsubscribed:
                raise ProviderError(
                    "US_OPTION_NOT_SUBSCRIBED: Webull SG API key lacks US_OPTION (OPRA) subscription."
                )
            batch = occ_symbols[start : start + batch_sz]
            if total_batches > 2:
                label = f"{ticker}: " if ticker else ""
                print(
                    f"[Webull SG] {label}snapshot batch {b_idx}/{total_batches}...",
                    file=sys.stderr,
                    flush=True,
                )
            self._snapshot_limiter.acquire()
            try:
                resp = dc.option_market_data.get_option_snapshot(
                    symbols=batch,
                    category="US_OPTION",
                )
                status = getattr(resp, "status_code", 0)
                if status != 200:
                    if status == 403:
                        self._options_unsubscribed = True
                        self._warn_once(
                            "Webull SG API key is not subscribed to US_OPTION (OPRA) market data "
                            "(HTTP 403 MARKET_DATA_NOT_SUBSCRIBED). Subscribing to US Options quotes "
                            "on Webull SG OpenAPI is required for live option scans; skipping remaining "
                            "option-chain requests in this run.",
                            key="options_unsubscribed",
                        )
                        raise ProviderError(
                            "US_OPTION_NOT_SUBSCRIBED: Webull SG API key lacks US_OPTION (OPRA) subscription (HTTP 403)."
                        )
                    raise ProviderError(f"get_option_snapshot HTTP {status}")
            except ProviderError:
                raise
            except Exception as exc:
                if self._is_unsubscribed_error(exc):
                    self._options_unsubscribed = True
                    self._warn_once(
                        "Webull SG API key is not subscribed to US_OPTION (OPRA) market data "
                        "(HTTP 403 MARKET_DATA_NOT_SUBSCRIBED). Skipping remaining option-chain "
                        "requests in this run.",
                        key="options_unsubscribed",
                    )
                    raise ProviderError(
                        f"US_OPTION_NOT_SUBSCRIBED: {exc}"
                    ) from exc
                raise ProviderError(f"get_option_snapshot failed: {exc}") from exc
            items = _unwrap_payload(resp.json())
            if isinstance(items, dict):
                items = items.get("snapshots") or items.get("items") or items.get("list") or [items]
            if not isinstance(items, list):
                continue
            for item in items:
                if not isinstance(item, dict):
                    continue
                sym = str(item.get("symbol", "")).strip()
                if sym:
                    snaps[sym] = item
        return snaps

    def get_option_chain(
        self,
        ticker: str,
        min_dte: int,
        max_dte: int,
        as_of_date: date,
    ) -> list[OptionContract]:
        if self._options_unsubscribed:
            raise ProviderError(
                "US_OPTION_NOT_SUBSCRIBED: Webull SG API key lacks US_OPTION (OPRA) subscription."
            )
        sym = ticker.upper().strip()
        dc = self._adapter.get_data_client()
        contract_metas = self._list_option_contracts(dc, sym, min_dte, max_dte, as_of_date)
        if not contract_metas:
            return []

        occ_symbols = [m["symbol"] for m in contract_metas]
        batch_sz = max(1, min(20, self.cfg.option_snapshot_batch_size))
        total_batches = math.ceil(len(occ_symbols) / batch_sz)
        print(
            f"[Webull SG] {sym}: listed {len(contract_metas)} tradable option contracts; "
            f"fetching {total_batches} snapshot batch(es)...",
            file=sys.stderr,
            flush=True,
        )
        snap_by_symbol = self._fetch_option_snapshots(dc, occ_symbols, ticker=sym)

        results: list[OptionContract] = []
        for meta in contract_metas:
            occ = meta["symbol"]
            snap = snap_by_symbol.get(occ)
            if not snap:
                continue

            bid = _safe_float(snap.get("bid_price", snap.get("bid")), 0.0) or 0.0
            ask = _safe_float(snap.get("ask_price", snap.get("ask")), 0.0) or 0.0
            volume = _safe_int(snap.get("volume"), 0)
            oi_raw = (
                snap.get("open_interest")
                if snap.get("open_interest") is not None
                else snap.get("position", snap.get("oi", 0))
            )
            open_interest = _safe_int(oi_raw, 0)

            iv = _safe_float(
                snap.get("implied_volatility", snap.get("imp_vol", snap.get("iv"))),
                None,
            )
            if iv is not None:
                if iv > 5.0:
                    iv /= 100.0
                if not (0.01 < iv < 5.0):
                    iv = None

            results.append(
                OptionContract(
                    ticker=sym,
                    symbol=occ,
                    expiration=meta["expiration"],
                    dte=meta["dte"],
                    option_type=meta["option_type"],
                    strike=meta["strike"],
                    bid=max(0.0, float(bid)),
                    ask=max(0.0, float(ask)),
                    volume=max(0, volume),
                    open_interest=max(0, open_interest),
                    iv=iv,
                    delta=_safe_float(snap.get("delta"), None),
                    gamma=_safe_float(snap.get("gamma"), None),
                    theta=_safe_float(snap.get("theta"), None),
                    vega=_safe_float(snap.get("vega"), None),
                )
            )
        return results

    def get_ticker_events(self, ticker: str) -> list[MarketEvent]:
        sym = ticker.upper().strip()
        events: list[MarketEvent] = []
        seen: set[tuple[str, date]] = set()
        found_earnings = False
        found_dividends = False

        def _add_event(ev_type: str, dt: date, desc: str) -> None:
            nonlocal found_earnings, found_dividends
            key = (ev_type, dt)
            if key in seen:
                return
            seen.add(key)
            events.append(MarketEvent(dt, ev_type, sym, desc))
            if ev_type == "EARNINGS":
                found_earnings = True
            elif ev_type == "EX_DIVIDEND":
                found_dividends = True

        def _extract_list(payload: Any) -> list[Any]:
            items = _unwrap_payload(payload)
            if isinstance(items, dict):
                items = (
                    items.get("items")
                    or items.get("data")
                    or items.get("list")
                    or items.get("events")
                    or []
                )
            return items if isinstance(items, list) else []

        try:
            dc = self._adapter.get_data_client()

            # Earnings calendar (upcoming items have no eps_actual)
            try:
                e_resp = dc.fundamentals.get_earnings_calendar(sym, "US_STOCK")
                if getattr(e_resp, "status_code", 0) == 200:
                    for item in _extract_list(e_resp.json()):
                        if not isinstance(item, dict):
                            continue
                        if item.get("eps_actual") not in (None, ""):
                            continue
                        dt = _parse_date(
                            item.get("report_date")
                            or item.get("earnings_date")
                            or item.get("date")
                            or item.get("release_date")
                        )
                        if dt is not None:
                            _add_event("EARNINGS", dt, "webull calendar")
            except Exception:
                pass

            # Dividend calendar (ex-dividend date)
            try:
                d_resp = dc.fundamentals.get_dividend_calendar(sym, "US_STOCK")
                if getattr(d_resp, "status_code", 0) == 200:
                    for item in _extract_list(d_resp.json()):
                        if not isinstance(item, dict):
                            continue
                        dt = _parse_date(
                            item.get("ex_dividend_date")
                            or item.get("ex_date")
                            or item.get("dividend_date")
                            or item.get("date")
                        )
                        if dt is not None:
                            _add_event("EX_DIVIDEND", dt, "webull calendar")
            except Exception:
                pass
        except Exception:
            pass

        # Always merge yfinance earnings (and ex-dividend if missing) so missing
        # Webull fundamentals entitlements never allow an earnings date to slip through.
        if (not found_earnings or not found_dividends) and self._ohlcv_fallback is not None:
            for ev in self._ohlcv_fallback.get_ticker_events(sym):
                if ev.event_type == "EARNINGS" and not found_earnings:
                    _add_event(ev.event_type, ev.event_date, ev.description)
                elif ev.event_type == "EX_DIVIDEND" and not found_dividends:
                    _add_event(ev.event_type, ev.event_date, ev.description)
        return events

    def get_market_cap(self, ticker: str) -> float | None:
        sym = ticker.upper().strip()
        try:
            dc = self._adapter.get_data_client()
            resp = dc.fundamentals.get_financials_indicators(sym, "US_STOCK")
            if getattr(resp, "status_code", 0) == 200:
                payload = _unwrap_payload(resp.json())
                candidates = payload if isinstance(payload, list) else [payload]
                for item in candidates:
                    if not isinstance(item, dict):
                        continue
                    for key in ("market_cap", "marketCap", "market_value", "total_market_val"):
                        val = _safe_float(item.get(key), default=None)
                        if val is not None and val > 0:
                            return val
        except Exception:
            pass
        if self._ohlcv_fallback is not None:
            return self._ohlcv_fallback.get_market_cap(sym)
        return None
