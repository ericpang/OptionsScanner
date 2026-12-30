"""Two-stage weekly options income screener engine.

For large universes (e.g., S&P 500), `OptionsScreenerEngine.run()` executes two passes:
- Pass 1 (Stage-1A): Batch OHLCV load/cache + OHLCV-only regime checks (ZERO option-chain API calls).
- Pass 2 (Stage-1B + Stage-2): Option chain & event fetches ONLY for Stage-1A survivors,
  optionally parallelized with ThreadPoolExecutor while keeping SQLite writes on the main thread.
"""

from __future__ import annotations

import json
import math
import sys
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Sequence
from zoneinfo import ZoneInfo

from cache_store import MarketCacheStore
from config import ScreenerConfig
from indicators import (
    bs_delta,
    bs_implied_vol,
    calc_expected_move,
    calc_pop,
    compute_ohlcv_precheck_metrics,
    compute_underlying_metrics,
    estimate_atm_iv,
)
from models import (
    STRATEGY_DISPLAY_ORDER,
    Candidate,
    MarketEvent,
    OHLCVBar,
    OptionContract,
    RejectionRecord,
    ScanResult,
    StrategyType,
    UnderlyingMetrics,
)
from providers.base import MarketDataProvider


def load_events_calendar(
    events_file: str | Path,
) -> tuple[list[MarketEvent], dict[str, list[MarketEvent]]]:
    """Load macro events (FOMC/CPI) and manual ticker overrides from JSON."""
    path = Path(events_file)
    if not path.is_file():
        return [], {}
    data = json.loads(path.read_text(encoding="utf-8"))
    macro_events: list[MarketEvent] = []
    for item in data.get("macro_events", []):
        macro_events.append(
            MarketEvent(
                event_date=date.fromisoformat(str(item["date"])[:10]),
                event_type=str(item["event"]).upper().strip(),
                ticker=None,
                description=str(item.get("description", "")),
            )
        )
    ticker_overrides: dict[str, list[MarketEvent]] = {}
    for sym, items in data.get("ticker_overrides", {}).items():
        up = sym.upper().strip()
        ticker_overrides[up] = [
            MarketEvent(
                event_date=date.fromisoformat(str(it["date"])[:10]),
                event_type=str(it["event"]).upper().strip(),
                ticker=up,
                description=str(it.get("description", "")),
            )
            for it in items
        ]
    return macro_events, ticker_overrides


def find_blocking_event(
    today: date,
    expiration: date,
    macro_events: Sequence[MarketEvent],
    ticker_events: Sequence[MarketEvent],
    cfg: ScreenerConfig,
) -> MarketEvent | None:
    """Return the first blocking event falling inside [today, expiration] inclusive."""
    s1 = cfg.stage1
    if s1.block_macro_events:
        for ev in macro_events:
            if today <= ev.event_date <= expiration:
                return ev
    for ev in ticker_events:
        if not (today <= ev.event_date <= expiration):
            continue
        ev_type = ev.event_type.upper()
        if ev_type == "EARNINGS" and s1.block_earnings:
            return ev
        if ev_type in {"EX_DIVIDEND", "EX-DIVIDEND", "DIVIDEND"} and s1.block_ex_dividend:
            return ev
        if ev_type in {"FOMC", "CPI"} and s1.block_macro_events:
            return ev
    return None


def _strategy_dte_window(
    strategy: StrategyType,
    is_index_etf: bool,
    cfg: ScreenerConfig,
) -> tuple[int, int]:
    s1 = cfg.stage1
    if strategy == StrategyType.SELL_PUT:
        return s1.sell_put_dte_min, s1.sell_put_dte_max
    low, high = s1.spread_dte_min, s1.spread_dte_max
    if s1.allow_0dte_index and is_index_etf:
        low = min(low, s1.index_0dte_min)
        high = max(high, s1.index_0dte_max)
    return low, high


def _effective_credit(mid_px: float, natural_px: float, mode: str, haircut: float) -> float:
    if mode == "mid":
        return mid_px
    if mode == "natural":
        return natural_px
    return mid_px - haircut * max(0.0, mid_px - natural_px)


def _latest_expected_trading_day(as_of_date: date) -> date:
    """Return the most recent weekday <= as_of_date - 1 (accounting for market close/weekends)."""
    d = as_of_date - timedelta(days=1)
    while d.weekday() >= 5:  # Sat=5, Sun=6
        d -= timedelta(days=1)
    return d


class OptionsScreenerEngine:
    """Executes Stage-1 underlying/regime filters and Stage-2 contract/spread filters."""

    def __init__(
        self,
        cfg: ScreenerConfig,
        provider: MarketDataProvider,
        cache: MarketCacheStore | None = None,
        macro_events: Sequence[MarketEvent] | None = None,
        ticker_event_overrides: dict[str, list[MarketEvent]] | None = None,
    ) -> None:
        self.cfg = cfg
        self.provider = provider
        self.cache = cache
        if macro_events is None or ticker_event_overrides is None:
            loaded_macro, loaded_overrides = load_events_calendar(cfg.general.events_file)
            self.macro_events = list(macro_events) if macro_events is not None else loaded_macro
            self.ticker_event_overrides = (
                dict(ticker_event_overrides)
                if ticker_event_overrides is not None
                else loaded_overrides
            )
        else:
            self.macro_events = list(macro_events)
            self.ticker_event_overrides = dict(ticker_event_overrides)

    def _enrich_contract_greeks(
        self,
        contract: OptionContract,
        spot: float,
        fallback_iv: float,
    ) -> OptionContract:
        if contract.iv is not None and contract.delta is not None:
            return contract
        t_years = max(contract.dte, 1) / 365.0
        rate = self.cfg.general.risk_free_rate
        iv = contract.iv
        if iv is None or not (0.01 < iv < 5.0):
            solved = bs_implied_vol(
                market_price=contract.mid,
                spot=spot,
                strike=contract.strike,
                t_years=t_years,
                rate=rate,
                option_type=contract.option_type,
            )
            iv = solved if solved is not None else fallback_iv
        delta = contract.delta
        if delta is None:
            delta = bs_delta(spot, contract.strike, t_years, rate, iv, contract.option_type)
        return OptionContract(
            ticker=contract.ticker,
            symbol=contract.symbol,
            expiration=contract.expiration,
            dte=contract.dte,
            option_type=contract.option_type,
            strike=contract.strike,
            bid=contract.bid,
            ask=contract.ask,
            volume=contract.volume,
            open_interest=contract.open_interest,
            iv=iv,
            delta=delta,
            gamma=contract.gamma,
            theta=contract.theta,
            vega=contract.vega,
        )

    def _check_stage1a_ohlcv(
        self,
        ticker: str,
        strategy: StrategyType,
        pre: dict[str, float | bool | list[float]],
        rejections: list[RejectionRecord],
    ) -> bool:
        """OHLCV-only Stage-1A pre-filter (safe to run before any option-chain API call)."""
        s1 = self.cfg.stage1
        avg_vol = float(pre["avg_volume_20d"])
        spot = float(pre["spot"])
        ema_200 = float(pre["ema_200"])
        adx_14 = float(pre["adx_14"])
        plus_di = float(pre["plus_di"])
        minus_di = float(pre["minus_di"])
        high_20d = float(pre["high_20d"])
        bb_upper_20d = float(pre["bb_upper_20d"])
        hv_pct = float(pre["hv_percentile"])
        has_warm_iv = bool(pre["has_warm_iv_history"])

        # 1. Underlying liquidity (exempt configured indices such as SPX/XSP)
        if not self.cfg.is_volume_exempt(ticker):
            if avg_vol < s1.min_underlying_avg_volume:
                rejections.append(
                    RejectionRecord(
                        "STAGE_1",
                        ticker,
                        strategy.value,
                        "LOW_UNDERLYING_VOLUME",
                        f"avg_vol_20d={avg_vol:,.0f} < {s1.min_underlying_avg_volume:,.0f}",
                    )
                )
                return False

        # 2. Trend & Directional ADX guardrails
        if strategy in (StrategyType.SELL_PUT, StrategyType.SELL_PUT_SPREAD):
            if spot < ema_200:
                rejections.append(
                    RejectionRecord(
                        "STAGE_1",
                        ticker,
                        strategy.value,
                        "BELOW_EMA_200",
                        f"spot={spot:.2f} < EMA{s1.ema_period}={ema_200:.2f}",
                    )
                )
                return False
            if adx_14 > s1.max_adx_bearish_for_puts and minus_di > plus_di:
                rejections.append(
                    RejectionRecord(
                        "STAGE_1",
                        ticker,
                        strategy.value,
                        "BEARISH_ADX_SPIKE",
                        f"ADX={adx_14:.1f} > {s1.max_adx_bearish_for_puts:.1f} "
                        f"with -DI={minus_di:.1f} > +DI={plus_di:.1f}",
                    )
                )
                return False
        else:  # SELL_CALL_SPREAD
            below_ema = spot <= ema_200
            near_high = high_20d * (1.0 - s1.resistance_band_pct) <= spot <= high_20d * 1.005
            near_bb = spot >= bb_upper_20d * (1.0 - s1.resistance_band_pct)
            if not (below_ema or near_high or near_bb):
                rejections.append(
                    RejectionRecord(
                        "STAGE_1",
                        ticker,
                        strategy.value,
                        "CALL_TREND_NOT_AT_RESISTANCE",
                        f"spot={spot:.2f} > EMA{s1.ema_period}={ema_200:.2f} "
                        f"and outside resistance band (20dH={high_20d:.2f}, BB={bb_upper_20d:.2f})",
                    )
                )
                return False
            if adx_14 > s1.max_adx_bullish_for_calls and plus_di > minus_di:
                rejections.append(
                    RejectionRecord(
                        "STAGE_1",
                        ticker,
                        strategy.value,
                        "BULLISH_ADX_SQUEEZE",
                        f"ADX={adx_14:.1f} > {s1.max_adx_bullish_for_calls:.1f} "
                        f"with +DI={plus_di:.1f} > -DI={minus_di:.1f}",
                    )
                )
                return False

        # 3. Cold-start HV percentile check (only when IV cache is not yet warm)
        if not has_warm_iv:
            if hv_pct < s1.ivr_min:
                rejections.append(
                    RejectionRecord(
                        "STAGE_1",
                        ticker,
                        strategy.value,
                        "IVR_TOO_LOW",
                        f"HV_PCT_PROXY={hv_pct:.1f}% < {s1.ivr_min:.1f}%",
                    )
                )
                return False
            if hv_pct > s1.ivr_max:
                allow_high = strategy != StrategyType.SELL_PUT and s1.allow_high_ivr_for_spreads
                if not allow_high:
                    rejections.append(
                        RejectionRecord(
                            "STAGE_1",
                            ticker,
                            strategy.value,
                            "IVR_TOO_HIGH",
                            f"HV_PCT_PROXY={hv_pct:.1f}% > {s1.ivr_max:.1f}%",
                        )
                    )
                    return False

        return True

    def _check_stage1b_volatility(
        self,
        ticker: str,
        strategy: StrategyType,
        metrics: UnderlyingMetrics,
        rejections: list[RejectionRecord],
    ) -> bool:
        """Option-IV dependent Stage-1B checks (vol edge + warm IVR)."""
        s1 = self.cfg.stage1
        diff_ok = metrics.iv_minus_rv_pts >= s1.vol_edge_diff_min
        ratio_ok = metrics.iv_rv_ratio >= s1.vol_edge_ratio_min
        edge_ok = (diff_ok or ratio_ok) if s1.vol_edge_mode == "or" else (diff_ok and ratio_ok)
        if not edge_ok:
            rejections.append(
                RejectionRecord(
                    "STAGE_1",
                    ticker,
                    strategy.value,
                    "INSUFFICIENT_VOL_EDGE",
                    f"IV-RV={metrics.iv_minus_rv_pts:+.1f}pts, IV/RV={metrics.iv_rv_ratio:.2f} "
                    f"(need diff>={s1.vol_edge_diff_min:.1f} {s1.vol_edge_mode} ratio>={s1.vol_edge_ratio_min:.2f})",
                )
            )
            return False

        if metrics.ivr < s1.ivr_min:
            tag = "HV_PCT_PROXY" if metrics.ivr_is_proxy else "IVR"
            rejections.append(
                RejectionRecord(
                    "STAGE_1",
                    ticker,
                    strategy.value,
                    "IVR_TOO_LOW",
                    f"{tag}={metrics.ivr:.1f}% < {s1.ivr_min:.1f}%",
                )
            )
            return False
        if metrics.ivr > s1.ivr_max:
            allow_high = strategy != StrategyType.SELL_PUT and s1.allow_high_ivr_for_spreads
            if not allow_high:
                tag = "HV_PCT_PROXY" if metrics.ivr_is_proxy else "IVR"
                rejections.append(
                    RejectionRecord(
                        "STAGE_1",
                        ticker,
                        strategy.value,
                        "IVR_TOO_HIGH",
                        f"{tag}={metrics.ivr:.1f}% > {s1.ivr_max:.1f}%",
                    )
                )
                return False
        return True

    def _check_stage1_regime(
        self,
        ticker: str,
        strategy: StrategyType,
        metrics: UnderlyingMetrics,
        rejections: list[RejectionRecord],
    ) -> bool:
        """Combined Stage-1 check (retained for direct unit testing and compatibility)."""
        pre: dict[str, float | bool | list[float]] = {
            "spot": metrics.spot,
            "ema_200": metrics.ema_200,
            "avg_volume_20d": metrics.avg_volume_20d,
            "adx_14": metrics.adx_14,
            "plus_di": metrics.plus_di,
            "minus_di": metrics.minus_di,
            "high_20d": metrics.high_20d,
            "bb_upper_20d": metrics.bb_upper_20d,
            "hv_percentile": metrics.ivr,
            "has_warm_iv_history": not metrics.ivr_is_proxy,
        }
        if not self._check_stage1a_ohlcv(ticker, strategy, pre, rejections):
            return False
        return self._check_stage1b_volatility(ticker, strategy, metrics, rejections)

    def _short_leg_abs_spread_cap(self, mid: float) -> float:
        s2 = self.cfg.stage2
        return s2.max_abs_spread_under_3 if mid < 3.0 else s2.max_abs_spread_3_or_more

    def _evaluate_short_leg(
        self,
        contract: OptionContract,
        strategy: StrategyType,
        spot: float,
        expected_move: float,
        is_index_etf: bool,
        ivr: float,
        rejections: list[RejectionRecord],
    ) -> bool:
        s2 = self.cfg.stage2
        min_vol = s2.min_volume_index_etf if is_index_etf else s2.min_volume_equity
        min_oi = s2.min_oi_index_etf if is_index_etf else s2.min_oi_equity
        max_rel = s2.max_rel_spread_index_etf if is_index_etf else s2.max_rel_spread_equity

        if contract.volume < min_vol:
            rejections.append(
                RejectionRecord("STAGE_2", contract.ticker, strategy.value, "LOW_OPTION_VOLUME",
                                f"{contract.strike}{contract.option_type} vol={contract.volume} < {min_vol}")
            )
            return False
        if contract.open_interest < min_oi:
            rejections.append(
                RejectionRecord("STAGE_2", contract.ticker, strategy.value, "LOW_OPEN_INTEREST",
                                f"{contract.strike}{contract.option_type} oi={contract.open_interest} < {min_oi}")
            )
            return False
        if contract.bid <= 0 or contract.mid <= 0:
            rejections.append(
                RejectionRecord("STAGE_2", contract.ticker, strategy.value, "INVALID_QUOTE",
                                f"{contract.strike}{contract.option_type} bid={contract.bid} ask={contract.ask}")
            )
            return False
        abs_cap = self._short_leg_abs_spread_cap(contract.mid)
        if contract.abs_spread > abs_cap + 1e-9:
            rejections.append(
                RejectionRecord("STAGE_2", contract.ticker, strategy.value, "WIDE_BID_ASK_ABS",
                                f"{contract.strike}{contract.option_type} sprd=${contract.abs_spread:.2f} > ${abs_cap:.2f}")
            )
            return False
        if contract.rel_spread > max_rel + 1e-9:
            rejections.append(
                RejectionRecord("STAGE_2", contract.ticker, strategy.value, "WIDE_BID_ASK_REL",
                                f"{contract.strike}{contract.option_type} sprd={contract.rel_spread*100:.1f}% > {max_rel*100:.1f}%")
            )
            return False

        abs_delta = abs(contract.delta or 0.0)
        if strategy == StrategyType.SELL_PUT:
            d_min, d_max = s2.sell_put_delta_min, s2.sell_put_delta_max
        else:
            d_min = s2.spread_delta_min
            d_max = (
                s2.high_iv_etf_spread_delta_max
                if (is_index_etf and ivr >= 50.0)
                else s2.spread_delta_max
            )
        if not (d_min <= abs_delta <= d_max):
            rejections.append(
                RejectionRecord("STAGE_2", contract.ticker, strategy.value, "DELTA_OUT_OF_RANGE",
                                f"{contract.strike}{contract.option_type} |delta|={abs_delta:.3f} not in [{d_min:.2f}, {d_max:.2f}]")
            )
            return False

        req_buffer = s2.expected_move_multiplier * expected_move
        dist = (spot - contract.strike) if contract.option_type == "P" else (contract.strike - spot)
        if dist < req_buffer:
            rejections.append(
                RejectionRecord("STAGE_2", contract.ticker, strategy.value, "INSIDE_EXPECTED_MOVE",
                                f"{contract.strike}{contract.option_type} dist=${dist:.2f} < EM=${req_buffer:.2f}")
            )
            return False
        return True

    def _evaluate_long_leg(
        self,
        contract: OptionContract,
        is_index_etf: bool,
    ) -> tuple[bool, str]:
        s2 = self.cfg.stage2
        short_min_vol = s2.min_volume_index_etf if is_index_etf else s2.min_volume_equity
        short_min_oi = s2.min_oi_index_etf if is_index_etf else s2.min_oi_equity
        min_vol = math.ceil(short_min_vol * s2.long_leg_liquidity_factor)
        min_oi = math.ceil(short_min_oi * s2.long_leg_liquidity_factor)

        if contract.ask <= 0:
            return False, "LONG_LEG_INVALID_QUOTE"
        if contract.volume < min_vol:
            return False, "LONG_LEG_LOW_VOLUME"
        if contract.open_interest < min_oi:
            return False, "LONG_LEG_LOW_OI"
        abs_cap = self._short_leg_abs_spread_cap(contract.mid) * s2.long_leg_max_abs_spread_multiplier
        if contract.abs_spread > abs_cap + 1e-9:
            return False, "LONG_LEG_WIDE_SPREAD"
        return True, ""

    def _scan_stage2_for_ticker_strategy(
        self,
        ticker: str,
        strategy: StrategyType,
        metrics: UnderlyingMetrics,
        chain_by_exp: dict[date, list[OptionContract]],
        allowed_exps: list[date],
        rejections: list[RejectionRecord],
    ) -> list[Candidate]:
        s2 = self.cfg.stage2
        rate = self.cfg.general.risk_free_rate
        equity = self.cfg.general.account_equity
        is_index_etf = self.cfg.is_index_or_etf(ticker)
        opt_type = "C" if strategy == StrategyType.SELL_CALL_SPREAD else "P"
        candidates: list[Candidate] = []

        for exp in allowed_exps:
            exp_contracts = chain_by_exp.get(exp, [])
            if not exp_contracts:
                continue
            dte = exp_contracts[0].dte
            exp_atm_iv = estimate_atm_iv(exp_contracts, metrics.spot) or metrics.atm_iv
            enriched = [
                self._enrich_contract_greeks(c, metrics.spot, exp_atm_iv)
                for c in exp_contracts
                if c.option_type == opt_type
            ]
            if not enriched:
                continue

            expected_move = calc_expected_move(metrics.spot, exp_atm_iv, dte)
            by_strike: dict[float, OptionContract] = {round(c.strike, 4): c for c in enriched}
            t_years = max(dte, 1) / 365.0

            for short in enriched:
                if not self._evaluate_short_leg(
                    short, strategy, metrics.spot, expected_move, is_index_etf, metrics.ivr, rejections
                ):
                    continue

                notes: list[str] = []
                if metrics.ivr_is_proxy:
                    notes.append("IVR_PROXY")
                if self.cfg.is_volume_exempt(ticker):
                    notes.append("VOL_EXEMPT")
                if metrics.ivr > self.cfg.stage1.ivr_max:
                    notes.append("HIGH_IVR_SPREAD")

                if strategy == StrategyType.SELL_PUT:
                    credit = _effective_credit(
                        short.mid, short.bid, s2.credit_pricing_mode, s2.slippage_haircut
                    )
                    if credit <= 0:
                        continue
                    max_loss = (short.strike - credit) * 100.0
                    cap = equity * s2.max_csp_notional_pct
                    if max_loss > cap:
                        rejections.append(
                            RejectionRecord(
                                "STAGE_2",
                                ticker,
                                strategy.value,
                                "CSP_NOTIONAL_CAP",
                                f"{short.strike}P max_loss=${max_loss:,.0f} > ${cap:,.0f} ({s2.max_csp_notional_pct*100:.0f}% eq)",
                            )
                        )
                        continue
                    breakeven = short.strike - credit
                    pop = calc_pop(metrics.spot, breakeven, t_years, rate, exp_atm_iv, "above")
                    est_roc = (credit * 100.0 / max_loss) * 100.0 if max_loss > 0 else 0.0
                    ann_roc = est_roc * (365.0 / max(dte, 1))
                    candidates.append(
                        Candidate(
                            ticker=ticker,
                            strategy=strategy,
                            expiration=exp,
                            dte=dte,
                            short_strike=short.strike,
                            long_strike=None,
                            pop=pop,
                            short_delta=short.delta or 0.0,
                            iv=short.iv or exp_atm_iv,
                            rv_20d=metrics.rv_20d,
                            iv_minus_rv_pts=((short.iv or exp_atm_iv) - metrics.rv_20d) * 100.0,
                            ivr=metrics.ivr,
                            ivr_is_proxy=metrics.ivr_is_proxy,
                            bid=short.bid,
                            ask=short.ask,
                            mid=short.mid,
                            spread_pct=short.rel_spread * 100.0,
                            credit=credit,
                            width=None,
                            credit_to_width=None,
                            max_loss=max_loss,
                            est_roc=est_roc,
                            annualized_roc=ann_roc,
                            expected_move=expected_move,
                            breakeven=breakeven,
                            notes=tuple(notes),
                        )
                    )
                else:
                    for width in s2.spread_candidate_widths:
                        target_long = (
                            round(short.strike - width, 4)
                            if strategy == StrategyType.SELL_PUT_SPREAD
                            else round(short.strike + width, 4)
                        )
                        long_leg = by_strike.get(target_long)
                        if long_leg is None:
                            continue
                        long_ok, long_reason = self._evaluate_long_leg(long_leg, is_index_etf)
                        if not long_ok:
                            rejections.append(
                                RejectionRecord(
                                    "STAGE_2",
                                    ticker,
                                    strategy.value,
                                    long_reason,
                                    f"{short.strike}/{long_leg.strike}{opt_type}",
                                )
                            )
                            continue

                        net_mid = short.mid - long_leg.mid
                        net_natural = short.bid - long_leg.ask
                        net_ask = short.ask - long_leg.bid
                        credit = _effective_credit(
                            net_mid, net_natural, s2.credit_pricing_mode, s2.slippage_haircut
                        )
                        if credit <= 0 or credit >= width:
                            continue

                        cr_width = credit / width
                        if cr_width < s2.min_credit_to_width:
                            rejections.append(
                                RejectionRecord(
                                    "STAGE_2",
                                    ticker,
                                    strategy.value,
                                    "LOW_CREDIT_TO_WIDTH",
                                    f"{short.strike}/{long_leg.strike}{opt_type} cr/w={cr_width:.2f} < {s2.min_credit_to_width:.2f}",
                                )
                            )
                            continue

                        max_loss = (width - credit) * 100.0
                        cap = equity * s2.max_spread_loss_pct
                        if max_loss > cap:
                            rejections.append(
                                RejectionRecord(
                                    "STAGE_2",
                                    ticker,
                                    strategy.value,
                                    "SPREAD_MAX_LOSS_CAP",
                                    f"{short.strike}/{long_leg.strike}{opt_type} max_loss=${max_loss:,.0f} > ${cap:,.0f}",
                                )
                            )
                            continue

                        leg_notes = list(notes)
                        if s2.min_credit_to_width <= cr_width <= s2.target_credit_to_width_max:
                            leg_notes.append("TARGET_CRW")

                        if strategy == StrategyType.SELL_PUT_SPREAD:
                            breakeven = short.strike - credit
                            pop = calc_pop(metrics.spot, breakeven, t_years, rate, exp_atm_iv, "above")
                        else:
                            breakeven = short.strike + credit
                            pop = calc_pop(metrics.spot, breakeven, t_years, rate, exp_atm_iv, "below")

                        est_roc = (credit * 100.0 / max_loss) * 100.0 if max_loss > 0 else 0.0
                        ann_roc = est_roc * (365.0 / max(dte, 1))
                        spread_pct = (
                            max(0.0, net_ask - net_natural) / net_mid * 100.0
                            if net_mid > 0
                            else 0.0
                        )
                        candidates.append(
                            Candidate(
                                ticker=ticker,
                                strategy=strategy,
                                expiration=exp,
                                dte=dte,
                                short_strike=short.strike,
                                long_strike=long_leg.strike,
                                pop=pop,
                                short_delta=short.delta or 0.0,
                                iv=short.iv or exp_atm_iv,
                                rv_20d=metrics.rv_20d,
                                iv_minus_rv_pts=((short.iv or exp_atm_iv) - metrics.rv_20d) * 100.0,
                                ivr=metrics.ivr,
                                ivr_is_proxy=metrics.ivr_is_proxy,
                                bid=net_natural,
                                ask=net_ask,
                                mid=net_mid,
                                spread_pct=spread_pct,
                                credit=credit,
                                width=width,
                                credit_to_width=cr_width,
                                max_loss=max_loss,
                                est_roc=est_roc,
                                annualized_roc=ann_roc,
                                expected_move=expected_move,
                                breakeven=breakeven,
                                notes=tuple(leg_notes),
                            )
                        )

        candidates.sort(
            key=lambda c: (-c.pop, -c.est_roc, -c.iv_minus_rv_pts, c.ticker, c.expiration)
        )
        return candidates[: self.cfg.stage2.max_candidates_per_ticker_strategy]

    def _load_ohlcv_batch(
        self,
        tickers: list[str],
        as_of_date: date,
        use_cache: bool,
    ) -> dict[str, list[OHLCVBar]]:
        bars_map: dict[str, list[OHLCVBar]] = {}
        min_bars = self.cfg.stage1.ema_period + 5
        expected_latest = _latest_expected_trading_day(as_of_date)
        max_stale_date = expected_latest - timedelta(days=max(0, self.cfg.general.ohlcv_cache_max_age_days - 1))

        missing_or_stale: list[str] = []
        exclude_mock = self.provider.name != "mock"
        if use_cache and self.cache is not None:
            for ticker in tickers:
                latest_dt = self.cache.get_latest_bar_date(
                    ticker, interval="1d", exclude_mock=exclude_mock
                )
                if latest_dt is not None and latest_dt >= max_stale_date:
                    cached_bars = self.cache.get_ohlcv(
                        ticker, limit=300, interval="1d", exclude_mock=exclude_mock
                    )
                    if len(cached_bars) >= min_bars:
                        bars_map[ticker] = cached_bars
                        # Prime yfinance spot cache if supported so option chains avoid re-fetching bars
                        if hasattr(self.provider, "_spot_cache"):
                            getattr(self.provider, "_spot_cache")[ticker] = cached_bars[-1].close
                        continue
                missing_or_stale.append(ticker)
        else:
            missing_or_stale = list(tickers)

        if missing_or_stale:
            if len(tickers) > 10:
                print(
                    f"[Pass 1] Downloading OHLCV for {len(missing_or_stale)}/{len(tickers)} ticker(s)...",
                    file=sys.stderr,
                )
            fetched = self.provider.get_ohlcv_bulk(missing_or_stale, lookback_days=300)
            for ticker, bars in fetched.items():
                bars_map[ticker] = bars
                if self.cache is not None:
                    self.cache.upsert_ohlcv(
                        ticker, bars, interval="1d", source=self.provider.name
                    )

        return bars_map

    def _fetch_chain_and_events(
        self,
        ticker: str,
        min_dte: int,
        max_dte: int,
        as_of_date: date,
        delay_sec: float,
    ) -> tuple[str, list[OptionContract], list[MarketEvent], Exception | None]:
        if delay_sec > 0:
            time.sleep(delay_sec)
        try:
            chain = self.provider.get_option_chain(ticker, min_dte, max_dte, as_of_date)
            events = self.provider.get_ticker_events(ticker)
            return ticker, chain, events, None
        except Exception as exc:
            return ticker, [], [], exc

    def run(
        self,
        universe: Sequence[str],
        strategies: Sequence[StrategyType],
        run_time_utc: datetime | None = None,
        use_cache: bool = True,
        run_options: bool = True,
        run_stock_filter_flag: bool | None = None,
    ) -> ScanResult:
        now_utc = run_time_utc or datetime.now(timezone.utc)
        market_tz = ZoneInfo(self.cfg.general.market_timezone)
        as_of_date = now_utc.astimezone(market_tz).date()

        ordered_strategies = [st for st in STRATEGY_DISPLAY_ORDER if st in strategies] if run_options else []
        tickers = list(dict.fromkeys(sym.upper().strip() for sym in universe if sym.strip()))
        verbose = len(tickers) > 10

        rejections: list[RejectionRecord] = []
        stage1_passed_counts: dict[StrategyType, int] = {st: 0 for st in ordered_strategies}
        candidates_by_strategy: dict[StrategyType, list[Candidate]] = {
            st: [] for st in ordered_strategies
        }
        metrics_by_ticker: dict[str, UnderlyingMetrics] = {}
        cached_events_map: dict[str, list[MarketEvent]] = {}

        # ---------------- PASS 1: Batch OHLCV + Stage-1A Pre-Filter ----------------
        bars_map = self._load_ohlcv_batch(tickers, as_of_date, use_cache=use_cache)
        latest_ohlcv_date = max(
            (bars[-1].date for bars in bars_map.values() if bars),
            default=None,
        )
        exclude_mock = self.provider.name != "mock"

        survivors: dict[str, tuple[list[OHLCVBar], list[float], dict[str, float | bool | list[float]], list[StrategyType]]] = {}
        if run_options and ordered_strategies:
            for ticker in tickers:
                bars = bars_map.get(ticker)
                if not bars:
                    for st in ordered_strategies:
                        rejections.append(
                            RejectionRecord("STAGE_1", ticker, st.value, "DATA_FETCH_ERROR", "No OHLCV bars returned")
                        )
                    continue

                iv_history = (
                    self.cache.get_iv_history(ticker, limit=252, exclude_mock=exclude_mock)
                    if self.cache is not None
                    else []
                )
                try:
                    pre = compute_ohlcv_precheck_metrics(ticker, bars, iv_history, self.cfg.stage1)
                except ValueError as exc:
                    for st in ordered_strategies:
                        rejections.append(
                            RejectionRecord("STAGE_1", ticker, st.value, "METRICS_ERROR", str(exc))
                        )
                    continue

                passed_strats = [
                    st
                    for st in ordered_strategies
                    if self._check_stage1a_ohlcv(ticker, st, pre, rejections)
                ]
                if passed_strats:
                    survivors[ticker] = (bars, iv_history, pre, passed_strats)

            stage1a_count = len(survivors)
            if verbose:
                print(
                    f"[Pass 1] Loaded OHLCV for {len(bars_map)}/{len(tickers)} tickers; "
                    f"{stage1a_count} survived Stage-1A pre-filter.",
                    file=sys.stderr,
                )
        else:
            stage1a_count = 0
            if verbose:
                print(
                    f"[Pass 1] Loaded OHLCV for {len(bars_map)}/{len(tickers)} tickers (stocks-only mode).",
                    file=sys.stderr,
                )

        # -------- PASS 2: Option Chains + Stage-1B + Stage-2 (Survivors Only) --------
        chain_results: dict[str, tuple[list[OptionContract], list[MarketEvent], Exception | None]] = {}
        survivor_list = list(survivors.keys())
        delay_sec = self.cfg.general.chain_request_delay_ms / 1000.0
        max_workers = 1 if self.provider.name == "mock" else self.cfg.general.chain_max_workers

        if survivor_list:
            if verbose:
                print(
                    f"[Pass 2] Fetching option chains for {len(survivor_list)} survivor(s) "
                    f"(workers={max_workers})...",
                    file=sys.stderr,
                )
            if max_workers <= 1:
                for idx, ticker in enumerate(survivor_list, start=1):
                    _, _, _, passed_strats = survivors[ticker]
                    is_idx = self.cfg.is_index_or_etf(ticker)
                    windows = [_strategy_dte_window(st, is_idx, self.cfg) for st in passed_strats]
                    _, ch, evs, err = self._fetch_chain_and_events(
                        ticker,
                        min(w[0] for w in windows),
                        max(w[1] for w in windows),
                        as_of_date,
                        delay_sec=0.0 if self.provider.name == "mock" else delay_sec,
                    )
                    chain_results[ticker] = (ch, evs, err)
                    if verbose and (idx % 25 == 0 or idx == len(survivor_list)):
                        print(f"[Pass 2] Progress: {idx}/{len(survivor_list)} chains fetched", file=sys.stderr)
            else:
                with ThreadPoolExecutor(max_workers=max_workers) as pool:
                    futures = {}
                    for ticker in survivor_list:
                        _, _, _, passed_strats = survivors[ticker]
                        is_idx = self.cfg.is_index_or_etf(ticker)
                        windows = [_strategy_dte_window(st, is_idx, self.cfg) for st in passed_strats]
                        fut = pool.submit(
                            self._fetch_chain_and_events,
                            ticker,
                            min(w[0] for w in windows),
                            max(w[1] for w in windows),
                            as_of_date,
                            delay_sec,
                        )
                        futures[fut] = ticker
                    done_count = 0
                    for fut in as_completed(futures):
                        ticker, ch, evs, err = fut.result()
                        chain_results[ticker] = (ch, evs, err)
                        done_count += 1
                        if verbose and (done_count % 25 == 0 or done_count == len(survivor_list)):
                            print(
                                f"[Pass 2] Progress: {done_count}/{len(survivor_list)} chains fetched",
                                file=sys.stderr,
                            )

        # Evaluate Stage-1B & Stage-2 and write IV snapshots strictly on the main thread
        for ticker in survivor_list:
            bars, iv_history, pre, passed_strats = survivors[ticker]
            chain, provider_events, err = chain_results[ticker]
            if err is None:
                cached_events_map[ticker] = list(provider_events)
            if err is not None:
                code = (
                    "WEBULL_OPTION_UNSUBSCRIBED"
                    if "US_OPTION_NOT_SUBSCRIBED" in str(err)
                    else "DATA_FETCH_ERROR"
                )
                for st in passed_strats:
                    rejections.append(
                        RejectionRecord("STAGE_1", ticker, st.value, code, str(err))
                    )
                continue

            is_index_etf = self.cfg.is_index_or_etf(ticker)
            if not chain:
                windows = [_strategy_dte_window(st, is_index_etf, self.cfg) for st in passed_strats]
                for st in passed_strats:
                    rejections.append(
                        RejectionRecord(
                            "STAGE_1",
                            ticker,
                            st.value,
                            "EMPTY_OPTION_CHAIN",
                            f"No contracts found in DTE [{min(w[0] for w in windows)}, {max(w[1] for w in windows)}]",
                        )
                    )
                continue

            spot = float(pre["spot"])
            atm_iv = estimate_atm_iv(chain, spot)
            if atm_iv is None:
                for st in passed_strats:
                    rejections.append(
                        RejectionRecord("STAGE_1", ticker, st.value, "MISSING_ATM_IV", "No valid ATM IV")
                    )
                continue

            metrics = compute_underlying_metrics(
                ticker, bars, atm_iv, iv_history, self.cfg.stage1, precheck=pre
            )
            metrics_by_ticker[ticker] = metrics
            if self.cache is not None:
                self.cache.record_iv_snapshot(
                    ticker, as_of_date, metrics.atm_iv, metrics.rv_20d, metrics.spot, self.provider.name
                )

            ticker_events = list(provider_events) + list(self.ticker_event_overrides.get(ticker, []))
            chain_by_exp: dict[date, list[OptionContract]] = defaultdict(list)
            for c in chain:
                chain_by_exp[c.expiration].append(c)

            for st in passed_strats:
                if not self._check_stage1b_volatility(ticker, st, metrics, rejections):
                    continue

                d_min, d_max = _strategy_dte_window(st, is_index_etf, self.cfg)
                in_window_exps = sorted(
                    exp
                    for exp, contracts in chain_by_exp.items()
                    if d_min <= contracts[0].dte <= d_max
                )
                if not in_window_exps:
                    rejections.append(
                        RejectionRecord(
                            "STAGE_1",
                            ticker,
                            st.value,
                            "NO_EXPIRATIONS_IN_DTE",
                            f"No expirations inside DTE [{d_min}, {d_max}]",
                        )
                    )
                    continue

                allowed_exps: list[date] = []
                blocked_details: list[str] = []
                blocked_by_earnings = False
                for exp in in_window_exps:
                    ev = find_blocking_event(
                        as_of_date, exp, self.macro_events, ticker_events, self.cfg
                    )
                    if ev is not None:
                        if ev.event_type.upper() == "EARNINGS":
                            blocked_by_earnings = True
                        blocked_details.append(f"{exp.isoformat()}({ev.event_type}:{ev.event_date.isoformat()})")
                    else:
                        allowed_exps.append(exp)

                if not allowed_exps:
                    reason_code = "EARNINGS_BEFORE_DTE" if blocked_by_earnings else "EVENT_BLOCKLIST"
                    rejections.append(
                        RejectionRecord(
                            "STAGE_1",
                            ticker,
                            st.value,
                            reason_code,
                            f"All expirations blocked: {', '.join(blocked_details)}",
                        )
                    )
                    continue

                stage1_passed_counts[st] += 1
                found = self._scan_stage2_for_ticker_strategy(
                    ticker, st, metrics, chain_by_exp, allowed_exps, rejections
                )
                candidates_by_strategy[st].extend(found)

        for st in ordered_strategies:
            candidates_by_strategy[st].sort(
                key=lambda c: (-c.pop, -c.est_roc, -c.iv_minus_rv_pts, c.ticker, c.expiration)
            )

        # ---------------- PASS 3: S&P 500 Stocks Filter (reuses Pass-1 OHLCV) ----------------
        do_stock_filter = (
            self.cfg.stock_filter.enabled
            if run_stock_filter_flag is None
            else run_stock_filter_flag
        )
        stock_candidates = []
        stock_rejections: list[RejectionRecord] = []
        stock_scanned_count = 0
        if do_stock_filter:
            from stock_filter import run_stock_filter

            stock_candidates, stock_rejections, stock_scanned_count = run_stock_filter(
                tickers=tickers,
                bars_map=bars_map,
                cfg=self.cfg,
                provider=self.provider,
                cache=self.cache,
                as_of_date=as_of_date,
                ticker_event_overrides=self.ticker_event_overrides,
                cached_events_map=cached_events_map,
            )
            if verbose:
                print(
                    f"[Stock Filter] Qualified {len(stock_candidates)} / {stock_scanned_count} non-ETF stock(s).",
                    file=sys.stderr,
                )

        return ScanResult(
            run_time_utc=now_utc,
            provider_name=self.provider.name,
            provider_warnings=list(self.provider.warnings),
            universe=tickers,
            strategies=ordered_strategies,
            stage1_passed_counts=stage1_passed_counts,
            candidates_by_strategy=candidates_by_strategy,
            rejections=rejections,
            underlying_metrics=metrics_by_ticker,
            stage1a_survivor_count=stage1a_count,
            stock_candidates=stock_candidates,
            stock_rejections=stock_rejections,
            stock_scanned_count=stock_scanned_count,
            latest_ohlcv_date=latest_ohlcv_date,
        )
