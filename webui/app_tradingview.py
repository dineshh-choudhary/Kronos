"""
app_tradingview.py — Production-grade Kronos Trading Platform backend.

Features:
  - Real OHLCV data via Binance (crypto) or yfinance (stocks/forex/commodities)
  - Actual Kronos model inference (async, with job-id polling)
  - Live Mode: fetch latest N candles → predict next M candles
  - Backtest Mode: fetch historical range → rolling predictions → accuracy metrics
  - Auto-detects locally fine-tuned model checkpoints
  - Thread-safe model loading with progress endpoint
"""

from __future__ import annotations

import json
import logging
import os
import sys
import threading
import time
import traceback
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Dict, Optional

import numpy as np
import pandas as pd
from flask import Flask, jsonify, request, send_from_directory
from flask_cors import CORS

# ──────────────────────────────────────────────────────────────────────────────
# Path setup — allow importing from project root
# ──────────────────────────────────────────────────────────────────────────────

_WEBUI_DIR    = Path(__file__).parent.resolve()
_PROJECT_ROOT = _WEBUI_DIR.parent.resolve()
sys.path.insert(0, str(_PROJECT_ROOT))
sys.path.insert(0, str(_WEBUI_DIR))

import market_data as md
import kronos_predictor as kp

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)

# ──────────────────────────────────────────────────────────────────────────────
# Flask app
# ──────────────────────────────────────────────────────────────────────────────

app = Flask(__name__, static_folder="static", template_folder="templates")
CORS(app)

# ──────────────────────────────────────────────────────────────────────────────
# Async job store
# ──────────────────────────────────────────────────────────────────────────────

# job_id → {"status": "pending"|"done"|"error", "result": ..., "error": ..., "created": float}
_jobs: Dict[str, dict] = {}
_jobs_lock = threading.Lock()

JOB_TTL_SECONDS = 600   # clean up jobs older than 10 minutes


def _new_job() -> str:
    job_id = str(uuid.uuid4())
    with _jobs_lock:
        _jobs[job_id] = {"status": "pending", "result": None, "error": None, "created": time.time()}
    return job_id


def _finish_job(job_id: str, result: dict) -> None:
    with _jobs_lock:
        if job_id in _jobs:
            _jobs[job_id]["status"] = "done"
            _jobs[job_id]["result"] = result


def _fail_job(job_id: str, error: str) -> None:
    with _jobs_lock:
        if job_id in _jobs:
            _jobs[job_id]["status"] = "error"
            _jobs[job_id]["error"]  = error


def _get_job(job_id: str) -> Optional[dict]:
    with _jobs_lock:
        return _jobs.get(job_id)


def _cleanup_jobs() -> None:
    now = time.time()
    with _jobs_lock:
        stale = [jid for jid, j in _jobs.items() if now - j["created"] > JOB_TTL_SECONDS]
        for jid in stale:
            del _jobs[jid]

# ──────────────────────────────────────────────────────────────────────────────
# Helper: safe JSON float (replace NaN/Inf)
# ──────────────────────────────────────────────────────────────────────────────

def _safe_float(v, default=0.0):
    try:
        f = float(v)
        return default if (np.isnan(f) or np.isinf(f)) else f
    except Exception:
        return default


# ──────────────────────────────────────────────────────────────────────────────
# Routes — Static
# ──────────────────────────────────────────────────────────────────────────────

@app.route("/")
def index():
    return send_from_directory("static", "tradingview.html")


@app.route("/static/<path:filename>")
def static_files(filename):
    return send_from_directory("static", filename)


# ──────────────────────────────────────────────────────────────────────────────
# Routes — Models
# ──────────────────────────────────────────────────────────────────────────────

@app.route("/api/models", methods=["GET"])
def get_models():
    """Return all available models (HuggingFace + local finetuned checkpoints)."""
    models = kp.discover_models()
    result = []
    for key, cfg in models.items():
        result.append({
            "id":             key,
            "name":           cfg["name"],
            "params":         cfg["params"],
            "context_length": cfg["context_length"],
            "source":         cfg.get("source", "huggingface"),
            "description":    cfg.get("description", ""),
        })
    return jsonify({"success": True, "models": result, "loaded": kp.get_loaded_model_key()})


@app.route("/api/load-model", methods=["POST"])
def load_model_endpoint():
    """
    Load a model into memory (runs synchronously — may take 10-60s on first call).
    Frontend should show a loading state during this.
    """
    data = request.json or {}
    model_key = data.get("model", "kronos-small")

    success, message = kp.load_model(model_key)
    return jsonify({"success": success, "message": message, "loaded": kp.get_loaded_model_key()})


# ──────────────────────────────────────────────────────────────────────────────
# Routes — Data Fetch
# ──────────────────────────────────────────────────────────────────────────────

@app.route("/api/fetch-data", methods=["POST"])
def fetch_data():
    """
    Fetch real OHLCV candles for a symbol.
    Auto-detects Binance (crypto) vs yfinance (stocks/forex).

    Body:
        symbol:    e.g. 'BTCUSDT', 'AAPL', 'XAUUSD=X', '^NSEI'
        timeframe: '1m' | '5m' | '15m' | '30m' | '1h' | '4h' | '1d'
        limit:     number of candles (default 200, max 1000)
    """
    data = request.json or {}
    symbol    = data.get("symbol",    "BTCUSDT")
    timeframe = data.get("timeframe", "1h")
    limit     = int(data.get("limit", 1000))
    limit     = max(50, min(limit, 2000))

    df = md.fetch_ohlcv(symbol, timeframe, limit)

    if df.empty:
        return jsonify({"success": False, "error": f"No data returned for '{symbol}'"}), 404

    candles = md.df_to_candle_list(df)
    stats   = md.compute_stats(df)

    return jsonify({
        "success":   True,
        "symbol":    symbol,
        "timeframe": timeframe,
        "candles":   candles,
        "stats":     stats,
        "count":     len(candles),
    })


# ──────────────────────────────────────────────────────────────────────────────
# Routes — Prediction (async)
# ──────────────────────────────────────────────────────────────────────────────

def _prediction_worker(job_id: str, symbol: str, timeframe: str,
                        lookback: int, pred_len: int,
                        temperature: float, top_p: float, sample_count: int):
    try:
        logger.info("[job %s] Fetching data for prediction: %s %s", job_id, symbol, timeframe)
        df = md.fetch_ohlcv(symbol, timeframe, lookback)

        if df.empty:
            _fail_job(job_id, f"No data for symbol '{symbol}'")
            return

        logger.info("[job %s] Running Kronos inference (pred_len=%d)", job_id, pred_len)
        pred_df = kp.run_prediction(
            df, pred_len=pred_len, lookback=lookback,
            temperature=temperature, top_p=top_p, sample_count=sample_count,
        )

        historical = md.df_to_candle_list(df)
        predicted  = kp.predictions_to_candle_list(pred_df)
        stats      = md.compute_stats(df)

        _finish_job(job_id, {
            "symbol":     symbol,
            "timeframe":  timeframe,
            "historical": historical,
            "predicted":  predicted,
            "stats":      stats,
            "pred_len":   pred_len,
            "lookback":   lookback,
        })
        logger.info("[job %s] Prediction done (%d candles)", job_id, len(predicted))

    except Exception as exc:
        logger.error("[job %s] Prediction failed: %s", job_id, exc)
        traceback.print_exc()
        _fail_job(job_id, str(exc))


@app.route("/api/predict/start", methods=["POST"])
def predict_start():
    """
    Start an async Kronos prediction job.

    Body:
        symbol:       trading symbol
        timeframe:    candle interval
        lookback:     context candles (default 200)
        pred_len:     candles to predict (default 20)
        temperature:  sampling temperature (default 1.0)
        top_p:        nucleus sampling (default 0.9)
        sample_count: ensemble samples (default 2)
        model:        model key to use (loads if needed)

    Returns:
        { job_id: "..." }
    """
    data         = request.json or {}
    symbol       = data.get("symbol",       "BTCUSDT")
    timeframe    = data.get("timeframe",    "1h")
    lookback     = int(data.get("lookback",     200))
    pred_len     = int(data.get("pred_len",      20))
    temperature  = float(data.get("temperature",  1.0))
    top_p        = float(data.get("top_p",        0.9))
    sample_count = int(data.get("sample_count",    2))
    model_key    = data.get("model", "kronos-small")

    lookback     = max(50, min(lookback,  512))
    pred_len     = max(5,  min(pred_len,  100))
    temperature  = max(0.1, min(temperature, 2.0))

    # Load model synchronously if not already loaded
    if kp.get_loaded_model_key() != model_key:
        success, msg = kp.load_model(model_key)
        if not success:
            return jsonify({"success": False, "error": msg}), 400

    _cleanup_jobs()
    job_id = _new_job()

    t = threading.Thread(
        target=_prediction_worker,
        args=(job_id, symbol, timeframe, lookback, pred_len, temperature, top_p, sample_count),
        daemon=True,
    )
    t.start()

    return jsonify({"success": True, "job_id": job_id})


@app.route("/api/predict/status/<job_id>", methods=["GET"])
def predict_status(job_id: str):
    """Poll prediction job status."""
    job = _get_job(job_id)
    if job is None:
        return jsonify({"success": False, "error": "Job not found"}), 404

    return jsonify({
        "success": True,
        "status":  job["status"],
        "result":  job["result"],
        "error":   job["error"],
    })


# ──────────────────────────────────────────────────────────────────────────────
# Routes — Backtest (async)
# ──────────────────────────────────────────────────────────────────────────────

def _backtest_worker(job_id: str, symbol: str, timeframe: str,
                     start_dt: datetime, end_dt: datetime,
                     lookback: int, pred_len: int, temperature: float,
                     sample_count: int = 1):
    try:
        logger.info("[job %s] Fetching backtest data: %s %s %s→%s",
                    job_id, symbol, timeframe, start_dt.date(), end_dt.date())

        df = md.fetch_ohlcv(symbol, timeframe, limit=5000, start=start_dt, end=end_dt)

        if df.empty:
            _fail_job(job_id, f"No historical data for '{symbol}' in the selected range.")
            return

        if len(df) < lookback + pred_len:
            _fail_job(job_id, f"Not enough data ({len(df)} candles) for lookback={lookback} + pred_len={pred_len}.")
            return

        logger.info("[job %s] Running rolling backtest (%d candles)", job_id, len(df))

        rows           = []
        window_summary = []
        window_dir_correct = 0
        candle_dir_correct = 0
        n_candles = 0

        # Step through history: every pred_len candles, run a prediction
        positions = range(lookback, len(df) - pred_len, pred_len)
        total = len(positions)

        for i, pos in enumerate(positions):
            context_df  = df.iloc[pos - lookback : pos].copy()
            actual_df   = df.iloc[pos : pos + pred_len].copy()

            try:
                pred_df = kp.run_prediction(
                    context_df, pred_len=pred_len, lookback=lookback,
                    temperature=temperature, top_p=0.9, sample_count=sample_count,
                )
            except Exception as e:
                logger.warning("[job %s] Window %d failed: %s", job_id, pos, e)
                continue

            min_len = min(len(actual_df), len(pred_df))
            if min_len == 0:
                continue

            window_num = i + 1

            # Window-level directional accuracy calculation: across full prediction horizon
            start_price     = float(actual_df["open"].iloc[0])
            act_window_end  = float(actual_df["close"].iloc[min_len - 1])
            pred_window_end = _safe_float(pred_df["close"].iloc[min_len - 1])

            act_window_move  = act_window_end - start_price
            pred_window_move = pred_window_end - start_price

            act_window_dir  = 1 if act_window_move >= 0 else -1
            pred_window_dir = 1 if pred_window_move >= 0 else -1
            w_match         = (act_window_dir == pred_window_dir)

            if w_match:
                window_dir_correct += 1

            act_w_pct  = (act_window_move / start_price * 100) if start_price != 0 else 0.0
            pred_w_pct = (pred_window_move / start_price * 100) if start_price != 0 else 0.0

            ts_start = pd.Timestamp(actual_df["timestamps"].iloc[0]).isoformat() if "timestamps" in actual_df.columns else ""
            ts_end   = pd.Timestamp(actual_df["timestamps"].iloc[min_len - 1]).isoformat() if "timestamps" in actual_df.columns else ""

            window_summary.append({
                "window":            window_num,
                "ts_start":          ts_start,
                "ts_end":            ts_end,
                "start_price":       round(start_price, 6),
                "actual_end":        round(act_window_end, 6),
                "pred_end":          round(pred_window_end, 6),
                "actual_move_pct":   round(act_w_pct, 4),
                "pred_move_pct":     round(pred_w_pct, 4),
                "window_dir_match":  w_match,
                "candle_count":      min_len,
            })

            # Candle-level details
            for j in range(min_len):
                act_close  = float(actual_df["close"].iloc[j])
                pred_close = _safe_float(pred_df["close"].iloc[j])
                act_open   = float(actual_df["open"].iloc[j])
                pred_open  = _safe_float(pred_df["open"].iloc[j])
                pred_high  = _safe_float(pred_df["high"].iloc[j])
                pred_low   = _safe_float(pred_df["low"].iloc[j])

                act_dir  = 1 if act_close  >= act_open  else -1
                pred_dir = 1 if pred_close >= pred_open else -1
                c_match  = (act_dir == pred_dir)

                ts_raw = actual_df["timestamps"].iloc[j] if "timestamps" in actual_df.columns else None
                ts_str = pd.Timestamp(ts_raw).isoformat() if ts_raw is not None else ""

                rows.append({
                    "window":           window_num,
                    "candle_idx":       j + 1,
                    "timestamp":        ts_str,
                    "actual_open":      round(act_open, 6),
                    "actual_close":     round(act_close, 6),
                    "actual_high":      round(float(actual_df["high"].iloc[j]), 6),
                    "actual_low":       round(float(actual_df["low"].iloc[j]), 6),
                    "pred_open":        round(pred_open, 6),
                    "pred_close":       round(pred_close, 6),
                    "pred_high":        round(pred_high, 6),
                    "pred_low":         round(pred_low, 6),
                    "dir_match":        c_match,
                    "window_dir_match": w_match,
                    "abs_error":        round(abs(act_close - pred_close), 6),
                    "pct_error":        round(abs(act_close - pred_close) / act_close * 100, 4) if act_close != 0 else 0.0,
                })
                if c_match:
                    candle_dir_correct += 1
                n_candles += 1

            logger.info("[job %s] Backtest progress %d/%d", job_id, i + 1, total)

        if not window_summary:
            _fail_job(job_id, "No valid prediction windows could be generated.")
            return

        actual_closes = [r["actual_close"] for r in rows]
        pred_closes   = [r["pred_close"]   for r in rows]
        abs_errors    = [r["abs_error"]    for r in rows]
        pct_errors    = [r["pct_error"]    for r in rows]

        rmse  = float(np.sqrt(np.mean(np.square(np.array(actual_closes) - np.array(pred_closes)))))
        mae   = float(np.mean(abs_errors))
        mape  = float(np.mean(pct_errors))

        window_dir_acc = round(window_dir_correct / len(window_summary) * 100, 2)
        candle_dir_acc = round(candle_dir_correct / n_candles * 100, 2) if n_candles > 0 else 0.0

        # Extract window start timestamps for chart markers
        window_starts = []
        for w in window_summary:
            if w.get("ts_start"):
                ts_unix = int(pd.Timestamp(w["ts_start"]).timestamp())
                window_starts.append({
                    "window": w["window"],
                    "time": ts_unix,
                    "match": w["window_dir_match"],
                })

        # Build chart series for actual vs predicted (downsample if too many points)
        chart_rows = rows if len(rows) <= 500 else rows[::max(1, len(rows)//500)]

        _finish_job(job_id, {
            "symbol":    symbol,
            "timeframe": timeframe,
            "start":     start_dt.isoformat(),
            "end":       end_dt.isoformat(),
            "metrics": {
                "total_windows":          len(window_summary),
                "window_dir_correct":     window_dir_correct,
                "window_dir_accuracy":    window_dir_acc,
                "candle_dir_accuracy":    candle_dir_acc,
                "directional_accuracy":   window_dir_acc,  # Primary metric is now Window-level Directional Accuracy!
                "evaluated_candles":      n_candles,
                "rmse":     round(rmse, 6),
                "mae":      round(mae, 6),
                "mape":     round(mape, 4),
                "lookback": lookback,
                "pred_len": pred_len,
            },
            "window_summary": window_summary,
            "window_starts":  window_starts,
            "table":  rows[:500],          # cap table at 500 rows for UI
            # OHLC candlestick data for predicted overlay
            "chart_predicted": [{
                "time":  int(pd.Timestamp(r["timestamp"]).timestamp()),
                "open":  r["pred_open"],
                "high":  r["pred_high"],
                "low":   r["pred_low"],
                "close": r["pred_close"],
            } for r in chart_rows if r["timestamp"]],
        })
        logger.info("[job %s] Backtest complete. Window Dir Accuracy: %.1f%% (%d/%d windows), Candle Dir Accuracy: %.1f%%",
                    job_id, window_dir_acc, window_dir_correct, len(window_summary), candle_dir_acc)

    except Exception as exc:
        logger.error("[job %s] Backtest failed: %s", job_id, exc)
        traceback.print_exc()
        _fail_job(job_id, str(exc))


@app.route("/api/backtest/start", methods=["POST"])
def backtest_start():
    """
    Start an async backtest job.

    Body:
        symbol:      trading symbol
        timeframe:   candle interval
        start_date:  'YYYY-MM-DD'
        end_date:    'YYYY-MM-DD'
        lookback:    context window size
        pred_len:    prediction horizon
        temperature: sampling temperature
        model:       model key
    """
    data        = request.json or {}
    symbol      = data.get("symbol",      "BTCUSDT")
    timeframe   = data.get("timeframe",   "1h")
    start_str   = data.get("start_date",  "")
    end_str     = data.get("end_date",    "")
    lookback    = int(data.get("lookback",   200))
    pred_len    = int(data.get("pred_len",    10))
    temperature = float(data.get("temperature", 1.0))
    sample_count = max(1, min(int(data.get("sample_count", 1)), 3))  # cap at 3 for backtest
    model_key   = data.get("model", "kronos-small")

    lookback = max(50, min(lookback, 512))
    pred_len = max(5,  min(pred_len, 50))

    try:
        start_dt = datetime.strptime(start_str, "%Y-%m-%d") if start_str else datetime.now() - timedelta(days=90)
        end_dt   = datetime.strptime(end_str,   "%Y-%m-%d") if end_str   else datetime.now()
    except ValueError as e:
        return jsonify({"success": False, "error": f"Invalid date format: {e}"}), 400

    if (end_dt - start_dt).days < 1:
        return jsonify({"success": False, "error": "End date must be after start date"}), 400

    # Ensure model is loaded
    if kp.get_loaded_model_key() != model_key:
        success, msg = kp.load_model(model_key)
        if not success:
            return jsonify({"success": False, "error": msg}), 400

    _cleanup_jobs()
    job_id = _new_job()

    t = threading.Thread(
        target=_backtest_worker,
        args=(job_id, symbol, timeframe, start_dt, end_dt, lookback, pred_len, temperature, sample_count),
        daemon=True,
    )
    t.start()

    return jsonify({"success": True, "job_id": job_id})


@app.route("/api/backtest/status/<job_id>", methods=["GET"])
def backtest_status(job_id: str):
    """Poll backtest job status."""
    job = _get_job(job_id)
    if job is None:
        return jsonify({"success": False, "error": "Job not found"}), 404

    return jsonify({
        "success": True,
        "status":  job["status"],
        "result":  job["result"],
        "error":   job["error"],
    })


# ──────────────────────────────────────────────────────────────────────────────
# Routes — Market Compass (multi-timeframe trend prediction, async)
# ──────────────────────────────────────────────────────────────────────────────

# TF weight hierarchy (longer TF = stronger macro signal)
_TF_WEIGHTS = {"5m": 1, "15m": 2, "1h": 4, "4h": 8}


def _analyze_tf_prediction(pred_df, current_close: float, spread_close: list, agreement: float) -> dict:
    """Derive per-timeframe signals from a median prediction DataFrame."""
    if pred_df is None or len(pred_df) == 0:
        return {"error": "no prediction"}

    closes = pred_df["close"].values.tolist()
    opens  = pred_df["open"].values.tolist()
    highs  = pred_df["high"].values.tolist()
    lows   = pred_df["low"].values.tolist()

    n = len(closes)
    bull_count = sum(1 for o, c in zip(opens, closes) if c >= o)
    bear_count = n - bull_count
    bull_ratio = bull_count / n if n > 0 else 0.5

    # Direction score: -1 (full bear) .. +1 (full bull)
    direction_score = (bull_count - bear_count) / n if n > 0 else 0.0

    # Predicted % move from current price to last predicted close
    last_close = closes[-1] if closes else current_close
    pct_move = ((last_close - current_close) / current_close * 100) if current_close != 0 else 0.0

    # Volatility: avg candle body size normalised by current price
    avg_body = float(np.mean([abs(c - o) for o, c in zip(opens, closes)]))
    body_pct  = (avg_body / current_close * 100) if current_close != 0 else 0.0
    if body_pct < 0.3:
        volatility = "LOW"
    elif body_pct < 0.8:
        volatility = "MEDIUM"
    else:
        volatility = "HIGH"

    # Predicted high/low extremes
    pred_high = float(max(highs)) if highs else current_close
    pred_low  = float(min(lows))  if lows  else current_close

    # Candle sparkline for UI (direction per candle)
    sparkline = ["▲" if c >= o else "▼" for o, c in zip(opens, closes)]

    # Mean spread as % of price (model uncertainty measure)
    mean_spread_pct = float(np.mean(spread_close) / current_close * 100) if current_close != 0 and spread_close else 0.0

    return {
        "direction_score": round(direction_score, 4),
        "pct_move":        round(pct_move, 4),
        "bull_count":      bull_count,
        "bear_count":      bear_count,
        "bull_ratio":      round(bull_ratio, 4),
        "volatility":      volatility,
        "avg_body_pct":    round(body_pct, 4),
        "pred_high":       round(pred_high, 6),
        "pred_low":        round(pred_low, 6),
        "last_close":      round(last_close, 6),
        "sparkline":       sparkline,
        "agreement":       round(agreement, 4),
        "spread_pct":      round(mean_spread_pct, 4),
        "candles":         kp.predictions_to_candle_list(pred_df),
    }


def _compute_composite_bias(tf_signals: dict, current_close: float) -> dict:
    """
    Compute weighted composite bias from per-TF signals.
    Returns: { bias, confidence, composite_score, alignment, momentum, estimated_move_pct }
    """
    total_weight = 0.0
    weighted_score = 0.0
    pct_moves = []
    volatilities = []
    direction_signs = []

    for tf, sig in tf_signals.items():
        if "error" in sig:
            continue
        w = _TF_WEIGHTS.get(tf, 1)
        ds = sig["direction_score"]  # -1..+1
        # Weight by agreement (uncertain TF contributes less)
        effective_score = ds * sig["agreement"]
        weighted_score += effective_score * w
        total_weight   += w
        pct_moves.append(sig["pct_move"])
        volatilities.append(sig["volatility"])
        direction_signs.append(1 if ds > 0.05 else (-1 if ds < -0.05 else 0))

    if total_weight == 0:
        return {"bias": "UNKNOWN", "confidence": 0.0, "composite_score": 0.0,
                "alignment": "UNKNOWN", "momentum": "WEAK", "estimated_move_pct": 0.0}

    composite = weighted_score / total_weight  # -1..+1

    # Bias classification
    if composite > 0.15:
        bias = "BULLISH"
    elif composite < -0.15:
        bias = "BEARISH"
    else:
        bias = "SIDEWAYS"

    confidence = round(min(100.0, abs(composite) * 100), 1)

    # Alignment: do all TFs agree?
    if all(s > 0 for s in direction_signs):
        alignment = "ALL BULLISH"
    elif all(s < 0 for s in direction_signs):
        alignment = "ALL BEARISH"
    elif all(s == 0 for s in direction_signs):
        alignment = "ALL SIDEWAYS"
    elif sum(direction_signs) > 0:
        alignment = "MIXED BULLISH"
    elif sum(direction_signs) < 0:
        alignment = "MIXED BEARISH"
    else:
        alignment = "CONFLICTED"

    # Momentum (how strong is the composite signal)
    if abs(composite) > 0.6:
        momentum = "STRONG"
    elif abs(composite) > 0.3:
        momentum = "MODERATE"
    elif abs(composite) > 0.1:
        momentum = "WEAK"
    else:
        momentum = "NEUTRAL"

    # Weighted estimated move
    if pct_moves:
        weights = [_TF_WEIGHTS.get(tf, 1) for tf, sig in tf_signals.items() if "error" not in sig]
        estimated_move = float(np.average(pct_moves, weights=weights[:len(pct_moves)])) if weights else 0.0
    else:
        estimated_move = 0.0

    # Volatility regime (most common across TFs)
    vol_counts = {"LOW": 0, "MEDIUM": 0, "HIGH": 0}
    for v in volatilities:
        vol_counts[v] = vol_counts.get(v, 0) + 1
    overall_vol = max(vol_counts, key=vol_counts.get)

    # TF divergence check: short TFs ≠ long TFs
    short_tfs = [tf for tf in ["5m", "15m"] if tf in tf_signals and "error" not in tf_signals[tf]]
    long_tfs  = [tf for tf in ["1h", "4h"]  if tf in tf_signals and "error" not in tf_signals[tf]]
    divergence_alert = False
    if short_tfs and long_tfs:
        short_avg = np.mean([tf_signals[tf]["direction_score"] for tf in short_tfs])
        long_avg  = np.mean([tf_signals[tf]["direction_score"] for tf in long_tfs])
        if short_avg > 0.1 and long_avg < -0.1:
            divergence_alert = True
            divergence_msg   = "⚠️ Short TFs bullish but long TFs bearish — possible reversal zone"
        elif short_avg < -0.1 and long_avg > 0.1:
            divergence_alert = True
            divergence_msg   = "⚠️ Short TFs bearish but long TFs bullish — possible reversal zone"
        else:
            divergence_msg = ""
    else:
        divergence_msg = ""

    return {
        "bias":               bias,
        "confidence":         confidence,
        "composite_score":    round(composite, 4),
        "alignment":          alignment,
        "momentum":           momentum,
        "estimated_move_pct": round(estimated_move, 4),
        "volatility_regime":  overall_vol,
        "divergence_alert":   divergence_alert,
        "divergence_msg":     divergence_msg,
    }


def _compass_worker(job_id: str, symbol: str, timeframes: list, lookback: int,
                    pred_len: int, temperature: float, top_p: float, n_runs: int):
    """
    Run median predictions for each timeframe (in parallel sub-threads),
    compute per-TF signals, then synthesise composite market bias.
    """
    import concurrent.futures

    try:
        logger.info("[compass %s] Starting %s — TFs=%s runs=%d", job_id, symbol, timeframes, n_runs)

        # Fetch current price once from the shortest available TF
        primary_tf = timeframes[0] if timeframes else "1h"
        price_df   = md.fetch_ohlcv(symbol, primary_tf, limit=10)
        current_close = float(price_df["close"].iloc[-1]) if not price_df.empty else 0.0

        # Progress tracker per TF
        tf_progress = {tf: "pending" for tf in timeframes}

        def _run_one_tf(tf):
            tf_progress[tf] = "running"
            try:
                df = md.fetch_ohlcv(symbol, tf, limit=lookback + 20)
                if df.empty:
                    tf_progress[tf] = "error"
                    return tf, None, None, None
                result = kp.run_prediction_median(
                    df, n_runs=n_runs, pred_len=pred_len,
                    lookback=lookback, temperature=temperature, top_p=top_p,
                )
                tf_progress[tf] = "done"
                return tf, result["median_df"], result["spread_close"], result["agreement"]
            except Exception as exc:
                logger.error("[compass %s] TF %s failed: %s", job_id, tf, exc)
                tf_progress[tf] = "error"
                return tf, None, None, None

        # Run predictions sequentially per timeframe to avoid PyTorch model thread contention
        tf_signals  = {}
        tf_candles  = {}
        for tf in timeframes:
            tf_progress[tf] = "running"
            try:
                df = md.fetch_ohlcv(symbol, tf, limit=lookback + 20)
                if df.empty:
                    tf_progress[tf] = "error"
                    tf_signals[tf]  = {"error": "no data returned"}
                    tf_candles[tf]  = []
                    continue

                result = kp.run_prediction_median(
                    df, n_runs=n_runs, pred_len=pred_len,
                    lookback=lookback, temperature=temperature, top_p=top_p,
                )
                tf_progress[tf] = "done"

                median_df = result["median_df"]
                spread    = result["spread_close"]
                agreement = result["agreement"]

                sig = _analyze_tf_prediction(median_df, current_close, spread or [], agreement or 0.0)
                tf_signals[tf] = sig
                tf_candles[tf] = sig.pop("candles", [])

            except Exception as exc:
                logger.error("[compass %s] TF %s failed: %s", job_id, tf, exc)
                tf_progress[tf] = "error"
                tf_signals[tf]  = {"error": str(exc)}
                tf_candles[tf]  = []

        composite = _compute_composite_bias(tf_signals, current_close)

        _finish_job(job_id, {
            "symbol":        symbol,
            "current_close": round(current_close, 6),
            "timeframes":    timeframes,
            "n_runs":        n_runs,
            "pred_len":      pred_len,
            "lookback":      lookback,
            "tf_signals":    tf_signals,
            "tf_candles":    tf_candles,
            "composite":     composite,
        })
        logger.info("[compass %s] Done — bias=%s confidence=%.1f%%",
                    job_id, composite["bias"], composite["confidence"])

    except Exception as exc:
        logger.error("[compass %s] Failed: %s", job_id, exc)
        traceback.print_exc()
        _fail_job(job_id, str(exc))


@app.route("/api/compass/start", methods=["POST"])
def compass_start():
    """
    Start an async Market Compass job (multi-TF prediction + synthesis).

    Body:
        symbol:       trading symbol
        timeframes:   list of TF strings (default ["5m","15m","1h","4h"])
        lookback:     context candles (default 200)
        pred_len:     candles to predict per TF (default 20)
        temperature:  sampling temperature (default 1.0)
        n_runs:       independent runs to median (default 3)
        model:        model key
    """
    data        = request.json or {}
    symbol      = data.get("symbol",      "BTCUSDT")
    timeframes  = data.get("timeframes",  ["5m", "15m", "1h", "4h"])
    lookback    = int(data.get("lookback",    200))
    pred_len    = int(data.get("pred_len",     20))
    temperature = float(data.get("temperature", 1.0))
    top_p       = float(data.get("top_p",       0.9))
    n_runs      = int(data.get("n_runs",          3))
    model_key   = data.get("model",  "kronos-small")

    lookback    = max(50, min(lookback,  512))
    pred_len    = max(5,  min(pred_len,  100))
    temperature = max(0.1, min(temperature, 2.0))
    n_runs      = max(1,  min(n_runs,     9))
    timeframes  = [tf for tf in timeframes if tf in _TF_WEIGHTS]
    if not timeframes:
        timeframes = ["5m", "15m", "1h", "4h"]

    # Load model if needed
    if kp.get_loaded_model_key() != model_key:
        success, msg = kp.load_model(model_key)
        if not success:
            return jsonify({"success": False, "error": msg}), 400

    _cleanup_jobs()
    job_id = _new_job()

    t = threading.Thread(
        target=_compass_worker,
        args=(job_id, symbol, timeframes, lookback, pred_len, temperature, top_p, n_runs),
        daemon=True,
    )
    t.start()

    return jsonify({"success": True, "job_id": job_id})


@app.route("/api/compass/status/<job_id>", methods=["GET"])
def compass_status(job_id: str):
    """Poll compass job status."""
    job = _get_job(job_id)
    if job is None:
        return jsonify({"success": False, "error": "Job not found"}), 404

    return jsonify({
        "success": True,
        "status":  job["status"],
        "result":  job["result"],
        "error":   job["error"],
    })




# ──────────────────────────────────────────────────────────────────────────────
# Routes — Health
# ──────────────────────────────────────────────────────────────────────────────

@app.route("/health", methods=["GET"])
def health():
    from model import Kronos  # noqa
    kronos_ok = True
    try:
        pass
    except Exception:
        kronos_ok = False

    return jsonify({
        "status":          "ok",
        "kronos_available": kp._KRONOS_AVAILABLE,
        "loaded_model":    kp.get_loaded_model_key(),
        "discovered_models": list(kp.discover_models().keys()),
    })


# ──────────────────────────────────────────────────────────────────────────────
# Error handlers
# ──────────────────────────────────────────────────────────────────────────────

@app.errorhandler(404)
def not_found(e):
    return jsonify({"success": False, "error": "Not found"}), 404


@app.errorhandler(500)
def server_error(e):
    return jsonify({"success": False, "error": "Internal server error"}), 500


# ──────────────────────────────────────────────────────────────────────────────
# Entry point
# ──────────────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    import sys
    port = int(os.environ.get("PORT", 5000))
    if len(sys.argv) > 1:
        try:
            port = int(sys.argv[1])
        except ValueError:
            pass

    logger.info("=" * 60)
    logger.info(" Kronos Production Trading Platform")
    logger.info(" Kronos model available : %s", kp._KRONOS_AVAILABLE)

    # Pre-load default model at startup
    if kp._KRONOS_AVAILABLE:
        logger.info(" Pre-loading kronos-small ...")
        ok, msg = kp.load_model("kronos-small")
        logger.info(" %s", msg)

    logger.info(" URL: http://localhost:%d", port)
    logger.info("=" * 60)

    app.run(debug=False, host="0.0.0.0", port=port, threaded=True)
