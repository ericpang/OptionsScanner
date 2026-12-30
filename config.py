"""Configuration loader backed by config.ini and optional .env overrides."""

from __future__ import annotations

import configparser
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

from dotenv import load_dotenv


def _split_csv(value: str) -> list[str]:
    return [item.strip() for item in value.split(",") if item.strip()]


def _split_upper_set(value: str) -> frozenset[str]:
    return frozenset(item.strip().upper() for item in value.split(",") if item.strip())


def _split_floats(value: str) -> tuple[float, ...]:
    return tuple(float(item.strip()) for item in value.split(",") if item.strip())


def _split_ints(value: str) -> tuple[int, ...]:
    return tuple(int(item.strip()) for item in value.split(",") if item.strip())


@dataclass(frozen=True)
class GeneralConfig:
    default_universe: tuple[str, ...] = ("SPY", "XSP", "QQQ", "NVDA", "AVGO")
    index_etf_tickers: frozenset[str] = frozenset(
        {"SPY", "QQQ", "IWM", "DIA", "SPX", "XSP", "NDX", "RUT"}
    )
    volume_exempt_tickers: frozenset[str] = frozenset({"SPX", "XSP", "NDX", "RUT"})
    default_strategies: tuple[str, ...] = (
        "sell_put",
        "sell_put_spread",
        "sell_call_spread",
    )
    default_provider: str = "mock"
    account_equity: float = 100000.0
    risk_free_rate: float = 0.0425
    cache_db_path: str = "cache/market_cache.db"
    events_file: str = "events_calendar.json"
    display_timezone: str = "Asia/Singapore"
    market_timezone: str = "America/New_York"
    sp500_cache_file: str = "cache/sp500_tickers.txt"
    sp500_cache_ttl_days: int = 7
    ohlcv_cache_max_age_days: int = 1
    ohlcv_batch_size: int = 50
    chain_max_workers: int = 4
    chain_request_delay_ms: int = 100


@dataclass(frozen=True)
class OutputConfig:
    results_dir: str = "results"
    date_pattern: str = "%Y%m%d"
    timestamp_pattern: str = "%H%M%S"
    filename_pattern: str = "{date}_{timestamp}.txt"
    write_mode: str = "overwrite"
    report_top_n_per_strategy: int = 30


@dataclass(frozen=True)
class WebullSGConfig:
    region_id: str = "sg"
    api_endpoint: str = "api.webull.com.sg"
    environment: str = "prod"
    token_dir: str = "cache/webull_token"
    token_check_timeout_seconds: int = 180
    sdk_log_file: str = "cache/webull_data_sdk.log"
    timeout_seconds: int = 15
    option_snapshot_batch_size: int = 20
    option_snapshot_rpm: int = 55
    bars_batch_size: int = 20
    strike_band_pct: float = 0.30
    rate_limit_per_min: int = 300
    use_yfinance_ohlcv_fallback: bool = True
    app_key: str = ""
    app_secret: str = ""


@dataclass(frozen=True)
class Stage1Config:
    sell_put_dte_min: int = 25
    sell_put_dte_max: int = 50
    spread_dte_min: int = 25
    spread_dte_max: int = 50
    allow_0dte_index: bool = False
    index_0dte_min: int = 0
    index_0dte_max: int = 7
    vol_edge_diff_min: float = 3.0
    vol_edge_ratio_min: float = 1.15
    vol_edge_mode: str = "or"
    ivr_min: float = 30.0
    ivr_max: float = 80.0
    allow_high_ivr_for_spreads: bool = True
    ivr_min_snapshots: int = 30
    min_underlying_avg_volume: float = 1_000_000.0
    ema_period: int = 200
    adx_period: int = 14
    max_adx_bearish_for_puts: float = 35.0
    max_adx_bullish_for_calls: float = 35.0
    call_resistance_lookback: int = 20
    resistance_band_pct: float = 0.03
    block_earnings: bool = True
    block_ex_dividend: bool = True
    block_macro_events: bool = False


@dataclass(frozen=True)
class Stage2Config:
    min_volume_equity: int = 250
    min_volume_index_etf: int = 1000
    min_oi_equity: int = 500
    min_oi_index_etf: int = 1000
    long_leg_liquidity_factor: float = 0.25
    max_rel_spread_index_etf: float = 0.08
    max_rel_spread_equity: float = 0.12
    max_abs_spread_under_3: float = 0.10
    max_abs_spread_3_or_more: float = 0.25
    long_leg_max_abs_spread_multiplier: float = 1.5
    sell_put_delta_min: float = 0.15
    sell_put_delta_max: float = 0.30
    spread_delta_min: float = 0.10
    spread_delta_max: float = 0.20
    high_iv_etf_spread_delta_max: float = 0.25
    spread_candidate_widths: tuple[float, ...] = (1.0, 2.0, 2.5, 5.0, 10.0)
    credit_pricing_mode: str = "haircut_mid"
    slippage_haircut: float = 0.25
    min_credit_to_width: float = 0.10
    target_credit_to_width_max: float = 0.30
    max_spread_loss_pct: float = 0.02
    max_csp_notional_pct: float = 0.20
    expected_move_multiplier: float = 0.85
    max_candidates_per_ticker_strategy: int = 3


@dataclass(frozen=True)
class StockFilterConfig:
    enabled: bool = True
    min_market_cap_usd: float = 100_000_000_000.0
    market_cap_cache_ttl_days: int = 7
    bullish_candles_count: int = 3
    require_strict_higher_closes: bool = False
    bounce_emas: tuple[int, ...] = (20, 50, 200)
    bounce_lookback_days: int = 5
    ema_bounce_below_pct: float = 0.02
    ema_bounce_above_pct: float = 0.03
    max_distance_above_ema_pct: float = 0.06
    require_ema50_above_ema200: bool = True
    rsi_period: int = 14
    rsi_min: float = 45.0
    rsi_max: float = 70.0
    min_avg_volume: float = 1_000_000.0
    min_bounce_volume_ratio: float = 0.0
    block_earnings_within_days: int = 14
    report_top_n: int = 30


@dataclass(frozen=True)
class ScreenerConfig:
    general: GeneralConfig = field(default_factory=GeneralConfig)
    output: OutputConfig = field(default_factory=OutputConfig)
    webull_sg: WebullSGConfig = field(default_factory=WebullSGConfig)
    stage1: Stage1Config = field(default_factory=Stage1Config)
    stage2: Stage2Config = field(default_factory=Stage2Config)
    stock_filter: StockFilterConfig = field(default_factory=StockFilterConfig)
    config_path: str = "config.ini"

    def is_index_or_etf(self, ticker: str) -> bool:
        return ticker.upper().strip() in self.general.index_etf_tickers

    def is_volume_exempt(self, ticker: str) -> bool:
        return ticker.upper().strip() in self.general.volume_exempt_tickers


def parse_universe(
    raw: str | Iterable[str],
    cfg: ScreenerConfig | None = None,
    force_refresh_sp500: bool = False,
) -> list[str]:
    """Parse 'sp500', a comma-separated string, iterable, or .txt/.csv ticker list."""
    if not isinstance(raw, str):
        seen: dict[str, None] = {}
        for item in raw:
            sym = item.strip().upper()
            if sym:
                seen[sym] = None
        return list(seen)

    stripped = raw.strip()
    if not stripped:
        return []

    if stripped.lower() in {"sp500", "s&p500", "s&p 500"}:
        from universe import load_sp500_tickers

        cache_file = cfg.general.sp500_cache_file if cfg is not None else "cache/sp500_tickers.txt"
        ttl_days = cfg.general.sp500_cache_ttl_days if cfg is not None else 7
        return load_sp500_tickers(
            cache_path=cache_file,
            ttl_days=ttl_days,
            force_refresh=force_refresh_sp500,
        )

    candidate_path = Path(stripped)
    if candidate_path.is_file() and candidate_path.suffix.lower() in {".txt", ".csv"}:
        tokens: list[str] = []
        for line in candidate_path.read_text(encoding="utf-8").splitlines():
            line = line.split("#", 1)[0].strip()
            if not line:
                continue
            parts = [p.strip().upper() for p in line.replace(";", ",").split(",") if p.strip()]
            # Skip simple CSV header row
            if parts and parts[0] in {"TICKER", "SYMBOL"}:
                continue
            tokens.extend(parts)
        return list(dict.fromkeys(tokens))

    return list(dict.fromkeys(item.strip().upper() for item in stripped.split(",") if item.strip()))


def load_config(
    config_path: str | Path = "config.ini",
    env_path: str | Path | None = ".env",
) -> ScreenerConfig:
    """Load screener configuration from config.ini with optional .env overrides."""
    if env_path is not None:
        env_file = Path(env_path)
        if env_file.is_file():
            load_dotenv(env_file, override=False)

    cfg_file = Path(config_path)
    parser = configparser.ConfigParser(interpolation=None)
    if not cfg_file.is_file():
        raise FileNotFoundError(f"Configuration file not found: {cfg_file}")
    parser.read(cfg_file, encoding="utf-8")

    g = parser["general"] if parser.has_section("general") else {}
    o = parser["output"] if parser.has_section("output") else {}
    w = parser["webull_sg"] if parser.has_section("webull_sg") else {}
    s1 = parser["stage1"] if parser.has_section("stage1") else {}
    s2 = parser["stage2"] if parser.has_section("stage2") else {}
    sf = parser["stock_filter"] if parser.has_section("stock_filter") else {}

    def _get(section, key: str, default: str) -> str:
        return section.get(key, default) if hasattr(section, "get") else default

    def _get_int(section, key: str, default: int) -> int:
        return int(str(_get(section, key, str(default))).strip())

    def _get_float(section, key: str, default: float) -> float:
        return float(str(_get(section, key, str(default))).strip())

    def _get_bool(section, key: str, default: bool) -> bool:
        val = str(_get(section, key, str(default))).strip().lower()
        return val in {"1", "true", "yes", "on"}

    general = GeneralConfig(
        default_universe=tuple(
            sym.upper()
            for sym in _split_csv(_get(g, "default_universe", "SPY,XSP,QQQ,NVDA,AVGO"))
        ),
        index_etf_tickers=_split_upper_set(
            _get(g, "index_etf_tickers", "SPY,QQQ,IWM,DIA,SPX,XSP,NDX,RUT")
        ),
        volume_exempt_tickers=_split_upper_set(
            _get(g, "volume_exempt_tickers", "SPX,XSP,NDX,RUT")
        ),
        default_strategies=tuple(
            s.lower()
            for s in _split_csv(
                _get(g, "default_strategies", "sell_put,sell_put_spread,sell_call_spread")
            )
        ),
        default_provider=_get(g, "default_provider", "mock").strip().lower(),
        account_equity=_get_float(g, "account_equity", 100000.0),
        risk_free_rate=_get_float(g, "risk_free_rate", 0.0425),
        cache_db_path=_get(g, "cache_db_path", "cache/market_cache.db").strip(),
        events_file=_get(g, "events_file", "events_calendar.json").strip(),
        display_timezone=_get(g, "display_timezone", "Asia/Singapore").strip(),
        market_timezone=_get(g, "market_timezone", "America/New_York").strip(),
        sp500_cache_file=_get(g, "sp500_cache_file", "cache/sp500_tickers.txt").strip(),
        sp500_cache_ttl_days=_get_int(g, "sp500_cache_ttl_days", 7),
        ohlcv_cache_max_age_days=_get_int(g, "ohlcv_cache_max_age_days", 1),
        ohlcv_batch_size=max(1, _get_int(g, "ohlcv_batch_size", 50)),
        chain_max_workers=max(1, _get_int(g, "chain_max_workers", 4)),
        chain_request_delay_ms=max(0, _get_int(g, "chain_request_delay_ms", 100)),
    )

    output = OutputConfig(
        results_dir=_get(o, "results_dir", "results").strip(),
        date_pattern=_get(o, "date_pattern", "%Y%m%d").strip(),
        timestamp_pattern=_get(o, "timestamp_pattern", "%H%M%S").strip(),
        filename_pattern=_get(o, "filename_pattern", "{date}_{timestamp}.txt").strip(),
        write_mode=_get(o, "write_mode", "overwrite").strip().lower(),
        report_top_n_per_strategy=max(0, _get_int(o, "report_top_n_per_strategy", 30)),
    )

    webull_sg = WebullSGConfig(
        region_id=os.getenv(
            "WEBULL_SG_REGION_ID", _get(w, "region_id", "sg").strip()
        ).strip(),
        api_endpoint=os.getenv(
            "WEBULL_SG_ENDPOINT",
            _get(w, "api_endpoint", "api.webull.com.sg").strip(),
        ).strip(),
        environment=os.getenv(
            "WEBULL_SG_ENV", _get(w, "environment", "prod").strip()
        ).strip(),
        token_dir=os.getenv(
            "WEBULL_OPENAPI_TOKEN_DIR",
            _get(w, "token_dir", "cache/webull_token").strip(),
        ).strip(),
        token_check_timeout_seconds=max(
            5, _get_int(w, "token_check_timeout_seconds", 180)
        ),
        sdk_log_file=_get(w, "sdk_log_file", "cache/webull_data_sdk.log").strip(),
        timeout_seconds=_get_int(w, "timeout_seconds", 15),
        option_snapshot_batch_size=max(
            1, min(20, _get_int(w, "option_snapshot_batch_size", 20))
        ),
        option_snapshot_rpm=max(1, _get_int(w, "option_snapshot_rpm", 55)),
        bars_batch_size=max(1, _get_int(w, "bars_batch_size", 20)),
        strike_band_pct=max(0.05, _get_float(w, "strike_band_pct", 0.30)),
        rate_limit_per_min=_get_int(w, "rate_limit_per_min", 300),
        use_yfinance_ohlcv_fallback=_get_bool(w, "use_yfinance_ohlcv_fallback", True),
        app_key=os.getenv("WEBULL_SG_APP_KEY", "").strip(),
        app_secret=os.getenv("WEBULL_SG_APP_SECRET", "").strip(),
    )

    vol_edge_mode = _get(s1, "vol_edge_mode", "or").strip().lower()
    if vol_edge_mode not in {"or", "and"}:
        raise ValueError(f"Invalid stage1.vol_edge_mode: {vol_edge_mode!r} (expected 'or' or 'and')")

    stage1 = Stage1Config(
        sell_put_dte_min=_get_int(s1, "sell_put_dte_min", 25),
        sell_put_dte_max=_get_int(s1, "sell_put_dte_max", 50),
        spread_dte_min=_get_int(s1, "spread_dte_min", 25),
        spread_dte_max=_get_int(s1, "spread_dte_max", 50),
        allow_0dte_index=_get_bool(s1, "allow_0dte_index", False),
        index_0dte_min=_get_int(s1, "index_0dte_min", 0),
        index_0dte_max=_get_int(s1, "index_0dte_max", 7),
        vol_edge_diff_min=_get_float(s1, "vol_edge_diff_min", 3.0),
        vol_edge_ratio_min=_get_float(s1, "vol_edge_ratio_min", 1.15),
        vol_edge_mode=vol_edge_mode,
        ivr_min=_get_float(s1, "ivr_min", 30.0),
        ivr_max=_get_float(s1, "ivr_max", 80.0),
        allow_high_ivr_for_spreads=_get_bool(s1, "allow_high_ivr_for_spreads", True),
        ivr_min_snapshots=_get_int(s1, "ivr_min_snapshots", 30),
        min_underlying_avg_volume=_get_float(s1, "min_underlying_avg_volume", 1_000_000.0),
        ema_period=_get_int(s1, "ema_period", 200),
        adx_period=_get_int(s1, "adx_period", 14),
        max_adx_bearish_for_puts=_get_float(s1, "max_adx_bearish_for_puts", 35.0),
        max_adx_bullish_for_calls=_get_float(s1, "max_adx_bullish_for_calls", 35.0),
        call_resistance_lookback=_get_int(s1, "call_resistance_lookback", 20),
        resistance_band_pct=_get_float(s1, "resistance_band_pct", 0.03),
        block_earnings=_get_bool(s1, "block_earnings", True),
        block_ex_dividend=_get_bool(s1, "block_ex_dividend", True),
        block_macro_events=_get_bool(s1, "block_macro_events", False),
    )

    credit_pricing_mode = _get(s2, "credit_pricing_mode", "haircut_mid").strip().lower()
    if credit_pricing_mode not in {"mid", "natural", "haircut_mid"}:
        raise ValueError(
            f"Invalid stage2.credit_pricing_mode: {credit_pricing_mode!r} "
            "(expected 'mid', 'natural', or 'haircut_mid')"
        )

    stage2 = Stage2Config(
        min_volume_equity=_get_int(s2, "min_volume_equity", 250),
        min_volume_index_etf=_get_int(s2, "min_volume_index_etf", 1000),
        min_oi_equity=_get_int(s2, "min_oi_equity", 500),
        min_oi_index_etf=_get_int(s2, "min_oi_index_etf", 1000),
        long_leg_liquidity_factor=_get_float(s2, "long_leg_liquidity_factor", 0.25),
        max_rel_spread_index_etf=_get_float(s2, "max_rel_spread_index_etf", 0.08),
        max_rel_spread_equity=_get_float(s2, "max_rel_spread_equity", 0.12),
        max_abs_spread_under_3=_get_float(s2, "max_abs_spread_under_3", 0.10),
        max_abs_spread_3_or_more=_get_float(s2, "max_abs_spread_3_or_more", 0.25),
        long_leg_max_abs_spread_multiplier=_get_float(
            s2, "long_leg_max_abs_spread_multiplier", 1.5
        ),
        sell_put_delta_min=_get_float(s2, "sell_put_delta_min", 0.15),
        sell_put_delta_max=_get_float(s2, "sell_put_delta_max", 0.30),
        spread_delta_min=_get_float(s2, "spread_delta_min", 0.10),
        spread_delta_max=_get_float(s2, "spread_delta_max", 0.20),
        high_iv_etf_spread_delta_max=_get_float(s2, "high_iv_etf_spread_delta_max", 0.25),
        spread_candidate_widths=_split_floats(
            _get(s2, "spread_candidate_widths", "1,2,2.5,5,10")
        ),
        credit_pricing_mode=credit_pricing_mode,
        slippage_haircut=_get_float(s2, "slippage_haircut", 0.25),
        min_credit_to_width=_get_float(s2, "min_credit_to_width", 0.10),
        target_credit_to_width_max=_get_float(s2, "target_credit_to_width_max", 0.30),
        max_spread_loss_pct=_get_float(s2, "max_spread_loss_pct", 0.02),
        max_csp_notional_pct=_get_float(s2, "max_csp_notional_pct", 0.20),
        expected_move_multiplier=_get_float(s2, "expected_move_multiplier", 0.85),
        max_candidates_per_ticker_strategy=_get_int(
            s2, "max_candidates_per_ticker_strategy", 3
        ),
    )

    stock_filter = StockFilterConfig(
        enabled=_get_bool(sf, "enabled", True),
        min_market_cap_usd=_get_float(sf, "min_market_cap_usd", 100_000_000_000.0),
        market_cap_cache_ttl_days=max(0, _get_int(sf, "market_cap_cache_ttl_days", 7)),
        bullish_candles_count=max(1, _get_int(sf, "bullish_candles_count", 3)),
        require_strict_higher_closes=_get_bool(sf, "require_strict_higher_closes", False),
        bounce_emas=_split_ints(_get(sf, "bounce_emas", "20,50,200")),
        bounce_lookback_days=max(1, _get_int(sf, "bounce_lookback_days", 5)),
        ema_bounce_below_pct=_get_float(sf, "ema_bounce_below_pct", 0.02),
        ema_bounce_above_pct=_get_float(sf, "ema_bounce_above_pct", 0.03),
        max_distance_above_ema_pct=_get_float(sf, "max_distance_above_ema_pct", 0.06),
        require_ema50_above_ema200=_get_bool(sf, "require_ema50_above_ema200", True),
        rsi_period=max(2, _get_int(sf, "rsi_period", 14)),
        rsi_min=_get_float(sf, "rsi_min", 45.0),
        rsi_max=_get_float(sf, "rsi_max", 70.0),
        min_avg_volume=_get_float(sf, "min_avg_volume", 1_000_000.0),
        min_bounce_volume_ratio=_get_float(sf, "min_bounce_volume_ratio", 0.0),
        block_earnings_within_days=max(0, _get_int(sf, "block_earnings_within_days", 14)),
        report_top_n=max(0, _get_int(sf, "report_top_n", 30)),
    )

    return ScreenerConfig(
        general=general,
        output=output,
        webull_sg=webull_sg,
        stage1=stage1,
        stage2=stage2,
        stock_filter=stock_filter,
        config_path=str(cfg_file),
    )
