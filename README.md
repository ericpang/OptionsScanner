# Weekly Options Income Screener — Build Specification (`README.md`)

> **Role & Instruction for Gemini:** Read this specification end-to-end and generate a clean, modular, production-ready Python implementation (e.g., `screener.py`, `config.py`, `indicators.py`, `providers.py`, `reporter.py`, plus `.env.example` and `requirements.txt`). Do not invent unsupported broker SDK methods; clearly isolate unverified/stubbed API calls behind interface classes with dry-run/mock support.

---

## 1. Objective

Build a Python CLI options screener for **weekly income strategies** restricted strictly to three structures:

1. **Sell Put** (Cash-Secured Put / CSP or margin-backed short put)
2. **Sell Put Spread** (Bull Put Spread / defined-risk credit spread)
3. **Sell Call Spread** (Bear Call Spread / defined-risk credit spread)

The script must apply a **two-stage filter** (underlying/volatility regime first, then contract/strike/combo liquidity and risk-reward), log candidates and rejection reasons, and **persist scan output to `results/YYYYMMDD.txt`** (note: the user prompt mentioned `YYYYMMDDD.txt`; use standard `YYYYMMDD.txt` by default and make the date format configurable in `config.py`).

---

## 2. Project Layout

```text
weekly-options-screener/
├── README.md
├── config.py
├── main.py
├── indicators.py
├── providers/
│   ├── __init__.py
│   ├── base.py
│   ├── webull_provider.py      # Primary execution/chain feed (stub/verify SDK calls)
│   └── yfinance_fallback.py    # Offline research/OHLCV fallback only (not for live fills)
├── filters.py
├── reporter.py
├── cache/                      # Local SQLite/Parquet bars & rolling IV history
├── results/                    # Output reports: results/YYYYMMDD.txt
└── requirements.txt
```

---

## 3. Data Architecture & Source Rules

* **Decoupled Feeds:**
  * **Historical & Regime Store (`cache/`):** Store daily/hourly OHLCV bars and rolling IV snapshots locally so `EMA 200`, `ATR%`, `20d RV`, and `IV Rank (IVR)` do not rely on live scrapes.
  * **Live Chain & Execution Layer:** Use **Webull API** (or configured broker feed) for live option chains, NBBO/bid-ask spreads, OI, volume, and Greeks.
  * **Yahoo Finance (`yfinance`):** Permitted **only** as an optional offline fallback for historical bars/sanity checks—never as the sole gate for live spread credit/slippage checks.
* **Timezone & Session Alignment:** Support `Asia/Singapore` (SGT) display timestamps alongside `America/New_York` (US market session/expiration dates).

---

## 4. Screener Filter Rules

### Stage 1: Underlying & Volatility Regime
* **DTE Window:**
  * Sell Put: `7–21 DTE`
  * Sell Put Spread: `5–14 DTE` (allow `0–7 DTE` only when `allow_0dte_index=True` for index/ETF tickers)
  * Sell Call Spread: `5–14 DTE` (allow `0–7 DTE` only when `allow_0dte_index=True` for index/ETF tickers)
* **Volatility Edge:** `IV - RV_20d >= +3.0` pts (or `IV / RV_20d >= 1.15`), using log-return annualized realized volatility.
* **IV Rank (IVR):** `30% <= IVR <= 80%` for single-leg/unhedged checks (allow `> 80%` only for defined-risk spreads if configured).
* **Underlying Liquidity:** Average daily volume `>= 1,000,000` shares (exempt configured index tickers like `SPX`/`XSP`).
* **Event Blocklist:** Exclude tickers with earnings, CPI, FOMC, or ex-dividend dates inside `[today, expiration]`.
* **Trend / Regime Guardrails:**
  * Sell Put / Sell Put Spread: `close >= EMA_200` (and reject freefall/ADX spikes above threshold).
  * Sell Call Spread: `close <= EMA_200` or below resistance; reject parabolic squeezes (`ADX` / momentum cap).

### Stage 2: Contract, Spread & Sizing Filters
* **Contract Volume:** `>= 250` (equities) or `>= 1,000` (indices/ETFs).
* **Open Interest (OI):** `>= 500` (equities) or `>= 1,000` (indices/ETFs).
* **Bid-Ask Spread:**
  * Relative: `<= 8%` of mid-price on liquid ETFs/indices.
  * Absolute: `<= $0.10` for mid `< $3.00`, `<= $0.25` for mid `>= $3.00`.
* **Short-Leg Delta:**
  * Sell Put: `0.15 <= |delta| <= 0.30`
  * Sell Put Spread / Sell Call Spread: `0.10 <= |delta| <= 0.20` (configurable up to `0.25` on high-IV ETFs)
* **Credit / Width & Risk Cap (Spreads):**
  * `credit / width >= 0.20` (target `0.20–0.30`)
  * `max_loss <= 1%–2%` of account equity (configurable)
* **Expected Move Buffer:** Short strike outside `1.0x–1.25x` weekly expected move (`spot * IV * sqrt(DTE / 365)`).

---

## 5. Output File Requirement (`results/YYYYMMDD.txt`)

* Always ensure `results/` exists (`os.makedirs("results", exist_ok=True)`).
* Default filename: `results/{YYYYMMDD}.txt` based on the scan run date (e.g., `results/20261230.txt`).
* Include a config flag `date_pattern` defaulting to `"%Y%m%d"` (documenting that the user's earlier `YYYYMMDDD.txt` note is normalized to standard 8-digit `YYYYMMDD.txt` for unambiguous parsing).
* **Report Contents:**
  1. Header: run timestamp (UTC, SGT, ET), data provider(s), universe size, active thresholds.
  2. Summary counts: scanned, Stage-1 passed, Stage-2 qualified candidates per strategy (`SELL_PUT`, `SELL_PUT_SPREAD`, `SELL_CALL_SPREAD`).
  3. Ranked candidate table: ticker, strategy, expiration, DTE, short/long strikes, delta, IV, RV20, `IV-RV`, bid/ask/mid, spread %, credit, width, credit/width, max loss, est. ROC, notes.
  4. Audit / rejection summary (top drop reasons) + disclaimer (`Educational screening output only; not financial or tax advice.`).

---

## 6. CLI & Configuration Requirements

* CLI flags:
  * `--universe` (comma-separated tickers or path to `.txt`/`.csv`, e.g., `SPY,XSP,QQQ,NVDA,AVGO`)
  * `--strategies` (subset of `sell_put,sell_put_spread,sell_call_spread`)
  * `--provider` (`webull`, `mock`, `yfinance-fallback`)
  * `--account-equity` (float, for max-loss % and CSP notional checks)
  * `--dry-run` (runs with fixture/mock option chains if live API credentials are absent)
* Never hardcode API keys or secrets; load from environment variables / `.env`.

---

## 7. Verification & Acceptance Criteria

1. Running `python main.py --dry-run --universe SPY,QQQ,NVDA` creates `results/YYYYMMDD.txt` without crashing.
2. Unit tests verify:
   * Log-return 20d RV and Black-Scholes/fallback delta math.
   * Spread `credit / width` and `max_loss` gating.
   * Event-window exclusion and EMA 200 regime checks.
   * Idempotent overwrite/append behavior for `results/YYYYMMDD.txt`.
3. Clear inline comments marking any broker API endpoint that requires live account entitlement verification.

---

## 8. Setup & Running Instructions

### Prerequisites & Installation

Install dependencies and the bundled local Webull OpenAPI Python SDK (`webull-openapi-python-sdk-main`):

```powershell
python -m pip install -r requirements.txt
# Or install the local Webull SDK editable package directly:
python -m pip install -e .\webull-openapi-python-sdk-main
```

### Webull Singapore OpenAPI Credentials (`.env`)

1. Copy `.env.example` to `.env`:
   ```powershell
   Copy-Item .env.example .env
   ```
2. Populate your Webull Singapore OpenAPI credentials in `.env`:
   ```env
   WEBULL_SG_APP_KEY=your_app_key
   WEBULL_SG_APP_SECRET=your_app_secret
   WEBULL_SG_REGION_ID=sg
   WEBULL_SG_ENDPOINT=api.webull.com.sg
   WEBULL_SG_ENV=prod
   WEBULL_OPENAPI_TOKEN_DIR=cache/webull_token
   ```
   > **Note:** Live US options chains/quotes require an active **OPRA Real-Time Non-Display** entitlement on your API App Key. On the first live run, if 2FA token verification is enabled, approve the prompt in your Webull Singapore app/portal when `[Webull Auth]` messages appear; the token is cached at `cache/webull_token/token.txt` for subsequent runs. SDK diagnostics are written to `cache/webull_data_sdk.log` (tokens are automatically masked).

### Configuration

- **`config.ini`**: Controls universe (`default_universe = sp500`), provider (`default_provider = webull`), account equity, DTE windows (**default `25–50` days**), no-earnings-before-DTE filter (`block_earnings = true`), volatility edge, IVR cold-start fallback (1-year HV percentile), directional ADX guardrails, Stage-2 liquidity/delta/spread caps, batch/rate-limit settings, `[stock_filter]` rules (S&P 500 `$100B+` EMA-bounce swing filter), and report formatting (`results/YYYYMMDD_HHMMSS.txt`).
  - *Macro events note:* `block_macro_events = false` by default because FOMC/CPI occur every 4–6 weeks and would block most 30–50 DTE expirations. Set `true` for shorter-DTE scans.
  - *Stage-2 note:* Defaults use `min_credit_to_width = 0.10` and `expected_move_multiplier = 0.85` so Black-Scholes-priced `0.10–0.20` delta spreads and `0.15–0.30` delta puts qualify cleanly. Raise them in `config.ini` for stricter screening.
- **`events_calendar.json`**: Maintain upcoming FOMC/CPI macro dates and any manual ticker overrides (`EARNINGS` / `EX_DIVIDEND`).

### Common CLI Commands

```powershell
# 1. Dry-run with deterministic mock chains (no API credentials needed)
python main.py --dry-run --universe SPY,QQQ,NVDA,AVGO

# 2. Dry-run against cached S&P 500 constituents (first 25 tickers)
python main.py --dry-run --universe sp500 --limit 25

# 3. Live Webull Singapore OpenAPI — single ticker test
python main.py --provider webull --universe AAPL --no-cache

# 4. Live Webull Singapore OpenAPI — full S&P 500 scan (defaults from config.ini)
python main.py --export-csv results/sp500_webull.csv

# 5. Offline research fallback via Yahoo Finance (OHLCV/research only; not for live fills)
python main.py --provider yfinance-fallback --universe sp500 --limit 50

# 6. Force-refresh Wikipedia S&P 500 list, show all rows (no top-30 cap), export JSON
python main.py --refresh-sp500 --top-n 0 --export-json results/latest.json

# 7. Filter specific strategies, DTE range, or custom account equity
python main.py --dry-run --strategies sell_put_spread,sell_call_spread --dte-min 25 --dte-max 50 --account-equity 250000

# 8. Run only the S&P 500 large-cap EMA-bounce stock filter (no option-chain calls)
python main.py --provider yfinance-fallback --stocks-only

# 9. Run options scanner without the stock filter section
python main.py --provider webull --no-stock-filter
```

### Output Reports

- Every run writes a timestamped report to **`results/YYYYMMDD_HHMMSS.txt`** (in `Asia/Singapore` time).
- Candidates are grouped in order (**Sell Put**, **Sell Put Spread**, **Sell Call Spread**) and ranked by **descending POP%** within each group.
- Directly below the options tables, **Section 3: S&P 500 STOCKS FILTER** lists qualifying large-cap stocks (`MktCap >= $100B`, `Price >= EMA200`, bouncing near `EMA20`/`EMA50`/`EMA200`, last `3` daily candles bullish, `EMA50 >= EMA200`, `RSI(14) 45–70`, bounce volume ratio `>= 0.85`, no earnings within `14d`) ranked by quality score, along with a comma-separated **`FILTERED STOCKS (M):`** list.
- The bottom of each report includes an options audit/rejection summary, disclaimer, and a copy-paste-ready **`FILTERED TICKERS (N):`** section listing all unique qualifying options tickers as a comma-separated string.

### Running Tests

Run the project test suite targeting `tests/` (excluding the vendored SDK's placeholder tests):

```powershell
python -m pytest tests -v
```
