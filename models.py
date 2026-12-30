"""Domain models for the weekly options income screener."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from enum import Enum
from typing import Literal


class StrategyType(str, Enum):
    SELL_PUT = "SELL_PUT"
    SELL_PUT_SPREAD = "SELL_PUT_SPREAD"
    SELL_CALL_SPREAD = "SELL_CALL_SPREAD"

    @property
    def display_name(self) -> str:
        return {
            StrategyType.SELL_PUT: "Sell Put",
            StrategyType.SELL_PUT_SPREAD: "Sell Put Spread",
            StrategyType.SELL_CALL_SPREAD: "Sell Call Spread",
        }[self]


STRATEGY_DISPLAY_ORDER: tuple[StrategyType, ...] = (
    StrategyType.SELL_PUT,
    StrategyType.SELL_PUT_SPREAD,
    StrategyType.SELL_CALL_SPREAD,
)


def parse_strategies(raw: str | list[str] | tuple[str, ...]) -> list[StrategyType]:
    """Parse CLI/config strategy strings into ordered StrategyType enum values."""
    items = raw.split(",") if isinstance(raw, str) else list(raw)
    mapping = {
        "sell_put": StrategyType.SELL_PUT,
        "csp": StrategyType.SELL_PUT,
        "sell_put_spread": StrategyType.SELL_PUT_SPREAD,
        "put_spread": StrategyType.SELL_PUT_SPREAD,
        "sell_call_spread": StrategyType.SELL_CALL_SPREAD,
        "call_spread": StrategyType.SELL_CALL_SPREAD,
    }
    selected: list[StrategyType] = []
    for item in items:
        key = item.strip().lower()
        if not key:
            continue
        if key not in mapping:
            raise ValueError(
                f"Unknown strategy {item!r}. Allowed: sell_put, sell_put_spread, sell_call_spread"
            )
        st = mapping[key]
        if st not in selected:
            selected.append(st)
    # Always preserve canonical display order
    return [st for st in STRATEGY_DISPLAY_ORDER if st in selected]


@dataclass(frozen=True)
class OHLCVBar:
    date: date
    open: float
    high: float
    low: float
    close: float
    volume: float


@dataclass(frozen=True)
class MarketEvent:
    event_date: date
    event_type: str  # EARNINGS, EX_DIVIDEND, FOMC, CPI
    ticker: str | None = None
    description: str = ""


@dataclass(frozen=True)
class OptionContract:
    ticker: str
    symbol: str
    expiration: date
    dte: int
    option_type: Literal["P", "C"]
    strike: float
    bid: float
    ask: float
    volume: int
    open_interest: int
    iv: float | None = None  # decimal (e.g., 0.22 for 22%)
    delta: float | None = None  # signed: negative for puts, positive for calls
    gamma: float | None = None
    theta: float | None = None
    vega: float | None = None

    @property
    def mid(self) -> float:
        return (self.bid + self.ask) / 2.0

    @property
    def abs_spread(self) -> float:
        return max(0.0, self.ask - self.bid)

    @property
    def rel_spread(self) -> float:
        m = self.mid
        if m <= 0:
            return float("inf")
        return self.abs_spread / m


@dataclass(frozen=True)
class UnderlyingMetrics:
    ticker: str
    spot: float
    ema_200: float
    atr_pct: float
    rv_20d: float  # decimal (e.g., 0.16)
    atm_iv: float  # decimal (e.g., 0.22)
    iv_minus_rv_pts: float  # percentage points (e.g., 6.0)
    iv_rv_ratio: float
    ivr: float  # 0..100
    ivr_is_proxy: bool
    avg_volume_20d: float
    adx_14: float
    plus_di: float
    minus_di: float
    high_20d: float
    bb_upper_20d: float


@dataclass(frozen=True)
class RejectionRecord:
    stage: str  # "STAGE_1" or "STAGE_2"
    ticker: str
    strategy: str
    reason_code: str
    detail: str


@dataclass(frozen=True)
class Candidate:
    ticker: str
    strategy: StrategyType
    expiration: date
    dte: int
    short_strike: float
    long_strike: float | None
    pop: float  # Probability of Profit in % (0..100)
    short_delta: float  # signed delta
    iv: float  # decimal
    rv_20d: float  # decimal
    iv_minus_rv_pts: float  # vol points
    ivr: float  # 0..100
    ivr_is_proxy: bool
    bid: float
    ask: float
    mid: float
    spread_pct: float  # % of mid (e.g., 4.5 for 4.5%)
    credit: float  # per share
    width: float | None  # per share (None for CSP)
    credit_to_width: float | None  # ratio 0..1 (None for CSP)
    max_loss: float  # dollars per contract (x100)
    est_roc: float  # % non-annualized return on max loss/capital
    annualized_roc: float  # % annualized
    expected_move: float  # dollar expected move
    breakeven: float
    notes: tuple[str, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class StockCandidate:
    ticker: str
    price: float
    market_cap_usd: float
    bounce_ema_label: str  # e.g. "EMA20", "EMA50", "EMA200", or "EMA20/EMA50"
    bounce_ema_value: float
    dist_from_ema_pct: float  # % above matched bounce EMA
    ema_20: float
    ema_50: float
    ema_200: float
    change_3d_pct: float  # % change over last 3 candles (vs open of candle -3)
    rsi_14: float
    avg_volume_20d: float
    bounce_volume_ratio: float
    quality_score: float  # 0..100 composite quality score
    notes: tuple[str, ...] = field(default_factory=tuple)


@dataclass
class ScanResult:
    run_time_utc: datetime
    provider_name: str
    provider_warnings: list[str]
    universe: list[str]
    strategies: list[StrategyType]
    stage1_passed_counts: dict[StrategyType, int]
    candidates_by_strategy: dict[StrategyType, list[Candidate]]
    rejections: list[RejectionRecord]
    underlying_metrics: dict[str, UnderlyingMetrics] = field(default_factory=dict)
    stage1a_survivor_count: int = 0
    stock_candidates: list[StockCandidate] = field(default_factory=list)
    stock_rejections: list[RejectionRecord] = field(default_factory=list)
    stock_scanned_count: int = 0
    latest_ohlcv_date: date | None = None
