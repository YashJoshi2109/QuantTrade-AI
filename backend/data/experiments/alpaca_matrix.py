"""Experiment matrix that gates a full Alpaca raw-bar backfill.

Each row asks one question of the live API through the real pipeline code
(``AlpacaRawProvider`` -> ``FetchResult`` -> ``RawPriceStore`` -> fingerprint /
registry) against a scratch SQLite database, and returns a verdict:

    pass          the purpose of the row is met by what was returned
    fail          the API answered and the answer contradicts the purpose
    inconclusive  a request needed for the verdict did not return data
    not_run       nothing was requested

Every fact in a row is something read from a response in this run. The
"expected" values (split ratios, ex-dates, rename and delisting dates) are
reference values supplied by the caller; ``DEFAULT_REFERENCE`` holds them, and
they come from general knowledge, not from a fetched source. A row that fails
may therefore mean the reference is wrong: read the facts.

GET requests only: bars, corporate actions and the read-only asset record.
The same functions run in CI against a fake transport
(tests/data/test_alpaca_experiment_matrix.py), so the row logic is tested
without the network.

Run it live with ``python scripts/alpaca_raw_experiments.py`` (needs
ALPACA_API_KEY / ALPACA_SECRET_KEY in the app configuration).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any, Dict, List, Optional, Sequence, Tuple

from data.providers.alpaca_http import BARS_PATH, CORPORATE_ACTIONS_PATH, AlpacaMarketDataHttp
from data.providers.ohlcv.alpaca import AlpacaRawFetch, AlpacaRawProvider, et_date
from data.providers.outcome import FetchStatus
from data.security_master.alias_join import check_calendar
from data.security_master.alpaca_actions import map_corporate_actions
from data.security_master.fingerprint import (FINGERPRINT_BARS, FingerprintOutcome, FingerprintStore,
                                              compare_fingerprints, compute_fingerprint)
from data.security_master.identifiers import IdentifierMapping, IdentifierType, ValidationStatus
from data.security_master.raw_prices import RawBar, RawPriceStore, bars_from_frame
from data.security_master.registry import SecurityRegistry
from data.security_master.trading_calendar import TradingCalendar

PASS, FAIL, INCONCLUSIVE, NOT_RUN = "pass", "fail", "inconclusive", "not_run"

# Reference values from general knowledge (not fetched). Dates are ISO strings.
DEFAULT_REFERENCE: Dict[str, Any] = {
    "AAPL": {"splits": [("2014-06-09", 7.0), ("2020-08-31", 4.0)]},
    "NVDA": {"splits": [("2021-07-20", 4.0), ("2024-06-10", 10.0)]},
    "MSFT": {"ex_dates": ["2024-02-14", "2024-05-15", "2024-08-15", "2024-11-21"]},
    "renames": [("FB", "META", "2022-06-09"), ("ANTM", "ELV", "2022-06-28"), ("SQ", "XYZ", "2025-01-21")],
    "failures": [
        ("SIVB", "2023-03-09", "SIVBQ", "Failed company"),
        ("FRC", "2023-04-28", "FRCB", "Failed bank"),
        ("BBBY", "2023-05-02", "BBBYQ", "Bankruptcy and ticker reuse"),
        ("TWTR", "2022-10-27", None, "Acquisition and delisting"),
    ],
    "BBBY_reuse_from": "2025-08-29",      # a different company took the ticker (reference, unverified)
    "fictional": "ZQXJV",
    "earliest_probe": ("AAPL", "2015-01-02", "2016-06-30"),
}


@dataclass
class Row:
    security: str
    purpose: str
    verdict: str = NOT_RUN
    facts: List[str] = field(default_factory=list)
    requests: List[dict] = field(default_factory=list)

    def fact(self, text: str) -> None:
        self.facts.append(text)

    def to_dict(self) -> dict:
        return {"security": self.security, "purpose": self.purpose, "verdict": self.verdict,
                "facts": list(self.facts), "requests": list(self.requests)}


def _iso(d: date) -> str:
    return d.isoformat()


def _shift(day: str, n: int) -> str:
    return _iso(date.fromisoformat(day) + timedelta(days=n))


def _bars(fetch: AlpacaRawFetch) -> List[RawBar]:
    return bars_from_frame(fetch.result.bars)[0] if fetch.result.has_data else []


def _around(bars: Sequence[RawBar], day: date) -> Tuple[Optional[RawBar], Optional[RawBar]]:
    """(last bar before ``day``, first bar on or after it)."""
    before = [b for b in bars if b.bar_date < day]
    after = [b for b in bars if b.bar_date >= day]
    return (before[-1] if before else None, after[0] if after else None)


class AlpacaExperimentMatrix:
    def __init__(self, http: AlpacaMarketDataHttp, session, *, feed: str = "sip",
                 reference: Optional[Dict[str, Any]] = None, now=None) -> None:
        self.http = http
        self.session = session
        self.feed = feed
        self.ref = dict(DEFAULT_REFERENCE, **(reference or {}))
        self.provider = AlpacaRawProvider(http, feed=feed, now=now)
        self._otc = AlpacaRawProvider(http, feed="otc", now=now)
        self.registry = SecurityRegistry(session)
        self.store = RawPriceStore(session)
        self.fingerprints = FingerprintStore(session)
        self.calendar = TradingCalendar()

    # ------------------------------------------------------------------ requests

    def raw(self, row: Row, symbol: str, start: str, end: str, *, asof: Optional[str] = None,
            provider: Optional[AlpacaRawProvider] = None) -> AlpacaRawFetch:
        """A raw fetch through the provider; the request and the response shape go on the row."""
        fetch = (provider or self.provider).fetch_raw(symbol, start, end, asof=asof, use_cache=False)
        s = fetch.summary()
        row.requests.append({
            "endpoint": BARS_PATH, "symbol": symbol, "start": start, "end": end, "feed": s["feed"],
            "adjustment": s["adjustment"], "asof": s["asof"], "http_status": s["http_status"],
            "fetch_status": s["status"], "bars": s["rows"], "first_bar": s.get("first_bar"),
            "last_bar": s.get("last_bar"), "pages": s["pages"], "pagination_complete": s["pagination_complete"],
            "detail": s["detail"],
        })
        return fetch

    def adjusted_closes(self, row: Row, symbol: str, start: str, end: str) -> Dict[date, float]:
        """Closes with ``adjustment=all`` for comparison. This does NOT go through the
        raw provider (which cannot send it) and nothing from it is stored."""
        params = {"symbols": symbol, "timeframe": "1Day", "start": f"{start}T00:00:00Z",
                  "end": f"{end}T23:59:59Z", "adjustment": "all", "feed": self.feed, "limit": 10000, "sort": "asc"}
        paged = self.http.get_pages(BARS_PATH, params, max_pages=5)
        out: Dict[date, float] = {}
        for body in paged.pages:
            for r in ((body.get("bars") or {}).get(symbol) or []):
                out[et_date(r["t"])] = float(r["c"])
        row.requests.append({"endpoint": BARS_PATH, "symbol": symbol, "start": start, "end": end,
                             "feed": self.feed, "adjustment": "all", "asof": "vendor-default",
                             "http_status": paged.last.status, "bars": len(out),
                             "pagination_complete": paged.complete, "comparison_only": True})
        return out

    def asset(self, row: Row, symbol: str) -> Optional[dict]:
        res = self.http.get_asset(symbol)
        body = res.body if isinstance(res.body, dict) else {}
        summary = {"endpoint": f"/v2/assets/{symbol}", "http_status": res.status,
                   "status": body.get("status"), "exchange": body.get("exchange"),
                   "tradable": body.get("tradable"), "name": body.get("name")}
        row.requests.append(summary)
        if res.status == 200:
            row.fact(f"assets/{symbol}: status={body.get('status')!r} exchange={body.get('exchange')!r} "
                     f"tradable={body.get('tradable')!r}")
        else:
            row.fact(f"assets/{symbol}: HTTP {res.status} {res.error}".strip())
        return body if res.status == 200 else None

    def _new_security(self, label: str) -> str:
        return self.registry.create_security("alpaca-experiment", label)

    def _store(self, security_id: str, fetch: AlpacaRawFetch):
        return self.store.append_bars(security_id, fetch.source_id, _bars(fetch),
                                      price_basis=fetch.result.price_basis, recorded_at=fetch.result.fetched_at)

    # ------------------------------------------------------------------ rows

    def split_row(self, symbol: str, purpose: str) -> Row:
        row = Row(symbol, purpose)
        splits = self.ref[symbol]["splits"]
        seen = wrong = missing = unreachable = 0
        sid = self._new_security(f"{symbol} split row")
        for ex, ratio in splits:
            day = date.fromisoformat(ex)
            fetch = self.raw(row, symbol, _shift(ex, -12), _shift(ex, 12))
            if not fetch.result.has_data:
                # An empty 200 for an old window is what "history does not reach" looks like;
                # an error or a throttle says nothing.
                if fetch.result.status is FetchStatus.EMPTY_200:
                    unreachable += 1
                else:
                    missing += 1
                row.fact(f"split {ex} {ratio:g}:1 not visible: {fetch.result.status.value} "
                         f"(HTTP {fetch.result.http_status}); no bars for {_shift(ex, -12)}..{_shift(ex, 12)}")
                continue
            self._store(sid, fetch)
            prev, at = _around(_bars(fetch), day)
            adj = self.adjusted_closes(row, symbol, _shift(ex, -12), _shift(ex, 12))
            if prev is None or at is None or prev.bar_date not in adj or at.bar_date not in adj:
                missing += 1
                row.fact(f"split {ex}: no bar on both sides of the ex-date in the window")
                continue
            raw_jump = prev.close / at.close
            adj_jump = adj[prev.bar_date] / adj[at.bar_date]
            ok = abs(raw_jump / ratio - 1) < 0.15 and abs(adj_jump - 1) < 0.15
            seen += ok
            wrong += not ok
            row.fact(f"split {ex} expected {ratio:g}:1 (reference): raw close {prev.bar_date} {prev.close:g} -> "
                     f"{at.bar_date} {at.close:g} (x{raw_jump:.3f}); adjustment=all x{adj_jump:.3f}; "
                     f"{'raw shows the unadjusted jump' if ok else 'DOES NOT match'}")
        row.verdict = FAIL if wrong else (PASS if seen and not missing else INCONCLUSIVE)
        if unreachable:
            row.fact(f"{seen} of {len(splits)} reference splits visible; {unreachable} fall where no bars are "
                     "returned (see the earliest-bar row)")
        return row

    def earliest_row(self) -> Row:
        symbol, start, end = self.ref["earliest_probe"]
        row = Row(f"{symbol} (earliest bar)", "How far back raw bars are served")
        fetch = self.raw(row, symbol, start, end)
        if fetch.result.has_data:
            first = _bars(fetch)[0].bar_date
            row.fact(f"earliest bar returned for {start}..{end}: {first} (feed {self.feed})")
            row.verdict = PASS
        else:
            row.fact(f"no bars for {start}..{end}: {fetch.result.status.value} ({fetch.result.detail})")
            row.verdict = INCONCLUSIVE
        return row

    def dividend_row(self, symbol: str = "MSFT", purpose: str = "Historical dividends") -> Row:
        row = Row(symbol, purpose)
        ex_dates = sorted(self.ref[symbol]["ex_dates"])
        start, end = _shift(ex_dates[0], -12), _shift(ex_dates[-1], 12)
        fetch = self.raw(row, symbol, start, end)
        if not fetch.result.has_data:
            row.fact(f"no raw bars: {fetch.result.status.value} ({fetch.result.detail})")
            row.verdict = INCONCLUSIVE
            return row
        self._store(self._new_security(f"{symbol} dividend row"), fetch)
        bars = _bars(fetch)
        adj = self.adjusted_closes(row, symbol, start, end)
        steps = 0
        for ex in ex_dates:
            prev, at = _around(bars, date.fromisoformat(ex))
            if not (prev and at and prev.bar_date in adj and at.bar_date in adj):
                row.fact(f"ex-date {ex}: no bar on both sides")
                continue
            f_prev, f_at = adj[prev.bar_date] / prev.close, adj[at.bar_date] / at.close
            stepped = f_at > f_prev * 1.0005
            steps += stepped
            row.fact(f"ex-date {ex} (reference): adjusted/raw close factor {f_prev:.5f} on {prev.bar_date} -> "
                     f"{f_at:.5f} on {at.bar_date}; raw is {'not ' if stepped else 'possibly '}dividend-adjusted")
        # Corporate actions for the same window.
        params = {"symbols": symbol, "types": "cash_dividend", "start": start, "end": end, "limit": 1000}
        paged = self.http.get_pages(CORPORATE_ACTIONS_PATH, params, max_pages=5)
        records = [r for body in paged.pages
                   for r in ((body.get("corporate_actions") or {}).get("cash_dividends") or [])]
        row.requests.append({"endpoint": CORPORATE_ACTIONS_PATH, **params, "http_status": paged.last.status,
                             "records": len(records), "pagination_complete": paged.complete})
        if records:
            keys = sorted({k for r in records for k in r})
            dated = [k for k in keys if k.endswith("_date")]
            announce = [k for k in keys if "declar" in k or "announc" in k]
            row.fact(f"corporate actions: {len(records)} cash dividends; date fields {dated}; "
                     f"declaration/announcement field: {announce or 'none'}")
            ex_seen = sorted(str(r.get("ex_date")) for r in records)
            row.fact(f"corporate-action ex-dates {ex_seen} vs reference {ex_dates}")
            mapped = map_corporate_actions(paged.pages, observed_on=date.fromisoformat(end) + timedelta(days=400))
            row.fact("honest known_at from the vendor: "
                     + ("yes" if announce else "no; a record seen after its ex-date is skipped by default "
                        f"({sum(mapped.skipped.values())} skipped, {len(mapped.mapped)} mapped)"))
        else:
            row.fact(f"corporate actions: no cash dividends returned (HTTP {paged.last.status} "
                     f"{paged.last.error})".strip())
        row.verdict = PASS if steps == len(ex_dates) else (FAIL if steps == 0 and adj else INCONCLUSIVE)
        return row

    def rename_row(self, old: str, new: str, change: str, purpose: str) -> Row:
        row = Row(f"{old} / {new}", purpose)
        day = date.fromisoformat(change)
        before = (_shift(change, -60), _shift(change, -1))
        after = (change, _shift(change, 45))
        got: Dict[Tuple[str, str, str], AlpacaRawFetch] = {}
        for sym in (old, new):
            for label, (s, e) in (("before", before), ("after", after)):
                for asof in (None, "-", _shift(change, -1)):
                    f = self.raw(row, sym, s, e, asof=asof)
                    got[(sym, label, f.asof)] = f
                    row.fact(f"{sym} {label} the change, asof={f.asof}: {f.result.status.value}"
                             + (f", {len(f.result.bars)} bars {_bars(f)[0].bar_date}..{_bars(f)[-1].bar_date}"
                                if f.result.has_data else ""))

        old_pre = got[(old, "before", "-")]
        new_post = got[(new, "after", "-")]
        new_pre_mapped = got[(new, "before", "vendor-default")]
        if not (old_pre.result.has_data and new_post.result.has_data):
            row.fact("cannot join: the old symbol before the change or the new symbol after it returned no bars "
                     "with asof='-'")
            row.verdict = INCONCLUSIVE
            return row
        a, b = _bars(old_pre), _bars(new_post)
        overlap = {x.bar_date for x in a} & {x.bar_date for x in b}
        gap = (b[0].bar_date - a[-1].bar_date).days
        # The same adjacency rule the rename reconciliation workflow uses (trading sessions, not days).
        adjacency = check_calendar([x.bar_date for x in a], [x.bar_date for x in b], self.calendar.on_or_after(day),
                                   self.calendar)
        joined = not overlap and adjacency.passed
        row.fact(f"join with asof='-': {old} ends {a[-1].bar_date}, {new} starts {b[0].bar_date} "
                 f"(gap {gap} calendar days, {len(overlap)} overlapping dates): "
                 f"{'continuous' if joined else 'NOT continuous'} ({adjacency.reason})")

        # Same security across the rename: one ID, the fingerprint must corroborate.
        sid = self._new_security(f"{old}->{new}")
        self._store(sid, old_pre)
        first = self.fingerprints.verify_or_register(sid, old_pre.source_id, a)
        if not first.registered:
            row.fact(f"fingerprint not registered from {old}: {first.reason}")
            row.verdict = INCONCLUSIVE if joined else FAIL
            return row
        self._store(sid, new_post)
        stored = self.store.get_bars(sid, old_pre.source_id)
        row.fact(f"one security holds {len(stored)} raw bars {stored[0].bar_date}..{stored[-1].bar_date}")
        if new_pre_mapped.result.has_data:
            check = self.fingerprints.verify_or_register(sid, new_pre_mapped.source_id, _bars(new_pre_mapped))
            row.fact(f"fingerprint of {old}'s bars vs the same dates requested as {new} (default asof): "
                     f"{check.outcome.value} ({check.reason}); flagged={check.flagged}")
            fp_ok = check.outcome is FingerprintOutcome.MATCH
            if check.flagged:
                row.verdict = FAIL
                return row
        else:
            row.fact(f"{new} with the default asof returned no bars before the change "
                     f"({new_pre_mapped.result.status.value}): history is reachable only under {old} with asof='-'")
            fp_ok = True  # nothing contradicts; the stored fingerprint is from the old symbol's own bars
        row.verdict = PASS if (joined and fp_ok) else FAIL
        return row

    def failure_row(self, symbol: str, last_day: str, otc_symbol: Optional[str], purpose: str) -> Row:
        row = Row(symbol, purpose)
        fetches = [self.raw(row, symbol, _shift(last_day, -45), _shift(last_day, 30), asof=asof)
                   for asof in (None, "-", last_day)]
        # Judge the symbol as it was on its last day (asof pinned, else unmapped). The
        # default asof interprets the symbol today, when it may belong to someone else.
        default, unmapped, pinned = fetches
        best = next((f for f in (pinned, unmapped) if f.result.has_data), None)
        for f in fetches:
            if f.result.has_data:
                last = _bars(f)[-1]
                row.fact(f"asof={f.asof}: {len(f.result.bars)} bars, last {last.bar_date} close {last.close:g} "
                         f"(reference last trading day {last_day})")
            else:
                row.fact(f"asof={f.asof}: {f.result.status.value} (HTTP {f.result.http_status})")
        after = self.raw(row, symbol, _shift(last_day, 31), _shift(last_day, 120), asof="-")
        row.fact(f"after the last bar (asof='-'): {after.result.status.value} (HTTP {after.result.http_status})"
                 + (f", {len(after.result.bars)} bars from {_bars(after)[0].bar_date}"
                    if after.result.has_data else ""))
        if otc_symbol:
            for prov in (self.provider, self._otc):
                f = self.raw(row, otc_symbol, last_day, _shift(last_day, 200), asof="-", provider=prov)
                row.fact(f"OTC symbol {otc_symbol} on feed {prov.feed}: {f.result.status.value} "
                         f"(HTTP {f.result.http_status})"
                         + (f", {len(f.result.bars)} bars {_bars(f)[0].bar_date}..{_bars(f)[-1].bar_date}"
                            if f.result.has_data else f" {f.result.detail[:80]}"))
            self.asset(row, otc_symbol)
        self.asset(row, symbol)
        if best is not None and default.result.has_data:
            d_last, b_last = _bars(default)[-1], _bars(best)[-1]
            if (d_last.bar_date, d_last.close) != (b_last.bar_date, b_last.close):
                row.fact(f"the default asof returns a DIFFERENT series for the same dates (last {d_last.bar_date} "
                         f"close {d_last.close:g}): pin asof for this symbol, never use the default")
        elif best is not None:
            row.fact(f"the default asof returns no bars ({default.result.status.value}); the history is "
                     "reachable only with asof pinned or skipped")
        elif default.result.has_data:
            row.fact("only the default asof returned bars; whose bars they are is not established")
        if best is None:
            errors = any(f.result.status in (FetchStatus.ERROR, FetchStatus.RATE_LIMITED) for f in fetches)
            row.verdict = INCONCLUSIVE if errors else FAIL
            return row
        sid = self._new_security(f"{symbol} failure row")
        self._store(sid, best)
        last = _bars(best)[-1].bar_date
        row.verdict = PASS if abs((last - date.fromisoformat(last_day)).days) <= 7 else FAIL
        return row

    def reuse_row(self, symbol: str = "BBBY") -> Row:
        """Does one request for a reused ticker mix two companies, and does the pipeline keep them apart?"""
        row = Row(f"{symbol} (ticker reuse)", "Ticker reuse must not merge two companies")
        old_last = next(f[1] for f in self.ref["failures"] if f[0] == symbol)
        reuse_from = self.ref[f"{symbol}_reuse_from"]
        start, end = _shift(old_last, -200), _shift(reuse_from, 120)
        eras: Dict[str, Tuple[List[RawBar], List[RawBar]]] = {}
        for asof in (None, "-"):
            f = self.raw(row, symbol, start, end, asof=asof)
            if not f.result.has_data:
                row.fact(f"asof={f.asof}: {f.result.status.value} (HTTP {f.result.http_status})")
                continue
            bars = _bars(f)
            cut = max(range(1, len(bars)), key=lambda i: (bars[i].bar_date - bars[i - 1].bar_date).days,
                      default=None) if len(bars) > 1 else None
            gap = (bars[cut].bar_date - bars[cut - 1].bar_date).days if cut else 0
            if cut and gap > 30:
                eras[f.asof] = (bars[:cut], bars[cut:])
                row.fact(f"asof={f.asof}: ONE response holds two eras: {bars[0].bar_date}..{bars[cut - 1].bar_date} "
                         f"({cut} bars) and {bars[cut].bar_date}..{bars[-1].bar_date} ({len(bars) - cut} bars), "
                         f"{gap} days apart: the request mixes the two companies")
            else:
                row.fact(f"asof={f.asof}: one era only, {bars[0].bar_date}..{bars[-1].bar_date} ({len(bars)} bars)")
        for label, (a, b) in eras.items():
            cmp = compare_fingerprints(compute_fingerprint(a, self.provider.source_id),
                                       compute_fingerprint(b, self.provider.source_id))
            row.fact(f"asof={label}: fingerprint of the first {FINGERPRINT_BARS} bars of each era: "
                     f"{cmp.outcome.value} ({cmp.reason})")

        # The security master keeps them apart by dated ticker mappings; this part needs no vendor.
        s_old, s_new = self._new_security(f"{symbol} original"), self._new_security(f"{symbol} reused")
        d_old, d_new = date.fromisoformat(old_last), date.fromisoformat(reuse_from)
        for sid, vf, vt in ((s_old, None, d_old), (s_new, d_new, None)):
            self.registry.add_mapping(sid, IdentifierMapping(
                subject_key=f"experiment:{sid}", id_type=IdentifierType.TICKER, value=symbol,
                known_at=vt or vf, source="alpaca-experiment", validation_status=ValidationStatus.VALIDATED,
                valid_from=vf, valid_to=vt))
        r_old = self.registry.resolve(IdentifierType.TICKER, symbol, d_old - timedelta(days=30))
        r_new = self.registry.resolve(IdentifierType.TICKER, symbol, d_new + timedelta(days=30))
        r_mid = self.registry.resolve(IdentifierType.TICKER, symbol, d_old + timedelta(days=60))
        apart = (r_old.security_id == s_old and r_new.security_id == s_new and not r_mid.resolved)
        row.fact(f"registry: {symbol} resolves to {r_old.security_id} before, {r_new.security_id} after, and "
                 f"{r_mid.outcome.value} ({r_mid.reason_code}) in between: "
                 f"{'two securities kept apart' if apart else 'NOT kept apart'}")
        from data.ingestion.alpaca_raw import AlpacaRawIngestion, RawIngestTarget

        ingest = AlpacaRawIngestion(self.session, self.provider, max_span_days=2000).run([RawIngestTarget(symbol)], start, end)
        state = ingest.outcomes[0].state
        row.fact(f"bounded ingest of {symbol} across both eras: {state} ({ingest.outcomes[0].detail[:90]})")
        refused = state == "unresolved_security"
        if not apart or not refused:
            row.verdict = FAIL
        elif not eras and not any(r.get("fetch_status") == "data" for r in row.requests):
            row.verdict = INCONCLUSIVE
        else:
            row.verdict = PASS
        return row

    def fictional_row(self, delisted_symbol: str = "TWTR") -> Row:
        symbol = self.ref["fictional"]
        row = Row(f"{symbol} (fictional)", "Empty response handling")
        f = self.raw(row, symbol, "2024-01-02", "2024-03-28")
        res = f.result
        body = f.responses[0] if f.responses else None
        row.fact(f"fictional {symbol}: HTTP {res.http_status} -> FetchStatus.{res.status.name}; "
                 f"retryable={res.retryable}; confirmed_absent_at_vendor={res.confirmed_absent_at_vendor}"
                 + (f"; body {body!r}"[:120] if body else f"; {res.detail[:120]}"))
        last = next(x[1] for x in self.ref["failures"] if x[0] == delisted_symbol)
        d = self.raw(row, delisted_symbol, _shift(last, 31), _shift(last, 120), asof="-")
        row.fact(f"real but delisted {delisted_symbol} after its last day: HTTP {d.result.http_status} -> "
                 f"FetchStatus.{d.result.status.name}")
        same = (res.status, res.http_status) == (d.result.status, d.result.http_status)
        row.fact("bars endpoint: a fictional symbol and a delisted one "
                 + ("return the same thing and cannot be told apart" if same else "return different outcomes"))
        a_fake, a_real = self.asset(row, symbol), self.asset(row, delisted_symbol)
        row.fact("assets endpoint: " + ("tells them apart (record for the delisted one, none for the fictional)"
                                         if (a_real and not a_fake) else "does not tell them apart in this run"))
        expected = {200: FetchStatus.EMPTY_200, 404: FetchStatus.NOT_FOUND, 429: FetchStatus.RATE_LIMITED}
        if res.http_status in expected:
            row.verdict = PASS if res.status is expected[res.http_status] else FAIL
        else:
            row.verdict = INCONCLUSIVE
        return row

    # ------------------------------------------------------------------ all

    def run_all(self) -> List[Row]:
        rows = [
            self.split_row("AAPL", "Historical stock splits"),
            self.earliest_row(),
            self.split_row("NVDA", "Recent stock splits and raw price verification"),
            self.dividend_row("MSFT", "Historical dividends"),
        ]
        purposes = {"FB": "Ticker change", "ANTM": "Historical identity continuity", "SQ": "Recent ticker change"}
        for old, new, change in self.ref["renames"]:
            rows.append(self.rename_row(old, new, change, purposes.get(old, "Ticker change")))
        for symbol, last_day, otc, purpose in self.ref["failures"]:
            rows.append(self.failure_row(symbol, last_day, otc, purpose))
        rows.append(self.reuse_row("BBBY"))
        rows.append(self.fictional_row())
        return rows


def scratch_session(path: Optional[str] = None):
    """A SQLite database holding only the security-master tables. Never a real database."""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from app.db.database import Base
    from app.models.security_master import SECURITY_MASTER_TABLES

    engine = create_engine(f"sqlite:///{path}" if path else "sqlite://")
    Base.metadata.create_all(engine, tables=[m.__table__ for m in SECURITY_MASTER_TABLES])
    return sessionmaker(bind=engine)()


def to_markdown(rows: Sequence[Row]) -> str:
    out = ["| Security | Purpose | Verdict | Facts (measured in this run) |", "|---|---|---|---|"]
    for r in rows:
        facts = "<br>".join(f.replace("|", "\\|") for f in r.facts) or "-"
        out.append(f"| {r.security} | {r.purpose} | {r.verdict} | {facts} |")
    return "\n".join(out)
