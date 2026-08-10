"""
market_data.py — Unified OHLCV data fetching layer for Kronos Trading Platform.

Supports:
  - Crypto  : Binance REST API (no API key needed for public endpoints)
  - Stocks / Indices / Commodities / Forex : yfinance
  - CSV     : local file upload / file path

Auto-detects source from symbol string.
Caches responses for CACHE_TTL seconds to avoid hammering external APIs.
"""

from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, Optional, Tuple

import pandas as pd
import numpy as np
import requests

logger = logging.getLogger(__name__)

# ──────────────────────────────────────────────────────────────────────────────
# Cache
# ──────────────────────────────────────────────────────────────────────────────

CACHE_TTL = 30          # seconds before cached entry expires
_cache: Dict[str, Tuple[float, pd.DataFrame]] = {}


def _cache_get(key: str) -> Optional[pd.DataFrame]:
    entry = _cache.get(key)
    if entry and time.time() - entry[0] < CACHE_TTL:
        return entry[1]
    return None


def _cache_put(key: str, df: pd.DataFrame) -> None:
    _cache[key] = (time.time(), df)


# ──────────────────────────────────────────────────────────────────────────────
# Symbol classification
# ──────────────────────────────────────────────────────────────────────────────

# Known crypto quote currencies
_CRYPTO_QUOTES = {"USDT", "USDC", "BUSD", "BTC", "ETH", "BNB", "TUSD", "FDUSD"}

# Popular Indian stock / index aliases mapping to exact Yahoo Finance symbols
_INDIAN_ALIASES = {
    "NIFTY":        "^NSEI",
    "NIFTY50":      "^NSEI",
    "BANKNIFTY":    "^NSEBANK",
    "NIFTYBANK":    "^NSEBANK",
    "SENSEX":       "^BSESN",
    "BAJAJFINANCE": "BAJFINANCE.NS",
    "BAJAJFIN":     "BAJFINANCE.NS",
    "M&M":          "M&M.NS",
    "MM":           "M&M.NS",
    "L&T":          "LT.NS",
    "LT":           "LT.NS",
}

# Binance interval map
_BINANCE_TF = {
    "1m": "1m",  "3m": "3m",  "5m": "5m",  "15m": "15m",
    "30m": "30m", "1h": "1h",  "2h": "2h",  "4h": "4h",
    "6h": "6h",  "8h": "8h",  "12h": "12h", "1d": "1d",
    "3d": "3d",  "1w": "1w",  "1M": "1M",
}

# yfinance interval map
_YF_TF = {
    "1m": "1m",  "5m": "5m",  "15m": "15m", "30m": "30m",
    "1h": "60m", "4h": "60m", "1d": "1d",   "1w": "1wk",
}

# yfinance period based on timeframe + candle count
def _yf_period(tf: str, limit: int) -> str:
    """Compute a yfinance period string that covers at least `limit` candles."""
    minutes_per = {
        "1m": 1, "5m": 5, "15m": 15, "30m": 30,
        "1h": 60, "4h": 240, "1d": 1440, "1w": 10080,
    }
    mins = minutes_per.get(tf, 60) * limit
    days = max(1, mins // (60 * 24) + 1)
    if days <= 7:
        return "7d"
    elif days <= 60:
        return f"{days}d"
    elif days <= 730:
        return f"{min(days, 730)}d"
    else:
        return "max"


def _detect_source(symbol: str) -> str:
    """
    Returns 'binance' for crypto pairs, 'yfinance' for everything else.
    Examples:
        'BTCUSDT'  → binance
        'BTC/USDT' → binance
        'AAPL'     → yfinance
        'XAUUSD=X' → yfinance
        '^NSEI'    → yfinance
        'RELIANCE.NS' → yfinance
    """
    sym = symbol.upper().replace("/", "").replace("-", "")
    for q in _CRYPTO_QUOTES:
        if sym.endswith(q) and len(sym) > len(q):
            return "binance"
    return "yfinance"


def _normalize_symbol_binance(symbol: str) -> str:
    return symbol.upper().replace("/", "").replace("-", "")


# ──────────────────────────────────────────────────────────────────────────────
# Binance fetcher (no auth required)
# ──────────────────────────────────────────────────────────────────────────────

_BINANCE_BASE = "https://api.binance.com"


def _fetch_binance(symbol: str, tf: str, limit: int) -> pd.DataFrame:
    sym = _normalize_symbol_binance(symbol)
    interval = _BINANCE_TF.get(tf, "1h")

    url = f"{_BINANCE_BASE}/api/v3/klines"
    params = {"symbol": sym, "interval": interval, "limit": min(limit, 1000)}
    resp = requests.get(url, params=params, timeout=15)
    resp.raise_for_status()

    raw = resp.json()
    df = pd.DataFrame(raw, columns=[
        "open_time", "open", "high", "low", "close", "volume",
        "close_time", "quote_vol", "trades", "taker_buy_base",
        "taker_buy_quote", "ignore",
    ])
    df["timestamps"] = pd.to_datetime(df["open_time"], unit="ms", utc=True).dt.tz_localize(None)
    df = df[["timestamps", "open", "high", "low", "close", "volume"]].copy()
    for col in ["open", "high", "low", "close", "volume"]:
        df[col] = df[col].astype(float)

    return df.sort_values("timestamps").reset_index(drop=True)


# ──────────────────────────────────────────────────────────────────────────────
# yfinance fetcher
# ──────────────────────────────────────────────────────────────────────────────

def _fetch_yfinance(symbol: str, tf: str, limit: int,
                    start: Optional[datetime] = None,
                    end: Optional[datetime] = None) -> pd.DataFrame:
    try:
        import yfinance as yf
    except ImportError:
        raise ImportError("yfinance not installed. Run: pip3 install yfinance")

    # Check alias dictionary first
    sym_upper = symbol.strip().upper()
    resolved_symbol = _INDIAN_ALIASES.get(sym_upper, symbol)

    yf_interval = _YF_TF.get(tf, "1d")

    ticker = yf.Ticker(resolved_symbol)

    if start is not None and end is not None:
        df = ticker.history(start=start.strftime("%Y-%m-%d"),
                            end=end.strftime("%Y-%m-%d"),
                            interval=yf_interval)
    else:
        period = _yf_period(tf, limit)
        df = ticker.history(period=period, interval=yf_interval)

    # Fallback: If bare symbol failed and doesn't contain '.' or '=', try adding '.NS' for Indian stocks
    if (df is None or df.empty) and "." not in resolved_symbol and "=" not in resolved_symbol and "^" not in resolved_symbol:
        ns_symbol = f"{resolved_symbol}.NS"
        logger.info("Retrying with NSE suffix: %s", ns_symbol)
        ticker_ns = yf.Ticker(ns_symbol)
        if start is not None and end is not None:
            df = ticker_ns.history(start=start.strftime("%Y-%m-%d"),
                                   end=end.strftime("%Y-%m-%d"),
                                   interval=yf_interval)
        else:
            df = ticker_ns.history(period=period, interval=yf_interval)

    if df is None or df.empty:
        raise ValueError(f"yfinance returned no data for symbol '{symbol}'")

    df = df.reset_index()

    # Flatten MultiIndex columns (yfinance >= 0.2.x with multi-ticker behaviour)
    if isinstance(df.columns, pd.MultiIndex):
        df.columns = [c[0] if isinstance(c, tuple) else c for c in df.columns]

    # Column name normalisation (varies by yfinance version)
    col_map = {}
    for c in df.columns:
        lc = str(c).lower().strip()
        if lc in ("datetime", "date", "timestamp", "index"):
            col_map[c] = "timestamps"
        elif lc == "open":
            col_map[c] = "open"
        elif lc == "high":
            col_map[c] = "high"
        elif lc == "low":
            col_map[c] = "low"
        elif lc == "close":
            col_map[c] = "close"
        elif lc == "volume":
            col_map[c] = "volume"
    df = df.rename(columns=col_map)

    if "timestamps" not in df.columns:
        # Fallback: first column is likely the date/datetime index
        df = df.rename(columns={df.columns[0]: "timestamps"})

    df["timestamps"] = pd.to_datetime(df["timestamps"])
    if df["timestamps"].dt.tz is not None:
        df["timestamps"] = df["timestamps"].dt.tz_localize(None)

    needed = [c for c in ["open", "high", "low", "close", "volume"] if c in df.columns]
    if "volume" not in df.columns:
        df["volume"] = 0.0
    df = df[["timestamps", "open", "high", "low", "close", "volume"]].dropna()
    for col in ["open", "high", "low", "close", "volume"]:
        df[col] = df[col].astype(float)

    return df.sort_values("timestamps").tail(limit).reset_index(drop=True)


# ──────────────────────────────────────────────────────────────────────────────
# CSV fetcher
# ──────────────────────────────────────────────────────────────────────────────

def _load_csv(path: str, limit: int) -> pd.DataFrame:
    df = pd.read_csv(path)
    df.columns = [c.lower().strip() for c in df.columns]

    # Try to detect timestamp column
    ts_col = next((c for c in df.columns if "time" in c or "date" in c), df.columns[0])
    df = df.rename(columns={ts_col: "timestamps"})
    df["timestamps"] = pd.to_datetime(df["timestamps"])

    required = ["open", "high", "low", "close"]
    for col in required:
        if col not in df.columns:
            raise ValueError(f"CSV missing required column '{col}'")

    if "volume" not in df.columns:
        df["volume"] = 0.0

    df = df[["timestamps", "open", "high", "low", "close", "volume"]].dropna()
    for col in ["open", "high", "low", "close", "volume"]:
        df[col] = df[col].astype(float)

    return df.sort_values("timestamps").tail(limit).reset_index(drop=True)


# ──────────────────────────────────────────────────────────────────────────────
# Public API
# ──────────────────────────────────────────────────────────────────────────────

def fetch_ohlcv(
    symbol: str,
    timeframe: str = "1h",
    limit: int = 200,
    start: Optional[datetime] = None,
    end: Optional[datetime] = None,
    csv_path: Optional[str] = None,
) -> pd.DataFrame:
    """
    Fetch OHLCV data from the appropriate source.

    Args:
        symbol:    Trading symbol, e.g. 'BTCUSDT', 'AAPL', '^NSEI', 'XAUUSD=X'
        timeframe: Candle interval, e.g. '1m', '5m', '1h', '1d'
        limit:     Max number of candles to return
        start:     Start datetime (optional, for backtesting range)
        end:       End datetime (optional, for backtesting range)
        csv_path:  If provided, load from local CSV instead of network

    Returns:
        pd.DataFrame with columns: timestamps, open, high, low, close, volume
        Returns empty DataFrame on failure.
    """
    if csv_path:
        return _load_csv(csv_path, limit)

    cache_key = f"{symbol}|{timeframe}|{limit}|{start}|{end}"
    cached = _cache_get(cache_key)
    if cached is not None:
        logger.debug("Cache hit: %s", cache_key)
        return cached

    source = _detect_source(symbol)
    logger.info("Fetching %s via %s (tf=%s limit=%d)", symbol, source, timeframe, limit)

    try:
        if source == "binance":
            df = _fetch_binance(symbol, timeframe, limit)
        else:
            df = _fetch_yfinance(symbol, timeframe, limit, start=start, end=end)
    except Exception as exc:
        logger.error("Failed to fetch %s: %s", symbol, exc)
        return pd.DataFrame()

    if not df.empty:
        _cache_put(cache_key, df)

    return df


def df_to_candle_list(df: pd.DataFrame) -> list:
    """Convert DataFrame to list of dicts suitable for Lightweight Charts (Unix ms timestamps)."""
    records = []
    for _, row in df.iterrows():
        ts = row["timestamps"]
        if isinstance(ts, pd.Timestamp):
            ts_unix = int(ts.timestamp())
        else:
            ts_unix = int(pd.Timestamp(ts).timestamp())

        records.append({
            "time":   ts_unix,
            "open":   round(float(row["open"]),   6),
            "high":   round(float(row["high"]),   6),
            "low":    round(float(row["low"]),     6),
            "close":  round(float(row["close"]),  6),
            "volume": round(float(row.get("volume", 0)), 2),
        })
    return records


def compute_stats(df: pd.DataFrame) -> dict:
    """Compute summary stats from an OHLCV DataFrame."""
    if df.empty:
        return {}
    closes = df["close"].values
    first_close = float(closes[0])
    last_close = float(closes[-1])
    change_pct = ((last_close - first_close) / first_close * 100) if first_close != 0 else 0.0
    return {
        "currentPrice": round(last_close, 6),
        "change":       round(change_pct, 4),
        "dayHigh":      round(float(df["high"].max()), 6),
        "dayLow":       round(float(df["low"].min()), 6),
        "volume":       round(float(df["volume"].sum()), 2),
    }
