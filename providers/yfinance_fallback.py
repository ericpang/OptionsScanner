"""Offline Yahoo Finance (yfinance) fallback provider.

WARNING: Permitted ONLY as an optional offline research fallback for historical OHLCV
bars and sanity checks. NEVER rely solely on yfinance quotes for live spread credit,
slippage, or execution gating.
"""

from __future__ import annotations

import math
from datetime import date, datetime
from typing import Any, Sequence

from indicators import bs_delta
from models import MarketEvent, OHLCVBar, OptionContract
from providers.base import MarketDataProvider, ProviderError


def _safe_float(val: Any, default: float = 0.0) -> float:
    try:
        f = float(val)
        return default if (math.isnan(f) or math.isinf(f)) else f
    except (TypeError, ValueError):
        return default


def _safe_int(val: Any, default: int = 0) -> int:
    try:
        f = float(val)
        return default if (math.isnan(f) or math.isinf(f)) else int(f)
    except (TypeError, ValueError):
        return default


def _normalize_yf_symbol(ticker: str) -> str:
    sym = ticker.upper().strip()
    # Map common CBOE index tickers if queried via yfinance
    mapping = {"SPX": "^SPX", "NDX": "^NDX", "RUT": "^RUT", "XSP": "^XSP"}
    if sym in mapping:
        return mapping[sym]
    # Convert dot share-class tickers (e.g. BRK.B -> BRK-B, BF.B -> BF-B)
    return sym.replace(".", "-")


def _df_to_bars(df: Any, lookback_days: int) -> list[OHLCVBar]:
    if df is None or df.empty:
        return []
    if hasattr(df.columns, "nlevels") and df.columns.nlevels > 1:
        df = df.copy()
        df.columns = df.columns.get_level_values(0)
    bars: list[OHLCVBar] = []
    for idx, row in df.iterrows():
        bar_dt = idx.date() if hasattr(idx, "date") else date.fromisoformat(str(idx)[:10])
        close_px = _safe_float(row.get("Close"))
        if close_px <= 0:
            continue
        bars.append(
            OHLCVBar(
                date=bar_dt,
                open=_safe_float(row.get("Open"), close_px),
                high=_safe_float(row.get("High"), close_px),
                low=_safe_float(row.get("Low"), close_px),
                close=close_px,
                volume=max(0.0, _safe_float(row.get("Volume"), 0.0)),
            )
        )
    return bars[-lookback_days:] if len(bars) > lookback_days else bars


class YFinanceFallbackProvider(MarketDataProvider):
    """Offline research provider backed by yfinance."""

    name = "yfinance_fallback"
    is_live_chain_safe = False

    def __init__(self, risk_free_rate: float = 0.0425, batch_size: int = 50) -> None:
        super().__init__()
        self.risk_free_rate = risk_free_rate
        self.batch_size = max(1, int(batch_size))
        self._spot_cache: dict[str, float] = {}
        self.warnings.append(
            "yfinance fallback is for offline OHLCV research only — "
            "NOT for live spread fills/slippage checks."
        )

    def _import_yf(self):
        try:
            import yfinance as yf
        except ImportError as exc:
            raise ProviderError(
                "yfinance is not installed. Run `pip install yfinance` or use --dry-run."
            ) from exc
        return yf

    def get_ohlcv(self, ticker: str, lookback_days: int = 300) -> list[OHLCVBar]:
        yf = self._import_yf()
        canonical = ticker.upper().strip()
        sym = _normalize_yf_symbol(canonical)
        period = "2y" if lookback_days <= 500 else "5y"
        try:
            tk = yf.Ticker(sym)
            df = tk.history(period=period, interval="1d", auto_adjust=False)
        except Exception as exc:
            raise ProviderError(f"yfinance failed fetching OHLCV for {ticker}: {exc}") from exc

        bars = _df_to_bars(df, lookback_days)
        if not bars:
            raise ProviderError(f"yfinance returned empty OHLCV data for {ticker}")
        self._spot_cache[canonical] = bars[-1].close
        return bars

    def get_ohlcv_bulk(
        self,
        tickers: Sequence[str],
        lookback_days: int = 300,
    ) -> dict[str, list[OHLCVBar]]:
        if not tickers:
            return {}
        yf = self._import_yf()
        period = "2y" if lookback_days <= 500 else "5y"
        canonical_list = list(dict.fromkeys(t.upper().strip() for t in tickers if t.strip()))
        out: dict[str, list[OHLCVBar]] = {}

        for start in range(0, len(canonical_list), self.batch_size):
            chunk = canonical_list[start : start + self.batch_size]
            if len(chunk) == 1:
                try:
                    bars = self.get_ohlcv(chunk[0], lookback_days=lookback_days)
                    out[chunk[0]] = bars
                except ProviderError:
                    continue
                continue

            yf_to_canon = {_normalize_yf_symbol(t): t for t in chunk}
            yf_syms = list(yf_to_canon.keys())
            try:
                df = yf.download(
                    yf_syms,
                    period=period,
                    interval="1d",
                    group_by="ticker",
                    auto_adjust=False,
                    threads=True,
                    progress=False,
                )
            except Exception:
                # Fall back to single-ticker fetches for this chunk if bulk fails
                for canon in chunk:
                    try:
                        out[canon] = self.get_ohlcv(canon, lookback_days=lookback_days)
                    except ProviderError:
                        continue
                continue

            if df is None or df.empty:
                continue

            is_multi = hasattr(df.columns, "nlevels") and df.columns.nlevels > 1
            if is_multi:
                level0 = set(df.columns.get_level_values(0))
                for yf_sym, canon in yf_to_canon.items():
                    if yf_sym not in level0:
                        continue
                    sub = df[yf_sym].dropna(how="all")
                    bars = _df_to_bars(sub, lookback_days)
                    if bars:
                        out[canon] = bars
                        self._spot_cache[canon] = bars[-1].close
            else:
                # Defensive single-ticker shape
                bars = _df_to_bars(df, lookback_days)
                if bars and len(chunk) == 1:
                    out[chunk[0]] = bars
                    self._spot_cache[chunk[0]] = bars[-1].close

        return out

    def get_spot_price(self, ticker: str) -> float:
        canonical = ticker.upper().strip()
        if canonical in self._spot_cache:
            return self._spot_cache[canonical]
        bars = self.get_ohlcv(canonical, lookback_days=5)
        if not bars:
            raise ProviderError(f"yfinance returned no spot price for {ticker}")
        return bars[-1].close

    def get_option_chain(
        self,
        ticker: str,
        min_dte: int,
        max_dte: int,
        as_of_date: date,
    ) -> list[OptionContract]:
        yf = self._import_yf()
        canonical = ticker.upper().strip()
        sym = _normalize_yf_symbol(canonical)
        spot = self.get_spot_price(canonical)
        try:
            tk = yf.Ticker(sym)
            expirations = tk.options or ()
        except Exception as exc:
            raise ProviderError(f"yfinance failed listing options for {ticker}: {exc}") from exc

        contracts: list[OptionContract] = []
        for exp_str in expirations:
            try:
                exp_date = date.fromisoformat(str(exp_str)[:10])
            except ValueError:
                continue
            dte = (exp_date - as_of_date).days
            if not (min_dte <= dte <= max_dte):
                continue
            try:
                chain = tk.option_chain(exp_str)
            except Exception:
                continue

            t_years = max(dte, 1) / 365.0
            for opt_type, frame in (("P", chain.puts), ("C", chain.calls)):
                if frame is None or frame.empty:
                    continue
                for _, row in frame.iterrows():
                    strike = _safe_float(row.get("strike"))
                    bid = _safe_float(row.get("bid"))
                    ask = _safe_float(row.get("ask"))
                    iv_raw = _safe_float(row.get("impliedVolatility"), default=0.0)
                    iv = iv_raw if 0.01 < iv_raw < 5.0 else None
                    delta = (
                        bs_delta(spot, strike, t_years, self.risk_free_rate, iv, opt_type)
                        if (iv is not None and strike > 0 and spot > 0)
                        else None
                    )
                    contracts.append(
                        OptionContract(
                            ticker=ticker.upper(),
                            symbol=str(row.get("contractSymbol", f"{ticker}_{exp_str}_{opt_type}_{strike}")),
                            expiration=exp_date,
                            dte=dte,
                            option_type=opt_type,  # type: ignore[arg-type]
                            strike=strike,
                            bid=bid,
                            ask=ask,
                            volume=_safe_int(row.get("volume")),
                            open_interest=_safe_int(row.get("openInterest")),
                            iv=iv,
                            delta=delta,
                        )
                    )
        return contracts

    def get_ticker_events(self, ticker: str) -> list[MarketEvent]:
        yf = self._import_yf()
        sym = _normalize_yf_symbol(ticker)
        up = ticker.upper().strip()
        events: list[MarketEvent] = []
        seen: set[tuple[str, date]] = set()
        found_earnings = False

        def _add_event(ev_type: str, dt: date, desc: str) -> None:
            nonlocal found_earnings
            key = (ev_type, dt)
            if key in seen:
                return
            seen.add(key)
            events.append(MarketEvent(dt, ev_type, up, desc))
            if ev_type == "EARNINGS":
                found_earnings = True

        def _parse_date(val: Any) -> date | None:
            if isinstance(val, datetime):
                return val.date()
            if isinstance(val, date):
                return val
            if hasattr(val, "date") and callable(val.date):
                try:
                    return val.date()
                except Exception:
                    return None
            if isinstance(val, str):
                try:
                    return date.fromisoformat(val[:10])
                except ValueError:
                    return None
            return None

        try:
            tk = yf.Ticker(sym)
        except Exception:
            return events

        try:
            cal = tk.calendar
        except Exception:
            cal = None

        if isinstance(cal, dict):
            earnings_raw = cal.get("Earnings Date")
            if isinstance(earnings_raw, (list, tuple)):
                for item in earnings_raw:
                    dt = _parse_date(item)
                    if dt is not None:
                        _add_event("EARNINGS", dt, "yfinance calendar")
            elif earnings_raw is not None:
                dt = _parse_date(earnings_raw)
                if dt is not None:
                    _add_event("EARNINGS", dt, "yfinance calendar")

            ex_div_dt = _parse_date(cal.get("Ex-Dividend Date"))
            if ex_div_dt is not None:
                _add_event("EX_DIVIDEND", ex_div_dt, "yfinance calendar")

        # Fallback to get_earnings_dates() if calendar did not include earnings dates
        if not found_earnings:
            try:
                ed = tk.get_earnings_dates(limit=8)
                if ed is not None and not ed.empty:
                    for idx in ed.index:
                        dt = _parse_date(idx)
                        if dt is not None:
                            _add_event("EARNINGS", dt, "yfinance earnings_dates")
            except Exception:
                pass

        return events

    def get_market_cap(self, ticker: str) -> float | None:
        yf = self._import_yf()
        sym = _normalize_yf_symbol(ticker)
        try:
            tk = yf.Ticker(sym)
            fast = getattr(tk, "fast_info", None)
            if fast is not None:
                mcap = fast.get("marketCap") if hasattr(fast, "get") else getattr(fast, "market_cap", None)
                val = _safe_float(mcap, default=0.0)
                if val > 0:
                    return val
            info = getattr(tk, "info", None)
            if isinstance(info, dict):
                val = _safe_float(info.get("marketCap"), default=0.0)
                if val > 0:
                    return val
        except Exception:
            return None
        return None
