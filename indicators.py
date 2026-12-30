"""Pure-Python Black-Scholes math and technical/volatility indicators.

Zero SciPy dependency: uses stdlib math.erf for normal CDF.
All volatilities (iv, rv_20d, hv_history) are stored and returned as decimals
(e.g., 0.22 for 22%). Only iv_minus_rv_pts and ivr/pop are on a 0..100 scale.
"""

from __future__ import annotations

import math
from typing import Literal, Sequence

from config import Stage1Config
from models import OHLCVBar, OptionContract, UnderlyingMetrics

_SQRT_2 = math.sqrt(2.0)
_SQRT_2PI = math.sqrt(2.0 * math.pi)


def normal_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / _SQRT_2))


def normal_pdf(x: float) -> float:
    return math.exp(-0.5 * x * x) / _SQRT_2PI


def _bs_d1_d2(
    spot: float,
    strike: float,
    t_years: float,
    rate: float,
    sigma: float,
) -> tuple[float, float]:
    if spot <= 0 or strike <= 0 or t_years <= 0 or sigma <= 0:
        raise ValueError("spot, strike, t_years, and sigma must all be positive")
    vol_sqrt_t = sigma * math.sqrt(t_years)
    d1 = (math.log(spot / strike) + (rate + 0.5 * sigma * sigma) * t_years) / vol_sqrt_t
    d2 = d1 - vol_sqrt_t
    return d1, d2


def bs_price(
    spot: float,
    strike: float,
    t_years: float,
    rate: float,
    sigma: float,
    option_type: Literal["P", "C"],
) -> float:
    if t_years <= 0 or sigma <= 0:
        return max(0.0, spot - strike) if option_type == "C" else max(0.0, strike - spot)
    d1, d2 = _bs_d1_d2(spot, strike, t_years, rate, sigma)
    disc = math.exp(-rate * t_years)
    if option_type == "C":
        return spot * normal_cdf(d1) - strike * disc * normal_cdf(d2)
    return strike * disc * normal_cdf(-d2) - spot * normal_cdf(-d1)


def bs_delta(
    spot: float,
    strike: float,
    t_years: float,
    rate: float,
    sigma: float,
    option_type: Literal["P", "C"],
) -> float:
    """Return signed Black-Scholes delta (+ for call, - for put)."""
    if t_years <= 0 or sigma <= 0:
        if option_type == "C":
            return 1.0 if spot > strike else (0.5 if spot == strike else 0.0)
        return -1.0 if spot < strike else (-0.5 if spot == strike else 0.0)
    d1, _ = _bs_d1_d2(spot, strike, t_years, rate, sigma)
    if option_type == "C":
        return normal_cdf(d1)
    return normal_cdf(d1) - 1.0


def bs_vega(spot: float, strike: float, t_years: float, rate: float, sigma: float) -> float:
    if t_years <= 0 or sigma <= 0:
        return 0.0
    d1, _ = _bs_d1_d2(spot, strike, t_years, rate, sigma)
    return spot * normal_pdf(d1) * math.sqrt(t_years)


def bs_implied_vol(
    market_price: float,
    spot: float,
    strike: float,
    t_years: float,
    rate: float,
    option_type: Literal["P", "C"],
    tol: float = 1e-5,
    max_iter: int = 100,
) -> float | None:
    """Solve Black-Scholes implied volatility using safeguarded Newton/bisection."""
    if market_price <= 0 or spot <= 0 or strike <= 0 or t_years <= 0:
        return None
    disc = math.exp(-rate * t_years)
    intrinsic = max(0.0, spot - strike * disc) if option_type == "C" else max(0.0, strike * disc - spot)
    if market_price < intrinsic - 1e-6:
        return None

    low, high = 1e-4, 5.0
    p_low = bs_price(spot, strike, t_years, rate, low, option_type)
    p_high = bs_price(spot, strike, t_years, rate, high, option_type)
    if market_price < p_low or market_price > p_high:
        return None

    sigma = 0.25
    for _ in range(max_iter):
        if sigma <= low or sigma >= high:
            sigma = 0.5 * (low + high)
        price = bs_price(spot, strike, t_years, rate, sigma, option_type)
        diff = price - market_price
        if abs(diff) < tol:
            return sigma
        if diff > 0:
            high = sigma
        else:
            low = sigma
        vega = bs_vega(spot, strike, t_years, rate, sigma)
        if vega > 1e-8:
            candidate = sigma - diff / vega
            if low < candidate < high:
                sigma = candidate
                continue
        sigma = 0.5 * (low + high)
    return 0.5 * (low + high)


def calc_pop(
    spot: float,
    breakeven: float,
    t_years: float,
    rate: float,
    sigma: float,
    profit_direction: Literal["above", "below"],
) -> float:
    """Calculate Black-Scholes Probability of Profit (%) at expiration.

    profit_direction="above": P(S_T > breakeven) = N(d2)  (Sell Put / Bull Put Spread)
    profit_direction="below": P(S_T < breakeven) = N(-d2) (Bear Call Spread)
    """
    if spot <= 0 or breakeven <= 0:
        return 0.0
    if t_years <= 0 or sigma <= 0:
        if profit_direction == "above":
            return 100.0 if spot > breakeven else 0.0
        return 100.0 if spot < breakeven else 0.0
    _, d2 = _bs_d1_d2(spot, breakeven, t_years, rate, sigma)
    prob = normal_cdf(d2) if profit_direction == "above" else normal_cdf(-d2)
    return max(0.0, min(100.0, prob * 100.0))


def calc_expected_move(spot: float, atm_iv: float, dte: int) -> float:
    """Expected move: spot * atm_iv * sqrt(DTE / 365)."""
    if spot <= 0 or atm_iv <= 0 or dte <= 0:
        return 0.0
    return spot * atm_iv * math.sqrt(dte / 365.0)


def calc_ema(closes: Sequence[float], period: int = 200) -> float | None:
    if len(closes) < period or period <= 0:
        return None
    k = 2.0 / (period + 1.0)
    ema = sum(closes[:period]) / period
    for price in closes[period:]:
        ema = (price - ema) * k + ema
    return ema


def calc_ema_series(closes: Sequence[float], period: int) -> list[float | None]:
    """Return an EMA series aligned with `closes` (None before index `period - 1`)."""
    n = len(closes)
    out: list[float | None] = [None] * n
    if n < period or period <= 0:
        return out
    k = 2.0 / (period + 1.0)
    ema = sum(closes[:period]) / period
    out[period - 1] = ema
    for i in range(period, n):
        ema = (closes[i] - ema) * k + ema
        out[i] = ema
    return out


def calc_rsi(closes: Sequence[float], period: int = 14) -> float | None:
    """Wilder-smoothed RSI (0..100)."""
    if len(closes) < period + 1 or period <= 0:
        return None
    gains: list[float] = []
    losses: list[float] = []
    for i in range(1, len(closes)):
        diff = closes[i] - closes[i - 1]
        gains.append(max(0.0, diff))
        losses.append(max(0.0, -diff))
    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period
    for i in range(period, len(gains)):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period
    if avg_loss <= 1e-12:
        return 100.0 if avg_gain > 0 else 50.0
    rs = avg_gain / avg_loss
    return 100.0 - (100.0 / (1.0 + rs))


def calc_atr_pct(bars: Sequence[OHLCVBar], period: int = 14) -> float | None:
    if len(bars) < period + 1 or period <= 0:
        return None
    trs: list[float] = []
    for i in range(1, len(bars)):
        prev_close = bars[i - 1].close
        high = bars[i].high
        low = bars[i].low
        tr = max(high - low, abs(high - prev_close), abs(low - prev_close))
        trs.append(tr)
    atr = sum(trs[:period]) / period
    for tr in trs[period:]:
        atr = (atr * (period - 1) + tr) / period
    last_close = bars[-1].close
    if last_close <= 0:
        return None
    return (atr / last_close) * 100.0


def calc_realized_vol(
    closes: Sequence[float],
    window: int = 20,
    trading_days: int = 252,
) -> float | None:
    """Annualized log-return realized volatility (sample std dev, ddof=1) as decimal."""
    if len(closes) < window + 1 or window < 2:
        return None
    subset = closes[-(window + 1) :]
    log_returns = [math.log(subset[i] / subset[i - 1]) for i in range(1, len(subset))]
    mean = sum(log_returns) / len(log_returns)
    variance = sum((r - mean) ** 2 for r in log_returns) / (len(log_returns) - 1)
    return math.sqrt(variance) * math.sqrt(trading_days)


def calc_rolling_hv(
    closes: Sequence[float],
    window: int = 20,
    trading_days: int = 252,
) -> list[float]:
    """Compute chronological rolling window realized volatilities (decimals)."""
    if len(closes) < window + 1 or window < 2:
        return []
    log_returns = [math.log(closes[i] / closes[i - 1]) for i in range(1, len(closes))]
    out: list[float] = []
    scale = math.sqrt(trading_days)
    for end in range(window, len(log_returns) + 1):
        chunk = log_returns[end - window : end]
        mean = sum(chunk) / window
        variance = sum((r - mean) ** 2 for r in chunk) / (window - 1)
        out.append(math.sqrt(variance) * scale)
    return out


def calc_ivr_with_hv_fallback(
    current_iv: float,
    current_rv: float,
    iv_history: Sequence[float],
    hv_history: Sequence[float],
    min_snapshots: int = 30,
) -> tuple[float, bool]:
    """Compute IV Rank (0..100), falling back to 1-year HV percentile on cold start.

    Returns (ivr_value, is_proxy).
    Note: The 1-year HV percentile ranks current_rv against trailing 252-day
    rolling 20d HV (never current_iv vs HV, to avoid VRP upward bias).
    """
    if len(iv_history) >= min_snapshots:
        window = list(iv_history[-252:])
        lo = min(window)
        hi = max(window)
        if math.isclose(hi, lo, abs_tol=1e-9):
            return 50.0, False
        ivr = (current_iv - lo) / (hi - lo) * 100.0
        return max(0.0, min(100.0, ivr)), False

    hv_window = list(hv_history[-252:])
    if not hv_window:
        return 50.0, True
    pct = sum(1 for v in hv_window if v <= current_rv) / len(hv_window) * 100.0
    return max(0.0, min(100.0, pct)), True


def calc_adx_directional(
    bars: Sequence[OHLCVBar],
    period: int = 14,
) -> tuple[float, float, float] | None:
    """Compute Wilder-smoothed (ADX, +DI, -DI)."""
    if len(bars) < period * 2 + 1 or period <= 0:
        return None
    trs: list[float] = []
    plus_dms: list[float] = []
    minus_dms: list[float] = []
    for i in range(1, len(bars)):
        curr = bars[i]
        prev = bars[i - 1]
        up_move = curr.high - prev.high
        down_move = prev.low - curr.low
        plus_dm = up_move if (up_move > down_move and up_move > 0) else 0.0
        minus_dm = down_move if (down_move > up_move and down_move > 0) else 0.0
        tr = max(curr.high - curr.low, abs(curr.high - prev.close), abs(curr.low - prev.close))
        trs.append(tr)
        plus_dms.append(plus_dm)
        minus_dms.append(minus_dm)

    tr_s = sum(trs[:period])
    plus_s = sum(plus_dms[:period])
    minus_s = sum(minus_dms[:period])

    dx_values: list[float] = []
    plus_di = 0.0
    minus_di = 0.0

    def _di_and_dx(tr_val: float, p_val: float, m_val: float) -> tuple[float, float, float]:
        if tr_val <= 1e-12:
            return 0.0, 0.0, 0.0
        p_di = 100.0 * (p_val / tr_val)
        m_di = 100.0 * (m_val / tr_val)
        denom = p_di + m_di
        dx = 100.0 * abs(p_di - m_di) / denom if denom > 1e-12 else 0.0
        return p_di, m_di, dx

    plus_di, minus_di, dx0 = _di_and_dx(tr_s, plus_s, minus_s)
    dx_values.append(dx0)

    for i in range(period, len(trs)):
        tr_s = tr_s - (tr_s / period) + trs[i]
        plus_s = plus_s - (plus_s / period) + plus_dms[i]
        minus_s = minus_s - (minus_s / period) + minus_dms[i]
        plus_di, minus_di, dx = _di_and_dx(tr_s, plus_s, minus_s)
        dx_values.append(dx)

    if len(dx_values) < period:
        return None
    adx = sum(dx_values[:period]) / period
    for dx in dx_values[period:]:
        adx = (adx * (period - 1) + dx) / period
    return adx, plus_di, minus_di


def calc_resistance_levels(
    bars: Sequence[OHLCVBar],
    lookback: int = 20,
) -> tuple[float, float] | None:
    """Return (lookback_high, upper_bollinger_band_2std)."""
    if len(bars) < lookback or lookback < 2:
        return None
    window = bars[-lookback:]
    high_lb = max(b.high for b in window)
    closes = [b.close for b in window]
    mean = sum(closes) / lookback
    var = sum((c - mean) ** 2 for c in closes) / lookback
    bb_upper = mean + 2.0 * math.sqrt(var)
    return high_lb, bb_upper


def estimate_atm_iv(contracts: Sequence[OptionContract], spot: float) -> float | None:
    """Estimate ATM IV (decimal) by averaging the closest-to-spot contracts with valid IV."""
    valid = [c for c in contracts if c.iv is not None and 0.01 < c.iv < 5.0]
    if not valid or spot <= 0:
        return None
    closest = sorted(valid, key=lambda c: abs(c.strike - spot))
    nearest_strike_dist = abs(closest[0].strike - spot)
    # Include both put and call around the nearest strike(s)
    band = [c.iv for c in closest[:4] if abs(c.strike - spot) <= nearest_strike_dist + max(1.0, spot * 0.01)]
    if not band:
        return closest[0].iv
    return sum(band) / len(band)


def compute_ohlcv_precheck_metrics(
    ticker: str,
    bars: Sequence[OHLCVBar],
    iv_history: Sequence[float],
    cfg: Stage1Config,
) -> dict[str, float | bool | list[float]]:
    """Compute OHLCV-only Stage-1A pre-filter metrics (zero option-chain API calls)."""
    if len(bars) < max(cfg.ema_period, cfg.adx_period * 2 + 1, 21):
        raise ValueError(
            f"{ticker}: insufficient OHLCV bars ({len(bars)}) for EMA-{cfg.ema_period} / ADX-{cfg.adx_period}"
        )
    closes = [b.close for b in bars]
    spot = closes[-1]
    ema_200 = calc_ema(closes, cfg.ema_period)
    if ema_200 is None:
        raise ValueError(f"{ticker}: could not compute EMA-{cfg.ema_period}")
    atr_pct = calc_atr_pct(bars, 14) or 0.0
    rv_20d = calc_realized_vol(closes, 20)
    if rv_20d is None or rv_20d <= 0:
        raise ValueError(f"{ticker}: could not compute 20d realized volatility")
    hv_history = calc_rolling_hv(closes, 20)
    hv_pct, _ = calc_ivr_with_hv_fallback(
        current_iv=rv_20d,
        current_rv=rv_20d,
        iv_history=[],
        hv_history=hv_history,
        min_snapshots=cfg.ivr_min_snapshots,
    )
    adx_tuple = calc_adx_directional(bars, cfg.adx_period)
    if adx_tuple is None:
        raise ValueError(f"{ticker}: could not compute ADX-{cfg.adx_period}")
    adx_14, plus_di, minus_di = adx_tuple
    res_tuple = calc_resistance_levels(bars, cfg.call_resistance_lookback)
    high_20d, bb_upper_20d = res_tuple if res_tuple is not None else (spot, spot)
    avg_vol_20d = sum(b.volume for b in bars[-20:]) / 20.0
    return {
        "spot": spot,
        "ema_200": ema_200,
        "atr_pct": atr_pct,
        "rv_20d": rv_20d,
        "hv_history": hv_history,
        "hv_percentile": hv_pct,
        "has_warm_iv_history": len(iv_history) >= cfg.ivr_min_snapshots,
        "avg_volume_20d": avg_vol_20d,
        "adx_14": adx_14,
        "plus_di": plus_di,
        "minus_di": minus_di,
        "high_20d": high_20d,
        "bb_upper_20d": bb_upper_20d,
    }


def compute_underlying_metrics(
    ticker: str,
    bars: Sequence[OHLCVBar],
    atm_iv: float,
    iv_history: Sequence[float],
    cfg: Stage1Config,
    precheck: dict[str, float | bool | list[float]] | None = None,
) -> UnderlyingMetrics:
    """Compute Stage-1 underlying technical & volatility metrics."""
    pre = precheck if precheck is not None else compute_ohlcv_precheck_metrics(ticker, bars, iv_history, cfg)
    rv_20d = float(pre["rv_20d"])
    hv_history = pre["hv_history"]
    assert isinstance(hv_history, list)
    ivr, ivr_is_proxy = calc_ivr_with_hv_fallback(
        current_iv=atm_iv,
        current_rv=rv_20d,
        iv_history=iv_history,
        hv_history=hv_history,
        min_snapshots=cfg.ivr_min_snapshots,
    )
    iv_minus_rv_pts = (atm_iv - rv_20d) * 100.0
    iv_rv_ratio = atm_iv / rv_20d if rv_20d > 0 else 0.0

    return UnderlyingMetrics(
        ticker=ticker.upper(),
        spot=float(pre["spot"]),
        ema_200=float(pre["ema_200"]),
        atr_pct=float(pre["atr_pct"]),
        rv_20d=rv_20d,
        atm_iv=atm_iv,
        iv_minus_rv_pts=iv_minus_rv_pts,
        iv_rv_ratio=iv_rv_ratio,
        ivr=ivr,
        ivr_is_proxy=ivr_is_proxy,
        avg_volume_20d=float(pre["avg_volume_20d"]),
        adx_14=float(pre["adx_14"]),
        plus_di=float(pre["plus_di"]),
        minus_di=float(pre["minus_di"]),
        high_20d=float(pre["high_20d"]),
        bb_upper_20d=float(pre["bb_upper_20d"]),
    )
