"""Data loading, feature engineering, and dataset construction.

compute_features() is the canonical feature function — used by BOTH training and inference.

LEGACY, NOT POINT-IN-TIME. Everything in this module is keyed by ticker and
reads split- and dividend-adjusted prices from yfinance as they look today
(``auto_adjust=True``): the adjustment uses corporate actions that were not
known on the dates the features are stamped with, a ticker is not a stable
security identity, and the symbol lists it is given hold only currently listed
names (survivorship bias). ``make_targets`` is ``log(close[t+h] / close[t])``,
a fill at the signal bar's own close. It is kept unchanged because the LSTM
training path and the live inference service use it. The point-in-time path is
``ml.pit_dataset`` (security IDs, a pinned snapshot, next-session-close labels);
nothing in this module is used by it.

A failed download is an explicit outcome, not only an empty frame:
``download_symbol_result`` returns the ``FetchResult`` of
``data.providers.outcome``, and ``download_symbol`` (same signature and return
value as before) records the outcome of its last call per symbol in
``LAST_DOWNLOAD_OUTCOMES`` and logs it.
"""

from __future__ import annotations

import logging
import random
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Optional

import numpy as np
import pandas as pd
import torch
from sklearn.preprocessing import StandardScaler, MinMaxScaler, RobustScaler
from torch.utils.data import Dataset

from ml.constants import FEATURE_COLUMNS, DEFAULT_SEQ_LEN, DEFAULT_CACHE_DIR

logger = logging.getLogger(__name__)


# ── Data downloading ───────────────────────────────────────────────────

# Outcome of the most recent download per symbol: {"status", "provider", "detail"}.
# ``status`` uses the values of ``data.providers.outcome.FetchStatus`` ("data",
# "empty_200", "rate_limited", "error"); this module does not import that package
# at import time because the training container ships ``ml/`` only.
LAST_DOWNLOAD_OUTCOMES: dict[str, dict[str, str]] = {}


def _is_rate_limit(exc: Exception) -> bool:
    text = f"{type(exc).__name__} {exc}".lower()
    return "ratelimit" in text or "too many requests" in text or "429" in text


def _outcome(status: str, provider: str, detail: str = "") -> dict[str, str]:
    return {"status": status, "provider": provider, "detail": detail}


def download_symbol(
    symbol: str,
    period: str = "max",
    cache_dir: Path | str = DEFAULT_CACHE_DIR,
    max_age_hours: float = 26.0,
) -> pd.DataFrame:
    """Download OHLCV via yfinance with parquet caching. LEGACY, not point-in-time
    (ticker-keyed, adjusted prices as of today; see the module docstring).

    Re-downloads if cache is older than max_age_hours.
    Returns DataFrame with DatetimeIndex and columns: Open, High, Low, Close, Volume.
    An empty frame means the download did not produce data; WHY is in
    ``LAST_DOWNLOAD_OUTCOMES[symbol]`` and in the warning this function logs
    (``download_symbol_result`` returns it as a ``FetchResult``).
    """
    df, outcome = _download_symbol(symbol, period, cache_dir, max_age_hours)
    LAST_DOWNLOAD_OUTCOMES[symbol] = outcome
    if df.empty:
        logger.warning("download_symbol(%s): no data, outcome=%s provider=%s detail=%s",
                       symbol, outcome["status"], outcome["provider"], outcome["detail"])
    return df


def download_symbol_result(
    symbol: str,
    period: str = "max",
    cache_dir: Path | str = DEFAULT_CACHE_DIR,
    max_age_hours: float = 26.0,
):
    """``download_symbol`` with an explicit outcome: a ``data.providers.outcome.FetchResult``.

    ``status`` is DATA (``bars`` holds the frame ``download_symbol`` returns),
    EMPTY_200 (yfinance answered with no rows: unresolved, not proof of absence),
    RATE_LIMITED or ERROR. ``price_basis`` is always "adjusted": these frames
    must never enter the raw price store. Needs the ``data`` package (offline
    pipeline and tests); the training container uses ``download_symbol``."""
    from data.providers.outcome import FetchResult, FetchStatus

    df, outcome = _download_symbol(symbol, period, cache_dir, max_age_hours)
    LAST_DOWNLOAD_OUTCOMES[symbol] = outcome
    status = FetchStatus(outcome["status"])
    return FetchResult(status, outcome["provider"], symbol, bars=df if status is FetchStatus.DATA else None,
                       detail=outcome["detail"], price_basis="adjusted")


def _download_symbol(
    symbol: str,
    period: str,
    cache_dir: Path | str,
    max_age_hours: float,
) -> tuple[pd.DataFrame, dict[str, str]]:
    """(frame, outcome). The frame is empty unless the outcome status is "data"."""
    import yfinance as yf

    cache_dir = Path(cache_dir)
    cache_dir.mkdir(parents=True, exist_ok=True)
    cache_path = cache_dir / f"{symbol.replace('-', '_')}_{period}.parquet"

    # Check cache freshness
    if cache_path.exists():
        age_hours = (time.time() - cache_path.stat().st_mtime) / 3600
        if age_hours < max_age_hours:
            try:
                df = pd.read_parquet(cache_path)
                if len(df) > 0:
                    return df, _outcome("data", "yfinance:cache", f"fresh cache {cache_path.name}")
            except Exception:
                pass  # re-download on read failure

    # Download with retry (yfinance can have transient 404s/rate limits)
    # Jitter before first attempt to spread load when multiple shards start simultaneously
    time.sleep(random.uniform(0, 0.5))
    max_retries = 3
    for attempt in range(max_retries + 1):
        try:
            tk = yf.Ticker(symbol)
            df = tk.history(period=period, auto_adjust=True)
            if df.empty:
                if attempt < max_retries:
                    time.sleep(2 ** attempt + random.uniform(0, 1))
                    continue
                logger.warning(f"No data for {symbol} after {max_retries + 1} attempts")
                # An empty answer is not evidence that the symbol does not exist.
                return pd.DataFrame(), _outcome(
                    "empty_200", "yfinance", f"empty history after {max_retries + 1} attempts (period={period})")

            # Normalize timezone
            if hasattr(df.index, "tz") and df.index.tz is not None:
                df.index = df.index.tz_localize(None)

            # Keep only OHLCV
            cols = [c for c in ["Open", "High", "Low", "Close", "Volume"] if c in df.columns]
            df = df[cols].copy()

            # Cache
            df.to_parquet(cache_path)
            logger.info(f"Downloaded {symbol}: {len(df)} bars ({df.index[0].date()} to {df.index[-1].date()})")
            return df, _outcome("data", "yfinance")
        except Exception as e:
            if attempt < max_retries:
                logger.warning(f"Retry {attempt + 1}/{max_retries} for {symbol}: {e}")
                time.sleep(2 ** attempt + random.uniform(0, 2))
                continue
            logger.error(f"Failed to download {symbol} after {max_retries + 1} attempts: {e}")
            # Fall back to stale cache if available
            if cache_path.exists():
                try:
                    df = pd.read_parquet(cache_path)
                    if len(df) > 0:
                        logger.info(f"Using stale cache for {symbol} ({cache_path})")
                        return df, _outcome("data", "yfinance:stale_cache",
                                            f"download failed ({type(e).__name__}: {e}); stale cache used")
                except Exception:
                    pass
            return pd.DataFrame(), _outcome("rate_limited" if _is_rate_limit(e) else "error", "yfinance",
                                            f"{type(e).__name__}: {e}"[:500])
    return pd.DataFrame(), _outcome("error", "yfinance", "no attempt completed")


def download_bulk(
    symbols: list[str],
    period: str = "max",
    cache_dir: Path | str = DEFAULT_CACHE_DIR,
    max_workers: int = 4,
) -> dict[str, pd.DataFrame]:
    """Download multiple symbols in parallel."""
    results: dict[str, pd.DataFrame] = {}
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = {
            pool.submit(download_symbol, sym, period, cache_dir): sym
            for sym in symbols
        }
        for future in as_completed(futures):
            sym = futures[future]
            try:
                results[sym] = future.result()
            except Exception as e:
                logger.error(f"Download failed for {sym}: {e}")
                results[sym] = pd.DataFrame()
    return results


# ── Feature engineering ────────────────────────────────────────────────

def _compute_rsi(close: pd.Series, period: int = 14) -> pd.Series:
    """EMA-smoothed RSI (professional implementation)."""
    delta = close.diff()
    gain = delta.clip(lower=0)
    loss = (-delta).clip(lower=0)
    avg_gain = gain.ewm(alpha=1 / period, min_periods=period, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1 / period, min_periods=period, adjust=False).mean()
    rs = avg_gain / avg_loss.replace(0, np.nan)
    return (100 - 100 / (1 + rs)).fillna(50)


def _compute_atr(high: pd.Series, low: pd.Series, close: pd.Series, period: int = 14) -> pd.Series:
    """Average True Range."""
    prev_close = close.shift(1)
    tr = pd.concat([
        high - low,
        (high - prev_close).abs(),
        (low - prev_close).abs(),
    ], axis=1).max(axis=1)
    return tr.rolling(period).mean()


def compute_features(df: pd.DataFrame, spy_df: pd.DataFrame | None = None) -> pd.DataFrame:
    """Compute all 20 features from raw OHLCV.

    This is THE canonical feature function — called by both training and inference.
    Returns DataFrame with exactly FEATURE_COLUMNS. Drops NaN warmup rows.

    Args:
        df: OHLCV DataFrame with columns Open, High, Low, Close, Volume
        spy_df: Optional SPY OHLCV for relative returns. If None, Returns_vs_SPY = 0.
    """
    out = pd.DataFrame(index=df.index)
    close = df["Close"]
    volume = df["Volume"].astype(float)
    high = df["High"]
    low = df["Low"]

    # Price
    out["Close"] = close
    out["Volume"] = volume

    # Trend
    out["SMA_20"] = close.rolling(20).mean()
    out["SMA_50"] = close.rolling(50).mean()
    out["EMA_9"] = close.ewm(span=9, adjust=False).mean()
    out["EMA_21"] = close.ewm(span=21, adjust=False).mean()

    # Momentum
    out["RSI_14"] = _compute_rsi(close, 14)

    ema12 = close.ewm(span=12, adjust=False).mean()
    ema26 = close.ewm(span=26, adjust=False).mean()
    macd = ema12 - ema26
    signal = macd.ewm(span=9, adjust=False).mean()
    out["MACD"] = macd
    out["MACD_Signal"] = signal
    out["MACD_Histogram"] = macd - signal

    out["ROC_10"] = close.pct_change(10) * 100

    # Volatility
    bb_mid = close.rolling(20).mean()
    bb_std = close.rolling(20).std()
    bb_upper = bb_mid + 2 * bb_std
    bb_lower = bb_mid - 2 * bb_std
    bb_range = (bb_upper - bb_lower).replace(0, np.nan)
    out["BB_pctB"] = ((close - bb_lower) / bb_range).fillna(0.5)   # bounded ~[0,1], scale-free
    out["BB_Width"] = (bb_range / bb_mid.replace(0, np.nan)).fillna(0)  # volatility expansion proxy
    out["ATR_14"] = _compute_atr(high, low, close, 14)

    # Drawdown from rolling 252-day peak
    rolling_max = close.rolling(252, min_periods=1).max()
    out["Drawdown"] = (close - rolling_max) / rolling_max

    # Volume
    out["Volume_SMA_20"] = volume.rolling(20).mean()
    out["Volume_Change"] = volume.pct_change()

    # Context
    out["Log_Return"] = np.log(close / close.shift(1))

    # Distance from 52-week high
    high_52w = close.rolling(252, min_periods=1).max()
    out["Distance_52w_High"] = (close - high_52w) / high_52w

    # Returns vs SPY (relative strength) + Phase 2: rolling beta / correlation
    if spy_df is not None and "Close" in spy_df.columns and len(spy_df) > 1:
        spy_ret = np.log(spy_df["Close"] / spy_df["Close"].shift(1))
        stock_ret = out["Log_Return"]
        # Align indices
        aligned = pd.DataFrame({"stock": stock_ret, "spy": spy_ret}).reindex(out.index)
        _n_total = len(aligned)
        _n_missing = int(aligned["spy"].isna().sum())
        _missing_ratio = _n_missing / _n_total if _n_total > 0 else 0.0
        if _missing_ratio > 0.05:
            logger.warning(
                f"SPY alignment: {_n_missing}/{_n_total} dates missing ({_missing_ratio:.1%}). "
                "Missing SPY dates fill with 0 in Returns_vs_SPY. "
                "Check that SPY data_period covers the full symbol history."
            )
        else:
            logger.debug(
                f"SPY alignment: {_n_total - _n_missing}/{_n_total} dates aligned "
                f"({_missing_ratio:.2%} missing)"
            )
        out["Returns_vs_SPY"] = (aligned["stock"] - aligned["spy"]).fillna(0)
        _cov20 = aligned["stock"].rolling(20).cov(aligned["spy"])
        _var_spy = aligned["spy"].rolling(20).var().replace(0, np.nan)
        out["Beta_SPY_20d"] = (_cov20 / _var_spy).fillna(1.0).clip(-3, 3)
        out["Corr_SPY_20d"] = aligned["stock"].rolling(20).corr(aligned["spy"]).fillna(0.0)
    else:
        out["Returns_vs_SPY"] = 0.0
        out["Beta_SPY_20d"] = 1.0
        out["Corr_SPY_20d"] = 0.0

    # Directional features
    out["Momentum_5"] = close.pct_change(5) * 100
    out["Momentum_20"] = close.pct_change(20) * 100
    low_14 = low.rolling(14).min()
    high_14 = high.rolling(14).max()
    hl_range = (high_14 - low_14).replace(0, np.nan)
    out["Stochastic_K"] = ((close - low_14) / hl_range * 100).fillna(50)
    force_raw = (close - close.shift(1)) * volume
    out["Volume_Force"] = force_raw.rolling(13).mean() / (close * volume.replace(0, np.nan)).rolling(13).mean().replace(0, np.nan)
    out["Volume_Force"] = out["Volume_Force"].replace([np.inf, -np.inf], np.nan).fillna(0)

    # ── Phase 2: Multi-horizon log-returns ─────────────────────────────
    _lr = out["Log_Return"]
    out["Log_Return_3d"] = np.log(close / close.shift(3))
    out["Log_Return_5d"] = np.log(close / close.shift(5))
    out["Log_Return_10d"] = np.log(close / close.shift(10))
    out["Log_Return_20d"] = np.log(close / close.shift(20))
    out["Log_Return_60d"] = np.log(close / close.shift(60))

    # ── Phase 2: Rolling realized volatility (annualized) ──────────────
    _sqrt252 = np.sqrt(252)
    for _d in [5, 10, 20, 60]:
        out[f"Volatility_{_d}d"] = _lr.rolling(_d).std().fillna(0) * _sqrt252

    # ── Phase 2: Volume enrichment ─────────────────────────────────────
    _vol_std20 = volume.rolling(20).std().replace(0, np.nan)
    out["Volume_ZScore_20d"] = ((volume - out["Volume_SMA_20"]) / _vol_std20).fillna(0).clip(-5, 5)
    out["Dollar_Volume_Log"] = np.log1p(close * volume)

    # ── Phase 2: Moving average distance ───────────────────────────────
    _sma200 = close.rolling(200).mean()
    out["MA_Dist_20"] = ((close - bb_mid) / bb_mid.replace(0, np.nan)).fillna(0)
    out["MA_Dist_50"] = ((close - out["SMA_50"]) / out["SMA_50"].replace(0, np.nan)).fillna(0)
    out["MA_Dist_200"] = ((close - _sma200) / _sma200.replace(0, np.nan)).fillna(0)

    # ── Phase 2: Bollinger Z-score ──────────────────────────────────────
    out["BB_ZScore"] = ((close - bb_mid) / bb_std.replace(0, np.nan)).fillna(0).clip(-5, 5)

    # ── Phase 2: Gap and intraday (0.0 if Open unavailable) ─────────────
    if "Open" in df.columns:
        _open = df["Open"].astype(float)
        out["Gap_Return"] = (
            np.log(_open / close.shift(1).replace(0, np.nan))
            .replace([np.inf, -np.inf], 0)
            .fillna(0)
        )
        out["Intraday_Return"] = (
            np.log(close / _open.replace(0, np.nan))
            .replace([np.inf, -np.inf], 0)
            .fillna(0)
        )
    else:
        out["Gap_Return"] = 0.0
        out["Intraday_Return"] = 0.0

    # Ensure column order matches FEATURE_COLUMNS exactly
    out = out[FEATURE_COLUMNS]

    # Replace inf/-inf (from division by zero volume) with NaN so dropna handles them
    out = out.replace([np.inf, -np.inf], np.nan)

    # Drop NaN warmup rows (252 days for 52w features)
    out = out.dropna()

    return out


def make_targets(
    close: pd.Series,
    horizon: int = 1,
    mode: str = "log_return",
    threshold_bps: int = 0,
) -> pd.Series:
    """Create target variable from close prices. LEGACY same-close label, not point-in-time:
    it assumes a fill at the signal bar's own close, on prices adjusted with today's knowledge.
    The executable label (next session close to exit close) is ``ml.pit_dataset.labels``.

    Shifts forward by `horizon` days. Last `horizon` rows become NaN.
    Modes:
        log_return: log(close[t+h] / close[t])
        binary_direction: 1 if positive return, 0 if negative
        thresholded_direction: +1 / -1 / 0 based on threshold_bps
    """
    future_close = close.shift(-horizon)
    log_ret = np.log(future_close / close)

    if mode == "log_return":
        return log_ret
    elif mode == "binary_direction":
        return (log_ret > 0).astype(float)
    elif mode == "thresholded_direction":
        threshold = float(threshold_bps) / 10_000
        result = pd.Series(0.0, index=log_ret.index)
        result[log_ret > threshold] = 1.0
        result[log_ret < -threshold] = -1.0
        return result
    else:
        raise ValueError(f"Unknown target mode: {mode}")


# ── Scaler factory ─────────────────────────────────────────────────────

def make_scaler(scaler_type: str = "standard") -> Any:
    """Create scaler instance from type string."""
    if scaler_type == "standard":
        return StandardScaler()
    elif scaler_type == "minmax":
        return MinMaxScaler()
    elif scaler_type == "robust":
        return RobustScaler()
    else:
        raise ValueError(f"Unknown scaler type: {scaler_type}. Use standard/minmax/robust.")


# ── PyTorch Dataset ────────────────────────────────────────────────────

class StockDataset(Dataset):
    """Sliding window dataset for time-series prediction.

    Each item: (X: [seq_len, n_features], y: scalar)
    """

    def __init__(
        self,
        features: np.ndarray,
        targets: np.ndarray,
        seq_len: int = DEFAULT_SEQ_LEN,
    ):
        assert len(features) == len(targets)
        self.features = features.astype(np.float32)
        self.targets = targets.astype(np.float32)
        self.seq_len = seq_len

    def __len__(self) -> int:
        return max(0, len(self.features) - self.seq_len)

    def __getitem__(self, idx: int) -> tuple[torch.Tensor, torch.Tensor]:
        x = self.features[idx: idx + self.seq_len]
        y = self.targets[idx + self.seq_len - 1]
        return torch.from_numpy(x), torch.tensor(y)


# ── Master dataset builder ─────────────────────────────────────────────

class PrecomputedFeatures:
    """Cached feature data for all symbols — computed once, reused across horizons."""

    def __init__(
        self,
        symbol_features: dict[str, pd.DataFrame],
        symbol_close: dict[str, pd.Series],
    ):
        self.symbol_features = symbol_features
        self.symbol_close = symbol_close

    @property
    def symbols(self) -> list[str]:
        return list(self.symbol_features.keys())


def precompute_features(
    symbols: list[str],
    data_period: str = "max",
    cache_dir: Path | str = DEFAULT_CACHE_DIR,
) -> PrecomputedFeatures:
    """Download and compute features for all symbols ONCE.

    This is the expensive step (downloads + rolling windows). Call once,
    then pass the result to build_datasets_from_cache() for each horizon.
    """
    from ml.data_validation import validate_ohlcv, validate_features

    cache_dir = Path(cache_dir)
    spy_df = download_symbol("SPY", period=data_period, cache_dir=cache_dir)
    if spy_df is None or spy_df.empty:
        logger.warning(
            "SPY download returned no data — Returns_vs_SPY, Beta_SPY_20d, Corr_SPY_20d "
            "will be fallback constants (0.0 / 1.0 / 0.0). "
            "Phase 2 SPY-relative features are INACTIVE."
        )
        spy_df = None
    else:
        logger.info(
            f"SPY loaded: {len(spy_df)} bars "
            f"({spy_df.index[0].date()} to {spy_df.index[-1].date()})"
        )
    all_data = download_bulk(symbols, period=data_period, cache_dir=cache_dir)

    symbol_features: dict[str, pd.DataFrame] = {}
    symbol_close: dict[str, pd.Series] = {}

    for sym in symbols:
        raw_df = all_data.get(sym)
        if raw_df is None or raw_df.empty:
            logger.warning(f"Skipping {sym}: no data")
            continue

        report = validate_ohlcv(raw_df, sym)
        if not report.is_valid:
            logger.warning(f"Skipping {sym}: {report.rejection_reason}")
            continue

        feat_df = compute_features(raw_df, spy_df)

        feat_report = validate_features(feat_df, sym)
        if not feat_report.is_valid:
            logger.warning(f"Skipping {sym} features: {feat_report.rejection_reason}")
            continue

        symbol_features[sym] = feat_df
        symbol_close[sym] = raw_df["Close"].reindex(feat_df.index)

    logger.info(f"Precomputed features for {len(symbol_features)}/{len(symbols)} symbols")
    return PrecomputedFeatures(symbol_features, symbol_close)


def build_datasets_from_cache(
    cached: PrecomputedFeatures,
    horizon: int = 1,
    target_mode: str = "log_return",
    scaler_type: str = "standard",
    seq_len: int = DEFAULT_SEQ_LEN,
    val_days: int = 63,
    test_days: int = 63,
) -> tuple[StockDataset, StockDataset, StockDataset, Any]:
    """Build train/val/test datasets from pre-computed features (fast — targets only)."""
    all_features: list[np.ndarray] = []
    all_targets: list[np.ndarray] = []

    for sym in cached.symbols:
        feat_df = cached.symbol_features[sym]
        close = cached.symbol_close[sym]

        tgt = make_targets(close, horizon=horizon, mode=target_mode)
        valid_mask = tgt.notna()
        feat_arr = feat_df[valid_mask].values
        tgt_arr = tgt[valid_mask].values

        if len(feat_arr) < seq_len + val_days + test_days + 10:
            continue

        all_features.append(feat_arr)
        all_targets.append(tgt_arr)

    if not all_features:
        raise ValueError(
            f"No valid data for h={horizon}. "
            f"{len(cached.symbols)} symbols had features but none had enough rows "
            f"(need >= {seq_len + val_days + test_days + 10}). "
            f"Check yfinance connectivity and data_period setting."
        )

    # Temporal split per symbol
    train_feats, train_tgts = [], []
    val_feats, val_tgts = [], []
    test_feats, test_tgts = [], []

    for feat_arr, tgt_arr in zip(all_features, all_targets):
        n = len(feat_arr)
        test_start = n - test_days
        val_start = test_start - val_days

        if val_start < seq_len:
            train_feats.append(feat_arr)
            train_tgts.append(tgt_arr)
            continue

        train_feats.append(feat_arr[:val_start])
        train_tgts.append(tgt_arr[:val_start])
        val_feats.append(feat_arr[val_start:test_start])
        val_tgts.append(tgt_arr[val_start:test_start])
        test_feats.append(feat_arr[test_start:])
        test_tgts.append(tgt_arr[test_start:])

    train_f = np.concatenate(train_feats, axis=0)
    train_t = np.concatenate(train_tgts, axis=0)

    if not val_feats:
        raise ValueError(
            f"No symbols had sufficient data for val/test splits at h={horizon} "
            f"(need val_start >= seq_len={seq_len}). Reduce val_days/test_days or use more data."
        )

    val_f = np.concatenate(val_feats, axis=0)
    val_t = np.concatenate(val_tgts, axis=0)
    test_f = np.concatenate(test_feats, axis=0) if test_feats else np.empty((0, val_f.shape[1]))
    test_t = np.concatenate(test_tgts, axis=0) if test_tgts else np.array([])

    scaler = make_scaler(scaler_type)
    train_f = scaler.fit_transform(train_f)
    val_f = scaler.transform(val_f)
    if len(test_f) > 0:
        test_f = scaler.transform(test_f)

    logger.info(f"[h={horizon}] Dataset sizes — train: {len(train_f)}, val: {len(val_f)}, test: {len(test_f)}")

    return (
        StockDataset(train_f, train_t, seq_len),
        StockDataset(val_f, val_t, seq_len),
        StockDataset(test_f, test_t, seq_len),
        scaler,
    )


def build_datasets(
    symbols: list[str],
    horizon: int = 1,
    target_mode: str = "log_return",
    scaler_type: str = "standard",
    seq_len: int = DEFAULT_SEQ_LEN,
    val_days: int = 63,
    test_days: int = 63,
    data_period: str = "max",
    cache_dir: Path | str = DEFAULT_CACHE_DIR,
) -> tuple[StockDataset, StockDataset, StockDataset, Any]:
    """Legacy interface — downloads, computes features, and builds datasets in one call.

    For multi-horizon training, use precompute_features() + build_datasets_from_cache()
    instead to avoid recomputing features for each horizon.
    """
    cached = precompute_features(symbols, data_period=data_period, cache_dir=cache_dir)
    return build_datasets_from_cache(
        cached, horizon=horizon, target_mode=target_mode,
        scaler_type=scaler_type, seq_len=seq_len,
        val_days=val_days, test_days=test_days,
    )


def build_datasets_with_metadata(
    cached: PrecomputedFeatures,
    horizon: int = 1,
    target_mode: str = "log_return",
    scaler_type: str = "standard",
    seq_len: int = DEFAULT_SEQ_LEN,
    val_days: int = 63,
    test_days: int = 63,
    threshold_bps: int = 0,
    drop_neutral: bool = True,
    validation_mode: str = "days",
    train_ratio: float = 0.70,
    val_ratio: float = 0.15,
    test_ratio: float = 0.15,
) -> tuple[StockDataset, StockDataset, StockDataset, Any, dict]:
    """Build train/val/test datasets and return split metadata (Phase 1).

    Extends build_datasets_from_cache() with:
    - Date-range logging per split
    - Neutral-zone filtering for training (threshold_bps > 0 and drop_neutral=True)
    - Raw log-return arrays for val/test (needed for ranking metric computation)
    - Split summary dict

    Returns:
        (train_ds, val_ds, test_ds, scaler, metadata)
        metadata keys:
            split_summary:       dict with rows/date-ranges/symbol counts
            val_raw_targets:     np.ndarray of raw log-returns for val
            test_raw_targets:    np.ndarray of raw log-returns for test
            positive_count:      training samples with return > threshold
            negative_count:      training samples with return < -threshold
            neutral_count:       training samples dropped (|return| < threshold)
    """
    all_symbols: list[str] = []
    all_features: list[np.ndarray] = []
    all_targets: list[np.ndarray] = []   # log_return targets (used for training + val/test eval)
    all_dates: list[np.ndarray] = []     # date per row (for split summary)

    for sym in cached.symbols:
        feat_df = cached.symbol_features[sym]
        close = cached.symbol_close[sym]

        tgt = make_targets(close, horizon=horizon, mode="log_return")
        valid_mask = tgt.notna()
        feat_arr = feat_df[valid_mask].values
        tgt_arr = tgt[valid_mask].values
        date_arr = feat_df.index[valid_mask].to_numpy()

        min_rows = seq_len + val_days + test_days + 10
        if len(feat_arr) < min_rows:
            continue

        all_symbols.append(sym)
        all_features.append(feat_arr)
        all_targets.append(tgt_arr)
        all_dates.append(date_arr)

    if not all_features:
        raise ValueError(
            f"No valid data for h={horizon}. "
            f"{len(cached.symbols)} symbols had features but none had enough rows "
            f"(need >= {seq_len + val_days + test_days + 10})."
        )

    # Temporal split per symbol
    train_feats, train_tgts = [], []
    val_feats, val_tgts = [], []
    test_feats, test_tgts = [], []
    val_date_arrays, test_date_arrays = [], []
    train_date_arrays: list[np.ndarray] = []

    # Per-split symbol tracking for governance reporting
    train_symbols: set[str] = set()
    val_symbols: set[str] = set()
    test_symbols: set[str] = set()
    per_symbol_splits: list[dict] = []   # per-symbol date boundaries for non-overlap audit

    for sym, feat_arr, tgt_arr, date_arr in zip(all_symbols, all_features, all_targets, all_dates):
        n = len(feat_arr)

        if validation_mode == "ratio":
            val_size = max(1, int(n * val_ratio))
            test_size = max(1, int(n * test_ratio))
        else:
            val_size = val_days
            test_size = test_days

        test_start = n - test_size
        val_start = test_start - val_size

        if val_start < seq_len:
            train_feats.append(feat_arr)
            train_tgts.append(tgt_arr)
            train_date_arrays.append(date_arr)
            train_symbols.add(sym)
            per_symbol_splits.append({
                "symbol": sym,
                "train_start": str(date_arr[0])[:10],
                "train_end": str(date_arr[-1])[:10],
                "val_start": None,
                "val_end": None,
                "test_start": None,
                "test_end": None,
                "note": "train_only: insufficient rows for val/test split",
            })
            continue

        train_feats.append(feat_arr[:val_start])
        train_tgts.append(tgt_arr[:val_start])
        train_date_arrays.append(date_arr[:val_start])
        val_feats.append(feat_arr[val_start:test_start])
        val_tgts.append(tgt_arr[val_start:test_start])
        val_date_arrays.append(date_arr[val_start:test_start])
        test_feats.append(feat_arr[test_start:])
        test_tgts.append(tgt_arr[test_start:])
        test_date_arrays.append(date_arr[test_start:])
        train_symbols.add(sym)
        val_symbols.add(sym)
        test_symbols.add(sym)
        per_symbol_splits.append({
            "symbol": sym,
            "train_start": str(date_arr[0])[:10],
            "train_end": str(date_arr[val_start - 1])[:10],
            "val_start": str(date_arr[val_start])[:10],
            "val_end": str(date_arr[test_start - 1])[:10],
            "test_start": str(date_arr[test_start])[:10],
            "test_end": str(date_arr[-1])[:10],
            "note": None,
        })

    train_f = np.concatenate(train_feats, axis=0)
    train_t = np.concatenate(train_tgts, axis=0)
    train_dates_all = np.concatenate(train_date_arrays, axis=0) if train_date_arrays else np.array([])

    if not val_feats:
        raise ValueError(
            f"No symbols had sufficient data for val/test splits at h={horizon}. "
            f"All {len(all_features)} symbols were too short to produce val_start >= seq_len={seq_len}. "
            f"Reduce val_days/test_days or use more historical data."
        )

    val_f = np.concatenate(val_feats, axis=0)
    val_t = np.concatenate(val_tgts, axis=0)
    test_f = np.concatenate(test_feats, axis=0) if test_feats else np.empty((0, val_f.shape[1]))
    test_t = np.concatenate(test_tgts, axis=0) if test_tgts else np.array([])
    val_dates_raw = np.concatenate(val_date_arrays, axis=0)
    test_dates_raw = np.concatenate(test_date_arrays, axis=0) if test_date_arrays else np.array([])

    # Adjust date arrays to align with StockDataset sliding-window output.
    # StockDataset sample i: features[i:i+seq_len], target = targets[i+seq_len-1].
    # Prediction date = dates[i + seq_len - 1], for i = 0 .. len(ds)-1.
    # Slice: dates[seq_len-1 : -1]  (length = len(dates) - seq_len = len(StockDataset))
    def _window_dates(d: np.ndarray) -> np.ndarray:
        if len(d) <= seq_len:
            return np.array([])
        return d[seq_len - 1: -1]

    val_dates_all = _window_dates(val_dates_raw)
    test_dates_all = _window_dates(test_dates_raw)

    # Neutral-zone filtering — training only
    threshold = float(threshold_bps) / 10_000
    positive_count = int((train_t > threshold).sum()) if threshold > 0 else int((train_t > 0).sum())
    negative_count = int((train_t < -threshold).sum()) if threshold > 0 else int((train_t < 0).sum())
    neutral_count = 0

    if threshold > 0 and drop_neutral:
        neutral_mask = np.abs(train_t) < threshold
        neutral_count = int(neutral_mask.sum())
        keep = ~neutral_mask
        train_f = train_f[keep]
        train_t = train_t[keep]
        if len(train_dates_all) == len(keep):
            train_dates_all = train_dates_all[keep]
        logger.info(
            f"[h={horizon}] Neutral-zone filter (±{threshold_bps}bps): "
            f"+{positive_count} / -{negative_count} / neutral={neutral_count} dropped"
        )

    # Scale features (fit on training only)
    scaler = make_scaler(scaler_type)
    train_f = scaler.fit_transform(train_f)
    val_f = scaler.transform(val_f)
    test_f = scaler.transform(test_f)

    def _date_range(arr: np.ndarray) -> tuple[str | None, str | None]:
        if len(arr) == 0:
            return None, None
        return str(np.min(arr))[:10], str(np.max(arr))[:10]

    train_start, train_end = _date_range(train_dates_all)
    val_start_date, val_end_date = _date_range(val_dates_all)
    test_start_date, test_end_date = _date_range(test_dates_all)

    split_summary = {
        "horizon": horizon,
        "sequence_length": seq_len,
        "validation_mode": validation_mode,
        "symbols_with_valid_features": len(all_features),
        "train": {
            "rows": len(train_f),
            "unique_symbols": len(train_symbols),
            "start_date": train_start,
            "end_date": train_end,
            "neutral_rows_dropped": neutral_count,
        },
        "val": {
            "rows": len(val_f),
            "unique_symbols": len(val_symbols),
            "start_date": val_start_date,
            "end_date": val_end_date,
            "neutral_rows_dropped": 0,
        },
        "test": {
            "rows": len(test_f),
            "unique_symbols": len(test_symbols),
            "start_date": test_start_date,
            "end_date": test_end_date,
            "neutral_rows_dropped": 0,
        },
        "threshold_bps": threshold_bps,
        "positive_train": positive_count,
        "negative_train": negative_count,
    }

    logger.info(
        f"[h={horizon}] Dataset — train: {len(train_f)} "
        f"({train_start} → {train_end}), "
        f"val: {len(val_f)} ({val_start_date} → {val_end_date}), "
        f"test: {len(test_f)} ({test_start_date} → {test_end_date})"
    )

    metadata = {
        "split_summary": split_summary,
        "val_raw_targets": val_t,
        "test_raw_targets": test_t,
        "val_dates": val_dates_all,
        "test_dates": test_dates_all,
        "positive_count": positive_count,
        "negative_count": negative_count,
        "neutral_count": neutral_count,
        "per_symbol_splits": per_symbol_splits,
    }

    return (
        StockDataset(train_f, train_t, seq_len),
        StockDataset(val_f, val_t, seq_len),
        StockDataset(test_f, test_t, seq_len),
        scaler,
        metadata,
    )
