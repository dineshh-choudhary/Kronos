"""
kronos_predictor.py — Kronos model loading, inference, and checkpoint discovery.

Manages:
  - Loading Kronos tokenizer + model into process memory (cached globally).
  - Running actual KronosPredictor.predict() on OHLCV DataFrames.
  - Discovering locally fine-tuned model checkpoints in the `finetuned/` directory.
  - Returning denormalized predicted candles as a DataFrame.
"""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import pandas as pd
import numpy as np

logger = logging.getLogger(__name__)

# ──────────────────────────────────────────────────────────────────────────────
# Project root path resolution
# ──────────────────────────────────────────────────────────────────────────────

_WEBUI_DIR = Path(__file__).parent.resolve()
_PROJECT_ROOT = _WEBUI_DIR.parent.resolve()

if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

# ──────────────────────────────────────────────────────────────────────────────
# Model availability check
# ──────────────────────────────────────────────────────────────────────────────

try:
    from model import Kronos, KronosTokenizer, KronosPredictor
    _KRONOS_AVAILABLE = True
except ImportError as _e:
    _KRONOS_AVAILABLE = False
    logger.warning("Kronos model not importable: %s. Will run in demo mode.", _e)

# ──────────────────────────────────────────────────────────────────────────────
# Built-in model registry (HuggingFace)
# ──────────────────────────────────────────────────────────────────────────────

_BUILTIN_MODELS: Dict[str, dict] = {
    "kronos-mini": {
        "name": "Kronos-mini (4.1M)",
        "model_id": "NeoQuasar/Kronos-mini",
        "tokenizer_id": "NeoQuasar/Kronos-Tokenizer-2k",
        "context_length": 2048,
        "params": "4.1M",
        "source": "huggingface",
        "description": "Lightest model — fastest inference",
    },
    "kronos-small": {
        "name": "Kronos-small (24.7M)",
        "model_id": "NeoQuasar/Kronos-small",
        "tokenizer_id": "NeoQuasar/Kronos-Tokenizer-base",
        "context_length": 512,
        "params": "24.7M",
        "source": "huggingface",
        "description": "Balanced — good quality at reasonable speed",
    },
    "kronos-base": {
        "name": "Kronos-base (102.3M)",
        "model_id": "NeoQuasar/Kronos-base",
        "tokenizer_id": "NeoQuasar/Kronos-Tokenizer-base",
        "context_length": 512,
        "params": "102.3M",
        "source": "huggingface",
        "description": "Best open-source quality (slower on CPU)",
    },
}


def discover_models() -> Dict[str, dict]:
    """
    Return all available models: built-in HuggingFace models + any locally
    fine-tuned checkpoints found under <project_root>/finetune_csv/finetuned/.
    """
    models = dict(_BUILTIN_MODELS)

    finetuned_root = _PROJECT_ROOT / "finetune_csv" / "finetuned"
    if finetuned_root.exists():
        for exp_dir in sorted(finetuned_root.iterdir()):
            if not exp_dir.is_dir():
                continue
            tokenizer_ckpt = exp_dir / "tokenizer" / "best_model"
            basemodel_ckpt = exp_dir / "basemodel" / "best_model"

            if tokenizer_ckpt.exists() and basemodel_ckpt.exists():
                key = f"finetuned-{exp_dir.name}"
                models[key] = {
                    "name": f"Fine-tuned: {exp_dir.name}",
                    "model_id": str(basemodel_ckpt),
                    "tokenizer_id": str(tokenizer_ckpt),
                    "context_length": 512,
                    "params": "custom",
                    "source": "local",
                    "description": f"Locally fine-tuned on {exp_dir.name}",
                }
                logger.info("Discovered local model: %s", key)

    return models


# ──────────────────────────────────────────────────────────────────────────────
# Global model state
# ──────────────────────────────────────────────────────────────────────────────

_loaded_key:        Optional[str]            = None
_loaded_tokenizer:  Optional[object]         = None
_loaded_model:      Optional[object]         = None
_loaded_predictor:  Optional[object]         = None
_loading_lock = __import__("threading").Lock()


def get_loaded_model_key() -> Optional[str]:
    return _loaded_key


def load_model(model_key: str) -> Tuple[bool, str]:
    """
    Load a Kronos model by registry key.  Thread-safe.
    Returns (success: bool, message: str).
    """
    global _loaded_key, _loaded_tokenizer, _loaded_model, _loaded_predictor

    if not _KRONOS_AVAILABLE:
        return False, "Kronos model library not available in this environment."

    with _loading_lock:
        if _loaded_key == model_key:
            return True, f"Model '{model_key}' already loaded."

        models = discover_models()
        if model_key not in models:
            return False, f"Unknown model key: '{model_key}'"

        cfg = models[model_key]
        try:
            logger.info("Loading tokenizer: %s", cfg["tokenizer_id"])
            tok = KronosTokenizer.from_pretrained(cfg["tokenizer_id"])

            logger.info("Loading model: %s", cfg["model_id"])
            mdl = Kronos.from_pretrained(cfg["model_id"])

            pred = KronosPredictor(mdl, tok, max_context=cfg["context_length"])

            _loaded_tokenizer = tok
            _loaded_model     = mdl
            _loaded_predictor = pred
            _loaded_key       = model_key

            logger.info("Model loaded: %s", model_key)
            return True, f"Loaded '{cfg['name']}' successfully."

        except Exception as exc:
            logger.error("Failed to load model '%s': %s", model_key, exc)
            return False, str(exc)


def run_prediction(
    df: pd.DataFrame,
    pred_len: int = 20,
    lookback: int = 200,
    temperature: float = 1.0,
    top_p: float = 0.9,
    sample_count: int = 2,
) -> pd.DataFrame:
    """
    Run Kronos prediction on an OHLCV DataFrame.

    Args:
        df:           Historical OHLCV data (columns: open, high, low, close, volume).
                      Should have a 'timestamps' column.
        pred_len:     Number of future candles to predict.
        lookback:     How many recent candles to use as context.
        temperature:  Sampling temperature (higher = more creative).
        top_p:        Nucleus sampling threshold.
        sample_count: Number of ensemble samples to average.

    Returns:
        DataFrame with predicted candles. Same columns as input.
        Timestamps are extrapolated from the last real candle.
    """
    if not _KRONOS_AVAILABLE or _loaded_predictor is None:
        raise RuntimeError("No model loaded. Call load_model() first.")

    # Trim to lookback window
    context_df = df.tail(lookback).reset_index(drop=True)

    x_df = context_df[["open", "high", "low", "close", "volume"]].copy()

    # Build timestamp arrays
    x_timestamps = None
    y_timestamps = None

    if "timestamps" in context_df.columns:
        x_timestamps = context_df["timestamps"]

        # Infer candle interval from data
        if len(context_df) >= 2:
            delta = pd.Timestamp(context_df["timestamps"].iloc[-1]) - \
                    pd.Timestamp(context_df["timestamps"].iloc[-2])
        else:
            delta = pd.Timedelta(hours=1)

        last_ts = pd.Timestamp(context_df["timestamps"].iloc[-1])
        y_ts_list = [last_ts + delta * (i + 1) for i in range(pred_len)]
        y_timestamps = pd.Series(y_ts_list)

    pred_df = _loaded_predictor.predict(
        df=x_df,
        x_timestamp=x_timestamps,
        y_timestamp=y_timestamps,
        pred_len=pred_len,
        T=temperature,
        top_p=top_p,
        sample_count=sample_count,
        verbose=False,
    )

    # Attach extrapolated timestamps if present
    if y_timestamps is not None and "timestamps" not in pred_df.columns:
        pred_df.insert(0, "timestamps", y_timestamps.values)

    # Replace any NaN with 0 for JSON serialization safety
    pred_df = pred_df.fillna(0.0)

    return pred_df.reset_index(drop=True)


def run_prediction_median(
    df: pd.DataFrame,
    n_runs: int = 3,
    pred_len: int = 20,
    lookback: int = 200,
    temperature: float = 1.0,
    top_p: float = 0.9,
) -> dict:
    """
    Run Kronos prediction n_runs independent times and compute element-wise
    median OHLC across all runs.  Returns a dict with:
        - 'median_df'    : pd.DataFrame — median consensus prediction
        - 'all_runs'     : list of DataFrames — each individual run
        - 'spread_close' : list of float — std-dev of close across runs per candle
        - 'agreement'    : float 0..1 — how tightly runs agree (1 = perfect)
    """
    if n_runs < 1:
        n_runs = 1

    all_dfs: list[pd.DataFrame] = []
    for _ in range(n_runs):
        pred_df = run_prediction(
            df, pred_len=pred_len, lookback=lookback,
            temperature=temperature, top_p=top_p, sample_count=1,
        )
        all_dfs.append(pred_df)

    if len(all_dfs) == 1:
        spread = [0.0] * len(all_dfs[0])
        return {
            "median_df": all_dfs[0],
            "all_runs": all_dfs,
            "spread_close": spread,
            "agreement": 1.0,
        }

    # Stack OHLCV arrays: shape (n_runs, pred_len)
    length = min(len(d) for d in all_dfs)
    cols = ["open", "high", "low", "close", "volume"]

    stacked = {col: np.vstack([d[col].values[:length] for d in all_dfs]) for col in cols}
    median_vals = {col: np.median(stacked[col], axis=0) for col in cols}

    spread_close = list(np.std(stacked["close"], axis=0))

    # Build median DataFrame preserving timestamps from first run
    median_df = all_dfs[0].iloc[:length].copy()
    for col in cols:
        median_df[col] = median_vals[col]

    # Agreement: 1 - (mean_spread / mean_range); clamped to [0, 1]
    mean_range = float(np.mean(median_vals["high"] - median_vals["low"])) or 1e-9
    mean_spread = float(np.mean(spread_close))
    agreement = float(max(0.0, min(1.0, 1.0 - mean_spread / mean_range)))

    return {
        "median_df": median_df.reset_index(drop=True),
        "all_runs": all_dfs,
        "spread_close": spread_close,
        "agreement": agreement,
    }


def predictions_to_candle_list(pred_df: pd.DataFrame) -> list:
    """Convert prediction DataFrame to Lightweight Charts candle list."""
    candles = []
    for _, row in pred_df.iterrows():
        ts = row.get("timestamps", None)
        if ts is not None:
            ts_unix = int(pd.Timestamp(ts).timestamp())
        else:
            ts_unix = 0

        candles.append({
            "time":   ts_unix,
            "open":   round(float(row.get("open",  0)), 6),
            "high":   round(float(row.get("high",  0)), 6),
            "low":    round(float(row.get("low",   0)), 6),
            "close":  round(float(row.get("close", 0)), 6),
            "volume": round(float(row.get("volume", 0)), 2),
        })
    return candles
