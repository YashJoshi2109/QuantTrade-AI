"""Statistical forecast API — GET /api/v1/forecast/{ticker}.

Serves app.services.forecasting.engine: SARIMAX with exogenous regressors known
at forecast time, baselines (random walk, drift, ARIMA, ETS, ensemble) and
GJR-GARCH bands, each horizon judged against the random walk in a walk-forward
test.

Cost control (2-vCPU host, 768M container, one uvicorn worker):
- Fits run in worker threads (``asyncio.to_thread``), at most two at once.
- The walk-forward evaluation (~7s locally) is cached for a week per ticker;
  the daily forecast reuses it and only refits the final models (<1s).
- The evaluation has its own time budget (FORECAST_EVAL_BUDGET_S). When it
  runs out, the result covers fewer tests, says so, and is cached for a day.
- Forecasts are cached until the next market close (expiry staggered per
  ticker); a longer-lived "last good" copy is served stale while a background
  fit refreshes it. Concurrent requests for one ticker share one fit job.
- A request waits at most INTERACTIVE_WAIT_S for a fit and then gets HTTP 202
  {"status": "pending"}; the fit goes on in the background and fills the cache.
  A fit has its own time budget (checked cooperatively), so a timed-out fit
  releases its slot and does not linger as an orphan thread.
- Daily updates do not re-estimate: the SARIMAX/ARIMA Kalman state is
  persisted in Redis (params + last state, a few KB) and only new bars are
  filtered. Parameters are re-estimated every 30 bars, when the order is
  re-selected, or when the one-step-error drift check fails.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import threading
import time
import zlib
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

import pandas as pd
from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse

from app.services.forecasting.engine import HISTORY_DAYS, MIN_HISTORY, forecast
from app.services.forecasting.evaluation import EVAL_VERSION
from app.services.forecasting.models import STATE_VERSION
from app.services.forecasting.summary import summarize_forecast
from app.services.model_status import EXPERIMENTAL_LABEL, annotate_forecast
from app.services import provider_meter
from app.services.redis_cache_service import cache_service

logger = logging.getLogger(__name__)
router = APIRouter()

_TICKER_RE = re.compile(r"^[A-Z0-9][A-Z0-9.\-]{0,9}$")
_CACHE_VERSION = "v3"  # v3: SARIMAX + per-horizon walk-forward eval, 60-day horizon
_EVAL_TTL_S = 7 * 86400
_EVAL_PARTIAL_TTL_S = 86400
_STATE_TTL_S = 45 * 86400
# Fits are CPU-bound and hold the GIL; on the 2-vCPU host more than two at once
# just slows every other request.
_FIT_SLOTS = threading.BoundedSemaphore(2)
_FIT_SLOT_COUNT = 2

# How long an interactive request waits for a fit before it gets "pending".
INTERACTIVE_WAIT_S = 10.0
# Whole-fit budgets (slot wait + downloads + evaluation + final fit), enforced
# cooperatively inside the worker thread. Warm fits run at low priority and may
# take longer than ones a user is waiting for.
FIT_BUDGET_INTERACTIVE_S = 150.0
FIT_BUDGET_WARM_S = 300.0
_FINAL_FIT_RESERVE_S = 20.0   # time kept after the evaluation for the final fit
_LAST_GOOD_TTL_S = 4 * 86400  # yesterday's forecast stays servable over a long weekend
_EXPIRY_STAGGER_S = 1500      # fresh entries expire spread over 25 min, not all at once
_PENDING_RETRY_S = 15
_MAX_ACTIVE_JOBS = 12         # queued + running fit jobs; beyond this requests get 503
_WARM_BACKOFF_S = (60, 180, 600, 1800)
_PERMANENT_RETRY_S = 6 * 3600  # short history / delisted: not worth retrying soon

# Sector ETF used as an exogenous regressor. Unmapped tickers simply go without.
SECTOR_ETF = {
    **dict.fromkeys(("AAPL", "MSFT", "NVDA", "AVGO", "AMD", "ORCL", "CRM", "INTC", "PLTR", "ADBE",
                     "CSCO", "QCOM", "TXN", "MU", "IBM", "NOW", "AMAT"), "XLK"),
    **dict.fromkeys(("GOOGL", "GOOG", "META", "NFLX", "DIS", "T", "VZ", "CMCSA"), "XLC"),
    **dict.fromkeys(("AMZN", "TSLA", "HD", "MCD", "NKE", "SBUX", "LOW", "BKNG"), "XLY"),
    **dict.fromkeys(("JPM", "V", "MA", "BRK.B", "BAC", "WFC", "GS", "MS", "C", "COIN", "SOFI",
                     "AXP", "SCHW", "BLK"), "XLF"),
    **dict.fromkeys(("LLY", "UNH", "JNJ", "PFE", "MRK", "ABBV", "TMO", "ABT"), "XLV"),
    **dict.fromkeys(("XOM", "CVX", "COP", "SLB", "EOG", "OXY"), "XLE"),
    **dict.fromkeys(("COST", "WMT", "PG", "KO", "PEP", "PM"), "XLP"),
    **dict.fromkeys(("BA", "CAT", "GE", "HON", "UPS", "RTX", "LMT", "DE"), "XLI"),
}
# Funds have no earnings and are their own market proxy.
_FUNDS = {"SPY", "QQQ", "IWM", "DIA", "VTI", "VOO", "XLK", "XLC", "XLY", "XLF", "XLV", "XLE",
          "XLP", "XLI", "XLU", "XLB", "XLRE", "GLD", "TLT"}


def eval_budget_s() -> float:
    try:
        return max(5.0, float(os.environ.get("FORECAST_EVAL_BUDGET_S", "45")))
    except ValueError:
        return 45.0


def _seconds_to_next_close(now: datetime | None = None) -> int:
    """TTL until ~30 min after the next 16:00 ET close (ET approximated as UTC-5)."""
    now = now or datetime.now(timezone.utc)
    et = now - timedelta(hours=5)
    nxt = et.replace(hour=16, minute=30, second=0, microsecond=0)
    if et >= nxt:
        nxt += timedelta(days=1)
    while nxt.weekday() >= 5:
        nxt += timedelta(days=1)
    return max(600, int((nxt - et).total_seconds()))


def _download(symbols: list[str]) -> dict[str, pd.Series]:
    """~5 years of split/dividend-adjusted daily closes from Yahoo (free).
    Raw DB bars would turn a split into a fake -90% day."""
    import yfinance as yf

    out: dict[str, pd.Series] = {}
    for s in symbols:
        df = yf.download(s.replace(".", "-"), period="5y", interval="1d", auto_adjust=True,
                         progress=False, threads=False)
        if df is None or df.empty:
            continue
        close = df["Close"]
        if isinstance(close, pd.DataFrame):  # multi-index columns in newer yfinance
            close = close.iloc[:, 0]
        out[s] = close.dropna()
    return out


def _load_closes(ticker: str) -> pd.Series:
    return _download([ticker]).get(ticker, pd.Series(dtype=float))


# Shared market series (SPY, VIX, 10y yield, sector ETFs), cached in-process
# until the next close: a handful of 1,260-row float series.
_series_cache: dict[str, tuple[float, pd.Series]] = {}
_series_lock = threading.Lock()


def _market_series(symbol: str) -> Optional[pd.Series]:
    now = time.time()
    with _series_lock:
        hit = _series_cache.get(symbol)
        if hit and hit[0] > now:
            return hit[1]
    s = _download([symbol]).get(symbol)
    if s is not None and len(s):
        with _series_lock:
            _series_cache[symbol] = (now + _seconds_to_next_close(), s)
    return s


def _load_exog(ticker: str) -> Optional[pd.DataFrame]:
    """Raw exogenous inputs (closes/levels). Missing sources are dropped, not fatal."""
    wanted = {"vix": "^VIX", "tnx": "^TNX"}
    if ticker != "SPY":
        wanted["mkt"] = "SPY"
    etf = SECTOR_ETF.get(ticker)
    if etf and etf != ticker:
        wanted["sector"] = etf
    cols = {}
    for name, sym in wanted.items():
        try:
            s = _market_series(sym)
            if s is not None and len(s) > 100:
                cols[name] = s
        except Exception as e:  # provider hiccup: forecast without that regressor
            logger.warning("exog %s unavailable: %s", sym, e)
    return pd.DataFrame(cols) if cols else None


def _load_earnings(ticker: str) -> Optional[list]:
    """Past and scheduled earnings timestamps; None when unavailable (funds, errors)."""
    if ticker in _FUNDS:
        return None
    try:
        import yfinance as yf

        df = yf.Ticker(ticker.replace(".", "-")).get_earnings_dates(limit=28)
        if df is None or df.empty:
            return None
        return list(df.index)
    except Exception as e:
        logger.info("earnings dates unavailable for %s: %s", ticker, e)
        return None


class FitTimeout(Exception):
    """A fit ran out of its time budget (cooperative check)."""


class ForecastPending(Exception):
    """The fit for this ticker is still running; it will fill the cache when done."""

    def __init__(self, ticker: str):
        super().__init__(f"forecast for {ticker} is being computed")
        self.ticker = ticker


class ForecastBusy(Exception):
    """Too many fit jobs queued to accept another."""


def _check_deadline(deadline: Optional[float], what: str) -> None:
    if deadline is not None and time.monotonic() > deadline:
        raise FitTimeout(f"fit budget exhausted {what}")


def _compute(ticker: str, evaluation: Optional[dict], state: Optional[dict] = None,
             deadline: Optional[float] = None, sink: Any = None) -> dict:
    """Run one fit in the calling (worker) thread, holding a fit slot. Waiting for a
    slot is bounded by ``deadline``: a fit nobody is waiting for any more gives up
    instead of queueing forever as an orphan thread."""
    while not _FIT_SLOTS.acquire(timeout=0.5):
        _check_deadline(deadline, "while waiting for a fit slot")
    try:
        return _compute_unlimited(ticker, evaluation, state, deadline=deadline, sink=sink)
    finally:
        _FIT_SLOTS.release()


def forecast_history_problem(ticker: str, closes: pd.Series) -> Optional[str]:
    """Why a series must not be forecast, or None when it is usable.

    PARA (2026-11-27) was forecast from a series that jumped $0.03 -> $3.04
    overnight (unadjusted reverse split on a reassigned ticker): 479.8%
    annualised vol and a 3-month range of $0.03-$253. Refuse instead.
    """
    from app.services.bar_hygiene import SPLIT_JUMP_RATIO, split_breaks
    from app.services.ticker_lifecycle import REUSED, retirement

    r = retirement(ticker)
    if r is not None and r.inactive:
        succ = f" Its successor trades as {r.successor}." if r.successor else ""
        return f"{ticker} no longer trades ({r.note}).{succ} No forecast is produced."
    if r is not None and r.kind == REUSED:
        return (f"{ticker} was reassigned to {r.current_name or 'a different company'}, so its price history "
                "mixes two issuers. No forecast is produced until it has enough clean history of its own.")
    window = closes.iloc[-HISTORY_DAYS:]
    breaks = split_breaks(list(window.astype(float)))
    if breaks:
        i = breaks[-1]
        when = str(window.index[i])[:10]
        ratio = float(window.iloc[i]) / float(window.iloc[i - 1])
        move = f"{ratio:.1f}x" if ratio >= 1 else f"1/{1 / ratio:.1f}x"
        return (f"{ticker}'s daily closes jump {move} on {when} (more than {SPLIT_JUMP_RATIO:g}x in one session): "
                "most likely an unadjusted split or ticker change. A forecast fitted across that jump would be "
                "meaningless, so none is produced.")
    return None


def _compute_unlimited(ticker: str, evaluation: Optional[dict], state: Optional[dict] = None,
                       deadline: Optional[float] = None, sink: Any = None) -> dict:
    closes = _load_closes(ticker)
    closes = closes[pd.to_numeric(closes, errors="coerce") > 0]
    problem = forecast_history_problem(ticker, closes)
    if problem:
        raise ValueError(problem)
    if len(closes) < MIN_HISTORY:
        raise ValueError(
            f"{ticker} has {len(closes)} daily closes; forecasting needs at least {MIN_HISTORY} "
            "(about 20 months of trading) to test the models first. Recent IPOs and illiquid "
            "listings are not forecast."
        )
    _check_deadline(deadline, "after downloading prices")
    raw = _load_exog(ticker)
    earnings = _load_earnings(ticker)
    _check_deadline(deadline, "after downloading market data")
    if evaluation is not None and evaluation.get("version") != EVAL_VERSION:
        evaluation = None
    eval_deadline = time.monotonic() + eval_budget_s()
    if deadline is not None:
        # the evaluation stops early (and says so) so the final fit still fits the budget
        eval_deadline = min(eval_deadline, deadline - _FINAL_FIT_RESERVE_S)
        if evaluation is None and eval_deadline <= time.monotonic() + 2.0:
            raise FitTimeout("fit budget exhausted before the evaluation could start")
    out = forecast(closes.iloc[-HISTORY_DAYS:], raw=raw, earnings_stamps=earnings,
                   evaluation=evaluation, deadline=eval_deadline, state=state, on_evaluation=sink)
    out["ticker"] = ticker
    out["generated_at"] = datetime.now(timezone.utc).isoformat()
    out["exog_sources"] = sorted(raw.columns) if raw is not None else []
    out["earnings_dates"] = earnings is not None
    return annotate_forecast(out)


def _eval_key(t: str) -> str:
    return f"forecast:eval:v{EVAL_VERSION}:{t}"


def _state_key(t: str) -> str:
    """Serving state: fitted params + last Kalman state (a few KB, no model objects)."""
    return f"forecast:state:v{STATE_VERSION}:{t}"


def _forecast_key(t: str) -> str:
    return f"forecast:{_CACHE_VERSION}:{t}"


def _last_key(t: str) -> str:
    """Last good forecast, kept for days: served (marked stale) once the fresh entry expires."""
    return f"forecast:last:{_CACHE_VERSION}:{t}"


def _fresh_ttl(t: str, now: datetime | None = None) -> int:
    """Seconds to the next close plus a stable per-ticker offset, so the entries do not
    all expire (and all want refitting) at the same instant."""
    return _seconds_to_next_close(now) + zlib.crc32(t.encode()) % _EXPIRY_STAGGER_S


def _as_stale(last: dict, refreshing: bool) -> dict:
    out = dict(last)
    out["stale"] = True
    out["refreshing"] = refreshing
    out["stale_note"] = (f"Showing the forecast from {out.get('as_of') or 'the last close'}; "
                         "a new one is being computed." if refreshing else
                         f"Showing the forecast from {out.get('as_of') or 'the last close'}.")
    return out


# ── fit jobs ─────────────────────────────────────────────────────────────
# One job per ticker, running on the server loop as a background task that no
# request owns: a request that stops waiting never cancels it, so the work is
# not lost and its result (and a finished evaluation, even if the final fit
# fails) is cached. Interactive jobs run ahead of warm ones: the warm loop
# pauses while any interactive job is active.

@dataclass
class _Job:
    ticker: str
    priority: str                       # "interactive" | "warm"
    task: Optional[asyncio.Task] = None
    partial_eval: Optional[dict] = None
    started: float = field(default_factory=time.monotonic)


_jobs: dict[str, _Job] = {}
_slot_sems: dict[Any, asyncio.Semaphore] = {}
_last_failure: dict = {}                # {"ticker", "type", "message", "at"} of the newest failed fit
_warm_fail: dict[str, tuple[int, float, str]] = {}   # ticker -> (count, next_try_mono, type)
_fit_stats = {"timeouts": 0, "completed": 0, "failed": 0}


def _slot_sem() -> asyncio.Semaphore:
    """Async gate of the same size as the thread slots, so only that many worker threads
    are ever occupied by fits (the rest wait here, not in the default executor)."""
    loop = asyncio.get_running_loop()
    for lp in [lp for lp in _slot_sems if lp.is_closed()]:
        _slot_sems.pop(lp, None)
    sem = _slot_sems.get(loop)
    if sem is None:
        sem = _slot_sems[loop] = asyncio.Semaphore(_FIT_SLOT_COUNT)
    return sem


def _live_job(t: str) -> Optional[_Job]:
    job = _jobs.get(t)
    if job is None or job.task is None or job.task.done():
        return None
    try:
        if job.task.get_loop() is not asyncio.get_running_loop():
            return None
    except RuntimeError:
        return None
    return job


def active_jobs() -> list[_Job]:
    return [j for j in list(_jobs.values()) if j.task is not None and not j.task.done()]


def _interactive_active() -> bool:
    return any(j.priority == "interactive" for j in active_jobs())


def _ensure_job(t: str, priority: str) -> _Job:
    job = _live_job(t)
    if job is not None:
        if priority == "interactive":
            job.priority = "interactive"
        return job
    if len(active_jobs()) >= _MAX_ACTIVE_JOBS:
        raise ForecastBusy("too many forecasts are being computed")
    job = _Job(ticker=t, priority=priority)
    job.task = asyncio.get_running_loop().create_task(_run_job(job))

    def _done(task: asyncio.Task, job: _Job = job) -> None:
        if _jobs.get(job.ticker) is job:
            _jobs.pop(job.ticker, None)
        if not task.cancelled():
            task.exception()   # retrieved: waiters see it via result(); fire-and-forget jobs stay quiet
    job.task.add_done_callback(_done)
    _jobs[t] = job
    return job


def _note_failure(t: str, exc: BaseException) -> None:
    _last_failure.update(ticker=t, type=type(exc).__name__, message=str(exc)[:200], at=time.time())


async def _run_job(job: _Job) -> dict:
    t = job.ticker
    async with _slot_sem():
        deadline = time.monotonic() + (FIT_BUDGET_INTERACTIVE_S if job.priority == "interactive"
                                       else FIT_BUDGET_WARM_S)
        evaluation = await cache_service.get(_eval_key(t))
        state = await cache_service.get(_state_key(t))

        def sink(ev: dict) -> None:
            job.partial_eval = ev

        t0 = time.perf_counter()
        try:
            result = await asyncio.to_thread(_compute, t, evaluation, state, deadline, sink)
        except ValueError:
            # Short / missing history for this ticker: the service worked.
            provider_meter.meter.record("forecast_compute", True, (time.perf_counter() - t0) * 1000)
            raise
        except BaseException as e:
            if isinstance(e, asyncio.CancelledError):
                raise
            _fit_stats["timeouts" if isinstance(e, FitTimeout) else "failed"] += 1
            provider_meter.meter.record("forecast_compute", False, (time.perf_counter() - t0) * 1000,
                                        error=type(e).__name__)
            _note_failure(t, e)
            raise
        finally:
            # the slow part is kept even when the final fit then failed or timed out
            if job.partial_eval is not None and evaluation is None:
                ev = job.partial_eval
                await cache_service.set(_eval_key(t), ev,
                                        ttl=_EVAL_PARTIAL_TTL_S if ev.get("budget_hit") else _EVAL_TTL_S)
    provider_meter.meter.record("forecast_compute", True, (time.perf_counter() - t0) * 1000)
    _fit_stats["completed"] += 1
    result.pop("_evaluation", None)    # already cached by the sink path above
    new_state = result.pop("_state", None)
    if new_state is not None:
        await cache_service.set(_state_key(t), new_state, ttl=_STATE_TTL_S)
    await cache_service.set(_forecast_key(t), result, ttl=_fresh_ttl(t))
    await cache_service.set(_last_key(t), result, ttl=_LAST_GOOD_TTL_S)
    _warm_fail.pop(t, None)
    return result


async def _await_job(job: _Job, wait_s: Optional[float]) -> dict:
    done, _ = await asyncio.wait({job.task}, timeout=wait_s)
    if not done:
        raise ForecastPending(job.ticker)
    return job.task.result()


async def _get_or_compute(t: str, refresh: bool = False, *, wait_s: Optional[float] = None,
                          priority: str = "interactive") -> dict:
    """Forecast for a validated ticker: fresh cache, else last-good (marked stale) while a
    background fit refreshes it, else a fit job awaited for at most ``wait_s`` seconds
    (None: until it finishes). Raises ForecastPending when the wait runs out."""
    if not refresh:
        cached = await cache_service.get(_forecast_key(t))
        if cached:
            return cached
        if priority == "interactive":
            last = await cache_service.get(_last_key(t))
            if last:
                try:
                    _ensure_job(t, priority)
                    return _as_stale(last, refreshing=True)
                except ForecastBusy:
                    return _as_stale(last, refreshing=False)
    job = _ensure_job(t, priority)
    return await _await_job(job, wait_s)


def _pending_response(t: str) -> JSONResponse:
    return JSONResponse(status_code=202, headers={"Retry-After": str(_PENDING_RETRY_S)},
                        content={"status": "pending", "ticker": t, "retry_after_s": _PENDING_RETRY_S,
                                 "detail": "The forecast is being computed; try again shortly."})


@router.get("/forecast/{ticker}")
async def get_forecast(ticker: str, refresh: bool = False):
    """Price forecast ranges (50/80/95%) for 1, 5, 20 and 60 trading days, with
    walk-forward accuracy of every model versus the random walk.

    Never holds the caller longer than INTERACTIVE_WAIT_S: if the fit is not done by
    then the answer is HTTP 202 {"status": "pending"} and the fit carries on in the
    background. After the daily expiry the previous forecast is returned at once with
    ``stale: true`` and ``refreshing: true`` (its own ``as_of`` says how old it is)."""
    t = ticker.upper().strip()
    if not _TICKER_RE.match(t):
        raise HTTPException(status_code=400, detail="Invalid ticker")
    try:
        return await _get_or_compute(t, refresh, wait_s=INTERACTIVE_WAIT_S)
    except ForecastPending:
        if refresh:
            cached = await cache_service.get(_forecast_key(t)) or await cache_service.get(_last_key(t))
            if cached:
                return _as_stale(cached, refreshing=True)
        return _pending_response(t)
    except ForecastBusy:
        raise HTTPException(status_code=503, detail="Forecasts are busy; try again shortly",
                            headers={"Retry-After": str(_PENDING_RETRY_S)})
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    except (FitTimeout, asyncio.TimeoutError):
        raise HTTPException(status_code=504, detail="Forecast timed out; it will be retried in the background")
    except Exception:
        logger.exception("forecast failed for %s", t)
        raise HTTPException(status_code=503, detail="Forecast temporarily unavailable")


# ── Compact summaries for lists (watchlist, portfolio, screener) ─────────────
# Cache-only: a list page must never trigger one fit per row in the request.
# Misses are reported as "pending" and up to _SUMMARY_WARM_MAX of them are
# computed in the background (one at a time, behind the same fit slots), so a
# later poll finds them.

_SUMMARY_MAX_TICKERS = 50
_SUMMARY_WARM_MAX = 3
_bg_tasks: set = set()


async def _warm_quietly(tickers: list[str]) -> None:
    for t in tickers:
        try:
            await _get_or_compute(t, wait_s=None)
        except Exception as e:  # 422 (short history) etc. — the next poll stays pending/unavailable
            logger.info("background forecast for %s failed: %s: %s", t, type(e).__name__, e)


@router.get("/forecasts/summary")
async def get_forecast_summaries(tickers: str, warm: bool = True):
    """Compact forecast summaries for up to 50 tickers, from cache only.

    Each item is {ticker, status: ready|pending|invalid, summary}. ``summary``
    follows app.services.forecasting.summary (ranges always; midpoint and
    P(up) only where the horizon beat ARIMA(0,1,0) in walk-forward tests).
    """
    seen: list[str] = []
    for raw in tickers.split(","):
        t = raw.upper().strip()
        if t and t not in seen:
            seen.append(t)
    if not seen:
        raise HTTPException(status_code=400, detail="tickers is required")
    if len(seen) > _SUMMARY_MAX_TICKERS:
        raise HTTPException(status_code=400, detail=f"At most {_SUMMARY_MAX_TICKERS} tickers")

    items, missing = [], []
    for t in seen:
        if not _TICKER_RE.match(t):
            items.append({"ticker": t, "status": "invalid", "summary": None})
            continue
        cached = await cache_service.get(_forecast_key(t))
        stale = False
        if not cached:   # yesterday's forecast beats an empty row
            cached = await cache_service.get(_last_key(t))
            stale = bool(cached)
        summary = summarize_forecast(cached, t) if cached else None
        if summary:
            item = {"ticker": t, "status": "ready", "summary": summary}
            if stale:
                item["stale"] = True
                missing.append(t)
            items.append(item)
        else:
            items.append({"ticker": t, "status": "pending", "summary": None})
            if _live_job(t) is None:
                missing.append(t)

    if warm and missing:
        task = asyncio.create_task(_warm_quietly(missing[:_SUMMARY_WARM_MAX]))
        _bg_tasks.add(task)
        task.add_done_callback(_bg_tasks.discard)

    return {
        "items": items,
        "label": EXPERIMENTAL_LABEL,
        "benchmark": "ARIMA(0,1,0)",
        "note": ("Statistical ranges, not signals. Midpoint and P(up) appear only for horizons that "
                 "beat the ARIMA(0,1,0) random walk in walk-forward tests."),
    }


# ── Cache warming ──────────────────────────────────────────────────────────
# Pre-compute the most viewed tickers right after each close so users nearly
# always hit the cache.

WARM_TICKERS = (
    "SPY", "QQQ", "IWM", "AAPL", "MSFT", "NVDA", "AMZN", "GOOGL", "META", "TSLA",
    "AVGO", "AMD", "NFLX", "PLTR", "JPM", "V", "MA", "BRK.B", "LLY", "UNH",
    "XOM", "COST", "WMT", "ORCL", "CRM", "INTC", "DIS", "BA", "COIN", "SOFI",
)
_WARM_PAUSE_S = 3.0  # between fits, so interactive requests get the CPU
_WARM_PASS_BUSY_S = 60.0   # next pass when something is still missing (backed-off tickers wait their turn)
_WARM_PASS_IDLE_S = 300.0  # next pass when everything is fresh: catches the staggered expiries


def last_failure() -> dict:
    """Newest failed fit in this process: {ticker, type, message, at} or {}."""
    return dict(_last_failure)


def _backoff_until(t: str) -> float:
    return _warm_fail.get(t, (0, 0.0, ""))[1]


def _record_warm_failure(t: str, exc: BaseException) -> None:
    n = _warm_fail.get(t, (0, 0.0, ""))[0] + 1
    wait = _PERMANENT_RETRY_S if isinstance(exc, ValueError) else _WARM_BACKOFF_S[min(n, len(_WARM_BACKOFF_S)) - 1]
    _warm_fail[t] = (n, time.monotonic() + wait, type(exc).__name__)


async def _wait_for_interactive_idle(max_wait_s: float = 120.0) -> None:
    """The warm loop gives way while a user is waiting on a fit."""
    waited = 0.0
    while _interactive_active() and waited < max_wait_s:
        await asyncio.sleep(1.0)
        waited += 1.0


async def warm_forecasts(tickers=WARM_TICKERS, pause: float = _WARM_PAUSE_S) -> int:
    """Fit tickers whose fresh entry is missing, one at a time at low priority. A ticker
    that fails is retried later in the same session with backoff (60 s, 3 min, 10 min,
    30 min; short-history tickers after 6 h). Returns how many were fitted."""
    fitted = 0
    for t in tickers:
        try:
            if await cache_service.get(_forecast_key(t)):
                continue
            if time.monotonic() < _backoff_until(t):
                continue
            await _wait_for_interactive_idle()
            await _get_or_compute(t, priority="warm", wait_s=None)
            fitted += 1
        except Exception as e:  # one bad ticker must not stop the rest
            _record_warm_failure(t, e)
            logger.warning("forecast warm failed for %s: %s: %s (retry in %.0fs)", t, type(e).__name__,
                           str(e) or "no message", max(0.0, _backoff_until(t) - time.monotonic()))
        await asyncio.sleep(pause)
    return fitted


async def _missing_fresh(tickers=WARM_TICKERS) -> list[str]:
    return [t for t in tickers if not await cache_service.get(_forecast_key(t))]


async def forecast_warm_loop(initial_delay: float = 120.0) -> None:
    """Keep the popular tickers fresh for as long as the process lives: a pass fits what
    is missing (one fit at a time, pausing for interactive requests), failed tickers come
    back with backoff in the same session, and the per-ticker expiry stagger means a pass
    after the close refits a few at a time instead of all thirty at once."""
    await asyncio.sleep(initial_delay)
    while True:
        try:
            n = await warm_forecasts()
            missing = await _missing_fresh()
            logger.info("forecast warm pass: %d fitted, %d still missing", n, len(missing))
            delay = _WARM_PASS_BUSY_S if missing else _WARM_PASS_IDLE_S
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("forecast warm loop error")
            delay = _WARM_PASS_BUSY_S
        await asyncio.sleep(delay)
