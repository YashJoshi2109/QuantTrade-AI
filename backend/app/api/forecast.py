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
from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import JSONResponse

from app.services.forecasting.engine import HISTORY_DAYS, MIN_HISTORY, forecast
from app.services.forecasting.evaluation import EVAL_VERSION
from app.services.forecasting.models import STATE_VERSION
from app.services.forecasting.summary import summarize_forecast
from app.services.model_status import EXPERIMENTAL_LABEL, annotate_forecast
from app.services import provider_meter
from app.services.redis_cache_service import cache_service

from app.logging_setup import exc_summary, mask_email  # noqa: E402
logger = logging.getLogger(__name__)
router = APIRouter()

_TICKER_RE = re.compile(r"^[A-Z0-9][A-Z0-9.\-]{0,9}$")
_CACHE_VERSION = "v3"  # v3: SARIMAX + per-horizon walk-forward eval, 60-day horizon
_EVAL_TTL_S = 7 * 86400
_EVAL_PARTIAL_TTL_S = 86400
_STATE_TTL_S = 45 * 86400
# Fits are CPU-bound and hold the GIL; on the 2-vCPU host more than two at once
# just slows every other request (the async _Gate below enforces this).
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
# Job caps. Popular (warm-list) tickers and tickers nobody asked about before are counted apart, so a
# crawler hitting distinct uncached tickers can hold at most _MAX_OTHER_JOBS and never crowds out the
# popular ones or a real user's request for a popular ticker.
_MAX_OTHER_JOBS = 4
_MAX_POPULAR_JOBS = 12
_NEG_UNKNOWN_S = 600          # unknown ticker: refused without any download for 10 min
_NEG_FAILURE_S = 720          # a ticker whose fit failed / has too little history: 12 min
_NEG_MAX_ENTRIES = 500
# Warm fits give way to load: skipped when the event loop lags or the process is busy, and capped
# at this many fit-seconds per hour.
WARM_MAX_LOOP_LAG_MS = 250.0
WARM_MAX_PROCESS_CPU = 1.2    # cores (the host has 2, shared with the news worker)
WARM_HOURLY_BUDGET_S = 900.0
# Under sustained load the gate above would skip warming for ever (and the popular tickers would
# then be fitted by the first visitor): one warm fit at least this often is allowed whatever the
# load check says. It still counts against WARM_HOURLY_BUDGET_S.
WARM_LOAD_FLOOR_S = 1800.0
_warm_state = {"last_fit": time.monotonic()}   # starts at process start: the first floor fit is 30 min in
_LOOKUP_SLOTS = 4             # concurrent symbols-table lookups (short DB reads, one thread each)
_MIN_FINAL_FIT_S = 5.0        # a final fit is not started with less budget than this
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
    """Run one fit in the calling (worker) thread. Slots are held by the async gate (_Gate) BEFORE a
    thread is started, so no thread ever waits for a slot: at most _FIT_SLOT_COUNT pool threads are
    occupied by fits (a blocking threading-semaphore acquire here is what once parked 28 of the 32
    executor threads)."""
    return _compute_unlimited(ticker, evaluation, state, deadline=deadline, sink=sink)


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
    def after_evaluation(ev: dict) -> None:
        if sink is not None:
            sink(ev)        # the finished evaluation is kept even if the final fit is not started
        if deadline is not None and time.monotonic() > deadline - _MIN_FINAL_FIT_S:
            raise FitTimeout("fit budget exhausted before the final fit could start")

    if deadline is not None and evaluation is not None and time.monotonic() > deadline - _MIN_FINAL_FIT_S:
        raise FitTimeout("fit budget exhausted before the final fit could start")
    out = forecast(closes.iloc[-HISTORY_DAYS:], raw=raw, earnings_stamps=earnings,
                   evaluation=evaluation, deadline=eval_deadline, state=state, on_evaluation=after_evaluation)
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
    priority: str                       # "interactive" | "warm"; interactive once a user asks
    origin: str = ""                    # priority it was created with (warm fits are budgeted)
    task: Optional[asyncio.Task] = None
    partial_eval: Optional[dict] = None
    started: float = field(default_factory=time.monotonic)
    waiter: Optional["_Waiter"] = None


_jobs: dict[str, _Job] = {}
_last_failure: dict = {}                # {"ticker", "type", "message", "at"} of the newest failed fit
_warm_fail: dict[str, tuple[int, float, str]] = {}   # ticker -> (count, next_try_mono, type)
_fit_stats = {"timeouts": 0, "completed": 0, "failed": 0}
_neg: dict[str, tuple[float, int, str]] = {}         # ticker -> (until_mono, http status, detail)
_warm_spend: list[tuple[float, float]] = []          # (finished_mono, fit seconds) of warm fits


# ── fit slots: a small priority gate ────────────────────────────────────

@dataclass
class _Waiter:
    priority: str
    fut: "asyncio.Future"
    held: str = ""          # the class of slot it was granted (priority may change while it queues)


class _Gate:
    """The two fit slots. An interactive fit takes the next free slot ahead of any queued warm fit;
    at most ONE warm fit runs at a time, and a warm fit is never started while two or more
    interactive fits are waiting. Only that many worker threads are ever occupied by fits."""

    def __init__(self, slots: int = _FIT_SLOT_COUNT):
        self.slots = slots
        self.running = {"interactive": 0, "warm": 0}
        self.queue: list[_Waiter] = []

    def _free(self) -> int:
        return self.slots - sum(self.running.values())

    def _waiting(self, priority: str) -> int:
        return sum(1 for w in self.queue if w.priority == priority and not w.fut.done())

    def _dispatch(self) -> None:
        while self._free() > 0:
            nxt = next((w for w in self.queue if w.priority == "interactive" and not w.fut.done()), None)
            if nxt is None and self.running["warm"] == 0 and self._waiting("interactive") < 2:
                nxt = next((w for w in self.queue if w.priority == "warm" and not w.fut.done()), None)
            if nxt is None:
                break
            self.queue.remove(nxt)
            self.running[nxt.priority] += 1
            nxt.held = nxt.priority
            nxt.fut.set_result(None)
        self.queue = [w for w in self.queue if not w.fut.done()]

    async def acquire(self, waiter: _Waiter) -> None:
        self.queue.append(waiter)
        self._dispatch()
        try:
            await waiter.fut
        except BaseException:
            if waiter.held:
                self.release(waiter.held)            # it was granted just as we were cancelled
            elif waiter in self.queue:
                self.queue.remove(waiter)
            raise

    def release(self, priority: str) -> None:
        self.running[priority] = max(0, self.running[priority] - 1)
        self._dispatch()

    def promote(self, waiter: _Waiter) -> None:
        """A user asked for a ticker whose warm fit is still queued: it now goes first."""
        if waiter.priority != "interactive" and not waiter.held:
            waiter.priority = "interactive"
            self._dispatch()


_gates: dict[Any, _Gate] = {}


def _gate() -> _Gate:
    loop = asyncio.get_running_loop()
    for lp in [lp for lp in _gates if lp.is_closed()]:
        _gates.pop(lp, None)
    g = _gates.get(loop)
    if g is None:
        g = _gates[loop] = _Gate()
    return g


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


class ForecastRefused(Exception):
    """A request that must not start a fit: unknown ticker, or one that failed moments ago."""

    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status, self.detail = status, detail


def _neg_get(t: str) -> Optional[tuple[int, str]]:
    hit = _neg.get(t)
    if hit is None:
        return None
    if time.monotonic() >= hit[0]:
        _neg.pop(t, None)
        return None
    return hit[1], hit[2]


def _neg_put(t: str, status: int, detail: str, ttl: float) -> None:
    now = time.monotonic()
    if len(_neg) >= _NEG_MAX_ENTRIES:
        for k in [k for k, v in _neg.items() if v[0] <= now] or list(_neg)[:50]:
            _neg.pop(k, None)
    _neg[t] = (now + ttl, status, detail)


def _is_popular(t: str) -> bool:
    return t in WARM_TICKERS


def _ticker_spellings(t: str) -> list:
    """Both share-class spellings (BRK.B in our table, BRK-B in URLs and at Yahoo), via the existing
    normaliser in app.services.ticker_validation."""
    from app.services.ticker_validation import is_share_class_ticker, yahoo_symbol
    t = (t or "").strip().upper()
    out = [t, yahoo_symbol(t)]
    dotted = re.sub(r"-([A-Z])$", r".\1", t)
    if dotted != t and is_share_class_ticker(dotted):
        out.append(dotted)
    return list(dict.fromkeys(out))


def _known_ticker(t: str) -> bool:
    """Is this a ticker we carry (symbols table) or one of the popular/mapped ones? Fails open when
    the database is not reachable: the fit's own history check still applies."""
    if _is_popular(t) or t in SECTOR_ETF or t in _FUNDS:
        return True
    try:
        from app.db import database
        if database.SessionLocal is None:
            return True
        from app.models.symbol import Symbol
        db = database.SessionLocal()
        try:
            return db.query(Symbol.id).filter(Symbol.symbol.in_(_ticker_spellings(t))).first() is not None
        finally:
            db.close()
    except Exception as e:  # noqa: BLE001
        logger.info("symbol lookup for %s failed (%s); allowing the request", t, type(e).__name__)
        return True


def _ensure_job(t: str, priority: str) -> _Job:
    job = _live_job(t)
    if job is not None:
        if priority == "interactive":
            job.priority = "interactive"
            if job.waiter is not None:
                try:
                    _gate().promote(job.waiter)
                except RuntimeError:
                    pass
        return job
    popular = _is_popular(t)
    live = active_jobs()
    n_pop = sum(1 for j in live if _is_popular(j.ticker))
    if (popular and n_pop >= _MAX_POPULAR_JOBS) or (not popular and len(live) - n_pop >= _MAX_OTHER_JOBS):
        raise ForecastBusy("too many forecasts are being computed")
    job = _Job(ticker=t, priority=priority, origin=priority)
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


def _warm_seconds_last_hour(now: Optional[float] = None) -> float:
    now = now if now is not None else time.monotonic()
    _warm_spend[:] = [(at, sec) for at, sec in _warm_spend if now - at < 3600]
    return sum(sec for _, sec in _warm_spend)


async def _run_job(job: _Job) -> dict:
    t = job.ticker
    waiter = _Waiter(priority=job.priority, fut=asyncio.get_running_loop().create_future())
    job.waiter = waiter
    gate = _gate()
    await gate.acquire(waiter)
    t_slot = time.perf_counter()
    try:
        deadline = time.monotonic() + (FIT_BUDGET_INTERACTIVE_S if job.priority == "interactive"
                                       else FIT_BUDGET_WARM_S)
        evaluation = await cache_service.get(_eval_key(t))
        state = await cache_service.get(_state_key(t))

        def sink(ev: dict) -> None:
            job.partial_eval = ev

        t0 = time.perf_counter()
        try:
            result = await asyncio.to_thread(_compute, t, evaluation, state, deadline, sink)
        except ValueError as e:
            # Short / missing history for this ticker: the service worked.
            provider_meter.meter.record("forecast_compute", True, (time.perf_counter() - t0) * 1000)
            _neg_put(t, 422, str(e), _NEG_FAILURE_S)
            raise
        except BaseException as e:
            if isinstance(e, asyncio.CancelledError):
                raise
            _fit_stats["timeouts" if isinstance(e, FitTimeout) else "failed"] += 1
            provider_meter.meter.record("forecast_compute", False, (time.perf_counter() - t0) * 1000,
                                        error=type(e).__name__)
            _note_failure(t, e)
            _neg_put(t, 504 if isinstance(e, FitTimeout) else 503,
                     "Forecast timed out; try again later" if isinstance(e, FitTimeout)
                     else "Forecast temporarily unavailable", _NEG_FAILURE_S)
            raise
        finally:
            # the slow part is kept even when the final fit then failed or timed out
            if job.partial_eval is not None and evaluation is None:
                ev = job.partial_eval
                await cache_service.set(_eval_key(t), ev,
                                        ttl=_EVAL_PARTIAL_TTL_S if ev.get("budget_hit") else _EVAL_TTL_S)
    finally:
        gate.release(waiter.held)
        if job.origin == "warm":
            _warm_spend.append((time.monotonic(), time.perf_counter() - t_slot))
    provider_meter.meter.record("forecast_compute", True, (time.perf_counter() - t0) * 1000)
    _fit_stats["completed"] += 1
    result.pop("_evaluation", None)    # already cached by the sink path above
    new_state = result.pop("_state", None)
    if new_state is not None:
        await cache_service.set(_state_key(t), new_state, ttl=_STATE_TTL_S)
    await cache_service.set(_forecast_key(t), result, ttl=_fresh_ttl(t))
    # A forecast whose evaluation ran out of budget is served today but must not replace a
    # better (complete-evaluation) last-good copy.
    if (result.get("backtest") or {}).get("budget_hit"):
        prev = await cache_service.get(_last_key(t))
        if prev and not (prev.get("backtest") or {}).get("budget_hit"):
            _neg.pop(t, None)
            _warm_fail.pop(t, None)
            return result
    await cache_service.set(_last_key(t), result, ttl=_LAST_GOOD_TTL_S)
    _neg.pop(t, None)
    _warm_fail.pop(t, None)
    return result


async def _await_job(job: _Job, wait_s: Optional[float]) -> dict:
    done, _ = await asyncio.wait({job.task}, timeout=wait_s)
    if not done:
        raise ForecastPending(job.ticker)
    return job.task.result()


_lookup_sems: dict[Any, asyncio.Semaphore] = {}


async def _lookup_known(t: str) -> bool:
    loop = asyncio.get_running_loop()
    sem = _lookup_sems.get(loop)
    if sem is None:
        for lp in [lp for lp in _lookup_sems if lp.is_closed()]:
            _lookup_sems.pop(lp, None)
        sem = _lookup_sems[loop] = asyncio.Semaphore(_LOOKUP_SLOTS)
    async with sem:
        return await asyncio.to_thread(_known_ticker, t)


async def _may_start_fit(t: str, priority: str) -> None:
    """Refuse (ForecastRefused) before any download when a fit should not start: a ticker that
    failed a moment ago, or one we do not carry. A running job for the ticker is always joined."""
    if _live_job(t) is not None:
        return
    if priority == "interactive":
        hit = _neg_get(t)
        if hit:
            raise ForecastRefused(*hit)
        if not (_is_popular(t) or t in SECTOR_ETF or t in _FUNDS) and not await _lookup_known(t):
            _neg_put(t, 404, f"Unknown ticker {t}", _NEG_UNKNOWN_S)
            raise ForecastRefused(404, f"Unknown ticker {t}")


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
                    await _may_start_fit(t, priority)
                    _ensure_job(t, priority)
                    return _as_stale(last, refreshing=True)
                except (ForecastBusy, ForecastRefused):
                    return _as_stale(last, refreshing=False)
    await _may_start_fit(t, priority)
    job = _ensure_job(t, priority)
    return await _await_job(job, wait_s)


_NO_STORE = {"Cache-Control": "no-store"}


def _pending_response(t: str) -> JSONResponse:
    return JSONResponse(status_code=202, headers={"Retry-After": str(_PENDING_RETRY_S), **_NO_STORE},
                        content={"status": "pending", "ticker": t, "retry_after_s": _PENDING_RETRY_S,
                                 "detail": "The forecast is being computed; try again shortly."})


def _is_admin_request(request: Request) -> bool:
    """Optional admin detection (no 401 for anonymous callers): the same token rules and the same
    ADMIN_EMAILS check as the admin routes."""
    try:
        from fastapi.security import HTTPAuthorizationCredentials

        from app.api.auth import get_current_user, is_admin_user
        from app.db import database
        if database.SessionLocal is None:
            return False
        header = request.headers.get("authorization", "")
        creds = None
        if header.lower().startswith("bearer "):
            creds = HTTPAuthorizationCredentials(scheme="Bearer", credentials=header[7:].strip())
        db = database.SessionLocal()
        try:
            return is_admin_user(get_current_user(request, creds, db))
        finally:
            db.close()
    except Exception as e:  # noqa: BLE001
        logger.debug("admin check failed: %s", type(e).__name__)
        return False


@router.get("/forecast/{ticker}")
async def get_forecast(ticker: str, request: Request, response: Response, refresh: bool = False):
    """Price forecast ranges (50/80/95%) for 1, 5, 20 and 60 trading days, with
    walk-forward accuracy of every model versus the random walk.

    Never holds the caller longer than INTERACTIVE_WAIT_S: if the fit is not done by
    then the answer is HTTP 202 {"status": "pending"} and the fit carries on in the
    background. After the daily expiry the previous forecast is returned at once with
    ``stale: true`` and ``refreshing: true`` (its own ``as_of`` says how old it is).
    ``refresh=true`` (force a new fit) is honoured for admins only; others get the normal answer."""
    t = ticker.upper().strip()
    if not _TICKER_RE.match(t):
        raise HTTPException(status_code=400, detail="Invalid ticker")
    if refresh and not await asyncio.to_thread(_is_admin_request, request):
        refresh = False
    try:
        out = await _get_or_compute(t, refresh, wait_s=INTERACTIVE_WAIT_S)
        if out.get("stale"):
            response.headers.update(_NO_STORE)
        return out
    except ForecastPending:
        if refresh:
            cached = await cache_service.get(_forecast_key(t))
            if cached:
                response.headers.update(_NO_STORE)
                return {**cached, "refreshing": True}
            last = await cache_service.get(_last_key(t))
            if last:
                response.headers.update(_NO_STORE)
                return _as_stale(last, refreshing=True)
        return _pending_response(t)
    except ForecastRefused as e:
        raise HTTPException(status_code=e.status, detail=e.detail, headers=_NO_STORE)
    except ForecastBusy:
        raise HTTPException(status_code=503, detail="Forecasts are busy; try again shortly",
                            headers={"Retry-After": str(_PENDING_RETRY_S), **_NO_STORE})
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    except (FitTimeout, asyncio.TimeoutError):
        raise HTTPException(status_code=504, detail="Forecast timed out; try again later")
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
            logger.info("background forecast for %s failed: %s", t, exc_summary(e))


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


async def _warm_load_ok(sample_s: float = 0.5) -> tuple[bool, str]:
    """May a warm fit start now? Event-loop lag is measured as in system_probes.probe_api (how late
    a short sleep wakes up); process CPU is the share of a core used over the same short window."""
    c0, w0 = time.process_time(), time.perf_counter()
    await asyncio.sleep(sample_s)
    wall = max(1e-6, time.perf_counter() - w0)
    lag_ms = max(0.0, (wall - sample_s) * 1000.0)
    cpu = (time.process_time() - c0) / wall
    if lag_ms > WARM_MAX_LOOP_LAG_MS:
        return False, f"event loop lag {lag_ms:.0f} ms"
    if cpu > WARM_MAX_PROCESS_CPU:
        return False, f"process CPU {cpu:.2f} cores"
    return True, ""


async def warm_forecasts(tickers=WARM_TICKERS, pause: float = _WARM_PAUSE_S, gated: bool = True) -> int:
    """Fit tickers whose fresh entry is missing, one at a time at low priority. A ticker
    that fails is retried later in the same session with backoff (60 s, 3 min, 10 min,
    30 min; short-history tickers after 6 h). Skipped when the host is busy and capped per hour
    (WARM_HOURLY_BUDGET_S); ``gated=False`` (start-up warm-up) ignores both. Returns how many were fitted."""
    fitted = 0
    for t in tickers:
        try:
            if await cache_service.get(_forecast_key(t)):
                continue
            if time.monotonic() < _backoff_until(t):
                continue
            if gated:
                spent = _warm_seconds_last_hour()
                if spent >= WARM_HOURLY_BUDGET_S:
                    logger.info("forecast warm paused: %.0fs of warm fits in the last hour (cap %.0fs)",
                                spent, WARM_HOURLY_BUDGET_S)
                    break
                ok, why = await _warm_load_ok()
                if not ok:
                    last = _warm_state["last_fit"]
                    if last is not None and time.monotonic() - last < WARM_LOAD_FLOOR_S:
                        logger.info("forecast warm pass skipped: %s", why)
                        break
                    logger.info("forecast warm: allowing one fit despite load (%s): none for %.0fs", why,
                                time.monotonic() - (last or 0.0))
            await _wait_for_interactive_idle()
            _warm_state["last_fit"] = time.monotonic()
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
