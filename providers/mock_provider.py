"""Deterministic offline mock provider for --dry-run, demos, and automated tests."""

from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass
from datetime import date, timedelta

from indicators import bs_delta, bs_price
from models import MarketEvent, OHLCVBar, OptionContract
from providers.base import MarketDataProvider


@dataclass(frozen=True)
class _MockProfile:
    spot: float
    base_rv: float
    atm_iv: float
    avg_volume: float
    trend: str  # "uptrend", "below_ema_resistance", "uptrend_at_resistance", "ema_bounce_bullish"
    strike_step: float
    is_index_etf: bool
    spread_tightness: float = 0.04  # approx relative half-spread on liquid strikes
    market_cap_usd: float | None = None


_DEFAULT_PROFILES: dict[str, _MockProfile] = {
    "SPY": _MockProfile(
        spot=595.0,
        base_rv=0.125,
        atm_iv=0.185,
        avg_volume=58_000_000,
        trend="uptrend",
        strike_step=1.0,
        is_index_etf=True,
        spread_tightness=0.02,
    ),
    "QQQ": _MockProfile(
        spot=515.0,
        base_rv=0.165,
        atm_iv=0.225,
        avg_volume=42_000_000,
        trend="uptrend",
        strike_step=1.0,
        is_index_etf=True,
        spread_tightness=0.02,
    ),
    "XSP": _MockProfile(
        spot=595.0,
        base_rv=0.125,
        atm_iv=0.185,
        avg_volume=0.0,  # exercises volume_exempt_tickers
        trend="uptrend",
        strike_step=1.0,
        is_index_etf=True,
        spread_tightness=0.025,
    ),
    "NVDA": _MockProfile(
        spot=132.0,
        base_rv=0.35,
        atm_iv=0.46,
        avg_volume=210_000_000,
        trend="below_ema_resistance",
        strike_step=1.0,
        is_index_etf=False,
        spread_tightness=0.025,
        market_cap_usd=3_200_000_000_000.0,
    ),
    "AVGO": _MockProfile(
        spot=175.0,
        base_rv=0.28,
        atm_iv=0.38,
        avg_volume=24_000_000,
        trend="uptrend_at_resistance",
        strike_step=2.5,
        is_index_etf=False,
        spread_tightness=0.025,
        market_cap_usd=820_000_000_000.0,
    ),
    "AAPL": _MockProfile(
        spot=238.0,
        base_rv=0.19,
        atm_iv=0.25,
        avg_volume=48_000_000,
        trend="ema_bounce_bullish",
        strike_step=2.5,
        is_index_etf=False,
        spread_tightness=0.025,
        market_cap_usd=3_600_000_000_000.0,
    ),
    "MSFT": _MockProfile(
        spot=422.0,
        base_rv=0.18,
        atm_iv=0.24,
        avg_volume=22_000_000,
        trend="ema_bounce_bullish",
        strike_step=2.5,
        is_index_etf=False,
        spread_tightness=0.025,
        market_cap_usd=3_100_000_000_000.0,
    ),
    "SMALLCAP": _MockProfile(
        spot=62.0,
        base_rv=0.22,
        atm_iv=0.28,
        avg_volume=4_500_000,
        trend="ema_bounce_bullish",
        strike_step=1.0,
        is_index_etf=False,
        spread_tightness=0.03,
        market_cap_usd=25_000_000_000.0,
    ),
}


def _profile_for_ticker(ticker: str) -> _MockProfile:
    sym = ticker.upper().strip()
    if sym in _DEFAULT_PROFILES:
        return _DEFAULT_PROFILES[sym]
    digest = int(hashlib.sha256(sym.encode("utf-8")).hexdigest()[:8], 16)
    spot = round(80.0 + (digest % 220), 2)
    base_rv = 0.18 + ((digest >> 8) % 20) * 0.01
    atm_iv = base_rv + 0.07
    mcap_b = 60.0 + ((digest >> 16) % 191)  # $60B .. $250B
    return _MockProfile(
        spot=spot,
        base_rv=base_rv,
        atm_iv=atm_iv,
        avg_volume=5_000_000,
        trend="uptrend" if (digest & 1) == 0 else "below_ema_resistance",
        strike_step=1.0 if spot < 200 else 2.5,
        is_index_etf=False,
        spread_tightness=0.025,
        market_cap_usd=mcap_b * 1_000_000_000.0,
    )


def _generate_trading_dates(end_date: date, count: int) -> list[date]:
    days: list[date] = []
    cur = end_date
    while len(days) < count:
        if cur.weekday() < 5:  # Mon-Fri
            days.append(cur)
        cur -= timedelta(days=1)
    days.reverse()
    return days


class MockMarketDataProvider(MarketDataProvider):
    """Generates deterministic synthetic OHLCV history and Black-Scholes option chains."""

    name = "mock"
    is_live_chain_safe = False

    def __init__(
        self,
        risk_free_rate: float = 0.0425,
        as_of_date: date | None = None,
        ticker_events: dict[str, list[MarketEvent]] | None = None,
    ) -> None:
        super().__init__()
        self.risk_free_rate = risk_free_rate
        self.as_of_date = as_of_date or date.today()
        self._ticker_events = {k.upper(): list(v) for k, v in (ticker_events or {}).items()}
        self.warnings.append(
            "Using deterministic MOCK fixture data (--dry-run / --provider mock). "
            "Do NOT trade live orders from mock output."
        )

    def _build_bars(self, ticker: str, lookback_days: int = 260) -> list[OHLCVBar]:
        prof = _profile_for_ticker(ticker)
        n = max(lookback_days, 260)
        dates = _generate_trading_dates(self.as_of_date, n)

        # Build a deterministic synthetic price series with realistic multi-day swings
        # so ADX(14) stays in a normal range (~12-28) instead of saturating to 100,
        # while rolling 20d RV oscillates around `prof.base_rv` (HV percentile ~45-65%).
        daily_sigma = prof.base_rv / math.sqrt(252.0)

        def _swing(i: int) -> float:
            # Multi-day mean-reverting noise (deterministic pseudo-random waves)
            return (
                0.55 * math.sin(i * 0.85)
                + 0.45 * math.cos(i * 1.47)
                + 0.35 * math.sin(i * 2.31)
            ) * daily_sigma

        if prof.trend == "ema_bounce_bullish":
            # Steady uptrend (EMA50 > EMA200), pullback touching EMA20/EMA50,
            # followed by 3 clean bullish candles bouncing up with healthy RSI (~55-62).
            raw_closes: list[float] = [prof.spot * 0.78]
            for i in range(1, n):
                if i < n - 12:
                    drift = 0.00105
                    vol_mult = 0.70 + 0.55 * (0.5 + 0.5 * math.sin(i / 21.0))
                    raw_closes.append(raw_closes[-1] * math.exp(drift + _swing(i) * vol_mult))
                elif i < n - 3:
                    # Controlled pullback right down to EMA20/EMA50 support
                    raw_closes.append(raw_closes[-1] * 0.9945)
                else:
                    # 3 consecutive bullish bounce days
                    raw_closes.append(raw_closes[-1] * 1.0085)

            scale = prof.spot / raw_closes[-1]
            closes = [c * scale for c in raw_closes]
            bars: list[OHLCVBar] = []
            for i, (dt, close_px) in enumerate(zip(dates, closes)):
                prev_c = closes[i - 1] if i > 0 else close_px
                if i >= n - 3:
                    open_px = close_px * 0.9940
                    low_px = open_px * 0.9970
                    high_px = close_px * 1.0020
                    vol_px = prof.avg_volume * 1.15
                elif i >= n - 5:
                    open_px = prev_c
                    low_px = min(open_px, close_px) * 0.9930
                    high_px = max(open_px, close_px) * 1.0040
                    vol_px = prof.avg_volume
                else:
                    open_px = prev_c
                    wick_up = close_px * max(0.002, daily_sigma * (0.35 + 0.45 * (0.5 + 0.5 * math.sin(i * 1.73))))
                    wick_dn = close_px * max(0.002, daily_sigma * (0.35 + 0.45 * (0.5 + 0.5 * math.cos(i * 1.91))))
                    high_px = max(close_px, open_px) + wick_up
                    low_px = min(close_px, open_px) - wick_dn
                    vol_px = prof.avg_volume
                bars.append(
                    OHLCVBar(
                        date=dt,
                        open=round(open_px, 4),
                        high=round(high_px, 4),
                        low=round(low_px, 4),
                        close=round(close_px, 4),
                        volume=vol_px,
                    )
                )
            return bars[-lookback_days:] if len(bars) > lookback_days else bars

        if prof.trend == "uptrend":
            # Smooth uptrend above EMA200 with realistic pullback off 20d high
            raw_closes: list[float] = [prof.spot * 0.84]
            for i in range(1, n):
                drift = 0.00080
                if i >= n - 14:
                    drift = -0.0028 if i < n - 5 else 0.0003
                vol_mult = 0.72 + 0.65 * (0.5 + 0.5 * math.sin(i / 22.0))
                if i >= n - 25:
                    vol_mult = 1.00
                raw_closes.append(raw_closes[-1] * math.exp(drift + _swing(i) * vol_mult))
        elif prof.trend == "uptrend_at_resistance":
            # Uptrend above EMA200 finishing near 20d high resistance band
            raw_closes = [prof.spot * 0.85]
            for i in range(1, n):
                drift = 0.00075 if i < n - 16 else 0.0009
                vol_mult = 0.72 + 0.65 * (0.5 + 0.5 * math.sin(i / 20.0))
                if i >= n - 25:
                    vol_mult = 1.00
                raw_closes.append(raw_closes[-1] * math.exp(drift + _swing(i) * vol_mult))
        else:  # below_ema_resistance (for SELL_CALL_SPREAD candidates)
            # Earlier higher prices so EMA200 > spot, mild sideways consolidation recently
            raw_closes = [prof.spot * 1.12]
            for i in range(1, n):
                drift = -0.00045 if i < n - 22 else 0.0002
                vol_mult = 0.72 + 0.65 * (0.5 + 0.5 * math.sin(i / 21.0))
                if i >= n - 25:
                    vol_mult = 1.00
                raw_closes.append(raw_closes[-1] * math.exp(drift + _swing(i) * vol_mult))

        scale = prof.spot / raw_closes[-1]
        closes = [c * scale for c in raw_closes]

        bars: list[OHLCVBar] = []
        for i, (dt, close_px) in enumerate(zip(dates, closes)):
            prev_c = closes[i - 1] if i > 0 else close_px
            # Realistic asymmetric wicks so +DM and -DM both trigger naturally
            wick_up = close_px * max(0.002, daily_sigma * (0.35 + 0.45 * (0.5 + 0.5 * math.sin(i * 1.73))))
            wick_dn = close_px * max(0.002, daily_sigma * (0.35 + 0.45 * (0.5 + 0.5 * math.cos(i * 1.91))))
            high_px = max(close_px, prev_c) + wick_up
            low_px = min(close_px, prev_c) - wick_dn
            bars.append(
                OHLCVBar(
                    date=dt,
                    open=round(prev_c, 4),
                    high=round(high_px, 4),
                    low=round(low_px, 4),
                    close=round(close_px, 4),
                    volume=prof.avg_volume,
                )
            )
        return bars[-lookback_days:] if len(bars) > lookback_days else bars

    def get_ohlcv(self, ticker: str, lookback_days: int = 300) -> list[OHLCVBar]:
        return self._build_bars(ticker, lookback_days=max(lookback_days, 260))

    def get_spot_price(self, ticker: str) -> float:
        return _profile_for_ticker(ticker).spot

    def get_option_chain(
        self,
        ticker: str,
        min_dte: int,
        max_dte: int,
        as_of_date: date,
    ) -> list[OptionContract]:
        prof = _profile_for_ticker(ticker)
        spot = prof.spot
        step = prof.strike_step

        # Weekly & monthly expirations covering 0-49 DTE filtered to requested window
        candidate_dtes = [0, 3, 5, 7, 10, 14, 18, 21, 28, 35, 42, 49]
        dtes = [d for d in candidate_dtes if min_dte <= d <= max_dte]
        if not dtes:
            return []

        base_strike = round(spot / step) * step
        contracts: list[OptionContract] = []

        for dte in dtes:
            exp = as_of_date + timedelta(days=dte)
            t_years = max(dte, 1) / 365.0
            # Build strikes covering ±28% around spot so low/high delta & spread wings exist up to 50 DTE
            max_offset = max(step * 18, spot * 0.28)
            n_steps = int(math.ceil(max_offset / step))

            for k_idx in range(-n_steps, n_steps + 1):
                strike = round(base_strike + k_idx * step, 2)
                if strike <= 0:
                    continue
                moneyness = (strike - spot) / spot  # negative = OTM put, positive = OTM call

                for opt_type in ("P", "C"):
                    # Keep slight realistic skew on puts while keeping ATM IV exact
                    skew = (-moneyness * 0.12) if opt_type == "P" else (moneyness * 0.04)
                    sigma = max(0.08, prof.atm_iv + skew)
                    theo = bs_price(spot, strike, t_years, self.risk_free_rate, sigma, opt_type)  # type: ignore[arg-type]
                    delta = bs_delta(spot, strike, t_years, self.risk_free_rate, sigma, opt_type)  # type: ignore[arg-type]

                    # Build tight, realistic bid/ask quotes
                    if theo < 0.05:
                        bid, ask = 0.01, 0.03
                    else:
                        half = max(0.01, min(0.08, theo * prof.spread_tightness))
                        bid = round(max(0.01, theo - half), 2)
                        ask = round(max(bid + 0.01, theo + half), 2)

                    abs_d = abs(delta)
                    # Realistic liquidity peaked around 0.10–0.50 delta
                    liq_scale = 2.5 if prof.is_index_etf else 1.0
                    base_vol = int((2200 if 0.08 <= abs_d <= 0.60 else 400) * liq_scale)
                    base_oi = int((6500 if 0.05 <= abs_d <= 0.65 else 900) * liq_scale)

                    occ_date = exp.strftime("%y%m%d")
                    occ_strike = f"{int(round(strike * 1000)):08d}"
                    occ_sym = f"{ticker.upper():<6}{occ_date}{opt_type}{occ_strike}"

                    contracts.append(
                        OptionContract(
                            ticker=ticker.upper(),
                            symbol=occ_sym,
                            expiration=exp,
                            dte=dte,
                            option_type=opt_type,  # type: ignore[arg-type]
                            strike=strike,
                            bid=bid,
                            ask=ask,
                            volume=base_vol,
                            open_interest=base_oi,
                            iv=round(sigma, 6),
                            delta=round(delta, 6),
                        )
                    )
        return contracts

    def get_ticker_events(self, ticker: str) -> list[MarketEvent]:
        return list(self._ticker_events.get(ticker.upper(), []))

    def get_market_cap(self, ticker: str) -> float | None:
        prof = _profile_for_ticker(ticker)
        if prof.is_index_etf:
            return None
        return prof.market_cap_usd
