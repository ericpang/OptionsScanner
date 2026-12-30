"""Unit tests for Stage-1 and Stage-2 options filtering, event blocking, and POP ranking."""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timedelta, timezone

from config import ScreenerConfig, Stage1Config, Stage2Config
from filters import OptionsScreenerEngine
from models import (
    MarketEvent,
    OptionContract,
    RejectionRecord,
    StrategyType,
    UnderlyingMetrics,
)
from providers.mock_provider import MockMarketDataProvider


def _sample_metrics(**overrides) -> UnderlyingMetrics:
    base = UnderlyingMetrics(
        ticker="TEST",
        spot=100.0,
        ema_200=95.0,
        atr_pct=1.5,
        rv_20d=0.20,
        atm_iv=0.28,
        iv_minus_rv_pts=8.0,
        iv_rv_ratio=1.40,
        ivr=55.0,
        ivr_is_proxy=False,
        avg_volume_20d=5_000_000.0,
        adx_14=22.0,
        plus_di=28.0,
        minus_di=14.0,
        high_20d=108.0,
        bb_upper_20d=109.0,
    )
    return replace(base, **overrides)


def test_stage1_directional_adx_does_not_block_strong_uptrend_for_puts() -> None:
    cfg = ScreenerConfig()
    engine = OptionsScreenerEngine(cfg, MockMarketDataProvider(), macro_events=[], ticker_event_overrides={})
    rejections: list[RejectionRecord] = []

    # High ADX with +DI > -DI (strong uptrend) should PASS sell put
    uptrend = _sample_metrics(adx_14=48.0, plus_di=40.0, minus_di=10.0)
    assert engine._check_stage1_regime("TEST", StrategyType.SELL_PUT, uptrend, rejections) is True

    # High ADX with -DI > +DI (freefall) should FAIL sell put
    freefall = _sample_metrics(adx_14=48.0, plus_di=10.0, minus_di=40.0)
    assert engine._check_stage1_regime("TEST", StrategyType.SELL_PUT, freefall, rejections) is False
    assert any(r.reason_code == "BEARISH_ADX_SPIKE" for r in rejections)


def test_stage1_ema200_and_ivr_rules() -> None:
    cfg = ScreenerConfig(stage1=Stage1Config(allow_high_ivr_for_spreads=True))
    engine = OptionsScreenerEngine(cfg, MockMarketDataProvider(), macro_events=[], ticker_event_overrides={})

    rej: list[RejectionRecord] = []
    below_ema = _sample_metrics(spot=90.0, ema_200=95.0)
    assert engine._check_stage1_regime("TEST", StrategyType.SELL_PUT, below_ema, rej) is False
    assert rej[-1].reason_code == "BELOW_EMA_200"
    # Below EMA 200 IS valid for Sell Call Spread
    assert engine._check_stage1_regime("TEST", StrategyType.SELL_CALL_SPREAD, below_ema, rej) is True

    # High IVR > 80 blocks SELL_PUT, allows SELL_PUT_SPREAD when configured
    high_ivr = _sample_metrics(ivr=88.0)
    rej2: list[RejectionRecord] = []
    assert engine._check_stage1_regime("TEST", StrategyType.SELL_PUT, high_ivr, rej2) is False
    assert rej2[-1].reason_code == "IVR_TOO_HIGH"
    assert engine._check_stage1_regime("TEST", StrategyType.SELL_PUT_SPREAD, high_ivr, rej2) is True


def test_stage1_event_window_exclusion() -> None:
    as_of = date(2026, 12, 30)
    # Block every expiration within [as_of, as_of + 50] using an FOMC macro event
    blocking = [MarketEvent(date(2027, 1, 2), "FOMC", None, "Test FOMC")]
    provider = MockMarketDataProvider(as_of_date=as_of)
    cfg = ScreenerConfig(stage1=Stage1Config(block_macro_events=True))
    engine = OptionsScreenerEngine(
        cfg, provider, macro_events=blocking, ticker_event_overrides={}
    )
    res = engine.run(
        universe=["SPY"],
        strategies=[StrategyType.SELL_PUT_SPREAD],
        run_time_utc=datetime(2026, 12, 30, 15, 0, tzinfo=timezone.utc),
    )
    assert res.candidates_by_strategy[StrategyType.SELL_PUT_SPREAD] == []
    assert any(r.reason_code == "EVENT_BLOCKLIST" for r in res.rejections)


def test_dte_25_to_50_window_and_no_earnings_before_dte() -> None:
    as_of = date(2026, 12, 30)
    now_utc = datetime(2026, 12, 30, 15, 0, tzinfo=timezone.utc)
    cfg = ScreenerConfig()

    # 1. Default window enforces 25 <= DTE <= 50
    provider = MockMarketDataProvider(as_of_date=as_of)
    engine = OptionsScreenerEngine(cfg, provider, macro_events=[], ticker_event_overrides={})
    res_clean = engine.run(
        universe=["SPY", "QQQ", "NVDA", "AVGO"],
        strategies=[
            StrategyType.SELL_PUT,
            StrategyType.SELL_PUT_SPREAD,
            StrategyType.SELL_CALL_SPREAD,
        ],
        run_time_utc=now_utc,
    )
    all_cands = [c for lst in res_clean.candidates_by_strategy.values() for c in lst]
    assert len(all_cands) > 0
    assert all(25 <= c.dte <= 50 for c in all_cands)

    # 2. Earnings at as_of + 32d excludes 35/42/49 DTE while keeping 28 DTE
    earn_mid = {"SPY": [MarketEvent(as_of + timedelta(days=32), "EARNINGS", "SPY", "Q4")]}
    engine_mid = OptionsScreenerEngine(
        cfg, MockMarketDataProvider(as_of_date=as_of, ticker_events=earn_mid), macro_events=[], ticker_event_overrides={}
    )
    res_mid = engine_mid.run(
        universe=["SPY"],
        strategies=[StrategyType.SELL_PUT_SPREAD],
        run_time_utc=now_utc,
    )
    mid_cands = res_mid.candidates_by_strategy[StrategyType.SELL_PUT_SPREAD]
    assert len(mid_cands) > 0
    assert all(c.dte < 32 for c in mid_cands)

    # 3. Earnings at as_of + 10d (before all 25-50 DTE exps) blocks everything with EARNINGS_BEFORE_DTE
    earn_early = {"SPY": [MarketEvent(as_of + timedelta(days=10), "EARNINGS", "SPY", "Q4")]}
    engine_early = OptionsScreenerEngine(
        cfg, MockMarketDataProvider(as_of_date=as_of, ticker_events=earn_early), macro_events=[], ticker_event_overrides={}
    )
    res_early = engine_early.run(
        universe=["SPY"],
        strategies=[StrategyType.SELL_PUT_SPREAD],
        run_time_utc=now_utc,
    )
    assert res_early.candidates_by_strategy[StrategyType.SELL_PUT_SPREAD] == []
    assert any(r.reason_code == "EARNINGS_BEFORE_DTE" for r in res_early.rejections)


def test_stage2_credit_width_and_max_loss_gating() -> None:
    cfg = ScreenerConfig(
        general=replace(ScreenerConfig().general, account_equity=10_000.0),  # 2% cap = $200
        stage2=Stage2Config(
            min_credit_to_width=0.20,
            max_spread_loss_pct=0.02,
            credit_pricing_mode="mid",
            spread_candidate_widths=(2.0, 5.0),
            expected_move_multiplier=1.0,
        ),
    )
    engine = OptionsScreenerEngine(cfg, MockMarketDataProvider(), macro_events=[], ticker_event_overrides={})
    exp = date(2027, 1, 9)
    # Spot=100, EM=100*0.25*sqrt(10/365)≈4.14 -> short strike 95P is outside EM
    contracts = [
        # Short leg 95P: mid=0.50 (50 / 2.0 width = 0.25 >= 0.20; max_loss=$150 <= $200)
        OptionContract("TEST", "S95", exp, 10, "P", 95.0, 0.48, 0.52, 600, 1200, 0.26, -0.16),
        # Long leg 93P: width=2.0, mid=0.20 -> net credit=0.30, cr/w=0.15 (< 0.20, reject)
        OptionContract("TEST", "L93", exp, 10, "P", 93.0, 0.19, 0.21, 500, 1000, 0.27, -0.11),
        # Long leg 90P: width=5.0, mid=0.05 -> credit=0.45, cr/w=0.09 (reject)
        OptionContract("TEST", "L90", exp, 10, "P", 90.0, 0.04, 0.06, 500, 1000, 0.28, -0.05),
    ]
    rej: list[RejectionRecord] = []
    out = engine._scan_stage2_for_ticker_strategy(
        "TEST",
        StrategyType.SELL_PUT_SPREAD,
        _sample_metrics(atm_iv=0.25),
        {exp: contracts},
        [exp],
        rej,
    )
    assert out == []
    assert any(r.reason_code == "LOW_CREDIT_TO_WIDTH" for r in rej)

    # Now make 93P cheaper so net credit=0.50 (cr/w=0.25, max_loss=$150 <= $200 -> PASS)
    # and make 90P mid=0.00? Use 0.01/0.03 so credit=0.48, cr/w=0.096 (reject)
    contracts_pass = [
        OptionContract("TEST", "S95", exp, 10, "P", 95.0, 0.68, 0.72, 600, 1200, 0.26, -0.16),
        OptionContract("TEST", "L93", exp, 10, "P", 93.0, 0.19, 0.21, 500, 1000, 0.27, -0.11),
    ]
    rej2: list[RejectionRecord] = []
    out2 = engine._scan_stage2_for_ticker_strategy(
        "TEST",
        StrategyType.SELL_PUT_SPREAD,
        _sample_metrics(atm_iv=0.25),
        {exp: contracts_pass},
        [exp],
        rej2,
    )
    assert len(out2) == 1
    assert out2[0].width == 2.0
    assert abs(out2[0].credit_to_width - 0.25) < 1e-6
    assert out2[0].max_loss == 150.0


def test_full_mock_scan_produces_all_three_groups_sorted_by_desc_pop() -> None:
    cfg = ScreenerConfig()
    now_utc = datetime(2026, 12, 30, 15, 0, tzinfo=timezone.utc)
    provider = MockMarketDataProvider(as_of_date=date(2026, 12, 30))
    engine = OptionsScreenerEngine(cfg, provider, macro_events=[], ticker_event_overrides={})

    res = engine.run(
        universe=["SPY", "QQQ", "XSP", "NVDA", "AVGO"],
        strategies=[
            StrategyType.SELL_PUT,
            StrategyType.SELL_PUT_SPREAD,
            StrategyType.SELL_CALL_SPREAD,
        ],
        run_time_utc=now_utc,
    )

    for st in (
        StrategyType.SELL_PUT,
        StrategyType.SELL_PUT_SPREAD,
        StrategyType.SELL_CALL_SPREAD,
    ):
        cands = res.candidates_by_strategy[st]
        assert len(cands) > 0, f"Expected candidates for {st.value}"
        pops = [c.pop for c in cands]
        assert pops == sorted(pops, reverse=True), f"{st.value} not sorted descending by POP"
