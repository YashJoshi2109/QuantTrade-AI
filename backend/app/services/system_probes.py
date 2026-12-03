"""The real probes behind /api/v1/system/status (see app.services.system_status).

Cost rules (enforced here, documented in PROBE_DOCS / the PR):
  * Quota-metered providers (Finnhub 60/min, FMP 250/day, Twelve Data,
    Alpha Vantage) are NEVER called by a probe: their status comes from the
    passive provider meter (app.services.provider_meter), i.e. real traffic.
  * Free / unmetered upstreams (Yahoo chart, SEC EDGAR, Alpaca IEX data,
    Public.com quotes) get one tiny request at a slow cadence, and only when
    real traffic has not already exercised them within that interval.
  * The Copilot synthetic check is the only probe that can cost money: the
    cheapest configured model, an 8-token answer, at most every 5 minutes, and
    skipped when real Copilot traffic succeeded in that window.
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from app.services import provider_meter as pm
from app.services.system_status import (DEGRADED, DOWN, NOT_CONFIGURED, OK, Probe, ProbeContext, ProbeResult,
                                        fmt_age, quota, worst)

logger = logging.getLogger(__name__)

_REDIS_LAST: Dict[str, int] = {}     # previous probe's evicted_keys (this process)


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, "") or default)
    except ValueError:
        return default


def _ts(dt: Optional[datetime]) -> Optional[float]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _ms(t0: float) -> float:
    return (time.perf_counter() - t0) * 1000


def _market_regular() -> bool:
    try:
        from app.services import market_calendar as mc
        return mc.session_at() == mc.REGULAR
    except Exception:
        return False


def _next_utc_midnight(now: float) -> float:
    d = datetime.fromtimestamp(now, tz=timezone.utc).date() + timedelta(days=1)
    return datetime(d.year, d.month, d.day, tzinfo=timezone.utc).timestamp()


# ── provider meter → status ──────────────────────────────────────────────

def meter_result(ctx: ProbeContext, provider: str, *, configured: bool, label: str,
                 minute_limit: Optional[int] = None, day_limit: Optional[int] = None,
                 idle_note: str = "No calls yet since the API started") -> ProbeResult:
    """Status of a provider from real traffic only (never spends a call)."""
    if not configured:
        return ProbeResult(NOT_CONFIGURED, f"{label} key is not set")
    now = ctx.now()
    m = ctx.meter.get(provider) or {}
    minute_used = len([t for t in m.get("minute_calls") or [] if t >= now - pm.WINDOW_S])
    day_used = max(int(ctx.daily.get(provider, 0)), int(m.get("day_count") or 0))
    q = None
    if day_limit is not None:
        q = quota(day_used, day_limit, _next_utc_midnight(now), "day (UTC)")
    elif minute_limit is not None:
        oldest = min(m.get("minute_calls") or [now])
        q = quota(minute_used, minute_limit, oldest + pm.WINDOW_S if minute_used else None, "minute")
    lat = sorted(m.get("recent_latency_ms") or [])
    p50 = pm.percentile(lat, 0.5)
    usage = []
    if minute_limit is not None:
        usage.append(f"{minute_used}/{minute_limit} this minute")
    if day_limit is not None:
        usage.append(f"{day_used}/{day_limit} today")
    if not m.get("total"):
        return ProbeResult(OK, f"{idle_note}. " + " · ".join(usage) if usage else idle_note, quota=q,
                           meta={"calls": 0})
    n, good = m.get("recent_n") or 0, m.get("recent_ok") or 0
    err_rate = (n - good) / n if n else 0.0
    last_ok, last_err = m.get("last_ok_at"), m.get("last_error_at")
    status = OK
    notes: List[str] = []
    if n >= 3 and good == 0:
        status = DOWN
        notes.append(f"last {n} calls failed ({m.get('last_error')})")
    elif last_err and (not last_ok or last_err > last_ok) and n >= 1 and err_rate >= 0.5:
        status = DOWN if n >= 3 else DEGRADED
        notes.append(f"failing: {m.get('last_error')}")
    elif err_rate >= 0.3 and n >= 5:
        status = DEGRADED
        notes.append(f"{round(err_rate * 100)}% of the last {n} calls failed ({m.get('last_error')})")
    rl = m.get("rate_limited_at")
    if rl and now - rl < 120:
        status = worst(status, DEGRADED)
        notes.append(f"rate limited {fmt_age(now - rl)} ago")
    if q:
        if q["remaining"] == 0:
            status = worst(status, DOWN if day_limit is not None else DEGRADED)
            notes.append("quota exhausted")
        elif q["used"] >= 0.9 * q["limit"]:
            status = worst(status, DEGRADED)
            notes.append("quota above 90%")
    head = f"Last call {fmt_age(now - m['last_call_at'])} ago" if m.get("last_call_at") else ""
    if p50 is not None:
        head += f" · p50 {int(p50)} ms"
    parts = [head] + usage + notes
    return ProbeResult(status, " · ".join(p for p in parts if p), latency_ms=m.get("last_latency_ms"),
                       last_ok_at=last_ok, quota=q,
                       meta={"calls": m.get("total"), "errors": m.get("errors"), "error_rate": round(err_rate, 3),
                             "p50_ms": p50, "last_status": m.get("last_status")})


def _idle(ctx: ProbeContext, provider: str, seconds: float) -> bool:
    m = ctx.meter.get(provider) or {}
    last = m.get("last_call_at")
    return last is None or ctx.now() - last >= seconds


# ── core ─────────────────────────────────────────────────────────────────

async def probe_api(ctx: ProbeContext) -> ProbeResult:
    t0 = time.perf_counter()
    await asyncio.sleep(0.05)
    lag_ms = max(0.0, _ms(t0) - 50.0)
    c = ctx.collector
    uptime = ctx.now() - (c.started_at if c else ctx.now())
    status = OK if lag_ms < 250 else (DEGRADED if lag_ms < 2000 else DOWN)
    version = os.environ.get("GIT_SHA", "unknown")[:12]
    detail = f"Up {fmt_age(uptime)} · event-loop lag {int(lag_ms)} ms · build {version}"
    from app.services import async_bridge
    bg = async_bridge.loop_lag()
    if bg["running"]:   # the shared loop that scheduler jobs run on
        detail += f" · jobs loop lag {int(bg['last_s'] * 1000)} ms (worst {int(bg['max_s'] * 1000)} ms)"
        if bg["last_s"] > async_bridge.LAG_WARN_S:
            status = worst(status, DEGRADED)
    if lag_ms >= 250:
        detail = f"Event loop is lagging ({int(lag_ms)} ms): requests are slow. " + detail
    return ProbeResult(status, detail, latency_ms=lag_ms, meta={"loop_lag_ms": round(lag_ms, 1),
                                                                 "background_loop_lag_ms": int(bg["last_s"] * 1000),
                                                                 "uptime_s": int(uptime), "version": version})


_PG_FLIGHT: dict = {}


async def probe_postgres(ctx: ProbeContext) -> ProbeResult:
    from app.db import database
    if database.SessionLocal is None:
        return ProbeResult(NOT_CONFIGURED, "DATABASE_URL is not set")

    def _q():
        from sqlalchemy import text
        db = database.SessionLocal()
        try:
            t = time.perf_counter()
            db.execute(text("SELECT 1"))
            return _ms(t)
        finally:
            db.close()

    from app.db import credentials as db_credentials

    # Public endpoint, and there is no admin-only split for probes: show only
    # "static" / "managed secret". Refresh timestamps and error classes stay in
    # the backend logs. Never the secret id, a URL or any value.
    cs = db_credentials.describe()
    cmeta = {"credential_source": cs["source"], "credential_refresh": cs["refresh"]}
    ctext = f" · credentials: {cs['source']}"
    refresh_note = ""
    if cs["degraded"]:
        refresh_note = (" · credential refresh is paused because fetches hung; new logins use the cached credentials"
                        if cs["refresh"] == "paused" else
                        " · credential refresh has been failing for over 30 minutes; "
                        "a password rotation would lock the app out")

    # Single flight: a check that outlives the probe timeout keeps its worker thread
    # (wait_for cannot stop it). Do not start another one on top of it.
    loop = asyncio.get_running_loop()
    prev = _PG_FLIGHT.get("task")
    if prev is not None and not prev.done() and _PG_FLIGHT.get("loop") is loop:
        return ProbeResult(DEGRADED, "Previous database check is still running (slow or stuck connect)" + ctext,
                           meta={**cmeta, "failure": "slow"})
    task = loop.create_task(asyncio.to_thread(_q))
    task.add_done_callback(lambda t: t.cancelled() or t.exception())   # never "unretrieved"
    _PG_FLIGHT["task"], _PG_FLIGHT["loop"] = task, loop

    t0 = time.perf_counter()
    try:
        ms = await asyncio.shield(task)
    except Exception as e:
        kind = db_credentials.classify_db_failure(e)
        if kind == "auth_failed":
            return ProbeResult(DOWN, "Authentication failed: the database rejected the credentials" + ctext,
                               latency_ms=_ms(t0), meta={**cmeta, "failure": "auth"})
        if kind == "unreachable":
            return ProbeResult(DOWN, "Database unreachable: the network connection failed" + ctext,
                               latency_ms=_ms(t0), meta={**cmeta, "failure": "unreachable"})
        if kind == "connection_failed":
            return ProbeResult(DOWN, "Database connection failed: the server refused it (not a password problem)" + ctext,
                               latency_ms=_ms(t0), meta={**cmeta, "failure": "connection_failed"})
        return ProbeResult(DOWN, f"SELECT 1 failed: {type(e).__name__}" + ctext, latency_ms=_ms(t0),
                           meta={**cmeta, "failure": "error"})
    pool = ""
    try:
        p = database.engine.pool
        pool = f" · pool {p.checkedout()}/{p.size()} in use"
    except Exception:
        pass
    status = OK if ms < 500 else DEGRADED
    detail = f"SELECT 1 in {ms:.0f} ms{pool}" + ("" if status == OK else " (slow)") + ctext + refresh_note
    if refresh_note:
        status = DEGRADED
    return ProbeResult(status, detail, latency_ms=ms, meta=cmeta)


_EXTRAS_EVERY_S = 30.0


async def _redis_extras(r) -> Dict[str, Any]:
    """INFO memory/stats + today's ai-cache byte counter, under one short timeout, re-read at most every 30 s.
    Failures are cached for the same interval so a slow node is not hammered."""
    now = time.time()
    if now - _REDIS_LAST.get("at", 0.0) < _EXTRAS_EVERY_S and "reading" in _REDIS_LAST:
        return _REDIS_LAST["reading"]
    _REDIS_LAST["at"] = now

    async def _read() -> Dict[str, Any]:
        from app.services import ai_guard
        mem = await r.info("memory")
        stats = await r.info("stats")
        raw = await r.get(ai_guard._k("cachebytes", ai_guard._day()))
        return {"mem": mem, "stats": stats, "raw": raw}

    try:        # INFO is O(1); never scan keys in a probe
        got = await asyncio.wait_for(_read(), _env_float("REDIS_EXTRAS_TIMEOUT_S", 1.0))
        used, cap = int(got["mem"].get("used_memory", 0)), int(got["mem"].get("maxmemory", 0))
        evicted = int(got["stats"].get("evicted_keys", 0))
        rd: Dict[str, Any] = {"ok": True, "used": used, "cap": cap, "evicted": evicted,
                              "prev_evicted": _REDIS_LAST.get("evicted")}
        _REDIS_LAST["evicted"] = evicted
        try:
            from app.services import ai_guard
            today = int(got["raw"] or 0)
            cs = ai_guard.cache_stats()
            rd["ai_bytes"] = today
            rd["ai_cache"] = (f" · ai cache today: {today / 1048576:.1f}/{ai_guard._cache_redis_daily_budget() / 1048576:.0f} MB, "
                              f"refused {cs['oversize_refused']} oversize / {cs['budget_refused']} budget")
        except Exception:  # noqa: BLE001
            pass
    except Exception as e:  # noqa: BLE001  (includes TimeoutError)
        logger.debug("redis extras unavailable: %s", type(e).__name__)
        rd = {"ok": False}
    _REDIS_LAST["reading"] = rd
    return rd


async def probe_redis(ctx: ProbeContext) -> ProbeResult:
    r = ctx.redis
    if r is None:
        return ProbeResult(NOT_CONFIGURED, "Redis is not connected; caches fall back to process memory")
    t0 = time.perf_counter()
    try:
        await r.ping()
    except Exception as e:
        return ProbeResult(DOWN, f"PING failed: {type(e).__name__}", latency_ms=_ms(t0))
    ms = _ms(t0)
    status = OK if ms < 200 else DEGRADED          # PING alone decides ok/down; the extras below can only add detail
    detail = f"PING in {ms:.1f} ms"
    meta: Dict[str, Any] = {}
    rd = await _redis_extras(r)
    if not rd.get("ok"):
        detail += " · memory stats unavailable"
    else:
        used, cap, evicted, prev = rd["used"], rd["cap"], rd["evicted"], rd.get("prev_evicted")
        meta.update({"used_memory": used, "maxmemory": cap, "evicted_keys": evicted})
        if cap > 0:
            pct = round(100.0 * used / cap, 1)
            meta["used_pct"] = pct
            detail += f" · memory {used / 1048576:.0f}/{cap / 1048576:.0f} MB ({pct:.0f}%) · evicted_keys {evicted}"
            if pct >= _env_float("REDIS_MEMORY_WARN_PCT", 85.0):
                status = DEGRADED
                detail += " · memory near maxmemory"
                if prev is not None and evicted > prev:
                    detail += f", {evicted - prev} keys evicted since the last probe"
        else:
            detail += f" · memory {used / 1048576:.0f} MB (no maxmemory) · evicted_keys {evicted}"
        if rd.get("ai_cache"):
            detail += rd["ai_cache"]
            meta["ai_cache_bytes_today"] = rd["ai_bytes"]
    return ProbeResult(status, detail, latency_ms=ms, meta=meta)


async def probe_email(ctx: ProbeContext) -> ProbeResult:
    from app.config import settings
    from app.services.email_service import email_provider_snapshot
    if not (settings.BREVO_API_KEY or "").strip():
        return ProbeResult(NOT_CONFIGURED, "No email provider key (BREVO_API_KEY)")
    state, detail = await asyncio.to_thread(email_provider_snapshot)
    meta = {"providers": {"brevo": detail}} if state != "ok" else {}
    if state == "ok":
        text = "Brevo key accepted (checked every 15 min)"
        last_ok = (ctx.meter.get("brevo") or {}).get("last_ok_at")
        if last_ok:
            text += f" · brevo last OK {fmt_age(ctx.now() - last_ok)} ago"
        return ProbeResult(OK, text)
    if state == "unreachable":
        return ProbeResult(DEGRADED, "Brevo could not be reached to check the key (retrying every minute)"
                           + (f" · {detail}" if detail else ""), meta=meta)
    return ProbeResult(DOWN, f"Brevo key rejected ({detail or 'no detail'}); sign-up codes and resets cannot be sent",
                       meta=meta)


# ── market data ──────────────────────────────────────────────────────────

# Share of the stock-page universe whose stored price printed in the latest session. Read from the
# database, at most once a minute (the probe itself runs every few seconds).
QUOTE_LATEST_MIN_SHARE = 0.8
QUOTE_OPEN_GRACE_MIN = 30
_latest_share_cache: Dict[str, Any] = {"at": 0.0, "value": None}


def _latest_session_share(db, wall: float) -> Optional[Dict[str, Any]]:
    if _latest_share_cache["value"] is not None and wall - _latest_share_cache["at"] < 60:
        return _latest_share_cache["value"]
    from app.services import quote_freshness as qf
    summ = qf.freshness_summary(db, cap=5)
    val = {"share": summ["latest_session_share"], "universe": summ["universe"],
           "latest_session": summ["latest_session"], "buckets": summ["buckets"],
           "dead_total": summ["dead_total"], "attribution": summ["attribution"],
           "contradicted": summ["contradicted"]}
    _latest_share_cache.update(at=wall, value=val)
    return val


def _within_open_grace(now_s: float) -> bool:
    """True in the first QUOTE_OPEN_GRACE_MIN minutes after the regular session opens, when every
    row legitimately still holds yesterday's close."""
    from app.services import market_calendar as mc
    at = datetime.fromtimestamp(now_s, tz=timezone.utc)
    opened = mc.session_open_at(at)
    return opened is not None and (at - opened.astimezone(timezone.utc)) < timedelta(minutes=QUOTE_OPEN_GRACE_MIN)


async def probe_quote_pipeline(ctx: ProbeContext) -> ProbeResult:
    from app.db import database
    from app.services import quote_cache
    now = ctx.now()
    pipe = quote_cache.pipeline_stats()
    newest = None
    fresh = None
    latest = None
    if database.SessionLocal is not None:
        def _q():
            from sqlalchemy import func
            from app.models.quote_snapshot import QuoteSnapshot
            db = database.SessionLocal()
            try:
                newest = db.query(func.max(QuoteSnapshot.fetched_at)).scalar()
                cutoff = datetime.now(timezone.utc) - timedelta(minutes=15)
                fresh = db.query(func.count(QuoteSnapshot.id)).filter(QuoteSnapshot.fetched_at >= cutoff).scalar()
                try:
                    latest = _latest_session_share(db, now)
                except Exception:   # the universe/print check is extra: never take the probe down
                    latest = None
                return newest, fresh, latest
            finally:
                db.close()
        try:
            newest, fresh, latest = await asyncio.to_thread(_q)
        except Exception as e:
            return ProbeResult(DOWN, f"Quote cache table unreadable: {type(e).__name__}")
    newest_ts = _ts(newest)
    age = None if newest_ts is None else now - newest_ts
    n, ok_n = pipe["recent_n"], pipe["recent_ok"]
    sources = ", ".join(f"{k} {v}" for k, v in pipe["sources"].items()) or "none yet"
    status = OK
    notes = []
    if n >= 5 and ok_n == 0:
        status = DOWN
        notes.append(f"the last {n} live fetches all failed")
    elif n >= 5 and ok_n / n < 0.5:
        status = DEGRADED
        notes.append(f"only {ok_n}/{n} recent live fetches succeeded")
    if _market_regular() and (age is None or age > 30 * 60):
        status = worst(status, DEGRADED)
        notes.append("no quote refreshed in 30 min during market hours")
    if latest and latest["universe"] and latest["share"] < QUOTE_LATEST_MIN_SHARE \
            and not _within_open_grace(now) and (latest["universe"] >= 20):
        status = worst(status, DEGRADED)
        notes.append(f"only {latest['share'] * 100:.0f}% of {latest['universe']} stock-page quotes hold a price "
                     f"from the {latest['latest_session']} session (needs {QUOTE_LATEST_MIN_SHARE * 100:.0f}%)")
    snap_pass = None
    try:    # what the market snapshot's own refresh did last (it writes most of these rows)
        from app.api.market import market_snapshots as _svc
        st = _svc.status()
        if st["last_success_at"] is not None:
            snap_pass = int(now - st["last_success_at"].timestamp())
            notes.append(f"market snapshot: last successful refresh pass {fmt_age(snap_pass)} ago"
                         + (f", backoff {fmt_age(st['backoff_left_s'])} left" if st["backoff_left_s"] > 0 else ""))
        elif st["last_attempt"] is not None:
            la = st["last_attempt"]
            notes.append(f"market snapshot: no successful pass yet; last attempt "
                         f"{'started' if la['outcome'] == 'ran' else 'refused: ' + str(la['reason'])}")
    except Exception:    # noqa: BLE001  (extra information: never take the probe down)
        pass
    if latest and latest.get("attribution"):
        a = latest["attribution"]
        notes.append(f"regular session attributed: verified {a.get('verified_reference', 0)}, "
                     f"regular print {a.get('provider_print', 0)}, fetch time {a.get('fetch_time', 0)}, "
                     f"legacy {a.get('unknown', 0)}; contradicted {latest.get('contradicted', 0)}")
    head = (f"Newest cached quote {fmt_age(age)} old · {fresh or 0} refreshed in 15 min"
            if age is not None else "Quote cache is empty")
    lat = pipe.get("p50_ms")
    detail = " · ".join([head, f"providers used: {sources}"] + notes)
    return ProbeResult(status, detail, latency_ms=lat, last_ok_at=pipe.get("last_ok_at") or newest_ts,
                       meta={"recent_fetches": n, "recent_ok": ok_n, "sources": pipe["sources"],
                             "newest_quote_age_s": None if age is None else int(age), "fresh_15m": fresh,
                             "latest_session_share": latest["share"] if latest else None,
                             "print_buckets": latest["buckets"] if latest else None,
                             "attribution": latest["attribution"] if latest else None,
                             "contradicted": latest["contradicted"] if latest else None,
                             "snapshot_last_success_age_s": snap_pass})


async def probe_public(ctx: ProbeContext) -> ProbeResult:
    from app.config import settings
    if not settings.PUBLIC_API_SECRET_KEY:
        return ProbeResult(NOT_CONFIGURED, "PUBLIC_API_SECRET_KEY is not set")
    from app.services import public_client as pc
    if _idle(ctx, "public", 120) and ctx.collector and ctx.collector.is_leader:
        # Free endpoint, 1 quote, only when no real traffic in 2 min.
        try:
            client = await pc._get_async_client()
            acct = getattr(client, "_qt_account_id", None) if client else None
            if client and acct:
                from public_api_sdk import InstrumentType
                from public_api_sdk.models import OrderInstrument
                await asyncio.wait_for(client.get_quotes(
                    instruments=[OrderInstrument(symbol="SPY", type=InstrumentType.EQUITY)], account_id=acct), 8)
        except Exception:
            pass   # recorded by the meter (or reflected below)
        ctx.meter = _refresh_local(ctx)
    res = meter_result(ctx, "public", configured=True, label="Public.com", idle_note="No calls yet")
    client = pc.peek_async_client()
    if client is None and pc.async_init_retry_pending():
        res.status = DOWN
        res.detail = "Client could not sign in (retrying every 60s). " + res.detail
    elif client is not None and not getattr(client, "_qt_account_id", None):
        res.status = worst(res.status, DEGRADED)
        res.detail = "Signed in but no brokerage account id: quotes need one. " + res.detail
    res.detail = "Quotes + option chains · " + res.detail
    return res


def _refresh_local(ctx: ProbeContext) -> Dict[str, Dict[str, Any]]:
    """Merge the local meter again after an active probe made a call."""
    shared = [s for k, s in (ctx.collector.shared_meters if ctx.collector else {}).items()]
    return pm.merge([pm.meter.snapshot()] + shared, now=ctx.now())


async def _http_probe(ctx: ProbeContext, provider: str, url: str, *, method: str = "GET",
                      headers: Optional[Dict[str, str]] = None, params: Optional[Dict[str, str]] = None,
                      idle_s: float = 60) -> None:
    """One small request (recorded by the meter) when the provider has been idle."""
    if not _idle(ctx, provider, idle_s) or not (ctx.collector and ctx.collector.is_leader):
        return
    import httpx
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            await client.request(method, url, headers=headers, params=params)
    except Exception:
        pass
    ctx.meter = _refresh_local(ctx)


# Same headers as QuoteCacheService._fetch_from_yahoo_direct: without
# Accept-Language + Referer Yahoo answers 429 to every request.
_YAHOO_UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                           "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
             "Accept": "application/json", "Accept-Language": "en-US,en;q=0.9",
             "Referer": "https://finance.yahoo.com/"}


async def probe_yahoo(ctx: ProbeContext) -> ProbeResult:
    await _http_probe(ctx, "yahoo", "https://query1.finance.yahoo.com/v8/finance/chart/SPY",
                      headers=_YAHOO_UA, params={"range": "1d", "interval": "1d"}, idle_s=60)
    res = meter_result(ctx, "yahoo", configured=True, label="Yahoo")
    res.detail = "Chart API + yfinance (no key) · " + res.detail
    return res


async def probe_alpaca(ctx: ProbeContext) -> ProbeResult:
    from app.config import settings
    key, secret = settings.ALPACA_API_KEY, settings.ALPACA_SECRET_KEY
    if not (key and secret):
        return ProbeResult(NOT_CONFIGURED, "ALPACA_API_KEY / ALPACA_SECRET_KEY are not set")
    await _http_probe(ctx, "alpaca", "https://data.alpaca.markets/v2/stocks/trades/latest",
                      headers={"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret},
                      params={"symbols": "SPY", "feed": "iex"}, idle_s=60)
    res = meter_result(ctx, "alpaca", configured=True, label="Alpaca", minute_limit=200)
    res.detail = "Market data, free plan (IEX live, SIP history) · " + res.detail
    return res


async def probe_sec(ctx: ProbeContext) -> ProbeResult:
    from app.services.sec_edgar_service import SEC_HEADERS
    await _http_probe(ctx, "sec_edgar", "https://data.sec.gov/submissions/CIK0000320193.json",
                      method="HEAD", headers=dict(SEC_HEADERS), idle_s=120)
    res = meter_result(ctx, "sec_edgar", configured=True, label="SEC EDGAR", minute_limit=600)
    res.detail = "Filings + XBRL facts (free, 10 req/s fair use) · " + res.detail
    return res


async def probe_finnhub(ctx: ProbeContext) -> ProbeResult:
    from app.config import settings
    res = meter_result(ctx, "finnhub", configured=bool(settings.FINNHUB_API_KEY), label="Finnhub", minute_limit=60)
    if res.status != NOT_CONFIGURED:
        res.detail = "Free plan, 60 calls/min (all processes) · " + res.detail
    return res


def fmp_status(res: ProbeResult, breaker: Dict[str, Any], meter: Dict[str, Any], now: float) -> ProbeResult:
    """Map the FMP meter result + quota breaker to a status.

    An exhausted daily quota is "degraded" (every caller has a free fallback
    and FMP comes back at the reset), never "down". "Down" is kept for real
    outages: network errors / 5xx, or a rejected key."""
    from app.services.fmp_guard import KEY, OUTAGE, QUOTA, fmt_utc_hm, next_utc_midnight
    if res.status == NOT_CONFIGURED:
        return res
    reason = breaker.get("reason") if breaker.get("open") else None
    q = res.quota or {}
    last_err = str(meter.get("last_error") or "")
    quota_hit = reason == QUOTA or (reason is None and (
        q.get("remaining") == 0                                   # our own daily count says so
        or (res.status in (DOWN, DEGRADED) and "rate limit" in last_err)))  # FMP said so
    if quota_hit:
        resets = breaker.get("until") if reason == QUOTA and breaker.get("until") else next_utc_midnight(now)
        res.status = DEGRADED
        res.detail = f"Daily quota exhausted — fallbacks active, resets {fmt_utc_hm(resets)} UTC · " + res.detail
    elif reason == KEY:
        res.status = DOWN
        res.detail = "API key rejected — FMP paused for 1 h, fallbacks active · " + res.detail
    elif reason == OUTAGE:
        res.status = DOWN
        res.detail = (f"Unreachable ({breaker.get('detail') or 'errors'}) — paused until "
                      f"{fmt_utc_hm(breaker['until'])} UTC, fallbacks active · ") + res.detail
    elif res.status == DOWN and "not on plan" in last_err:
        res.status = DEGRADED
        res.detail = "Endpoint not on the free plan — fallbacks active · " + res.detail
    res.meta = {**(res.meta or {}), "breaker": {k: breaker.get(k) for k in
                                                 ("open", "reason", "until", "calls_today", "budget",
                                                  "cache_hits", "skipped")}}
    return res


async def probe_fmp(ctx: ProbeContext) -> ProbeResult:
    from app.config import settings
    from app.services import fmp_guard
    res = meter_result(ctx, "fmp", configured=bool(settings.FMP_API_KEY), label="FMP", day_limit=250)
    if res.status == NOT_CONFIGURED:
        return res
    try:
        breaker = await asyncio.to_thread(fmp_guard.breaker_state)
    except Exception:  # noqa: BLE001
        breaker = {}
    res = fmp_status(res, breaker, ctx.meter.get("fmp") or {}, ctx.now())
    res.detail = "Free plan, 250 calls/day (counted by QuantTrade) · " + res.detail
    return res


async def probe_twelve_data(ctx: ProbeContext) -> ProbeResult:
    from app.config import settings
    res = meter_result(ctx, "twelve_data", configured=bool(settings.TWELVEDATA_API_KEY), label="Twelve Data",
                       day_limit=800)
    if res.status != NOT_CONFIGURED:
        res.detail = "Free plan, 800 credits/day · " + res.detail
    return res


async def probe_alpha_vantage(ctx: ProbeContext) -> ProbeResult:
    from app.config import settings
    res = meter_result(ctx, "alpha_vantage", configured=bool(settings.ALPHA_VANTAGE_API_KEY),
                       label="Alpha Vantage", day_limit=25)
    if res.status != NOT_CONFIGURED:
        res.detail = "Free plan, 25 calls/day · " + res.detail
    return res


# Regular hours: the newest quote in the snapshot may be at most this old before the probe is degraded, and
# at this age (or with no usable quote at all) it is down.
SNAPSHOT_QUOTE_DEGRADED_S = 20 * 60
SNAPSHOT_QUOTE_DOWN_S = 60 * 60
SNAPSHOT_FAIL_STREAK_DEGRADED = 3
# Right after the open the previous session is shown until today's quotes cover enough of the universe
# (the first pass takes under a minute): that is normal for this long, not a fault.
SNAPSHOT_OPEN_GRACE_S = 3 * 60


def _at(epoch: float) -> datetime:
    return datetime.fromtimestamp(epoch, tz=timezone.utc)


def _iso_or_none(dt: Optional[datetime]) -> Optional[str]:
    return dt.isoformat() if dt is not None else None


async def probe_market_snapshot(ctx: ProbeContext) -> ProbeResult:
    from app.api.market import market_snapshots as svc
    from app.services import market_calendar as mc
    from app.services.market_snapshot import relabel_for_now, tick_cadence_s, latest_session_date
    now = ctx.now()
    at = _at(now)
    snap = svc._snapshot
    st = svc.status()
    tick_note = ""
    tick_alive = None
    tick_age = None if st["tick_last_at"] is None else now - st["tick_last_at"].timestamp()
    idle_not_leader = st["tick_enabled"] and st["tick_gate"] == "leader" and st["lease"] is False
    if st["tick_failed"]:
        tick_alive = False
        tick_note = f"tick failed to start ({st['tick_note']})"
    elif idle_not_leader:
        tick_alive = None       # another process holds the lease and ticks; this one is a standby
        tick_note = "tick idle: another process holds the scheduler lease"
    elif st["tick_enabled"]:
        limit = 2 * tick_cadence_s(at) + 30
        tick_alive = tick_age is not None and tick_age <= limit
        tick_note = (f"tick alive, last run {fmt_age(tick_age)} ago" if tick_alive else
                     f"tick stalled, last run {fmt_age(tick_age)} ago" if tick_age is not None else "tick stalled")
        if st["tick_note"]:
            tick_note += f" ({st['tick_note']})"
    else:
        tick_note = "tick not running in this process"
    meta: Dict[str, Any] = {"tick_alive": tick_alive, "tick_last_run_age_s": None if tick_age is None else int(tick_age),
                            "tick_running_here": st["tick_enabled"], "tick_gate": st["tick_gate"],
                            "scheduler_lease": st["lease"], "tick_failed": st["tick_failed"]}
    la, lp, ls = st["last_attempt"], st["last_pass"], st["last_success_at"]
    parts: List[str] = []
    if la:
        lat = now - la["at"].timestamp()
        what = "started a pass" if la["outcome"] == "ran" else f"refused: {la['reason']}"
        parts.append(f"last attempt {fmt_age(lat)} ago by {la['source']} ({what})")
        meta["last_attempt"] = {"at": _iso_or_none(la["at"]), "source": la["source"], "outcome": la["outcome"],
                                "reason": la["reason"]}
    else:
        parts.append("no pass attempted yet in this process")
    if ls is not None:
        parts.append(f"last successful pass {fmt_age(now - ls.timestamp())} ago")
        meta["last_success_age_s"] = int(now - ls.timestamp())
    if lp:
        parts.append(f"last pass {lp['outcome']}: stale at start {lp['stale_at_start']}, answered by batch "
                     f"{lp['answered_by_batch']}, stored {lp['stored']}, chained {lp['chained']}, "
                     f"still stale {lp['still_stale']}")
        meta["last_pass"] = {k: (_iso_or_none(v) if isinstance(v, datetime) else v) for k, v in lp.items()
                             if k != "ago_s"}
    if st["backoff_left_s"] > 0:
        parts.append(f"backoff {fmt_age(st['backoff_left_s'])} left after {st['fail_streak']} failed pass(es)")
    meta["backoff_left_s"] = st["backoff_left_s"]
    meta["fail_streak"] = st["fail_streak"]
    meta["refusals"] = st["refusals"]
    parts.append(tick_note)
    if snap is None:
        idle = ("Idle: the S&P 500 snapshot (%d symbols) is built on the first Markets page view in this process"
                % len(svc.symbols))
        status = OK
        notes = []
        if tick_alive is False:
            status = DEGRADED
            notes.append("the scheduled tick is not running")
        meta["built"] = False
        return ProbeResult(status, " · ".join([idle] + notes + [tick_note]), meta=meta)
    snap = relabel_for_now(snap, at)
    built_age = now - snap.built_at.timestamp()
    newest = snap.newest_quote_at.timestamp() if snap.newest_quote_at else None
    quote_age = None if newest is None else now - newest
    status = OK
    notes = []
    regular = mc.session_at(at) == mc.REGULAR
    if regular:
        if quote_age is None or quote_age > SNAPSHOT_QUOTE_DEGRADED_S:
            status = DEGRADED
            notes.append("quotes older than 20 min during market hours")
            if quote_age is None or quote_age > SNAPSHOT_QUOTE_DOWN_S:
                status = DOWN
        today = latest_session_date(at)
        opened = mc.session_open_at(at)
        in_grace = opened is not None and (at - opened).total_seconds() < SNAPSHOT_OPEN_GRACE_S
        if in_grace:
            pass
        elif snap.previous_session or (snap.session_date is not None and snap.session_date != today):
            status = worst(status, DEGRADED)
            notes.append(f"the ranking is the {snap.session_date} session, not today's {today}")
        elif snap.partial:
            status = worst(status, DEGRADED)
            notes.append(f"only {snap.coverage * 100:.0f}% of the universe has a quote from today's session")
        if st["fail_streak"] >= SNAPSHOT_FAIL_STREAK_DEGRADED:
            status = worst(status, DEGRADED)
            notes.append(f"{st['fail_streak']} refresh passes in a row failed")
    if tick_alive is False:
        status = worst(status, DEGRADED)
        notes.append("the scheduled tick failed to start" if st["tick_failed"] else "the scheduled tick is not running")
    detail = (f"{len(snap.rows)}/{snap.universe_size} symbols · built {fmt_age(built_age)} ago · "
              f"newest quote {fmt_age(quote_age)} old" + (" · refreshing" if st["running"] else ""))
    meta.update({"rows": len(snap.rows), "universe": snap.universe_size, "built_age_s": int(built_age),
                 "refreshing": st["running"], "session_date": snap.session_date.isoformat() if snap.session_date else None,
                 "previous_session": snap.previous_session, "partial": snap.partial,
                 "newest_quote_age_s": None if quote_age is None else int(quote_age)})
    return ProbeResult(status, " · ".join([detail] + notes + parts), last_ok_at=snap.built_at.timestamp(), meta=meta)


# ── intelligence ─────────────────────────────────────────────────────────

async def probe_news_worker(ctx: ProbeContext) -> ProbeResult:
    from app.services.news_intel import worker_health
    h = await worker_health.check(ctx.redis, now=ctx.now())
    # Stacks that ship no news-worker container (docker-compose.dev.yml) set
    # NEWS_WORKER_DEPLOYED=0: a missing heartbeat there is by design, not an
    # outage. A worker that is running anyway is still reported normally.
    # Honoured only in an explicit local/dev env, so a stray flag in production can
    # never turn a dead worker from DOWN into NOT_CONFIGURED.
    local = os.environ.get("APP_ENV", "").strip().lower() in {"development", "dev", "local"}
    if local and os.environ.get("NEWS_WORKER_DEPLOYED", "1") == "0" and not h.get("worker_alive"):
        return ProbeResult(NOT_CONFIGURED,
                           "News worker is not part of this stack (NEWS_WORKER_DEPLOYED=0); "
                           "run `python -m app.services.news_intel.worker` to ingest news locally")
    return ProbeResult(h["status"], h["detail"], last_ok_at=h.get("last_ingest_ts"),
                       latency_ms=h.get("ingest_p50_s") and h["ingest_p50_s"] * 1000,
                       meta={k: h.get(k) for k in ("worker_alive", "heartbeat_age_s", "last_ingest_age_s",
                                                   "items_1h", "items_24h", "is_leader")})


async def probe_forecast(ctx: ProbeContext) -> ProbeResult:
    from app.api import forecast as fc
    from app.services import warmup
    from app.services.redis_cache_service import cache_service
    keys = [fc._forecast_key(t) for t in fc.WARM_TICKERS]
    last_keys = [fc._last_key(t) for t in fc.WARM_TICKERS]

    async def _present(ks):
        if ctx.redis is not None:
            try:
                return [bool(v) for v in await ctx.redis.mget(ks)]
            except Exception:
                pass
        return [cache_service._fallback.get(k) is not None for k in ks]

    fresh_flags, last_flags = await _present(keys), await _present(last_keys)
    total = len(keys)
    fresh = sum(fresh_flags)
    stale = sum(1 for f, l in zip(fresh_flags, last_flags) if not f and l)   # served, being refreshed
    pending = total - fresh - stale
    served = fresh + stale
    m = pm.meter.snapshot().get("forecast_compute") or {}
    n, ok_n = m.get("recent_n") or 0, m.get("recent_ok") or 0
    warm = warmup.status()
    warm_on = os.environ.get("RUN_BACKGROUND_JOBS", "1") != "0" and os.environ.get("FORECAST_WARM", "1") != "0"
    status = OK
    notes = []
    if n >= 3 and ok_n == 0:
        # every recent fit failed: an outage only if users are not being served the previous forecast
        status = DOWN if served == 0 else DEGRADED
        notes.append(f"the last {n} fits failed ({m.get('last_error')})")
    elif n >= 5 and ok_n / n < 0.5:
        status = DEGRADED
        notes.append(f"{n - ok_n}/{n} recent fits failed")
    if warm_on and served < total * 0.5 and warm.get("ready"):
        status = worst(status, DEGRADED)
        notes.append("fewer than half of the popular tickers can be served")
    fits = f"{ok_n}/{n} recent fits OK" if n else "no fits in this process yet"
    lat = pm.percentile(sorted(m.get("recent_latency_ms") or []), 0.5)
    head = (f"{fresh} fresh · {stale} stale (served, refreshing) · {pending} pending of {total} popular tickers"
            f" · {fits}")
    lf = fc.last_failure()
    if lf:
        head += f" · last failure: {lf['type']} for {lf['ticker']} {fmt_age(time.time() - lf['at'])} ago"
    if not warm_on:
        head += " · warm loop off in this process"
    return ProbeResult(status, " · ".join([head] + notes), latency_ms=lat, last_ok_at=m.get("last_ok_at"),
                       quota=None, meta={"cached": served, "fresh": fresh, "stale": stale, "pending": pending,
                                         "popular": total, "warm": warm.get("state"),
                                         "last_failure_type": lf.get("type") if lf else None})


async def probe_ml_gate(ctx: ProbeContext) -> ProbeResult:
    def _read():
        from app.services.mlops_status import gate_status
        g = gate_status()
        latest = None
        from app.db import database
        if database.SessionLocal is not None:
            from sqlalchemy import func
            from app.models.ml_training import ModelVersion
            db = database.SessionLocal()
            try:
                latest = db.query(func.max(ModelVersion.created_at)).scalar()
            finally:
                db.close()
        return g, latest
    try:
        g, latest = await asyncio.to_thread(_read)
    except Exception as e:
        return ProbeResult(DOWN, f"ML status unreadable: {type(e).__name__}")
    latest_ts = _ts(latest)
    reg = (f"newest registry version {fmt_age(ctx.now() - latest_ts)} old" if latest_ts
           else "model registry is empty")
    gates = (f"{g.get('gates_passed')}/{g.get('gates_total')} gates" if g.get("gates_passed") is not None
             else "gate not evaluated")
    verdict = g.get("verdict") or "unknown"
    serving = "served" if g.get("promoted") else "not served (statistical forecasts are used)"
    return ProbeResult(OK, f"Verdict {verdict} · {gates} · ML model {serving} · {reg}",
                       meta={"verdict": verdict, "gates_passed": g.get("gates_passed"),
                             "gates_total": g.get("gates_total"), "promoted": g.get("promoted"),
                             "registry_latest_at": latest.isoformat() if latest else None})


async def probe_backtests(ctx: ProbeContext) -> ProbeResult:
    from app.services.backtesting import jobs
    s = jobs.manager.stats()
    now = ctx.now()
    status = OK
    notes = []
    if s["queued"] >= jobs.MAX_QUEUED:
        status = DEGRADED
        notes.append("queue is full: new runs are rejected")
    recent = s["recent_statuses"]
    if len(recent) >= 3 and all(x == "failed" for x in recent[-3:]):
        status = DEGRADED
        notes.append("the last 3 runs crashed")
    last = s.get("last")
    last_txt = (f"last run {last['status']} {fmt_age(now - last['finished'])} ago"
                + (f" in {last['duration_s']:.0f}s" if last.get("duration_s") is not None else "")
                if last else "no runs since the API started")
    detail = f"{s['running']} running · {s['queued']}/{jobs.MAX_QUEUED} queued · {last_txt}"
    last_ok = last["finished"] if last and last["status"] == "done" else s.get("last_done_at")
    return ProbeResult(status, " · ".join([detail] + notes), last_ok_at=last_ok,
                       meta={"running": s["running"], "queued": s["queued"]})


# Data integrity (nightly EOD verification) ────────────────────────────────

def data_integrity_status(run, critical: int, warning: int, now: float) -> ProbeResult:
    """ok: last run clean and recent · degraded: warnings, failed run, no run or
    a run older than 1 trading day + 3h · down: critical issues in the last run."""
    if run is None:
        return ProbeResult(DEGRADED, "No end-of-day verification run recorded yet (job: Mon-Fri 22:15 UTC)")
    from app.services.eod_verify import stale_after
    session = run.session_date
    finished = _ts(run.finished_at) or _ts(run.started_at)
    meta = {"run_id": run.id, "session_date": session.isoformat(), "run_status": run.status,
            "critical": critical, "warning": warning}
    head = f"Session {session.isoformat()} verified {fmt_age(now - finished) if finished else '?'} ago"
    stale = now > stale_after(session).timestamp()
    if run.status == "failed":
        return ProbeResult(DEGRADED, f"Last verification run for {session.isoformat()} failed: "
                           f"{(run.counts or {}).get('error', 'unknown error')}", meta=meta)
    if critical:
        return ProbeResult(DOWN, f"{head} · {critical} critical, {warning} warning issues", meta=meta)
    notes = []
    status = OK
    if warning:
        status = DEGRADED
        notes.append(f"{warning} warning issues")
    if stale:
        status = DEGRADED
        notes.append("no newer run: the nightly job may not be running")
    detail = " · ".join([head] + (notes or ["no issues"]))
    return ProbeResult(status, detail, last_ok_at=finished if status == OK else None, meta=meta)


async def probe_data_integrity(ctx: ProbeContext) -> ProbeResult:
    from app.db import database
    if database.SessionLocal is None:
        return ProbeResult(NOT_CONFIGURED, "DATABASE_URL is not set")

    def _read():
        from sqlalchemy import func
        from app.models.eod_verification import EodVerificationIssue
        from app.services.eod_verify import latest_finished_run
        db = database.SessionLocal()
        try:
            run = latest_finished_run(db)
            if run is None:
                return None, 0, 0
            rows = dict(db.query(EodVerificationIssue.severity, func.count(EodVerificationIssue.id))
                        .filter(EodVerificationIssue.run_id == run.id)
                        .group_by(EodVerificationIssue.severity).all())
            counts = run.counts or {}
            crit = int(counts.get("critical", rows.get("critical", 0)) or 0)
            warn = int(counts.get("warning", rows.get("warning", 0)) or 0)
            db.expunge(run)
            return run, crit, warn
        finally:
            db.close()

    try:
        run, crit, warn = await asyncio.to_thread(_read)
    except Exception as e:
        return ProbeResult(DOWN, f"Verification results unreadable: {type(e).__name__}")
    return data_integrity_status(run, crit, warn, ctx.now())


# Copilot ─────────────────────────────────────────────────────────────────

_LLM_CFG: Dict[str, Any] = {"at": 0.0, "chain": [], "helper": None, "down": []}


def _copilot_config(now: float) -> Dict[str, Any]:
    if now - _LLM_CFG["at"] < 30:
        return _LLM_CFG
    from app.services.agentic import bedrock_client as bc
    chain = [{"provider": c.provider, "model": c.model} for c in bc.copilot_llm_candidates()]
    down = []
    # Bedrock switched off for the chat on purpose (COPILOT_BEDROCK=0, PREFER_OPENAI=1) is not an outage.
    if bc.copilot_bedrock_allowed():
        for mid in dict.fromkeys(m for m in (bc.COPILOT_MODEL_PRIMARY, bc.COPILOT_MODEL_FALLBACK) if m):
            if not bc.bedrock_model_available(mid):
                down.append(mid)
    _LLM_CFG.update(at=now, chain=chain, down=down)
    return _LLM_CFG


def _free_model_note() -> tuple[Optional[str], Dict[str, Any]]:
    """(detail sentence, meta) for the plan-aware free-user model; (None, {}) when
    COPILOT_FREE_MODEL is unset (feature off: the row reads exactly as before)."""
    from app.services.copilot import free_brake, plan_routing as pr
    model = pr.free_model()
    if not model:
        return None, {}
    pct = pr.rollout_pct()
    brake = free_brake.state()
    text = (f"Free users: {model} for {pct}% (fallback {pr.fallback_mode()})" if pct > 0
            else f"Free users: {model} configured, rollout 0% (not in use)")
    if pct > 0 and brake.get("available") is False:
        text += " · brake state unavailable (free users stay on the normal chain until it can be read)"
    elif pct > 0 and brake.get("permanent"):
        text += f" · brake OFF until an operator resets it ({brake['reason']})"
    elif pct > 0 and brake.get("cooling_off"):
        text += (f" · brake OPEN {max(1, round(brake['seconds_left'] / 60))} min left, stage {brake['stage']} "
                 f"({brake['reason']})")
    elif pct > 0:
        text += " · brake armed"
    return text, {"model": model, "rollout_pct": pct, "fallback": pr.fallback_mode(), "brake": brake}


def synthetic_interval_s() -> float:
    return max(300.0, _env_float("COPILOT_SYNTHETIC_INTERVAL_S", 300.0))


def synthetic_enabled() -> bool:
    return os.environ.get("COPILOT_SYNTHETIC_CHECK", "1") != "0"


def _provider_of(model: Optional[str]) -> Optional[str]:
    m = (model or "").lower()
    if not m:
        return None
    if m.startswith(("us.", "eu.", "apac.", "global.", "anthropic.", "amazon.")) or ":0" in m:
        return "bedrock"
    if m.startswith("claude"):
        return "anthropic"
    if m.startswith(("gpt", "o1", "o3", "o4")):
        return "openai"
    if "/" in m:
        return "openrouter"
    return None


async def run_copilot_synthetic(ctx: ProbeContext) -> Optional[Dict[str, Any]]:
    """Tiny real completion on the cheapest configured model (guarded + metered).

    Skipped when a real Copilot request succeeded within the interval."""
    from app.services.copilot.llm_stats import stats
    s = stats.summary()
    now = ctx.now()
    if s.get("last_ok_at") and now - s["last_ok_at"] < synthetic_interval_s():
        return None
    from app.services import ai_guard
    from app.services.agentic import bedrock_client as bc
    from langchain_core.messages import HumanMessage
    t0 = time.perf_counter()
    provider = model = None
    try:
        with ai_guard.system_context("status_probe"):
            llm = bc.get_llm_haiku(streaming=False, max_tokens=8)
            resp = await asyncio.wait_for(llm.ainvoke([HumanMessage("Reply with the single word: OK")]), 30)
        meta = getattr(resp, "response_metadata", None) or {}
        model = meta.get("model_id") or meta.get("model_name") or meta.get("model")
        provider = _provider_of(model)
        text = getattr(resp, "content", "")
        ok = bool(text)
        stats.record(provider=provider, model=model, ok=ok, latency_ms=_ms(t0), synthetic=True,
                     error=None if ok else "empty answer")
    except Exception as e:
        stats.record(provider=provider, model=model, ok=False, latency_ms=_ms(t0), synthetic=True,
                     error=type(e).__name__)
    return stats.summary().get("synthetic")


async def probe_copilot(ctx: ProbeContext) -> ProbeResult:
    from app.services.copilot.llm_stats import stats
    now = ctx.now()
    try:
        cfg = await asyncio.to_thread(_copilot_config, now)
    except Exception as e:
        return ProbeResult(DOWN, f"Could not read the LLM configuration: {type(e).__name__}")
    chain = cfg["chain"]
    if not chain and not cfg["down"]:
        return ProbeResult(NOT_CONFIGURED, "No LLM provider configured (Bedrock, Anthropic, OpenAI)")
    s = stats.summary()
    syn = s.get("synthetic")
    status = OK
    notes: List[str] = []
    outcomes = s["recent_outcomes"]
    if len(outcomes) >= 3 and not any(outcomes[-3:]):
        status = DOWN
        notes.append(f"the last 3 answers failed ({s['last_error']})")
    elif s["requests"] >= 4 and (s["error_rate"] or 0) >= 0.25:
        status = DEGRADED
        notes.append(f"{round(s['error_rate'] * 100)}% of the last {s['requests']} answers failed")
    if syn and not syn["ok"] and (not s["last_ok_at"] or s["last_ok_at"] < syn["at"]):
        status = worst(status, DOWN)
        notes.append(f"health-check completion failed {fmt_age(now - syn['at'])} ago ({syn['error']})")
    if not chain:
        status = DOWN
        notes.append("every configured model is tripped by the circuit breaker")
    elif cfg["down"]:
        status = worst(status, DEGRADED)
        notes.append(f"{', '.join(cfg['down'])} unavailable; answering with {chain[0]['model']}")
    primary = f"{chain[0]['provider']} {chain[0]['model']}" if chain else "none"
    fallbacks = len(chain) - 1
    head = f"Model {primary}" + (f" (+{fallbacks} fallback{'s' if fallbacks != 1 else ''})" if fallbacks > 0 else "")
    if s["requests"]:
        head += (f" · {s['requests'] - s['errors']}/{s['requests']} recent answers OK"
                 f" · p50 {s['p50_ms']} ms · p95 {s['p95_ms']} ms")
    else:
        head += " · no Copilot traffic since the API started"
    if syn and syn["ok"]:
        head += f" · health check OK {fmt_age(now - syn['at'])} ago ({syn['latency_ms']} ms)"
    try:
        free_text, free_meta = _free_model_note()
    except Exception:  # noqa: BLE001 - the note never changes the status or breaks the probe
        free_text, free_meta = None, {}
    if free_text:
        head += " · " + free_text
    last_ok = s["last_ok_at"]
    lat = s["p50_ms"] if s["p50_ms"] is not None else (syn or {}).get("latency_ms")
    return ProbeResult(status, " · ".join([head] + notes), latency_ms=lat, last_ok_at=last_ok,
                       meta={"chain": chain, "breaker_open": cfg["down"], "requests": s["requests"],
                             "errors": s["errors"], "error_rate": s["error_rate"], "p50_ms": s["p50_ms"],
                             "p95_ms": s["p95_ms"], "first_token_p50_ms": s["first_token_p50_ms"],
                             "last_error": s["last_error"],
                             "synthetic": syn, "synthetic_enabled": synthetic_enabled(),
                             "synthetic_interval_s": synthetic_interval_s(),
                             **({"free_model": free_meta} if free_meta else {})})


async def probe_llm_provider(ctx: ProbeContext) -> ProbeResult:
    """Bedrock health from the LLM provider layer: credentials, circuit breakers
    and the outcomes of recent real calls.  Makes no model call."""
    from app.services.llm import health
    status, detail, meta = await asyncio.to_thread(health.status)
    mapped = {"ok": OK, "degraded": DEGRADED, "down": DOWN, "not_configured": NOT_CONFIGURED}[status]
    return ProbeResult(mapped, detail, meta={"region": meta.get("region"), "breakers": meta.get("breakers"),
                                             "disabled_features": meta.get("disabled_features"),
                                             "anthropic_fallback": meta.get("anthropic_fallback")})


async def probe_copilot_rag(ctx: ProbeContext) -> ProbeResult:
    """Qdrant filing index behind the copilot's filing search (count on the
    chunks collection, free).  Down = degraded, not down: filing questions are
    answered by the live BM25 fallback.  Each transition becomes an ops_events
    row through the status-snapshot loop, and the state is published as the
    CloudWatch metric QuantTrade/Copilot VectorIndexUp when enabled."""
    from app.services.copilot import vector_health as vh
    st = await asyncio.to_thread(vh.refresh, True)
    await asyncio.to_thread(publish_copilot_metric, st["status"])
    meta = {"retrieval": "qdrant_hybrid" if st["status"] == vh.OK else "bm25_live_edgar",
            "chunks": st.get("chunks")}
    if st["status"] == vh.UNCONFIGURED:
        return ProbeResult(NOT_CONFIGURED, f"QDRANT_API_KEY not set; filing search uses {vh.FALLBACK}", meta=meta)
    if st["status"] == vh.OK:
        return ProbeResult(OK, f"Qdrant index {st.get('detail')}", latency_ms=st.get("latency_ms"),
                           last_ok_at=st.get("checked_at"), meta=meta)
    since = st.get("down_since")
    age = f" for {fmt_age(ctx.now() - since)}" if since else ""
    return ProbeResult(DEGRADED, f"Qdrant unreachable{age} ({st.get('detail')}); filing search falls back to "
                                 f"{vh.FALLBACK}", latency_ms=st.get("latency_ms"), meta=meta)


_CW: Dict[str, Any] = {"client": None, "disabled": False}


def publish_copilot_metric(status: str) -> None:
    """QuantTrade/Copilot VectorIndexUp = 1 (ok) / 0 (down) for the CloudWatch
    alarm in infra/monitoring-stack.yaml.  Opt-in (COPILOT_CLOUDWATCH_METRICS=1;
    the EC2 role needs cloudwatch:PutMetricData on that namespace).  Unconfigured
    publishes nothing.  One permission error disables publishing for the process."""
    if os.environ.get("COPILOT_CLOUDWATCH_METRICS", "0") != "1" or _CW["disabled"] or status not in ("ok", "down"):
        return
    try:
        if _CW["client"] is None:
            import boto3
            _CW["client"] = boto3.client("cloudwatch", region_name=os.environ.get("CLOUDWATCH_REGION")
                                         or os.environ.get("AWS_REGION") or "us-east-2")
        _CW["client"].put_metric_data(Namespace="QuantTrade/Copilot", MetricData=[{
            "MetricName": "VectorIndexUp", "Value": 1.0 if status == "ok" else 0.0, "Unit": "Count"}])
    except Exception as e:  # noqa: BLE001
        if "AccessDenied" in str(e) or "UnauthorizedOperation" in str(e):
            _CW["disabled"] = True
        import logging
        logging.getLogger(__name__).info("copilot metric not published: %s", type(e).__name__)


# ── registry ─────────────────────────────────────────────────────────────

def _db_label() -> str:
    """Name the database by what it really is (prod: AWS RDS PostgreSQL)."""
    import os
    from urllib.parse import urlsplit
    try:
        host = (urlsplit(os.getenv("DATABASE_URL") or "").hostname or "").lower()
    except ValueError:
        host = ""
    if host.endswith(".rds.amazonaws.com"):
        return "AWS RDS PostgreSQL"
    if host.endswith(".neon.tech"):
        return "Neon PostgreSQL"
    return "PostgreSQL"


def default_probes() -> List[Probe]:
    P = Probe
    return [
        P("api", "API server", "core", 1, probe_api, timeout_s=5, critical=True,
          method="Event-loop lag + uptime of this process", can_cost=False),
        P("postgres", _db_label(), "core", 5, probe_postgres, timeout_s=5, critical=True,
          method="SELECT 1 via the app pool", can_cost=False),
        P("redis", "Redis", "core", 2, probe_redis, timeout_s=3,
          method="PING on the app's client", can_cost=False),
        P("email", "Email (Brevo)", "core", 60, probe_email, timeout_s=10, shared=True,
          method="Key check on the account endpoint (cached 15 min) + last send", can_cost=False),
        P("quote_pipeline", "Quote pipeline", "market_data", 10, probe_quote_pipeline, timeout_s=5, critical=True,
          method="Outcome of recent live quote fetches + newest row in the quote cache", can_cost=False),
        P("public", "Public.com quotes & options", "market_data", 5, probe_public, timeout_s=12, shared=True,
          method="Real traffic; 1 quote when idle 2 min (free)", can_cost=False),
        P("alpaca", "Alpaca market data", "market_data", 5, probe_alpaca, timeout_s=10, shared=True,
          method="Real traffic; latest IEX trade when idle 60s (free plan)", can_cost=False),
        P("yahoo", "Yahoo Finance", "market_data", 5, probe_yahoo, timeout_s=10, shared=True,
          method="Real traffic; 1-day SPY chart when idle 60s (free)", can_cost=False),
        P("finnhub", "Finnhub", "market_data", 2, probe_finnhub, timeout_s=2,
          method="Usage counters only (never calls)", can_cost=False),
        P("fmp", "Financial Modeling Prep", "market_data", 5, probe_fmp, timeout_s=2,
          method="Usage counters only (never calls)", can_cost=False),
        P("twelve_data", "Twelve Data", "market_data", 5, probe_twelve_data, timeout_s=2,
          method="Usage counters only (never calls)", can_cost=False),
        P("alpha_vantage", "Alpha Vantage", "market_data", 5, probe_alpha_vantage, timeout_s=2,
          method="Usage counters only (never calls)", can_cost=False),
        P("sec_edgar", "SEC EDGAR", "market_data", 10, probe_sec, timeout_s=10, shared=True,
          method="Real traffic; HEAD of one submissions file when idle 2 min (free)", can_cost=False),
        P("market_snapshot", "Market snapshot job", "market_data", 5, probe_market_snapshot, timeout_s=2,
          method="Age of the in-memory S&P 500 snapshot", can_cost=False),
        P("data_integrity", "End-of-day data verification", "market_data", 300, probe_data_integrity, timeout_s=10,
          method="Latest nightly run: bars vs a second source, ledger vs stored P&L and snapshots", can_cost=False),
        P("copilot_llm", "AI Copilot (LLM)", "intelligence", 5, probe_copilot, timeout_s=10,
          method="Ring buffer of real Copilot answers + breaker state; synthetic completion every 5 min",
          can_cost=True),
        P("bedrock_llm", "Amazon Bedrock (LLM provider layer)", "intelligence", 15, probe_llm_provider, timeout_s=3,
          method="Credentials, circuit-breaker state and recent call outcomes (never calls a model)",
          can_cost=False),
        P("copilot_rag", "AI Copilot filing index (Qdrant)", "intelligence", 60, probe_copilot_rag, timeout_s=8,
          method="Point count on the Qdrant chunks collection (free); BM25 fallback when down", can_cost=False),
        P("news_worker", "News intelligence worker", "intelligence", 15, probe_news_worker, timeout_s=8,
          method="Worker heartbeat in Redis + newest ingested item", can_cost=False),
        P("forecast", "Forecasts", "intelligence", 30, probe_forecast, timeout_s=5,
          method="Cache coverage of the 30 popular tickers + recent fit outcomes", can_cost=False),
        P("ml_gate", "ML gate / MLOps", "intelligence", 120, probe_ml_gate, timeout_s=10,
          method="Promotion gate file + newest model registry row", can_cost=False),
        P("backtests", "Backtest runner", "intelligence", 2, probe_backtests, timeout_s=2,
          method="Job manager queue depth + last job", can_cost=False),
    ]


def build_collector(app=None, redis=None):
    """Collector with every real probe plus the meter / synthetic background tasks."""
    from app.services.system_status import SystemStatusCollector
    c = SystemStatusCollector(default_probes(), redis=redis, app=app)
    c.shared_meters = {}
    role_key = f"{pm.REDIS_PREFIX}api:{os.getpid()}"

    async def meter_loop():
        while c.running:
            try:
                await pm.publish(redis, "api", os.getpid())
                snaps, daily = await pm.read_shared(redis, exclude_key=role_key)
                c.shared_meters = {str(i): s for i, s in enumerate(snaps)}
                c.ctx.meter = pm.merge([pm.meter.snapshot()] + snaps)
                c.ctx.daily = daily
            except Exception:
                pass
            await asyncio.sleep(2.0)

    async def synthetic_loop():
        await asyncio.sleep(20)
        while c.running:
            if synthetic_enabled() and c.is_leader:
                try:
                    cfg = await asyncio.to_thread(_copilot_config, time.time())
                    if cfg["chain"]:
                        await run_copilot_synthetic(c.ctx)
                except Exception:
                    pass
            await asyncio.sleep(synthetic_interval_s())

    c.add_task(meter_loop)
    c.add_task(synthetic_loop)
    return c
