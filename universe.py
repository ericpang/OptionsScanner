"""S&P 500 constituent loader with local TTL file cache."""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

import requests
from bs4 import BeautifulSoup

SP500_WIKI_URL = "https://en.wikipedia.org/wiki/List_of_S%26P_500_companies"
_DEFAULT_HEADERS = {"User-Agent": "OptionsScanner/1.0 (local research)"}


def parse_sp500_html(html: str) -> list[str]:
    """Extract ordered, deduplicated S&P 500 ticker symbols from Wikipedia HTML."""
    soup = BeautifulSoup(html, "html.parser")
    table = soup.find("table", id="constituents") or soup.find("table", class_="wikitable")
    if table is None:
        raise ValueError("Could not locate S&P 500 constituents table in HTML")

    rows = table.find_all("tr")
    if not rows:
        raise ValueError("S&P 500 constituents table has no rows")

    # Locate the "Symbol" column dynamically
    header_cells = [th.get_text(" ", strip=True).lower() for th in rows[0].find_all(["th", "td"])]
    sym_idx = 0
    for idx, text in enumerate(header_cells):
        if "symbol" in text or "ticker" in text:
            sym_idx = idx
            break

    tickers: list[str] = []
    seen: set[str] = set()
    for row in rows[1:]:
        cells = row.find_all(["td", "th"])
        if len(cells) <= sym_idx:
            continue
        raw = cells[sym_idx].get_text(" ", strip=True).upper()
        if not raw:
            continue
        # Strip footnote markers if any
        sym = raw.split()[0].strip()
        if sym and sym not in seen:
            seen.add(sym)
            tickers.append(sym)

    if len(tickers) < 400:
        raise ValueError(f"Parsed unusually few S&P 500 tickers ({len(tickers)})")
    return tickers


def _read_cached_tickers(path: Path) -> list[str]:
    tickers: list[str] = []
    seen: set[str] = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        sym = line.split("#", 1)[0].strip().upper()
        if sym and sym not in seen:
            seen.add(sym)
            tickers.append(sym)
    return tickers


def load_sp500_tickers(
    cache_path: str | Path = "cache/sp500_tickers.txt",
    ttl_days: int = 7,
    force_refresh: bool = False,
    timeout: int = 15,
) -> list[str]:
    """Load S&P 500 constituents from local cache, refreshing from Wikipedia when stale."""
    path = Path(cache_path)
    max_age_sec = max(0, ttl_days) * 86400

    if not force_refresh and path.is_file():
        age_sec = time.time() - path.stat().st_mtime
        if age_sec <= max_age_sec:
            cached = _read_cached_tickers(path)
            if len(cached) >= 400:
                return cached

    try:
        resp = requests.get(SP500_WIKI_URL, headers=_DEFAULT_HEADERS, timeout=timeout)
        resp.raise_for_status()
        tickers = parse_sp500_html(resp.text)
    except Exception as exc:
        if path.is_file():
            cached = _read_cached_tickers(path)
            if cached:
                print(
                    f"[WARNING] Failed to refresh S&P 500 list from Wikipedia ({exc}); "
                    f"falling back to cached {path} ({len(cached)} tickers).",
                    file=sys.stderr,
                )
                return cached
        raise RuntimeError(f"Failed to load S&P 500 constituents from Wikipedia: {exc}") from exc

    os.makedirs(path.parent if str(path.parent) else ".", exist_ok=True)
    path.write_text("\n".join(tickers) + "\n", encoding="utf-8")
    return tickers
