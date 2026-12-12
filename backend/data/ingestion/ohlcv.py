"""OHLCV ingestion orchestrator.

Fetches daily bars from configured providers (Stooq → yfinance fallback),
runs quality checks, saves partitioned Parquet, and writes a JSON report.
"""
from __future__ import annotations

import json
import logging
import threading
from pathlib import Path
from typing import Callable, Dict, List, Optional, TypeVar

import pandas as pd

from data.config import FreeDataConfig
from data.providers.base import OHLCVProvider
from data.providers.outcome import FetchResult, FetchStatus, combine_results

log = logging.getLogger(__name__)

_OHLCV_COLS = ["symbol", "date", "open", "high", "low", "close", "volume", "source"]

# Quality-check thresholds
_Z_SCORE_VOL_THRESHOLD = 10.0
_SPLIT_JUMP_THRESHOLD = 0.40        # 40 % daily return signals a split
_STALE_DAYS = 30                    # last bar more than 30 calendar days ago
_MIN_BARS = 252                     # minimum bar count for sufficient history

_T = TypeVar("_T")


class _CallTimeout(Exception):
    pass


def _call_with_timeout(fn: Callable[[], _T], timeout: float, name: str) -> _T:
    """Run *fn* in a daemon thread and give up after *timeout* seconds.

    Unlike ``with ThreadPoolExecutor(...)``, whose exit calls
    ``shutdown(wait=True)`` and so blocks until a hung call returns, the
    worker here is abandoned on timeout: the caller returns immediately and
    the daemon thread cannot block interpreter exit. Providers also apply
    their own per-request HTTP timeouts so an abandoned thread ends soon.
    """
    result: dict = {}

    def _target() -> None:
        try:
            result["value"] = fn()
        except BaseException as e:  # noqa: BLE001 - re-raised in caller
            result["error"] = e

    t = threading.Thread(target=_target, name=name, daemon=True)
    t.start()
    t.join(timeout)
    if t.is_alive():
        raise _CallTimeout(f"{name} exceeded {timeout:.0f}s")
    if "error" in result:
        raise result["error"]
    return result["value"]


class OHLCVIngestion:
    """Fetch, validate, and persist OHLCV data for a list of symbols."""

    def __init__(self, config: FreeDataConfig) -> None:
        self.config = config
        self.providers = self._build_providers()
        self.last_fetch_outcomes: Dict[str, FetchResult] = {}

    # ------------------------------------------------------------------
    # Provider construction
    # ------------------------------------------------------------------

    def _build_providers(self) -> list:
        from data.providers.ohlcv.stooq import StooqProvider
        from data.providers.ohlcv.yfinance_provider import YFinanceProvider

        providers: list = []
        if self.config.use_stooq:
            providers.append(StooqProvider(
                raw_dir=self.config.raw_ohlcv_stooq,
                timeout=getattr(self.config, "ohlcv_stooq_timeout", 5.0),
            ))
        if self.config.use_yfinance:
            providers.append(YFinanceProvider(
                raw_dir=self.config.raw_ohlcv_yfinance,
                timeout=getattr(self.config, "ohlcv_yfinance_timeout", 60.0),
            ))
        return providers

    # ------------------------------------------------------------------
    # Fetch
    # ------------------------------------------------------------------

    @staticmethod
    def _provider_result(provider, symbol: str, start_date: str, end_date: str) -> FetchResult:
        """One provider, one explicit outcome. Never raises."""
        name = str(getattr(provider, "name", type(provider).__name__))
        basis = getattr(provider, "price_basis", "unknown")
        basis = basis if isinstance(basis, str) else "unknown"
        try:
            if isinstance(provider, OHLCVProvider):
                return provider.fetch_daily_bars_result(symbol, start_date, end_date)
            # Duck-typed provider with only fetch_daily_bars: it cannot say why
            # a frame is empty, so empty is unresolved, not "does not exist".
            df = provider.fetch_daily_bars(symbol, start_date, end_date)
        except Exception as e:
            return FetchResult(FetchStatus.ERROR, name, symbol, price_basis=basis,
                               detail=f"{type(e).__name__}: {e}")
        if df is None or df.empty:
            return FetchResult(FetchStatus.EMPTY_200, name, symbol, price_basis=basis,
                               detail="provider returned no rows and did not report why")
        return FetchResult(FetchStatus.DATA, name, symbol, bars=df, price_basis=basis)

    def fetch_symbol_result(self, symbol: str, start_date: str, end_date: str) -> FetchResult:
        """Try providers in order; return the first with data, else why there is none.

        The outcome is explicit (data / empty_200 / not_found / rate_limited /
        error). A symbol is ``not_found`` only when every provider said so;
        an empty answer, a throttle, an error or a timeout leaves it
        unresolved and retryable. It is never treated as non-existent.

        Enforces ``config.ohlcv_symbol_timeout`` total seconds per symbol so
        a single hung provider (e.g. pandas_datareader, slow DNS) can't stall
        the entire batch.
        """
        timeout = getattr(self.config, "ohlcv_symbol_timeout", 90.0)

        def _try_providers() -> FetchResult:
            attempts: list[FetchResult] = []
            for provider in self.providers:
                res = self._provider_result(provider, symbol, start_date, end_date)
                attempts.append(res)
                if res.has_data:
                    log.info("ohlcv %s: fetched %d bars via %s", symbol, len(res.bars), res.provider)
                    break
                log.warning("ohlcv %s: provider %s — %s (%s)", symbol, res.provider, res.status.value, res.detail)
            final = combine_results(symbol, attempts)
            if not final.has_data:
                log.error("ohlcv %s: no bars from any provider — %s", symbol, final.status.value)
            return final

        # The provider chain runs in a daemon thread that is abandoned on
        # timeout, so a hung provider cannot block the batch.
        try:
            return _call_with_timeout(_try_providers, timeout, f"ohlcv-{symbol}")
        except _CallTimeout:
            log.error("ohlcv %s: symbol timeout (%.0fs) exceeded — skipping", symbol, timeout)
            return FetchResult(FetchStatus.ERROR, "timeout", symbol,
                               detail=f"symbol timeout ({timeout:.0f}s) exceeded")
        except Exception as e:
            log.error("ohlcv %s: unexpected error — %s", symbol, e)
            return FetchResult(FetchStatus.ERROR, "ingestion", symbol, detail=f"{type(e).__name__}: {e}")

    def fetch_symbol(self, symbol: str, start_date: str, end_date: str) -> pd.DataFrame:
        """Bars for one symbol, or an empty frame.

        An empty frame says nothing about whether the symbol exists; use
        ``fetch_symbol_result`` for the reason.
        """
        return self.fetch_symbol_result(symbol, start_date, end_date).bars

    def fetch_batch(
        self,
        symbols: List[str],
        start_date: str,
        end_date: str,
    ) -> pd.DataFrame:
        """Fetch all symbols, log failures, concatenate into single DataFrame.

        The outcome of every requested symbol, including those with no bars,
        is kept in ``self.last_fetch_outcomes``.
        """
        frames: list[pd.DataFrame] = []
        outcomes: Dict[str, FetchResult] = {}
        for sym in symbols:
            res = self.fetch_symbol_result(sym, start_date, end_date)
            outcomes[sym] = res
            if not res.has_data:
                log.warning("ohlcv batch: no data for %s (%s)", sym, res.status.value)
            else:
                frames.append(res.bars)
        self.last_fetch_outcomes = outcomes
        if not frames:
            return pd.DataFrame(columns=_OHLCV_COLS)
        return pd.concat(frames, ignore_index=True)

    @staticmethod
    def summarise_outcomes(outcomes: Dict[str, FetchResult]) -> dict:
        """Report section: every requested symbol accounted for, by outcome."""
        counts = {s.value: 0 for s in FetchStatus}
        for res in outcomes.values():
            counts[res.status.value] += 1
        return {
            "fetch_outcomes": {sym: res.summary() for sym, res in outcomes.items()},
            "fetch_outcome_counts": counts,
            # Empty-200, throttled and failed fetches: no information, retry later.
            "unresolved_symbols": sorted(s for s, r in outcomes.items() if r.unresolved),
            # Every provider explicitly reported the symbol unknown. Still only
            # a statement about these vendors, not about the security.
            "not_found_symbols": sorted(s for s, r in outcomes.items() if r.confirmed_absent_at_vendor),
        }

    # ------------------------------------------------------------------
    # Quality checks
    # ------------------------------------------------------------------

    def run_quality_checks(self, df: pd.DataFrame) -> dict:
        """Run all quality checks; return a report dict."""
        report: dict = {
            "total_rows": len(df),
            "symbols_checked": int(df["symbol"].nunique()) if "symbol" in df.columns else 0,
            "missing_dates": {},
            "duplicate_bars": [],
            "zero_negative_prices": [],
            "abnormal_volume": [],
            "split_like_jumps": [],
            "stale_symbols": [],
            "insufficient_history": [],
        }

        if df.empty:
            return report

        # --- duplicate (symbol, date) bars
        dup_mask = df.duplicated(subset=["symbol", "date"], keep=False)
        if dup_mask.any():
            dups = df[dup_mask][["symbol", "date"]].drop_duplicates()
            report["duplicate_bars"] = dups.to_dict(orient="records")
            log.warning("ohlcv quality: %d duplicate (symbol, date) pairs", len(report["duplicate_bars"]))

        # --- zero or negative prices
        price_cols = ["open", "high", "low", "close"]
        available_price_cols = [c for c in price_cols if c in df.columns]
        for col in available_price_cols:
            bad = df[df[col] <= 0][["symbol", "date", col]]
            if not bad.empty:
                report["zero_negative_prices"].extend(bad.to_dict(orient="records"))
        if report["zero_negative_prices"]:
            log.warning("ohlcv quality: %d zero/negative price rows", len(report["zero_negative_prices"]))

        # --- per-symbol checks
        now = pd.Timestamp.now()
        for sym, grp in df.groupby("symbol"):
            grp = grp.sort_values("date")

            # missing business-day dates
            if len(grp) >= 2:
                bday_range = pd.bdate_range(grp["date"].min(), grp["date"].max())
                present = set(grp["date"].dt.normalize())
                missing = [str(d.date()) for d in bday_range if d not in present]
                if missing:
                    report["missing_dates"][sym] = missing

            # abnormal volume (z-score > threshold)
            if "volume" in grp.columns and grp["volume"].std() > 0:
                vol_mean = grp["volume"].mean()
                vol_std = grp["volume"].std()
                z = (grp["volume"] - vol_mean) / vol_std
                bad_vol = grp[z.abs() > _Z_SCORE_VOL_THRESHOLD][["symbol", "date", "volume"]]
                if not bad_vol.empty:
                    report["abnormal_volume"].extend(bad_vol.to_dict(orient="records"))

            # split-like daily return jumps
            if "close" in grp.columns:
                ret = grp["close"].pct_change().abs()
                jump_rows = grp[ret > _SPLIT_JUMP_THRESHOLD][["symbol", "date", "close"]]
                if not jump_rows.empty:
                    report["split_like_jumps"].extend(jump_rows.to_dict(orient="records"))

            # stale symbols (last bar > 30 calendar days ago)
            last_bar = grp["date"].max()
            if (now - last_bar).days > _STALE_DAYS:
                report["stale_symbols"].append({
                    "symbol": sym,
                    "last_bar": str(last_bar.date()),
                    "days_stale": int((now - last_bar).days),
                })

            # insufficient history
            if len(grp) < _MIN_BARS:
                report["insufficient_history"].append({
                    "symbol": sym,
                    "bars": len(grp),
                    "minimum": _MIN_BARS,
                })

        log.info(
            "ohlcv quality: %d symbols, %d missing-date symbols, %d stale, %d insufficient",
            report["symbols_checked"],
            len(report["missing_dates"]),
            len(report["stale_symbols"]),
            len(report["insufficient_history"]),
        )
        return report

    # ------------------------------------------------------------------
    # Persistence
    # ------------------------------------------------------------------

    def save_parquet(self, df: pd.DataFrame) -> None:
        """Save DataFrame partitioned by symbol and year to processed_parquet dir."""
        if df.empty:
            log.warning("ohlcv save_parquet: empty DataFrame, nothing to save")
            return

        base = Path(self.config.processed_parquet)
        for (sym, yr), grp in df.assign(year=df["date"].dt.year).groupby(["symbol", "year"]):
            out_dir = base / f"symbol={sym}" / f"year={yr}"
            out_dir.mkdir(parents=True, exist_ok=True)
            out_path = out_dir / "data.parquet"
            grp.drop(columns=["year"]).to_parquet(out_path, index=False)
            log.debug("ohlcv: saved %s/%d → %s (%d rows)", sym, yr, out_path, len(grp))

    # ------------------------------------------------------------------
    # Full pipeline
    # ------------------------------------------------------------------

    def run(
        self,
        symbols: List[str],
        start_date: str,
        end_date: str,
    ) -> dict:
        """Full pipeline: fetch → quality_check → save_parquet → return summary."""
        log.info("ohlcv run: fetching %d symbols [%s → %s]", len(symbols), start_date, end_date)
        df = self.fetch_batch(symbols, start_date, end_date)

        report = self.run_quality_checks(df)
        report["fetched_symbols"] = int(df["symbol"].nunique()) if not df.empty else 0
        report["total_rows"] = len(df)
        report.update(self.summarise_outcomes(self.last_fetch_outcomes))

        self.save_parquet(df)

        # Write quality report JSON
        report_dir = Path(self.config.processed_parquet)
        report_dir.mkdir(parents=True, exist_ok=True)
        report_path = report_dir / "ohlcv_data_quality_report.json"
        with open(report_path, "w") as f:
            json.dump(report, f, indent=2, default=str)
        log.info("ohlcv run: quality report written to %s", report_path)

        return report
