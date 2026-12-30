"""Unit tests for Black-Scholes math, RV, IVR HV-percentile fallback, and ADX."""

from __future__ import annotations

import math
from datetime import date, timedelta

from indicators import (
    bs_delta,
    bs_implied_vol,
    bs_price,
    calc_adx_directional,
    calc_expected_move,
    calc_ivr_with_hv_fallback,
    calc_pop,
    calc_realized_vol,
)
from models import OHLCVBar


def _make_trend_bars(count: int, step: float, start: float = 100.0) -> list[OHLCVBar]:
    bars: list[OHLCVBar] = []
    px = start
    d = date(2026, 1, 1)
    for i in range(count):
        prev = px
        px = max(1.0, px + step)
        bars.append(
            OHLCVBar(
                date=d + timedelta(days=i),
                open=prev,
                high=max(prev, px) + 0.5,
                low=min(prev, px) - 0.5,
                close=px,
                volume=1_500_000.0,
            )
        )
    return bars


def test_realized_vol_matches_manual_log_return_formula() -> None:
    closes = [100.0 * (1.01 if i % 2 == 0 else 0.992) ** (1 + (i % 3)) for i in range(25)]
    rv = calc_realized_vol(closes, window=20, trading_days=252)
    assert rv is not None

    subset = closes[-21:]
    rets = [math.log(subset[i] / subset[i - 1]) for i in range(1, len(subset))]
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / (len(rets) - 1)
    expected = math.sqrt(var) * math.sqrt(252)
    assert math.isclose(rv, expected, rel_tol=1e-12)


def test_bs_put_call_parity_and_delta_signs() -> None:
    spot, strike, t_years, rate, sigma = 500.0, 495.0, 14 / 365.0, 0.0425, 0.22
    call_px = bs_price(spot, strike, t_years, rate, sigma, "C")
    put_px = bs_price(spot, strike, t_years, rate, sigma, "P")
    lhs = call_px - put_px
    rhs = spot - strike * math.exp(-rate * t_years)
    assert math.isclose(lhs, rhs, abs_tol=1e-9)

    c_delta = bs_delta(spot, strike, t_years, rate, sigma, "C")
    p_delta = bs_delta(spot, strike, t_years, rate, sigma, "P")
    assert 0.0 < c_delta < 1.0
    assert -1.0 < p_delta < 0.0
    assert math.isclose(c_delta - p_delta, 1.0, abs_tol=1e-9)


def test_bs_implied_vol_inversion() -> None:
    spot, strike, t_years, rate, true_iv = 180.0, 170.0, 14 / 365.0, 0.04, 0.34
    mkt_put = bs_price(spot, strike, t_years, rate, true_iv, "P")
    solved = bs_implied_vol(mkt_put, spot, strike, t_years, rate, "P")
    assert solved is not None
    assert math.isclose(solved, true_iv, abs_tol=1e-4)


def test_calc_pop_monotonic_with_credit() -> None:
    spot, t_years, rate, sigma = 500.0, 10 / 365.0, 0.04, 0.20
    # Sell put / put spread: lower breakeven (higher credit) -> higher POP
    pop_low_credit = calc_pop(spot, 480.0, t_years, rate, sigma, "above")
    pop_high_credit = calc_pop(spot, 478.0, t_years, rate, sigma, "above")
    assert 70.0 < pop_low_credit < pop_high_credit < 99.0

    # Sell call spread: higher breakeven (higher credit) -> higher POP
    cpop_low = calc_pop(spot, 520.0, t_years, rate, sigma, "below")
    cpop_high = calc_pop(spot, 522.0, t_years, rate, sigma, "below")
    assert 70.0 < cpop_low < cpop_high < 99.0


def test_ivr_falls_back_to_1y_hv_percentile_on_cold_start() -> None:
    hv_hist = [0.10 + i * 0.001 for i in range(100)]  # 0.100 .. 0.199
    # Cold start (< 30 IV snapshots) -> HV percentile proxy
    ivr, is_proxy = calc_ivr_with_hv_fallback(
        current_iv=0.25,
        current_rv=0.1495,
        iv_history=[0.20, 0.22],
        hv_history=hv_hist,
        min_snapshots=30,
    )
    assert is_proxy is True
    assert math.isclose(ivr, 50.0, abs_tol=1.0)

    # Warm cache (>= 30 IV snapshots) -> true IVR
    iv_hist = [0.15 + i * 0.005 for i in range(31)]  # 0.15 .. 0.30
    ivr_warm, is_proxy_warm = calc_ivr_with_hv_fallback(
        current_iv=0.225,
        current_rv=0.1495,
        iv_history=iv_hist,
        hv_history=hv_hist,
        min_snapshots=30,
    )
    assert is_proxy_warm is False
    assert math.isclose(ivr_warm, 50.0, abs_tol=1e-6)


def test_directional_adx_distinguishes_uptrend_vs_downtrend() -> None:
    up_bars = _make_trend_bars(60, step=+1.0, start=100.0)
    up_res = calc_adx_directional(up_bars, period=14)
    assert up_res is not None
    up_adx, up_plus, up_minus = up_res
    assert up_adx > 35.0
    assert up_plus > up_minus

    dn_bars = _make_trend_bars(60, step=-1.0, start=200.0)
    dn_res = calc_adx_directional(dn_bars, period=14)
    assert dn_res is not None
    dn_adx, dn_plus, dn_minus = dn_res
    assert dn_adx > 35.0
    assert dn_minus > dn_plus


def test_expected_move_formula() -> None:
    em = calc_expected_move(500.0, 0.20, 14)
    assert math.isclose(em, 500.0 * 0.20 * math.sqrt(14 / 365.0), rel_tol=1e-12)
