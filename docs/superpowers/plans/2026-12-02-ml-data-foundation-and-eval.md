# ML data foundation and evaluation harness: implementation plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task by task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Phase 1 builds a survivorship-free, point-in-time research dataset from Alpaca SIP daily bars (2016 onward): a security master keyed by a bar fingerprint, raw bars plus corporate actions, a point-in-time total return index, exit values for delisted names, a monthly top-1,000 liquidity universe that includes later-delisted names, loud quality checks and a dataset version hash. Phase 2 builds the evaluation harness: a label with next-session fills and delisting returns and no label filtering, a spread and impact cost model, 20-offset backtests against an equal-weight universe, seed-averaged predictions, a baseline suite, a trial registry with a deflated Sharpe haircut, a gate fixed in a committed pre-registration file, and a single promotion authority.

**Architecture:** A thin Alpaca client and EDGAR/OpenFIGI adapters feed `backend/ml/foundation/`, which writes parquet tables under `<PitStore root>/foundation/` (the existing `ml.pit_store.PitStore`, mirrored to S3) through a resumable backfill run from GitHub Actions or the owner's machine, never from the web process. `backend/ml/eval/` reads those tables, reuses the existing feature code, walk-forward folds and statistics, and publishes its verdict into `backend/app/services/ml_promotion_status.json`, which is the only promotion authority; the Lambda becomes a staging-only registrar.

**Tech stack:** Python 3.12, pandas >= 2.2, pyarrow, numpy, scipy, LightGBM 4 (all already in `backend/requirements.txt`), httpx 0.25.2 (`httpx.MockTransport` for tests), pytest. No new dependencies. GitHub Actions for the backfill. Storage: local parquet plus `s3://quanttrade-ml-artifacts-208638972407/pit-store/`.

**Spec:** `docs/superpowers/specs/2026-12-02-ml-data-foundation-and-eval-design.md` (section numbers below refer to it).

## Global Constraints

- No module under `backend/app/` imports `ml.foundation` or `ml.eval` (Task 9 adds a test).
- Every test runs without network. Alpaca, EDGAR and OpenFIGI are reached only through `AlpacaSource`, `EdgarSource` and `FigiSource`; tests use the fakes in `backend/tests/ml/ml_fakes.py` and the fixtures in `backend/tests/ml/fixtures/`. HTTP clients are tested with `httpx.MockTransport`.
- Never read or print a `.env` file. Credentials come only from the environment variables `ALPACA_API_KEY`, `ALPACA_SECRET_KEY`, `ALPACA_BASE_URL`, `OPENFIGI_API_KEY`; they are never logged, written to disk, or put in fixtures.
- Never read the production `price_bars` table. Never run research or backfill code inside the API process.
- All research data goes through `PitStore` under `foundation/` and `trials/`. Date columns are tz-naive `datetime64[ns]` at midnight (ET session date). Sessions are SPY's raw bar dates.
- Run tests from `backend/` with `PYTHONPATH=.` (as `.github/workflows/ml-tests.yml` does): `cd backend && python -m pytest tests/ml/<file> -q`.
- Commit with `git -c user.name="Yash Joshi" commit -m "<message>"`. No `Co-Authored-By` line and no "Generated with" line in any commit, file or PR text.
- Fixture files stay under 200 KB each and contain no credentials.
- Each task leaves `python -m pytest tests/ml -q` green.

## Review Focus

1. **Reused and renamed tickers** (FB is Meta until 2022-06-08 and an ETF later; BBBY is Bed Bath & Beyond until 2023-05-02 and a later owner after). Expected: every bars request carries the probe's `asof`; fingerprints merge `(FB, 2021-06-01)` with `(META, none)` and keep `(FB, none)` separate; ticker ranges for one symbol never overlap.
2. **Exit timing edges**: merger effective on the last bar day (ATVI 2023-10-13), effective the next day (TWTR 2022-10-28), no corporate action (FRC), exit on the entry session (unfilled order), last bar within 10 sessions of `data_end` (pending, no exit). Expected values in Tasks 7 and 11.
3. **Corporate-action quirks**: split ex-date on a non-session, split and dividend on the same day, reverse splits, duplicate records, actions missing before 2020. Expected: roll to next bar, combined factor, `S x (C + D) / C_prev`, smallest `ca_id` kept, vendor-copy checks fail loudly.
4. **API failure modes**: 429 with and without `Retry-After`, 404/422 versus 5xx, `next_page_token` pagination, interruption mid-run, empty versus error. Expected: paced retries, `empty` only for 404/422/no bars, resumed runs give the same dataset version.
5. **Window edges**: rows in the last 21 sessions (label `NaN`), securities with fewer than 20 bars (fingerprint over all bars), months with fewer than `top_n` eligible names, the first formation date 2016-12-30, the 26-session purge gap.

## File map

```
backend/data/providers/alpaca/__init__.py, client.py
backend/ml/foundation/__init__.py, schema.py, corp_actions.py, edgar.py, openfigi.py, secmaster.py,
    bars.py, version.py, backfill.py, adjust.py, exits.py, universe.py, quality.py, acceptance.py,
    record_fixtures.py
backend/ml/eval/__init__.py, labels.py, panel.py, costs.py, backtest.py, walkforward.py,
    baseline_suite.py, trials.py, prereg.py, gate.py, harness.py, prereg/gate_v3.json (owner)
backend/tests/ml/ml_fakes.py, ml_synthetic.py
backend/tests/ml/fixtures/alpaca/{assets,bars,corporate_actions}.json
backend/tests/ml/fixtures/edgar/{company_tickers_exchange.json,fsds_sub.csv,form_2023q1.idx,f13.csv}
backend/tests/ml/fixtures/openfigi/mapping.json
backend/tests/ml/test_alpaca_client.py, test_fixtures_alpaca.py, test_foundation_sources.py,
    test_secmaster.py, test_foundation_backfill.py, test_adjust_exits.py, test_universe.py,
    test_foundation_quality.py, test_eval_labels.py, test_eval_backtest.py,
    test_eval_walkforward.py, test_trials.py, test_gate_v3.py, test_promotion_authority.py
.github/workflows/ml-foundation-backfill.yml (new), .github/workflows/ml-tests.yml (modify)
infra/lambdas/ml_auto_promote/handler.py, infra/lambdas/tests/test_auto_promote.py,
    infra/ml-pipeline-stack.yaml, backend/app/api/ml_runs.py (modify)
```

Tasks needing the owner (credentials, a real run, cost or a signature): **3, 10, 17**. All others are engineer tasks.

---

### Task 1: Alpaca research client

**Files:**
- Create: `backend/data/providers/alpaca/__init__.py`, `backend/data/providers/alpaca/client.py`, `backend/tests/ml/test_alpaca_client.py`

**Interfaces:**
- Consumes: `httpx` (pinned 0.25.2).
- Produces:
  - `ALPACA_DATA_URL = "https://data.alpaca.markets"`
  - `class AlpacaError(Exception)` with attributes `status: int`, `path: str`; `class AlpacaRateLimited(AlpacaError)`
  - `class AlpacaSource(typing.Protocol)`:
    - `daily_bars(self, symbol: str, *, start: date, end: date, adjustment: str, asof: date | None) -> list[dict]`
    - `corporate_actions(self, *, types: Sequence[str], start: date, end: date) -> dict[str, list[dict]]`
    - `assets(self, *, status: str) -> list[dict]`
  - `class AlpacaResearchClient` (implements `AlpacaSource`): `__init__(self, key_id: str, secret_key: str, *, trading_url: str, data_url: str = ALPACA_DATA_URL, requests_per_minute: int | None = 150, max_retries: int = 5, timeout_s: float = 30.0, transport: httpx.BaseTransport | None = None, sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic)`; properties `request_count: int`, `last_rate_limit_headers: dict[str, str]`.
  - `def bar_date(t: str) -> pd.Timestamp` (UTC ISO timestamp to tz-naive ET session date).
  - `def client_from_env(requests_per_minute: int | None = None) -> AlpacaResearchClient` (reads `ALPACA_API_KEY`, `ALPACA_SECRET_KEY`, `ALPACA_BASE_URL` default `https://paper-api.alpaca.markets`, `ALPACA_RESEARCH_RPM` default 150).

- [ ] **Step 1: Write the failing tests** in `backend/tests/ml/test_alpaca_client.py`:

```python
import logging
from datetime import date

import httpx
import pandas as pd
import pytest

from data.providers.alpaca.client import AlpacaError, AlpacaRateLimited, AlpacaResearchClient, bar_date

S, E = date(2016, 1, 1), date(2026, 11, 30)


def _bar(day):
    return {"t": f"{day}T05:00:00Z", "o": 1.0, "h": 1.0, "l": 1.0, "c": 1.0, "v": 10}


def _client(handler, sleeps, rpm=None, clock=lambda: 0.0):
    return AlpacaResearchClient("key-abc", "secret-xyz", trading_url="https://paper-api.alpaca.markets",
                                requests_per_minute=rpm, transport=httpx.MockTransport(handler),
                                sleep=sleeps.append, clock=clock)


def test_daily_bars_sends_asof_and_paginates():
    seen = []

    def handler(req):
        seen.append(req)
        if "page_token" not in req.url.params:
            return httpx.Response(200, json={"bars": [_bar("2016-01-04"), _bar("2016-01-05")], "next_page_token": "p2"})
        return httpx.Response(200, json={"bars": [_bar("2016-01-06")], "next_page_token": None})

    bars = _client(handler, []).daily_bars("FB", start=S, end=E, adjustment="raw", asof=date(2021, 6, 1))
    assert [b["t"][:10] for b in bars] == ["2016-01-04", "2016-01-05", "2016-01-06"]
    p = seen[0].url.params
    assert seen[0].url.path == "/v2/stocks/FB/bars"
    assert (p["timeframe"], p["feed"], p["adjustment"], p["limit"], p["asof"]) == ("1Day", "sip", "raw", "10000", "2021-06-01")
    assert (p["start"], p["end"]) == ("2016-01-01", "2026-12-01")
    assert seen[1].url.params["page_token"] == "p2"
    assert seen[0].headers["APCA-API-KEY-ID"] == "key-abc"


def test_daily_bars_omits_asof_and_drops_bars_after_end():
    def handler(req):
        assert "asof" not in req.url.params
        return httpx.Response(200, json={"bars": [_bar("2026-11-30"), _bar("2026-12-01")], "next_page_token": None})

    bars = _client(handler, []).daily_bars("META", start=S, end=E, adjustment="raw", asof=None)
    assert [b["t"][:10] for b in bars] == ["2026-11-30"]


def test_404_and_422_are_empty_other_4xx_raise():
    codes = iter([404, 422, 403])
    c = _client(lambda req: httpx.Response(next(codes), json={"message": "x"}), [])
    assert c.daily_bars("ZZZQ", start=S, end=E, adjustment="raw", asof=None) == []
    assert c.daily_bars("ZZZQ", start=S, end=E, adjustment="raw", asof=None) == []
    with pytest.raises(AlpacaError) as ei:
        c.daily_bars("ZZZQ", start=S, end=E, adjustment="raw", asof=None)
    assert ei.value.status == 403


def test_429_honours_retry_after():
    codes = iter([httpx.Response(429, headers={"Retry-After": "3"}), httpx.Response(200, json={"bars": [], "next_page_token": None})])
    sleeps = []
    c = _client(lambda req: next(codes), sleeps)
    assert c.daily_bars("FB", start=S, end=E, adjustment="raw", asof=None) == []
    assert sleeps == [3.0] and c.request_count == 2


def test_gives_up_after_five_retries_with_backoff():
    sleeps = []
    c = _client(lambda req: httpx.Response(503), sleeps)
    with pytest.raises(AlpacaError):
        c.assets(status="inactive")
    assert sleeps == [1.0, 2.0, 4.0, 8.0, 16.0] and c.request_count == 6
    c429 = _client(lambda req: httpx.Response(429), [])
    with pytest.raises(AlpacaRateLimited):
        c429.assets(status="inactive")


def test_pacing_spaces_request_starts():
    sleeps = []
    c = _client(lambda req: httpx.Response(200, json=[]), sleeps, rpm=60, clock=lambda: 100.0)
    c.assets(status="active")
    c.assets(status="inactive")
    assert sleeps == [1.0]


def test_assets_and_corporate_actions_requests():
    seen = []

    def handler(req):
        seen.append(req)
        if req.url.path == "/v2/assets":
            return httpx.Response(200, json=[{"id": "a1", "symbol": "XLNX", "status": "inactive"}])
        if "page_token" not in req.url.params:
            return httpx.Response(200, json={"corporate_actions": {"cash_mergers": [{"id": "c1"}]}, "next_page_token": "n"})
        return httpx.Response(200, json={"corporate_actions": {"cash_mergers": [{"id": "c2"}], "forward_splits": [{"id": "c3"}]}, "next_page_token": None})

    c = _client(handler, [])
    assert c.assets(status="inactive")[0]["symbol"] == "XLNX"
    assert seen[0].url.params["status"] == "inactive" and seen[0].url.params["asset_class"] == "us_equity"
    ca = c.corporate_actions(types=["cash_mergers", "forward_splits"], start=date(2022, 10, 1), end=date(2022, 12, 31))
    assert {k: [r["id"] for r in v] for k, v in ca.items()} == {"cash_mergers": ["c1", "c2"], "forward_splits": ["c3"]}
    assert seen[1].url.path == "/v1/corporate-actions"
    assert seen[1].url.params["types"] == "cash_mergers,forward_splits"


def test_secret_never_logged(caplog):
    caplog.set_level(logging.DEBUG)
    codes = iter([httpx.Response(500), httpx.Response(200, json=[])])
    _client(lambda req: next(codes), []).assets(status="active")
    assert "secret-xyz" not in caplog.text


def test_bar_date_is_et_session_date():
    assert bar_date("2024-06-10T04:00:00Z") == pd.Timestamp("2024-06-10")
    assert bar_date("2016-01-04T05:00:00Z") == pd.Timestamp("2016-01-04")
```

- [ ] **Step 2:** Run `cd backend && python -m pytest tests/ml/test_alpaca_client.py -q`. Expected: FAIL (`ModuleNotFoundError: data.providers.alpaca`).
- [ ] **Step 3:** Implement `client.py` per spec 7.1 and 7.12: pacing before every request start (`wait = last_start + 60 / rpm - clock()`), retry rules (429: `Retry-After` else 1, 2, 4, 8, 16; 5xx and `httpx.TransportError`: same backoff; 404/422 on bars: `[]`; other 4xx: `AlpacaError`), pagination merge, `end + 1 day` and post-filter by `bar_date`, assets from `trading_url + "/v2/assets"` with `asset_class=us_equity`, corporate actions from `data_url + "/v1/corporate-actions"` with `limit=1000`. Log only path and status, never headers.
- [ ] **Step 4:** Run the tests again. Expected: PASS.
- [ ] **Step 5:** Commit: `git add backend/data/providers/alpaca backend/tests/ml/test_alpaca_client.py && git -c user.name="Yash Joshi" commit -m "feat(ml-data): Alpaca research client with asof, paging, pacing and retries"`.

---

### Task 2: Fixtures, fakes and the fixture recorder

**Files:**
- Create: `backend/tests/ml/fixtures/alpaca/assets.json`, `backend/tests/ml/fixtures/alpaca/bars.json`, `backend/tests/ml/fixtures/alpaca/corporate_actions.json`, `backend/tests/ml/ml_fakes.py`, `backend/ml/foundation/__init__.py`, `backend/ml/foundation/record_fixtures.py`, `backend/tests/ml/test_fixtures_alpaca.py`

**Fixture format** (all three files): `{"provenance": "hand-built" | "recorded", "recorded_at": "YYYY-MM-DD" | null, ...}`.
- `assets.json`: `{"active": [asset...], "inactive": [asset...]}` with asset fields `id, symbol, name, exchange, status, cusip, tradable`. Active: META (Meta Platforms, Inc., NASDAQ, `30303M102`), FB (an ETF, ARCA, cusip `00000FB01`), BBBY (later owner, NASDAQ, cusip `00000BB01`), NVDA (`67066G104`), SPY (`78462F103`, ARCA). Inactive: XLNX (`983919101`, NASDAQ), ZZZQ (OTC, cusip `00000ZZ01`, no bars).
- `bars.json`: `{"series": {name: [bar...]}, "requests": [{"symbol", "asof" (ISO or null), "adjustment", "series"}]}`. Bars use Alpaca fields `t, o, h, l, c, v, n, vw`. Every series has its first 22 bars from its first date, the event windows below, and its last bar. Values marked V are verified facts (spec section 2); all other prices are hand-built.

| series | first bar | windows kept | last bar | requests mapped to it |
|---|---|---|---|---|
| `meta` | 2016-01-04 | 2022-06-07..2022-06-10 | 2026-11-27, close 633.47 (V) | `META@none raw`, `FB@2021-06-01 raw` (V), `FB@2022-06-08 raw`, `META@2022-06-09 raw` |
| `fb_etf` | 2018-12-20 | none | 2026-11-27, close 44.07 (V) | `FB@none raw` (V) |
| `bbby_orig` | 2016-01-04 | 2023-04-28..2023-05-02 | 2023-05-02, close 0.0751 (V) | `BBBY@2022-06-01 raw` (V), `BBBY@2023-05-02 raw`, `BBBYQ@2023-05-03 raw` |
| `bbby_later` | 2016-01-04 | none | 2026-08-14 (V date) | `BBBY@none raw` (V) |
| `twtr` | 2016-01-04 | 2022-10-25..2022-10-27, close 53.70 on 2022-10-27 | 2022-10-27 (V date) | `TWTR@2022-10-27 raw` |
| `atvi` | 2016-01-04 | 2023-10-11..2023-10-13, close 94.40 on 2023-10-13 | 2023-10-13 (V date) | `ATVI@2023-10-12 raw` |
| `frc` | 2016-01-04 | 2023-04-26..2023-04-28 | 2023-04-28, close 3.51 (V) | `FRC@2023-03-31 raw`, `FRC@none raw` |
| `sivb` | 2016-01-04 | 2023-03-07..2023-03-09 | 2023-03-09 (V date) | `SIVB@2022-12-31 raw` |
| `xlnx` | 2016-01-04 | 2022-02-09..2022-02-11 | 2022-02-11 (V date) | `XLNX@none raw` |
| `nvda_raw` | 2016-01-04 | 2024-06-06, 2024-06-07 close 1208.88 (V), 2024-06-10 close 121.79 (V), 2024-06-11 | 2026-11-27 | `NVDA@none raw` |
| `nvda_all` | same dates as `nvda_raw` | 2024-06-07 close 120.35 (V), 2024-06-10 close 121.25 (V) | 2026-11-27 | `NVDA@none all` |
| `spy` | 2016-01-04 | every session from 3 sessions before to 3 sessions after each event date in this table | 2026-11-27 | `SPY@none raw` |

  For every raw request listed above except NVDA's, the same request with `"adjustment": "all"` maps to the same series (no adjustments in those windows); NVDA's `all` request maps to `nvda_all`.
- `corporate_actions.json`: `{"corporate_actions": {type: [record...]}}` with `cash_mergers` TWTR (`acquiree_symbol "TWTR"`, `acquiree_cusip "90184L102"`, `effective_date "2022-10-28"`, `rate 54.2`, V) and ATVI (`"00507V109"`, `"2023-10-13"`, `95`, V); `forward_splits` NVDA (`new_rate 10`, `old_rate 1`, `ex_date "2024-06-10"`, cusip `67066G104`); `cash_dividends` NVDA (`rate 0.01`, `ex_date "2024-06-11"`); `name_changes` FB to META (`old_symbol "FB"`, `new_symbol "META"`, `old_cusip "30303M102"`, `new_cusip "30303M102"`, `process_date "2022-06-09"`) and BBBY to BBBYQ (`process_date "2023-05-03"`). Each record has an `id`.

**Interfaces:**
- Consumes: `AlpacaSource`, `AlpacaRateLimited` (Task 1).
- Produces:
  - `backend/tests/ml/ml_fakes.py`: `FIXTURES: Path`; `class FakeAlpacaSource` (implements `AlpacaSource`): `__init__(self, fixture_dir: Path = FIXTURES / "alpaca", *, strict: bool = True, budget: int | None = None)`, attribute `calls: list[tuple]` (`("bars", symbol, asof_iso_or_None, adjustment)`, `("ca", tuple(types), start_iso, end_iso)`, `("assets", status)`). Unknown bars key: `KeyError` if `strict`, else `[]`. After `budget` calls every call raises `AlpacaRateLimited(429, path)`. Bars are filtered to `[start, end]`; corporate actions to `event date in [start, end]`.
  - `backend/ml/foundation/record_fixtures.py`: `RECORD_SPEC: list[dict]` (one entry per request above, with `keep` dates); `def trim_series(bars: Sequence[dict], keep_dates: Sequence[str], head: int = 25, around: int = 3, tail: int = 3) -> list[dict]`; `def record(source: AlpacaSource, spec: Sequence[dict], out_dir: Path, *, recorded_at: str) -> dict` (writes fixture files, returns a capability report `{"requests": int, "ca_types_seen": list[str], "rate_limit_headers": dict, "empty_requests": list[str]}`); `def main(argv: Sequence[str] | None = None) -> int`.

- [ ] **Step 1: Write the failing tests** in `backend/tests/ml/test_fixtures_alpaca.py`:

```python
import json
from datetime import date

import pytest

from data.providers.alpaca.client import AlpacaRateLimited
from ml.foundation.record_fixtures import record, trim_series
from ml_fakes import FakeAlpacaSource

S, E = date(2016, 1, 1), date(2026, 11, 30)


def _bars(src, sym, asof, adj="raw"):
    return src.daily_bars(sym, start=S, end=E, adjustment=adj, asof=asof)


def test_fixture_anchors_match_verified_facts():
    src = FakeAlpacaSource()
    assert _bars(src, "FB", date(2021, 6, 1))[-1]["c"] == 633.47
    assert _bars(src, "FB", None)[-1]["c"] == 44.07
    last = _bars(src, "BBBY", date(2022, 6, 1))[-1]
    assert (last["t"][:10], last["c"]) == ("2023-05-02", 0.0751)
    assert _bars(src, "BBBY", None)[-1]["t"][:10] == "2026-08-14"
    last = _bars(src, "FRC", None)[-1]
    assert (last["t"][:10], last["c"]) == ("2023-04-28", 3.51)
    assert _bars(src, "TWTR", date(2022, 10, 27))[-1]["t"][:10] == "2022-10-27"
    raw = {b["t"][:10]: b["c"] for b in _bars(src, "NVDA", None)}
    adj = {b["t"][:10]: b["c"] for b in _bars(src, "NVDA", None, "all")}
    assert (raw["2024-06-07"], raw["2024-06-10"]) == (1208.88, 121.79)
    assert (adj["2024-06-07"], adj["2024-06-10"]) == (120.35, 121.25)
    ca = src.corporate_actions(types=["cash_mergers"], start=date(2022, 10, 1), end=date(2023, 12, 31))
    assert {r["acquiree_symbol"]: (r["rate"], r["effective_date"]) for r in ca["cash_mergers"]} == {
        "TWTR": (54.2, "2022-10-28"), "ATVI": (95, "2023-10-13")}


def test_fake_is_strict_counts_calls_and_has_budget():
    with pytest.raises(KeyError):
        _bars(FakeAlpacaSource(), "NOPE", None)
    lenient = FakeAlpacaSource(strict=False)
    assert _bars(lenient, "NOPE", None) == []
    assert lenient.calls[-1] == ("bars", "NOPE", None, "raw")
    limited = FakeAlpacaSource(budget=1)
    limited.assets(status="active")
    with pytest.raises(AlpacaRateLimited):
        limited.assets(status="inactive")


def test_trim_series_keeps_head_events_and_tail():
    bars = [{"t": f"2020-01-{d:02d}T05:00:00Z", "c": d} for d in range(1, 32)]
    out = trim_series(bars, keep_dates=["2020-01-28"], head=5, around=1, tail=2)
    assert [b["c"] for b in out] == [1, 2, 3, 4, 5, 27, 28, 29, 30, 31]


def test_record_writes_fixture_and_capability_report(tmp_path):
    spec = [{"file": "bars.json", "kind": "bars", "symbol": "FRC", "asof": None, "adjustment": "raw",
             "series": "frc", "keep": ["2023-04-28"]}]
    report = record(FakeAlpacaSource(), spec, tmp_path, recorded_at="2026-12-03")
    data = json.loads((tmp_path / "bars.json").read_text())
    assert (data["provenance"], data["recorded_at"]) == ("recorded", "2026-12-03")
    assert data["series"]["frc"][-1]["c"] == 3.51
    assert report["requests"] == 1 and report["empty_requests"] == []
```

- [ ] **Step 2:** Run `cd backend && python -m pytest tests/ml/test_fixtures_alpaca.py -q`. Expected: FAIL (`ModuleNotFoundError: ml_fakes`).
- [ ] **Step 3:** Write the three fixture files exactly as tabled (hand-built, `"provenance": "hand-built"`), then implement `FakeAlpacaSource`, `trim_series` (keeps the first `head` bars, `around` bars on each side of each keep date, and the last `tail` bars, in date order, without duplicates) and `record` (calls the source, trims with the spec's `keep`, writes `provenance "recorded"`). `main` builds the source with `client_from_env()` and writes to `--out` (default `tests/ml/fixtures/alpaca`); it prints the capability report as JSON and never prints credentials.
- [ ] **Step 4:** Run the tests again. Expected: PASS. Run `python -m pytest tests/ml -q`. Expected: PASS.
- [ ] **Step 5:** Commit: `git add backend/tests/ml/fixtures/alpaca backend/tests/ml/ml_fakes.py backend/ml/foundation/__init__.py backend/ml/foundation/record_fixtures.py backend/tests/ml/test_fixtures_alpaca.py && git -c user.name="Yash Joshi" commit -m "test(ml-data): hand-built Alpaca fixtures, fake source and fixture recorder"`.

---

### Task 3 (OWNER): Record real fixtures and resolve API assumptions

Needs Alpaca credentials. About 15 minutes, a few hundred requests. No cost.

- [ ] **Step 1:** In a shell with `ALPACA_API_KEY`, `ALPACA_SECRET_KEY`, `ALPACA_BASE_URL` exported (do not paste them into any file): `cd backend && python -m ml.foundation.record_fixtures --out tests/ml/fixtures/alpaca > /tmp/capability.json`.
- [ ] **Step 2:** Run `python -m pytest tests/ml/test_fixtures_alpaca.py -q`. Expected: PASS. If an anchor fails, the hand-built fixture or a verified fact is wrong: stop and report which.
- [ ] **Step 3:** From `/tmp/capability.json`, record in the commit message: which of `reverse_splits`, `stock_mergers`, `stock_and_cash_mergers`, `name_changes`, `worthless_removals` returned records (spec A2), whether a quarter window worked without symbols (A3), the `X-RateLimit-Limit` header value (A1), and the status for the unknown-symbol request `ZZZQ@none` (A4). If `X-RateLimit-Limit` is below 150, set `ALPACA_RESEARCH_RPM` to 80% of it in `.github/workflows/ml-foundation-backfill.yml` (Task 6).
- [ ] **Step 4:** Check `git diff --stat backend/tests/ml/fixtures` shows only fixture files, each under 200 KB, and `grep -ri "secret\|APCA" backend/tests/ml/fixtures` returns nothing.
- [ ] **Step 5:** Commit: `git add backend/tests/ml/fixtures/alpaca && git -c user.name="Yash Joshi" commit -m "test(ml-data): recorded Alpaca fixtures; capability: <one line per assumption>"`.

---

### Task 4: Source adapters: corporate actions, EDGAR, OpenFIGI

**Files:**
- Create: `backend/ml/foundation/schema.py`, `backend/ml/foundation/corp_actions.py`, `backend/ml/foundation/edgar.py`, `backend/ml/foundation/openfigi.py`, `backend/tests/ml/fixtures/edgar/company_tickers_exchange.json`, `backend/tests/ml/fixtures/edgar/fsds_sub.csv`, `backend/tests/ml/fixtures/edgar/form_2023q1.idx`, `backend/tests/ml/fixtures/edgar/f13.csv`, `backend/tests/ml/fixtures/openfigi/mapping.json`, `backend/tests/ml/test_foundation_sources.py`
- Modify: `backend/tests/ml/ml_fakes.py` (add `FakeEdgarSource`, `FakeFigiSource`)

EDGAR fixture content (hand-built, public identifiers): listed tickers `cik,name,ticker,exchange` for META `0001326801`, NVDA `0001045810`, SPY `0000884394`; FSDS `sub` rows `cik,name,sic,form,filed` for META PLATFORMS, INC. (`0001326801`, 7370, 10-K, 2026-01-29), NVIDIA CORP (`0001045810`, 3674, 10-Q, 2026-08-27), SPDR S&P 500 ETF TRUST (`0000884394`, 6726, 10-K, 2026-01-30), TWITTER, INC. (`0001418091`, 7370, 10-Q, 2022-07-26), ACTIVISION BLIZZARD, INC. (`0000718877`, 7372, 10-Q, 2023-08-01), SVB FINANCIAL GROUP (`0000719739`, 6022, 10-K, 2023-02-24), XILINX INC (`0000743988`, 3674, 10-Q, 2022-02-02); `f13.csv` rows `cusip,name,holders,period`: `90184L102,TWITTER INC,900,2022-06-30`, `33616C100,FIRST REP BK SAN FRANCISCO,500,2023-03-31`, `78486Q101,SVB FINL GROUP,600,2022-12-31`, `78462F103,SPDR S&P 500 ETF TR,1500,2022-06-30`, `99999Z999,TINY CO,3,2022-06-30`; `form_2023q1.idx` with the header lines of an EDGAR `form.idx` and two rows shown in the test; `openfigi/mapping.json`: `{"33616C100": ["FRC"], "78486Q101": ["SIVB"]}` (test data for the fake, not a claim about OpenFIGI).

**Interfaces:**
- Consumes: `AlpacaSource`, `AlpacaRateLimited` (Task 1); `ml.pit_store.PitStore`; `ml.pit_backfill.make_fetcher`, `sec_listed_tickers`; `ml.pit_features.norm_name`.
- Produces:
  - `schema.py`: `FOUNDATION_SCHEMA_VERSION = 1`; `ROOT = "foundation"`; `CA_COLUMNS: tuple[str, ...]` (spec 6.2 order); `EXIT_TYPES = ("cash_merger", "stock_merger", "failure", "unknown")`; `SECURITY_TYPES = ("operating", "operating_no_cik", "fund_trust", "non_common")`; `FUND_PATTERN`, `NONCOMMON_PATTERN` (compiled, spec 7.4 rules 3-4).
  - `corp_actions.py`: `CA_TYPES` (spec 7.5); `def quarter_windows(start: date, end: date) -> list[tuple[str, date, date]]`; `def normalize_corporate_actions(raw: Mapping[str, Sequence[Mapping]], fetched_at: datetime) -> pd.DataFrame`; `def fetch_corporate_actions(source: AlpacaSource, store: PitStore, start: date, end: date, *, refresh_from: date | None = None) -> pd.DataFrame`; `def load_corporate_actions(store: PitStore) -> pd.DataFrame`.
  - `edgar.py`: `DELISTING_FORMS = ("25-NSE", "25", "15-12B", "15-12G", "15-15D")`; `def parse_form_index(text: str) -> pd.DataFrame` (columns `form, company_name, cik` (10 digits), `date_filed`); `class EdgarSource(Protocol)`: `listed_tickers() -> pd.DataFrame` (`cik, name, ticker, exchange`), `filer_names() -> pd.DataFrame` (`cik, name, sic, form, filed`), `form_index(quarter: str) -> pd.DataFrame`, `holdings_13f() -> pd.DataFrame` (`cusip, name, holders, period`); `class StoreEdgarSource` (`__init__(self, store: PitStore, fetcher=None)`; reads FSDS `sub` and `f13` from the store, listed tickers via `sec_listed_tickers`, `form.idx` from `https://www.sec.gov/Archives/edgar/full-index/<YYYY>/QTR<q>/form.idx` through the cached fetcher).
  - `openfigi.py`: `class FigiSource(Protocol)`: `map_cusips(self, cusips: Sequence[str]) -> dict[str, list[str]]`; `class OpenFigiClient` (`__init__(self, api_key: str, *, transport: httpx.BaseTransport | None = None, sleep: Callable[[float], None] = time.sleep, requests_per_6s: int = 20)`, POST `https://api.openfigi.com/v3/mapping`, header `X-OPENFIGI-APIKEY`, 100 jobs per request); `def figi_probe_candidates(f13: pd.DataFrame, known_cusips: set[str], start_period: date) -> pd.DataFrame` (`cusip, last_period`).
  - `ml_fakes.py`: `FakeEdgarSource(fixture_dir: Path = FIXTURES / "edgar")`, `FakeFigiSource(path: Path = FIXTURES / "openfigi" / "mapping.json")`.

- [ ] **Step 1: Write the failing tests** in `backend/tests/ml/test_foundation_sources.py`:

```python
import json
from datetime import date, datetime, timezone

import httpx
import pandas as pd
import pytest

from data.providers.alpaca.client import AlpacaRateLimited
from ml.foundation.corp_actions import fetch_corporate_actions, normalize_corporate_actions, quarter_windows
from ml.foundation.edgar import parse_form_index
from ml.foundation.openfigi import OpenFigiClient, figi_probe_candidates
from ml.foundation.schema import CA_COLUMNS
from ml.pit_store import PitStore
from ml_fakes import FakeAlpacaSource

T1 = datetime(2026, 12, 2, tzinfo=timezone.utc)
T2 = datetime(2026, 12, 3, tzinfo=timezone.utc)


def test_normalize_cash_merger_and_split():
    raw = {"cash_mergers": [{"id": "ca1", "acquiree_symbol": "TWTR", "acquiree_cusip": "90184L102",
                             "effective_date": "2022-10-28", "rate": 54.2}],
           "forward_splits": [{"id": "ca2", "symbol": "NVDA", "cusip": "67066G104", "new_rate": 10,
                               "old_rate": 1, "ex_date": "2024-06-10"}]}
    df = normalize_corporate_actions(raw, fetched_at=T1)
    assert tuple(df.columns) == CA_COLUMNS
    tw = df[df.ca_id == "ca1"].iloc[0]
    assert (tw.ca_type, tw.symbol, tw.cusip, tw.rate, tw.event_date) == (
        "cash_mergers", "TWTR", "90184L102", 54.2, pd.Timestamp("2022-10-28"))
    nv = df[df.ca_id == "ca2"].iloc[0]
    assert (nv.new_rate / nv.old_rate, nv.event_date) == (10.0, pd.Timestamp("2024-06-10"))


def test_duplicates_keep_smallest_id_and_missing_id_is_stable():
    rec = {"symbol": "NVDA", "cusip": "67066G104", "new_rate": 10, "old_rate": 1, "ex_date": "2024-06-10"}
    df = normalize_corporate_actions({"forward_splits": [{**rec, "id": "b"}, {**rec, "id": "a"}]}, fetched_at=T1)
    assert df.ca_id.tolist() == ["a"]
    r = {"symbol": "X", "cusip": None, "new_rate": 2, "old_rate": 1, "ex_date": "2020-01-02"}
    a = normalize_corporate_actions({"forward_splits": [r]}, fetched_at=T1).ca_id.iloc[0]
    b = normalize_corporate_actions({"forward_splits": [dict(reversed(list(r.items())))]}, fetched_at=T2).ca_id.iloc[0]
    assert a == b and len(a) == 16


def test_quarter_windows():
    assert quarter_windows(date(2016, 1, 1), date(2016, 8, 15)) == [
        ("2016Q1", date(2016, 1, 1), date(2016, 3, 31)),
        ("2016Q2", date(2016, 4, 1), date(2016, 6, 30)),
        ("2016Q3", date(2016, 7, 1), date(2016, 8, 15))]


def test_fetch_corporate_actions_resumes(tmp_path):
    store = PitStore(tmp_path)
    with pytest.raises(AlpacaRateLimited):
        fetch_corporate_actions(FakeAlpacaSource(budget=2), store, date(2022, 7, 1), date(2023, 12, 31))
    src = FakeAlpacaSource()
    df = fetch_corporate_actions(src, store, date(2022, 7, 1), date(2023, 12, 31))
    assert len(src.calls) == 4
    assert set(df.loc[df.ca_type == "cash_mergers", "symbol"]) == {"TWTR", "ATVI"}


FORM_IDX = """Description:           Master Index of EDGAR Dissemination Feed by Form Type
Last Data Received:    March 31, 2023

Form Type   Company Name                                                  CIK         Date Filed  File Name
---------------------------------------------------------------------------------------------------------------------------------------------
25-NSE      SVB FINANCIAL GROUP                                           719739      2023-03-28  edgar/data/719739/0000879764-23-000021.txt
SC 13G      ACME  HOLDINGS CORP                                           1234567     2023-02-14  edgar/data/1234567/0001234567-23-000001.txt
"""


def test_parse_form_index():
    assert parse_form_index(FORM_IDX).to_dict("records") == [
        {"form": "25-NSE", "company_name": "SVB FINANCIAL GROUP", "cik": "0000719739",
         "date_filed": pd.Timestamp("2023-03-28")},
        {"form": "SC 13G", "company_name": "ACME  HOLDINGS CORP", "cik": "0001234567",
         "date_filed": pd.Timestamp("2023-02-14")}]


def test_openfigi_batches_100_and_parses_tickers():
    bodies = []

    def handler(req):
        jobs = json.loads(req.content)
        bodies.append(jobs)
        assert req.headers["X-OPENFIGI-APIKEY"] == "k"
        return httpx.Response(200, json=[{"data": [{"ticker": "FRC", "exchCode": "US"}]}
                                         if j["idValue"] == "33616C100" else {"warning": "No identifier found."}
                                         for j in jobs])

    c = OpenFigiClient("k", transport=httpx.MockTransport(handler), sleep=lambda s: None)
    out = c.map_cusips(["33616C100"] + [f"{i:09d}" for i in range(150)])
    assert [len(b) for b in bodies] == [100, 51]
    assert bodies[0][0] == {"idType": "ID_CUSIP", "idValue": "33616C100", "exchCode": "US"}
    assert out == {"33616C100": ["FRC"]}


def test_figi_candidates_filter_holders_funds_and_known():
    f13 = pd.DataFrame({"cusip": ["A1", "A1", "B2", "C3", "D4"],
                        "name": ["ACME CORP", "ACME CORP", "SPDR S&P 500 ETF TR", "TINY CO", "KNOWN INC"],
                        "holders": [50, 40, 900, 3, 70],
                        "period": pd.to_datetime(["2022-03-31", "2022-06-30", "2022-06-30", "2022-06-30", "2022-06-30"])})
    out = figi_probe_candidates(f13, known_cusips={"D4"}, start_period=date(2016, 1, 1))
    assert out.to_dict("records") == [{"cusip": "A1", "last_period": pd.Timestamp("2022-06-30")}]
```

- [ ] **Step 2:** Run `cd backend && python -m pytest tests/ml/test_foundation_sources.py -q`. Expected: FAIL (`ModuleNotFoundError: ml.foundation.corp_actions`).
- [ ] **Step 3:** Implement per spec 6.2, 7.5 and 7.1 source 5: field mapping for each `CA_TYPES` entry, `ca_id` fallback = first 16 hex of sha256 of `json.dumps(record, sort_keys=True, separators=(",", ":"))` without `id`, duplicate rule, quarter files `corp_actions/<YYYY>Q<q>.parquet` written through `PitStore.write_parquet` and marked done in the manifest (`refresh_from` forces re-fetch of quarters ending on or after that date). `parse_form_index` uses the regex `^(?P<form>.+?)\s{2,}(?P<name>.+?)\s{2,}(?P<cik>\d+)\s{2,}(?P<date>\d{4}-\d{2}-\d{2})\s{2,}\S+\s*$` on lines after the dashed separator. `OpenFigiClient` paces to `requests_per_6s`, retries 429 with 6-second waits up to 5 times, and maps a job to the tickers of `data` entries whose `exchCode == "US"`. `figi_probe_candidates` keeps cusips with `holders >= 10`, period on or after `start_period`, name not matching `FUND_PATTERN`/`NONCOMMON_PATTERN`, not in `known_cusips`, and returns the last period per cusip. Write the EDGAR and OpenFIGI fixtures and the two fakes.
- [ ] **Step 4:** Run the tests again. Expected: PASS. Run `python -m pytest tests/ml -q`. Expected: PASS.
- [ ] **Step 5:** Commit: `git add backend/ml/foundation backend/tests/ml && git -c user.name="Yash Joshi" commit -m "feat(ml-data): corporate actions, EDGAR and OpenFIGI source adapters"`.

---

### Task 5: Security master: probes, fingerprints, ticker ranges, CIK and type

**Files:**
- Create: `backend/ml/foundation/secmaster.py`, `backend/tests/ml/test_secmaster.py`

**Interfaces:**
- Consumes: `AlpacaSource` (Task 1); `EdgarSource`, `CA_COLUMNS`, `FUND_PATTERN`, `NONCOMMON_PATTERN` (Task 4); `ml.pit_features.norm_name`, `map_cusip_to_cik`; fakes (Tasks 2, 4).
- Produces:
  - `@dataclass(frozen=True) class Probe: symbol: str; asof: date | None; source: str; source_ref: str` with property `key -> str` (`"FB@2021-06-01"`, `"META@none"`).
  - `def plan_probes(active: Sequence[Mapping], inactive: Sequence[Mapping], ca: pd.DataFrame, existing_symbols: Iterable[str], figi: pd.DataFrame, data_end: date) -> list[Probe]` (`figi` columns `ticker, asof, cusip`; order and de-duplication per spec 7.1).
  - `def sweep_probes(symbol: str, data_end: date, first_year: int = 2016) -> list[Probe]`.
  - `def fingerprint(bars: Sequence[Mapping]) -> str | None`; `def security_id_for(fp: str) -> str`.
  - `def run_probes(source: AlpacaSource, probes: Sequence[Probe], *, start: date, end: date, store_bars: Callable[[str, list[dict]], None], done: Callable[[str], dict | None] = lambda key: None, on_probe: Callable[[dict], None] = lambda row: None) -> pd.DataFrame` (probe table, spec 6.3; `store_bars` called once per new security; `done(key)` returns a stored row to skip a probe).
  - `def sweep_needed(probe_table: pd.DataFrame, active_symbols: set[str]) -> list[str]`.
  - `def resolve_ticker_ranges(points: pd.DataFrame, name_changes: pd.DataFrame, spans: pd.DataFrame, sessions: pd.DatetimeIndex) -> pd.DataFrame` (`points`: `security_id, symbol, point_date`; `name_changes`: `security_id, old_symbol, new_symbol, process_date`; `spans`: `security_id, first_bar, last_bar`; output spec 6.6).
  - `def classify_security_type(name: str | None, sic: int | None, forms: frozenset[str], has_cik: bool) -> str`.
  - `def link_cik(securities: pd.DataFrame, identifiers: pd.DataFrame, edgar: EdgarSource) -> pd.DataFrame` (input columns `security_id, name, current_symbol` (the active asset's symbol, else None), `last_bar`; output `security_id, cik, cik_method, sic, forms`).
  - `@dataclass class MasterTables: securities: pd.DataFrame; identifiers: pd.DataFrame; ticker_ranges: pd.DataFrame`.
  - `def build_master(probe_table: pd.DataFrame, assets: pd.DataFrame, ca: pd.DataFrame, edgar: EdgarSource, sessions: pd.DatetimeIndex, data_end: date) -> MasterTables`.

- [ ] **Step 1: Write the failing tests** in `backend/tests/ml/test_secmaster.py`:

```python
from datetime import date

import pandas as pd
import pytest

from ml.foundation.secmaster import (Probe, classify_security_type, fingerprint, link_cik, resolve_ticker_ranges,
                                     run_probes, security_id_for, sweep_probes)
from ml_fakes import FakeAlpacaSource, FakeEdgarSource

S, E = date(2016, 1, 1), date(2026, 11, 30)
NO_NC = pd.DataFrame(columns=["security_id", "old_symbol", "new_symbol", "process_date"])


def _run(probes):
    return run_probes(FakeAlpacaSource(), probes, start=S, end=E, store_bars=lambda sid, bars: None)


def test_fingerprint_format_and_id():
    fp = fingerprint([{"t": "2016-01-04T05:00:00Z", "o": 1.0, "h": 2.0, "l": 0.5, "c": 1.5, "v": 100}])
    assert fp == "e05451af3ad9804946d410707c3c5ac517eabd5830d4ffc26d92b041bf5b1377"
    assert security_id_for(fp) == "Se05451af3ad9804"
    assert fingerprint([]) is None


def test_fb_asof_and_meta_are_one_security_fb_default_is_another():
    t = _run([Probe("META", None, "alpaca_active", "a-meta"), Probe("FB", date(2021, 6, 1), "sweep", "FB"),
              Probe("FB", None, "alpaca_active", "a-fb")])
    sid = dict(zip(t.probe_key, t.security_id))
    assert sid["META@none"] == sid["FB@2021-06-01"] != sid["FB@none"]
    assert t.security_id.nunique() == 2


def test_bbby_reuse_gives_two_securities():
    t = _run([Probe("BBBY", date(2022, 6, 1), "sweep", "BBBY"), Probe("BBBY", None, "alpaca_active", "a-bbby")])
    rows = t.set_index("probe_key")
    assert rows.loc["BBBY@2022-06-01", "last_bar"] == pd.Timestamp("2023-05-02")
    assert rows.loc["BBBY@none", "last_bar"] == pd.Timestamp("2026-08-14")
    assert t.security_id.nunique() == 2


def test_empty_probe_and_store_bars_once_per_security():
    stored = []
    t = run_probes(FakeAlpacaSource(strict=False),
                   [Probe("ZZZQ", None, "alpaca_inactive", "a-z"), Probe("META", None, "alpaca_active", "a"),
                    Probe("FB", date(2022, 6, 8), "ca_name_change_old", "nc1")],
                   start=S, end=E, store_bars=lambda sid, bars: stored.append(sid))
    assert t.set_index("probe_key").loc["ZZZQ@none", "status"] == "empty"
    assert len(stored) == 1


def test_sweep_probes_yearly():
    p = sweep_probes("ZZZQ", date(2026, 11, 30))
    assert [x.asof for x in p][:2] == [date(2016, 1, 15), date(2017, 1, 15)] and len(p) == 11
    assert {x.source for x in p} == {"sweep"}


def test_ticker_ranges_hard_and_clipped_soft():
    sessions = pd.bdate_range("2016-01-04", "2026-11-30")
    points = pd.DataFrame({"security_id": ["SM", "SM", "SE"], "symbol": ["FB", "META", "FB"],
                           "point_date": pd.to_datetime(["2021-06-01", "2026-11-27", "2026-11-27"])})
    spans = pd.DataFrame({"security_id": ["SM", "SE"], "first_bar": pd.to_datetime(["2016-01-04", "2018-12-20"]),
                          "last_bar": pd.to_datetime(["2026-11-27", "2026-11-27"])})
    nc = pd.DataFrame({"security_id": ["SM"], "old_symbol": ["FB"], "new_symbol": ["META"],
                       "process_date": pd.to_datetime(["2022-06-09"])})
    r = resolve_ticker_ranges(points, nc, spans, sessions).set_index(["security_id", "symbol"])
    cols = ["valid_from", "valid_to", "source"]
    assert tuple(r.loc[("SM", "FB"), cols]) == (pd.Timestamp("2016-01-04"), pd.Timestamp("2022-06-08"), "name_change")
    assert tuple(r.loc[("SM", "META"), cols]) == (pd.Timestamp("2022-06-09"), pd.Timestamp("2026-11-27"), "name_change")
    assert tuple(r.loc[("SE", "FB"), cols]) == (pd.Timestamp("2022-06-09"), pd.Timestamp("2026-11-27"), "inferred_boundary")


def test_two_soft_ranges_split_at_midpoint_session():
    sessions = pd.bdate_range("2020-01-01", "2020-01-31")
    points = pd.DataFrame({"security_id": ["SA", "SB"], "symbol": ["XYZ", "XYZ"],
                           "point_date": pd.to_datetime(["2020-01-06", "2020-01-20"])})
    spans = pd.DataFrame({"security_id": ["SA", "SB"], "first_bar": pd.to_datetime(["2020-01-01"] * 2),
                          "last_bar": pd.to_datetime(["2020-01-31"] * 2)})
    r = resolve_ticker_ranges(points, NO_NC, spans, sessions).set_index("security_id")
    assert r.loc["SA", "valid_to"] == pd.Timestamp("2020-01-10")
    assert r.loc["SB", "valid_from"] == pd.Timestamp("2020-01-13")


@pytest.mark.parametrize("name,sic,forms,has_cik,expected", [
    ("SPDR S&P 500 ETF Trust", 6726, frozenset(), True, "fund_trust"),
    ("Gold Trust", 6221, frozenset({"10-K"}), True, "fund_trust"),
    ("NVIDIA Corporation Common Stock", 3674, frozenset({"10-K", "10-Q"}), True, "operating"),
    ("Some Bancorp", 6022, frozenset({"10-K"}), True, "operating"),
    ("First Republic Bank", None, frozenset(), False, "operating_no_cik"),
    ("Example FB ETF", None, frozenset(), False, "fund_trust"),
    ("Northern Example Trust Co", None, frozenset(), False, "fund_trust"),
    ("Acme Acquisition Corp Warrants", None, frozenset(), False, "non_common"),
])
def test_classify_security_type(name, sic, forms, has_cik, expected):
    assert classify_security_type(name, sic, forms, has_cik) == expected


def test_link_cik_methods():
    secs = pd.DataFrame({"security_id": ["SMETA", "STWTR", "SATVI", "SFRC"],
                         "name": ["Meta Platforms, Inc.", "Twitter, Inc.", "Activision Blizzard, Inc.", "First Republic Bank"],
                         "current_symbol": ["META", None, None, None],
                         "last_bar": pd.to_datetime(["2026-11-27", "2022-10-27", "2023-10-13", "2023-04-28"])})
    ids = pd.DataFrame({"security_id": ["STWTR"], "id_type": ["cusip"], "value": ["90184L102"],
                        "valid_from": [pd.NaT], "valid_to": [pd.NaT], "source": ["ca"]})
    out = link_cik(secs, ids, FakeEdgarSource()).set_index("security_id")
    assert tuple(out.loc["SMETA", ["cik", "cik_method"]]) == ("0001326801", "listed_ticker")
    assert tuple(out.loc["STWTR", ["cik", "cik_method"]]) == ("0001418091", "cusip_13f")
    assert tuple(out.loc["SATVI", ["cik", "cik_method"]]) == ("0000718877", "name_fsds")
    assert out.loc["SFRC", "cik_method"] == "none" and pd.isna(out.loc["SFRC", "cik"])
```

- [ ] **Step 2:** Run `cd backend && python -m pytest tests/ml/test_secmaster.py -q`. Expected: FAIL (`ModuleNotFoundError: ml.foundation.secmaster`).
- [ ] **Step 3:** Implement per spec 7.1 to 7.4 and 7.10. `build_master` derives point dates from the probe table, name changes from `ca` (mapped by cusip, else by the probe whose `source_ref` is the `ca_id`), spans from first and last bars, CIK by `link_cik`, `security_type` by `classify_security_type`, names from the asset row (else the FSDS name at `last_bar`), and identifiers (cusips from assets and actions, asset ids, CIK). `link_cik` with method 3 requires exactly one CIK whose normalized FSDS name equals the security's and whose filing is within 400 days before `last_bar`.
- [ ] **Step 4:** Run the tests again. Expected: PASS. Run `python -m pytest tests/ml -q`. Expected: PASS.
- [ ] **Step 5:** Commit: `git add backend/ml/foundation/secmaster.py backend/tests/ml/test_secmaster.py && git -c user.name="Yash Joshi" commit -m "feat(ml-data): security master with fingerprint identity, ticker ranges, CIK and type"`.

---

### Task 6: Bar store, resumable backfill, dataset version, backfill workflow

**Files:**
- Create: `backend/ml/foundation/bars.py`, `backend/ml/foundation/version.py`, `backend/ml/foundation/backfill.py`, `backend/tests/ml/test_foundation_backfill.py`, `.github/workflows/ml-foundation-backfill.yml`

**Interfaces:**
- Consumes: Tasks 1, 4, 5; `PitStore` (`write_parquet`, `mark`, `done`, `entry`, `push`, `pull`).
- Produces:
  - `bars.py`: `def bars_to_frame(bars: Sequence[Mapping], fetched_at: datetime) -> pd.DataFrame` (spec 6.7 columns); `class RawBarRestated(Exception)`; `class BarStore`: `__init__(self, store: PitStore)`, `write_raw(self, security_id: str, df: pd.DataFrame) -> dict`, `read_raw(self, security_id: str) -> pd.DataFrame`, `merge_incremental(self, security_id: str, new: pd.DataFrame) -> int` (returns rows appended), `write_vendor_all(self, security_id: str, df: pd.DataFrame) -> dict`, `read_vendor_all(self, security_id: str) -> pd.DataFrame`, `security_ids(self) -> list[str]`.
  - `version.py`: `KEY_COLUMNS: dict[str, tuple[str, ...]]` (per table); `def frame_digest(df: pd.DataFrame, key_cols: Sequence[str]) -> str`; `def dataset_version(store: PitStore, data_end: date) -> str`; `def write_version_manifest(store: PitStore, data_end: date) -> dict`.
  - `backfill.py`: `def run_backfill(source: AlpacaSource, edgar: EdgarSource, figi: FigiSource | None, store: PitStore, *, data_end: date, mode: str = "full", start: date = date(2016, 1, 1), existing_symbols: Sequence[str] = ()) -> dict` (returns `dataset_version`, `requests`, `probes`, `securities`, `bar_rows_written`, `errors`); `def derive_all(store: PitStore, edgar: EdgarSource, data_end: date) -> dict` (in this task: master tables and version; later tasks add steps); `def sessions_from_store(store: PitStore) -> pd.DatetimeIndex` (SPY security's raw dates); `def main(argv: Sequence[str] | None = None) -> int` (`--root`, `--data-end`, `--mode full|incremental`, `--no-openfigi`, `--rpm`, `--push`).

- [ ] **Step 1: Write the failing tests** in `backend/tests/ml/test_foundation_backfill.py`:

```python
from datetime import date, datetime, timezone

import pandas as pd
import pytest

from data.providers.alpaca.client import AlpacaRateLimited
from ml.foundation.backfill import run_backfill
from ml.foundation.bars import BarStore, RawBarRestated, bars_to_frame
from ml.foundation.version import frame_digest
from ml.pit_store import PitStore
from ml_fakes import FakeAlpacaSource, FakeEdgarSource, FakeFigiSource

T1 = datetime(2026, 12, 2, tzinfo=timezone.utc)
T2 = datetime(2026, 12, 3, tzinfo=timezone.utc)
END = date(2026, 11, 30)


def _frame(days, closes):
    bars = [{"t": f"{d}T04:00:00Z", "o": c, "h": c, "l": c, "c": c, "v": 1000} for d, c in zip(days, closes)]
    return bars_to_frame(bars, fetched_at=T1)


def _run(root, **kw):
    src = kw.pop("source", FakeAlpacaSource(strict=False))
    return run_backfill(src, FakeEdgarSource(), FakeFigiSource(), PitStore(root), data_end=END, **kw)


def test_bars_to_frame_uses_et_session_date():
    df = _frame(["2024-06-10"], [121.79])
    assert df.loc[0, "date"] == pd.Timestamp("2024-06-10") and df.loc[0, "close"] == 121.79


def test_merge_incremental_appends_and_detects_restatement(tmp_path):
    bs = BarStore(PitStore(tmp_path))
    bs.write_raw("S1", _frame(["2024-06-06", "2024-06-07"], [1210.0, 1208.88]))
    assert bs.merge_incremental("S1", _frame(["2024-06-07", "2024-06-10"], [1208.88, 121.79])) == 1
    with pytest.raises(RawBarRestated):
        bs.merge_incremental("S1", _frame(["2024-06-10"], [121.80]))


def test_frame_digest_ignores_fetched_at_and_row_order():
    a = pd.DataFrame({"date": pd.to_datetime(["2020-01-02", "2020-01-03"]), "close": [1.0, 2.0], "fetched_at": [T1, T1]})
    b = a.iloc[::-1].assign(fetched_at=[T2, T2])
    assert frame_digest(a, ["date"]) == frame_digest(b, ["date"])
    assert frame_digest(a, ["date"]) != frame_digest(a.assign(close=[1.0, 2.5]), ["date"])


def test_full_backfill_on_fixtures(tmp_path):
    out = _run(tmp_path)
    assert out["securities"] == 11
    assert out["errors"] == []
    assert len(out["dataset_version"]) == 64


def test_interrupted_then_resumed_equals_uninterrupted(tmp_path):
    one = _run(tmp_path / "a")
    with pytest.raises(AlpacaRateLimited):
        _run(tmp_path / "b", source=FakeAlpacaSource(strict=False, budget=5))
    two = _run(tmp_path / "b")
    assert two["dataset_version"] == one["dataset_version"]


def test_incremental_with_no_new_data_writes_nothing(tmp_path):
    first = _run(tmp_path)
    second = _run(tmp_path, mode="incremental")
    assert second["bar_rows_written"] == 0
    assert second["dataset_version"] == first["dataset_version"]
```

  The 11 securities in the fixture world are `meta`, `fb_etf`, `bbby_orig`, `bbby_later`, `twtr`, `atvi`, `frc`, `sivb`, `xlnx`, `nvda_raw`, `spy` (ZZZQ is empty, FB/META probes merge, FIGI finds FRC and SIVB).

- [ ] **Step 2:** Run `cd backend && python -m pytest tests/ml/test_foundation_backfill.py -q`. Expected: FAIL (`ModuleNotFoundError: ml.foundation.backfill`).
- [ ] **Step 3:** Implement per spec 5, 6.1, 6.7, 7.12, 7.13. `run_backfill` steps in order: assets snapshot (manifest key `assets/<data_end>`), corporate actions (Task 4), probe plan (Task 5) with FIGI candidates when `figi` is given, `run_probes` with `done`/`on_probe` backed by manifest keys `probe/<key>` (the probe row is stored in the manifest entry), sweeps, vendor-copy fetch per security (`vendor_all/<security_id>`, `adjustment="all"` with the security's `fetch_symbol`/`fetch_asof`), then `derive_all` and `write_version_manifest`. Incremental mode follows spec 7.12 exactly. Probe `error` rows are collected in `errors` and also raise `RuntimeError` at the end of the run after everything else is written. `main` builds `client_from_env()`, `StoreEdgarSource`, and `OpenFigiClient(os.environ["OPENFIGI_API_KEY"])` unless `--no-openfigi`; with `--push` it calls `store.push("foundation")`.
  Workflow `.github/workflows/ml-foundation-backfill.yml`: `workflow_dispatch` inputs `mode` (default `incremental`), `data_end` (required), `openfigi` (default `true`); `permissions: contents: read`; `concurrency: ml-foundation-backfill`; `timeout-minutes: 350`; steps: checkout, setup-python 3.12 with pip cache, `pip install -r backend/requirements.txt`, configure AWS credentials (`secrets.AWS_ACCESS_KEY_ID`/`AWS_SECRET_ACCESS_KEY`, region `us-east-2`, same as `ml-data-pipeline.yml`), `python -c "from ml.pit_store import PitStore; PitStore('/tmp/pit').pull('foundation'); PitStore('/tmp/pit').pull('f13'); PitStore('/tmp/pit').pull('fsds/sub')"`, then `python -m ml.foundation.backfill --root /tmp/pit --data-end ${{ inputs.data_end }} --mode ${{ inputs.mode }} --push` with env `ALPACA_API_KEY: ${{ secrets.ALPACA_API_KEY }}`, `ALPACA_SECRET_KEY: ${{ secrets.ALPACA_SECRET_KEY }}`, `OPENFIGI_API_KEY: ${{ secrets.OPENFIGI_API_KEY }}`, `ML_S3_BUCKET: quanttrade-ml-artifacts-208638972407`, `ALPACA_RESEARCH_RPM: '150'`, and a final step `if: always()` that pushes `foundation` again so partial progress is kept.
- [ ] **Step 4:** Run the tests again. Expected: PASS. Run `python -m pytest tests/ml -q`. Expected: PASS.
- [ ] **Step 5:** Commit: `git add backend/ml/foundation backend/tests/ml/test_foundation_backfill.py .github/workflows/ml-foundation-backfill.yml && git -c user.name="Yash Joshi" commit -m "feat(ml-data): resumable SIP backfill, bar store, dataset version, backfill workflow"`.

---

### Task 7: Point-in-time total return index and exits

**Files:**
- Create: `backend/ml/foundation/adjust.py`, `backend/ml/foundation/exits.py`, `backend/tests/ml/test_adjust_exits.py`
- Modify: `backend/ml/foundation/backfill.py` (`derive_all` writes `adj_events.parquet` and `exits.parquet`), `backend/ml/foundation/version.py` (`KEY_COLUMNS` for both)

**Interfaces:**
- Consumes: normalized actions (Task 4), master tables (Task 5), `BarStore`, `sessions_from_store` (Task 6).
- Produces:
  - `adjust.py`: `def map_actions(ca: pd.DataFrame, identifiers: pd.DataFrame, ticker_ranges: pd.DataFrame, probes: pd.DataFrame) -> pd.DataFrame` (adds `security_id` and `acquirer_security_id`); `def adjustment_events(mapped_ca: pd.DataFrame, raw_dates: Mapping[str, pd.DatetimeIndex]) -> pd.DataFrame` (spec 6.8); `def total_return_index(raw: pd.DataFrame, events: pd.DataFrame) -> pd.DataFrame` (columns `date, close_raw, ret, tri, adj_factor`).
  - `exits.py`: `CONSERVATIVE_EXIT_RETURN = -0.30`; `def classify_exits(securities: pd.DataFrame, mapped_ca: pd.DataFrame, last_close: Mapping[str, float], sessions: pd.DatetimeIndex, data_end: date, acquirer_close: Callable[[str, pd.Timestamp], float | None]) -> pd.DataFrame` (spec 6.9).

- [ ] **Step 1: Write the failing tests** in `backend/tests/ml/test_adjust_exits.py`:

```python
from datetime import date

import pandas as pd
import pytest

from ml.foundation.adjust import adjustment_events, total_return_index
from ml.foundation.exits import classify_exits

SESS = pd.bdate_range("2022-01-03", "2026-11-30")
END = date(2026, 11, 30)
CA_EMPTY = pd.DataFrame(columns=["security_id", "acquirer_security_id", "ca_type", "effective_date", "rate",
                                 "acquirer_rate", "acquiree_rate", "cash_rate", "ca_id"])


def _raw(days, closes):
    return pd.DataFrame({"date": pd.to_datetime(days), "close": closes})


def _ev(sid, day, split=1.0, div=0.0):
    return pd.DataFrame({"security_id": [sid], "date": [pd.Timestamp(day)], "split_factor": [split], "dividend": [div]})


def _ca(sid, ca_type, eff, rate=None, **kw):
    row = {c: None for c in CA_EMPTY.columns}
    row.update(security_id=sid, ca_type=ca_type, effective_date=pd.Timestamp(eff), rate=rate, ca_id="m1", **kw)
    return pd.DataFrame([row])


def _exit(sid, last, close, ca=CA_EMPTY, acq=lambda s, d: None):
    secs = pd.DataFrame({"security_id": [sid], "last_bar": [pd.Timestamp(last)]})
    out = classify_exits(secs, ca, {sid: close}, SESS, END, acq)
    return out.iloc[0] if len(out) else None


def test_tri_nvda_split_return():
    t = total_return_index(_raw(["2024-06-06", "2024-06-07", "2024-06-10"], [1209.98, 1208.88, 121.79]),
                           _ev("SN", "2024-06-10", split=10.0))
    assert t.loc[0, "tri"] == 1209.98
    assert t.loc[2, "ret"] == pytest.approx(0.0074615, abs=1e-6)
    assert t.loc[2, "adj_factor"] == pytest.approx(t.loc[2, "tri"] / 121.79)


def test_tri_split_and_dividend_same_day():
    t = total_return_index(_raw(["2020-01-02", "2020-01-03"], [100.0, 49.0]), _ev("S1", "2020-01-03", 2.0, 0.5))
    assert t.loc[1, "ret"] == pytest.approx(-0.01)


def test_events_roll_to_next_bar_and_combine():
    ca = pd.DataFrame({"security_id": ["S1", "S1", "S1"], "ca_type": ["forward_splits", "cash_dividends", "reverse_splits"],
                       "event_date": pd.to_datetime(["2020-01-04", "2020-01-06", "2020-02-03"]),
                       "new_rate": [2.0, None, 1.0], "old_rate": [1.0, None, 10.0], "rate": [None, 0.25, None],
                       "ca_id": ["c1", "c2", "c3"]})
    ev = adjustment_events(ca, {"S1": pd.DatetimeIndex(["2020-01-03", "2020-01-06", "2020-02-03"])})
    assert ev.to_dict("records") == [
        {"security_id": "S1", "date": pd.Timestamp("2020-01-06"), "split_factor": 2.0, "dividend": 0.25, "ca_ids": "c1,c2"},
        {"security_id": "S1", "date": pd.Timestamp("2020-02-03"), "split_factor": 0.1, "dividend": 0.0, "ca_ids": "c3"}]


def test_cash_merger_after_last_bar_twtr():
    ex = _exit("ST", "2022-10-27", 53.70, _ca("ST", "cash_mergers", "2022-10-28", 54.2))
    assert (ex.exit_type, ex.exit_value, ex.exit_date, ex.exit_value_conservative) == (
        "cash_merger", 54.2, pd.Timestamp("2022-10-28"), 54.2)


def test_cash_merger_on_last_bar_atvi():
    ex = _exit("SA", "2023-10-13", 94.40, _ca("SA", "cash_mergers", "2023-10-13", 95.0))
    assert (ex.exit_type, ex.exit_value, ex.exit_date) == ("cash_merger", 95.0, pd.Timestamp("2023-10-16"))


def test_no_action_is_unknown_at_last_price_frc():
    ex = _exit("SF", "2023-04-28", 3.51)
    assert (ex.exit_type, ex.exit_value, ex.exit_date) == ("unknown", 3.51, pd.Timestamp("2023-05-01"))
    assert ex.exit_value_conservative == pytest.approx(2.457)


def test_worthless_removal_is_failure():
    ex = _exit("SV", "2023-03-09", 106.04, _ca("SV", "worthless_removals", "2023-03-28"))
    assert (ex.exit_type, ex.exit_value) == ("failure", 106.04)


def test_stock_merger_priced_by_acquirer():
    ca = _ca("SX", "stock_mergers", "2022-02-14", acquirer_security_id="SAMD", acquirer_rate=1.7234, acquiree_rate=1.0)
    ex = _exit("SX", "2022-02-11", 190.0, ca, acq=lambda sid, d: 100.0 if (sid, d) == ("SAMD", pd.Timestamp("2022-02-14")) else None)
    assert (ex.exit_type, ex.exit_value) == ("stock_merger", pytest.approx(172.34))


def test_recent_last_bar_has_no_exit_and_early_merger_is_ignored():
    assert _exit("SR", "2026-11-20", 10.0) is None
    ex = _exit("SE", "2022-06-30", 10.0, _ca("SE", "cash_mergers", "2022-01-10", 12.0))
    assert ex.exit_type == "unknown" and "merger_before_last_bar" in ex.evidence
```

- [ ] **Step 2:** Run `cd backend && python -m pytest tests/ml/test_adjust_exits.py -q`. Expected: FAIL (`ModuleNotFoundError: ml.foundation.adjust`).
- [ ] **Step 3:** Implement per spec 7.5 (mapping), 7.7 and 7.8. Split factor for `forward_splits` and `reverse_splits` is `new_rate / old_rate`; events on non-bar dates roll to the security's next bar; same-date events multiply factors and add dividends; `ca_ids` sorted and comma-joined. Extend `derive_all` and `KEY_COLUMNS` (`adj_events`: `security_id, date`; `exits`: `security_id`).
- [ ] **Step 4:** Run the tests again. Expected: PASS. Run `python -m pytest tests/ml -q`. Expected: PASS.
- [ ] **Step 5:** Commit: `git add backend/ml/foundation backend/tests/ml/test_adjust_exits.py && git -c user.name="Yash Joshi" commit -m "feat(ml-data): point-in-time total return index and delisting exit values"`.

---

### Task 8: Point-in-time universe

**Files:**
- Create: `backend/ml/foundation/universe.py`, `backend/tests/ml/test_universe.py`
- Modify: `backend/ml/foundation/backfill.py` (`derive_all` writes `universe/<universe_version>.parquet` with the default rule)

**Interfaces:**
- Consumes: `securities` (Task 5), raw bars (Task 6), `dataset_version` (Task 6).
- Produces:
  - `@dataclass(frozen=True) class UniverseRule: top_n: int = 1000; lookback: int = 63; min_periods: int = 50; min_price: float = 3.0; min_history: int = 252; eligible_types: tuple[str, ...] = ("operating", "operating_no_cik")`
  - `def formation_dates(sessions: pd.DatetimeIndex, data_end: date) -> list[pd.Timestamp]`
  - `def build_universe(raw_bars: Mapping[str, pd.DataFrame], securities: pd.DataFrame, sessions: pd.DatetimeIndex, rule: UniverseRule, data_end: date) -> pd.DataFrame` (spec 6.10)
  - `def universe_version(rule: UniverseRule, dataset_version: str) -> str`
  - `def members_on(universe: pd.DataFrame, sessions: pd.DatetimeIndex) -> pd.DataFrame` (`date, security_id`)

- [ ] **Step 1: Write the failing tests** in `backend/tests/ml/test_universe.py`:

```python
from datetime import date

import pandas as pd

from ml.foundation.universe import UniverseRule, build_universe, formation_dates, members_on, universe_version

SESS = pd.bdate_range("2019-11-01", "2020-02-28")
END = date(2020, 2, 28)
RULE = UniverseRule(top_n=2, lookback=3, min_periods=3, min_price=3.0, min_history=3)


def _bars(price, volume, start="2019-11-01", end="2020-02-28"):
    d = pd.bdate_range(start, end)
    return pd.DataFrame({"date": d, "close": price, "volume": float(volume)})


RAW = {"SA": _bars(10, 1000), "SA2": _bars(10, 500), "SB": _bars(2.5, 100000), "SC": _bars(20, 300),
       "SD": _bars(50, 1000), "SE": _bars(8, 1000, end="2020-02-10"), "SG": _bars(100, 1000, start="2020-01-30")}
SECS = pd.DataFrame({"security_id": ["SA", "SA2", "SB", "SC", "SD", "SE", "SG"],
                     "cik": ["0000000001", "0000000001", None, None, None, "0000000002", None],
                     "security_type": ["operating", "operating", "operating_no_cik", "operating_no_cik",
                                       "fund_trust", "operating", "operating_no_cik"]})


def test_formation_dates_exclude_last_month():
    assert formation_dates(SESS, END) == [pd.Timestamp("2019-11-29"), pd.Timestamp("2019-12-31"), pd.Timestamp("2020-01-31")]


def test_universe_rules_and_later_delisted_member():
    u = build_universe(RAW, SECS, SESS, RULE, END)
    jan = u[u.formation_date == pd.Timestamp("2020-01-31")].sort_values("rank")
    assert jan.security_id.tolist() == ["SA", "SE"]
    assert jan["med_dv"].tolist() == [10000.0, 8000.0]
    assert jan["close_raw"].tolist() == [10.0, 8.0]


def test_members_on_expands_to_sessions():
    m = members_on(build_universe(RAW, SECS, SESS, RULE, END), SESS)
    feb = m[(m.date >= "2020-02-01") & (m.security_id == "SE")]
    assert len(feb) == 20


def test_universe_version_depends_on_rule_and_data():
    a = universe_version(RULE, "d" * 64)
    assert a == universe_version(RULE, "d" * 64) and len(a) == 16
    assert a != universe_version(UniverseRule(), "d" * 64) and a != universe_version(RULE, "e" * 64)
```

  Expected selection on 2020-01-31: SB fails price, SD is `fund_trust`, SG has 2 bars of history, SA2 loses to SA on CIK `0000000001`, SC (6,000) ranks below SE (8,000).

- [ ] **Step 2:** Run `cd backend && python -m pytest tests/ml/test_universe.py -q`. Expected: FAIL (`ModuleNotFoundError: ml.foundation.universe`).
- [ ] **Step 3:** Implement per spec 7.9. Extend `derive_all` to write the default universe after the dataset version is computed. The universe is not part of `dataset_version` (spec 7.13); its own id is `universe_version(rule, dataset_version)`.
- [ ] **Step 4:** Run the tests again. Expected: PASS. Run `python -m pytest tests/ml -q`. Expected: PASS.
- [ ] **Step 5:** Commit: `git add backend/ml/foundation backend/tests/ml/test_universe.py && git -c user.name="Yash Joshi" commit -m "feat(ml-data): monthly point-in-time liquidity universe including later-delisted names"`.

---

### Task 9: Data quality checks and acceptance command

**Files:**
- Create: `backend/ml/foundation/quality.py`, `backend/ml/foundation/acceptance.py`, `backend/tests/ml/test_foundation_quality.py`
- Modify: `backend/ml/foundation/backfill.py` (`main` runs `run_quality` after `derive_all`, writes `qc/<dataset_version>.json`, exits 1 on errors; `run_backfill` itself does not run quality checks)

**Interfaces:**
- Consumes: everything from Tasks 4-8; `app.services.market_calendar.is_trading_day`; `ml.pit_features.map_cusip_to_cik`.
- Produces:
  - `@dataclass class QCResult: check: str; severity: str; value: float; threshold: float | None; detail: dict`
  - `CALENDAR_ALLOWLIST = (date(2018, 12, 5), date(2025, 1, 9))`
  - `def check_calendar(sessions: pd.DatetimeIndex, start: date, end: date) -> QCResult`
  - `def check_coverage_13f(f13: pd.DataFrame, identifiers: pd.DataFrame, cusip_cik: pd.DataFrame, bar_months: pd.DataFrame) -> list[QCResult]` (`bar_months`: `security_id, month`; one result per quarter plus `coverage_dying`)
  - `def check_month_counts(bar_months: pd.DataFrame, securities: pd.DataFrame) -> QCResult`
  - `def check_gaps(raw_bars: Mapping[str, pd.DataFrame], sessions: pd.DatetimeIndex, members: pd.DataFrame) -> QCResult`
  - `def check_ohlc(raw_bars: Mapping[str, pd.DataFrame], members: pd.DataFrame) -> QCResult`
  - `def check_splits(raw: pd.DataFrame, vendor_all: pd.DataFrame, events: pd.DataFrame, security_id: str) -> list[QCResult]` (`split_missing`, `split_mismatch`)
  - `def check_dividends(tri: Mapping[str, pd.DataFrame], vendor_all: Mapping[str, pd.DataFrame]) -> QCResult`
  - `def check_duplicates(securities: pd.DataFrame, identifiers: pd.DataFrame) -> QCResult`
  - `def check_ticker_reuse(ticker_ranges: pd.DataFrame) -> list[QCResult]` (`ticker_reuse` info, `ticker_overlap` error)
  - `def check_exits(exits: pd.DataFrame) -> QCResult`
  - `def run_quality(store: PitStore, data_end: date) -> list[QCResult]`; `class DataQualityError(Exception)`; `def raise_on_errors(results: Sequence[QCResult]) -> None`
  - `acceptance.py`: `ACCEPTANCE_LAST_BARS = {"TWTR": date(2022, 10, 27), "FRC": date(2023, 4, 28), "SIVB": date(2023, 3, 9), "ATVI": date(2023, 10, 13), "SPLK": date(2024, 3, 15), "VMW": date(2023, 11, 21), "XLNX": date(2022, 2, 11)}`; `def acceptance_checks(store: PitStore, data_end: date, *, only: Sequence[str] | None = None) -> list[QCResult]` (AC1-AC9 of spec 12, names `"AC1"`..`"AC9"`); `def main(argv: Sequence[str] | None = None) -> int`.

- [ ] **Step 1: Write the failing tests** in `backend/tests/ml/test_foundation_quality.py`:

```python
import subprocess
from datetime import date
from pathlib import Path

import pandas as pd
import pytest

from ml.foundation.acceptance import acceptance_checks
from ml.foundation.backfill import run_backfill
from ml.foundation.quality import (DataQualityError, QCResult, check_calendar, check_coverage_13f, check_dividends,
                                   check_duplicates, check_exits, check_gaps, check_month_counts, check_ohlc,
                                   check_splits, check_ticker_reuse, raise_on_errors)
from ml.pit_store import PitStore
from ml_fakes import FakeAlpacaSource, FakeEdgarSource, FakeFigiSource


def test_calendar_allows_known_closures_only():
    days = pd.bdate_range("2018-12-03", "2018-12-07")
    assert check_calendar(days.drop(pd.Timestamp("2018-12-05")), date(2018, 12, 3), date(2018, 12, 7)).severity == "info"
    bad = check_calendar(days.drop(pd.Timestamp("2018-12-06")), date(2018, 12, 3), date(2018, 12, 7))
    assert (bad.severity, bad.value) == ("error", 1)


def test_coverage_13f_ratio():
    f13 = pd.DataFrame({"cusip": ["C1", "C2", "C3", "C4"], "name": ["A CORP", "B CORP", "C CORP", "D CORP"],
                        "holders": [50] * 4, "period": pd.to_datetime(["2022-06-30"] * 4)})
    ids = pd.DataFrame({"security_id": ["S1", "S2", "S3"], "id_type": ["cusip"] * 3, "value": ["C1", "C2", "C3"]})
    months = pd.DataFrame({"security_id": ["S1", "S2", "S3"], "month": pd.PeriodIndex(["2022-06"] * 3, freq="M")})
    res = {r.check: r for r in check_coverage_13f(f13, ids, pd.DataFrame(columns=["cusip", "cik"]), months)}
    assert res["coverage_13f:2022Q2"].value == 0.75 and res["coverage_13f:2022Q2"].severity == "error"


def test_split_checks_need_matching_action():
    raw = pd.DataFrame({"date": pd.to_datetime(["2020-01-02", "2020-01-03"]), "close": [100.0, 50.0]})
    vend = pd.DataFrame({"date": raw.date, "close_all": [50.0, 50.0]})
    none = pd.DataFrame(columns=["security_id", "date", "split_factor", "dividend"])
    assert [r.severity for r in check_splits(raw, vend, none, "S1") if r.check == "split_missing"] == ["error"]
    ev = pd.DataFrame({"security_id": ["S1"], "date": [pd.Timestamp("2020-01-03")], "split_factor": [2.0], "dividend": [0.0]})
    assert all(r.severity != "error" for r in check_splits(raw, vend, ev, "S1"))


def test_dividend_mismatch_month_counts_ohlc_duplicates_reuse():
    tri = {"S1": pd.DataFrame({"date": pd.to_datetime(["2021-01-04", "2021-12-31"]), "tri": [100.0, 110.0]})}
    vend = {"S1": pd.DataFrame({"date": pd.to_datetime(["2021-01-04", "2021-12-31"]), "close_all": [100.0, 110.8]})}
    assert check_dividends(tri, vend).severity == "error"
    months = pd.DataFrame({"security_id": [f"S{i}" for i in range(100)] + [f"S{i}" for i in range(94)],
                           "month": pd.PeriodIndex(["2021-01"] * 100 + ["2021-02"] * 94, freq="M")})
    secs = pd.DataFrame({"security_id": [f"S{i}" for i in range(100)], "security_type": ["operating"] * 100})
    assert check_month_counts(months, secs).severity == "error"
    bars = {"S1": pd.DataFrame({"date": pd.to_datetime(["2021-01-04"]), "open": [10.0], "high": [11.0], "low": [10.5],
                                "close": [10.2], "volume": [100.0]})}
    members = pd.DataFrame({"date": pd.to_datetime(["2021-01-04"]), "security_id": ["S1"]})
    assert check_ohlc(bars, members).severity == "error"
    secs2 = pd.DataFrame({"security_id": ["S1", "S2"], "fingerprint": ["f", "f"]})
    assert check_duplicates(secs2, pd.DataFrame(columns=["security_id", "id_type", "value"])).severity == "error"
    rng = pd.DataFrame({"security_id": ["S1", "S2"], "symbol": ["FB", "FB"],
                        "valid_from": pd.to_datetime(["2016-01-04", "2022-06-01"]),
                        "valid_to": pd.to_datetime(["2022-06-08", "2026-11-27"]), "source": ["name_change", "name_change"]})
    assert {r.check: r.severity for r in check_ticker_reuse(rng)}["ticker_overlap"] == "error"


def test_gaps_and_exit_unknown_share():
    sessions = pd.bdate_range("2021-03-01", "2021-03-31")
    days = sessions.delete(range(5, 11))                       # 6 missing sessions in a row
    bars = {"S1": pd.DataFrame({"date": days, "close": 10.0})}
    members = pd.DataFrame({"date": sessions, "security_id": "S1"})
    assert (check_gaps(bars, sessions, members).severity, check_gaps(bars, sessions, members).value) == ("error", 1.0)
    exits = pd.DataFrame({"security_id": ["S1", "S2", "S3"], "exit_type": ["unknown", "cash_merger", "cash_merger"]})
    r = check_exits(exits)
    assert (r.check, r.severity, r.value) == ("exit_unknown_share", "warning", pytest.approx(1 / 3))


def test_raise_on_errors():
    with pytest.raises(DataQualityError, match="split_missing"):
        raise_on_errors([QCResult("split_missing", "error", 1, 0, {}), QCResult("gaps", "warning", 2, 5, {})])


def test_acceptance_identity_exits_reuse_split_on_fixture_world(tmp_path):
    store = PitStore(tmp_path)
    run_backfill(FakeAlpacaSource(strict=False), FakeEdgarSource(), FakeFigiSource(), store, data_end=date(2026, 11, 30))
    res = {r.check: r for r in acceptance_checks(store, date(2026, 11, 30), only=("AC2", "AC3", "AC4"))}
    assert all(r.severity == "info" for r in res.values()), {k: v.detail for k, v in res.items()}


def test_app_does_not_import_research_packages():
    root = Path(__file__).resolve().parents[2] / "app"
    out = subprocess.run(["grep", "-rnE", r"ml\.(foundation|eval)([^a-z_]|$)|from ml import (foundation|eval)", str(root)],
                         capture_output=True, text=True)
    assert out.stdout == ""
```

  In the fixture world AC1 cannot pass for SPLK and VMW (not in the fixtures), so the fixture test runs only AC2-AC4; AC1 and AC5-AC9 are checked on the real store in Task 10.

- [ ] **Step 2:** Run `cd backend && python -m pytest tests/ml/test_foundation_quality.py -q`. Expected: FAIL (`ModuleNotFoundError: ml.foundation.quality`).
- [ ] **Step 3:** Implement per spec 7.11 (thresholds and severities exactly as tabled; passing results use severity `info`) and spec 12 AC1-AC9 for `acceptance_checks`. `acceptance.main` prints one line per check (`AC4 PASS 0.0074615`) and returns 1 if any check is not `info`.
- [ ] **Step 4:** Run the tests again. Expected: PASS. Run `python -m pytest tests/ml -q`. Expected: PASS.
- [ ] **Step 5:** Commit: `git add backend/ml/foundation backend/tests/ml/test_foundation_quality.py && git -c user.name="Yash Joshi" commit -m "feat(ml-data): loud data quality checks and acceptance command"`.

---

### Task 10 (OWNER): Real backfill, quality checks and acceptance

Needs Alpaca and OpenFIGI credentials (repository secrets), AWS write to the ML bucket, and 2 to 3 runs of up to 350 minutes each on GitHub Actions. Cost: Actions minutes and a few hundred MB of S3.

- [ ] **Step 1:** Decide O7 (where it runs) and O8 (OpenFIGI). If OpenFIGI is not approved, use `openfigi: false`.
- [ ] **Step 2:** Make sure the 13F and FSDS stores from Phase 11 are in S3: `aws s3 ls s3://quanttrade-ml-artifacts-208638972407/pit-store/f13/ | head` and the same for `pit-store/fsds/sub/`. If missing, push them from the machine that has the Phase 11 store (`python -c "from ml.pit_store import PitStore; s=PitStore(); s.push('f13'); s.push('fsds/sub')"`).
- [ ] **Step 3:** Run workflow "ML foundation backfill" with `mode=full`, `data_end=2026-11-30`. If it times out, run it again with the same inputs until it finishes (it resumes). Expected final log: `dataset_version <64 hex>` and no `errors`.
- [ ] **Step 4:** Locally: `cd backend && python -c "from ml.pit_store import PitStore; PitStore('/tmp/pit').pull('foundation')"` then `python -m ml.foundation.acceptance --root /tmp/pit --data-end 2026-11-30`. Expected: every line `PASS`. For any `FAIL`, keep the output and decide with the engineer whether the data, the assumption (spec 13) or the check is wrong before changing anything.
- [ ] **Step 5:** Run the workflow again with `mode=incremental`, `data_end=2026-11-30`. Expected: `bar_rows_written 0` and the same `dataset_version` (AC11).
- [ ] **Step 6:** Write the `dataset_version`, the QC summary (counts per check) and the request count into the description of the Task 17 commit. Do not commit data files.

---

### Task 11: Labels and evaluation panel

**Files:**
- Create: `backend/ml/eval/__init__.py`, `backend/ml/eval/labels.py`, `backend/ml/eval/panel.py`, `backend/tests/ml/ml_synthetic.py`, `backend/tests/ml/test_eval_labels.py`

**Interfaces:**
- Consumes: `total_return_index` (Task 7), exits (Task 7), `members_on`, `build_universe`, `UniverseRule` (Task 8), `BarStore`, `dataset_version`, `sessions_from_store` (Task 6); `ml.gate_pipeline.compute_features`, `BASE_FEATURES`, `EXTENDED_FEATURES`; `ml.pit_features.winsorize_by_date`, `sector_from_sic`.
- Produces:
  - `labels.py`: `def forward_labels(tri: pd.DataFrame, exits: pd.DataFrame, sessions: pd.DatetimeIndex, data_end: date, *, horizon: int = 20, lag: int = 1, convention: str = "primary") -> pd.DataFrame` (`tri` long: `security_id, date, tri, close_raw`; output `date, security_id, label, entry_filled`).
  - `panel.py`: `@dataclass class Foundation: securities: pd.DataFrame; exits: pd.DataFrame; universe: pd.DataFrame; tri: pd.DataFrame; bars: pd.DataFrame; sessions: pd.DatetimeIndex; sector_map: dict[str, str]; dataset_version: str; data_end: date`; `def load_foundation(store: PitStore, data_end: date, rule: UniverseRule) -> Foundation` (reads `universe/<universe_version(rule, dataset_version)>.parquet` if present, else builds it with `build_universe`); `FEATURES: list[str]` (the 25 of `BASE_FEATURES + EXTENDED_FEATURES`); `def build_eval_panel(f: Foundation, *, horizon: int = 20, lag: int = 1) -> pd.DataFrame` (columns `date, security_id, sector, <FEATURES winsorised>, label, label_conservative, entry_filled`); `def training_target(df: pd.DataFrame, q: float = 0.01) -> pd.Series`.
  - `ml_synthetic.py`: `def make_synthetic_foundation(root: Path, *, n_securities: int = 40, n_sessions: int = 1100, seed: int = 0, top_n: int = 30) -> dict` (writes a complete foundation store with SPY, random-walk securities with a weak planted 20-session signal, two cash-merger exits in the first half, universe with `UniverseRule(top_n=top_n, min_history=60, lookback=20, min_periods=15)`; returns `{"dataset_version": str, "data_end": date, "rule": UniverseRule}`).

- [ ] **Step 1: Write the failing tests** in `backend/tests/ml/test_eval_labels.py`:

```python
import inspect
import math

import numpy as np
import pandas as pd
import pytest

import ml.eval.labels as labels_mod
import ml.eval.panel as panel_mod
from ml.eval.labels import forward_labels
from ml.eval.panel import build_eval_panel, load_foundation, training_target
from ml.foundation.universe import members_on
from ml.pit_store import PitStore
from ml_synthetic import make_synthetic_foundation

SESS = pd.bdate_range("2020-01-01", periods=40)
END = SESS[-1].date()
NO_EXITS = pd.DataFrame(columns=["security_id", "last_bar_date", "exit_date", "exit_type", "exit_value",
                                 "exit_value_conservative"])


def _tri(sid, values, start=0):
    d = SESS[start:start + len(values)]
    return pd.DataFrame({"security_id": sid, "date": d, "tri": values, "close_raw": values})


def _exits(sid, last_i, value, conservative):
    return pd.DataFrame({"security_id": [sid], "last_bar_date": [SESS[last_i]], "exit_date": [SESS[last_i + 1]],
                         "exit_type": ["cash_merger" if value == conservative else "unknown"],
                         "exit_value": [value], "exit_value_conservative": [conservative]})


def _label(df, sid, i, **kw):
    out = forward_labels(df, kw.pop("exits", NO_EXITS), SESS, END, **kw)
    return out[(out.security_id == sid) & (out.date == SESS[i])].iloc[0]


def test_label_uses_next_session_entry():
    row = _label(_tri("SX", [100 * 1.01 ** i for i in range(40)]), "SX", 0)
    assert row.label == pytest.approx(20 * math.log(1.01)) and bool(row.entry_filled)


def test_label_nan_only_when_window_open():
    tri = _tri("SX", [100 * 1.01 ** i for i in range(40)])
    assert not math.isnan(_label(tri, "SX", 18).label)
    assert math.isnan(_label(tri, "SX", 19).label)


def test_cash_exit_inside_window():
    row = _label(_tri("SY", [50.0] * 11), "SY", 0, exits=_exits("SY", 10, 55.0, 55.0))
    assert row.label == pytest.approx(math.log(1.1))


def test_conservative_unknown_exit():
    row = _label(_tri("SY", [50.0] * 11), "SY", 0, exits=_exits("SY", 10, 50.0, 35.0), convention="conservative")
    assert row.label == pytest.approx(math.log(0.7))


def test_unfilled_entry_when_exit_on_next_session():
    row = _label(_tri("SZ", [20.0]), "SZ", 0, exits=_exits("SZ", 0, 20.0, 14.0))
    assert row.label == 0.0 and not bool(row.entry_filled)


def test_extreme_label_is_kept():
    values = [10.0] * 2 + [60.0] * 38
    row = _label(_tri("SW", values), "SW", 0)
    assert row.label == pytest.approx(math.log(6))


def test_no_clean_panel_in_eval():
    assert "clean_panel" not in inspect.getsource(panel_mod) + inspect.getsource(labels_mod)


def test_training_target_clips_without_dropping():
    df = pd.DataFrame({"date": [SESS[0]] * 100, "label": list(range(99)) + [1000.0]})
    y = training_target(df, q=0.01)
    assert len(y) == 100 and y.max() == pytest.approx(np.quantile(df.label, 0.99))


def test_panel_rows_equal_member_bar_pairs(tmp_path):
    meta = make_synthetic_foundation(tmp_path)
    f = load_foundation(PitStore(tmp_path), meta["data_end"], meta["rule"])
    panel = build_eval_panel(f)
    expected = members_on(f.universe, f.sessions).merge(f.tri[["security_id", "date"]], on=["security_id", "date"])
    assert len(panel) == len(expected)
    assert set(panel.loc[panel.label.isna(), "date"]) <= set(f.sessions[-21:])
    assert f.dataset_version == meta["dataset_version"]
```

- [ ] **Step 2:** Run `cd backend && python -m pytest tests/ml/test_eval_labels.py -q`. Expected: FAIL (`ModuleNotFoundError: ml.eval`).
- [ ] **Step 3:** Implement per spec 8.1 and 8.2. `build_eval_panel` computes features with `compute_features` on `close = tri`, `volume` raw, `symbol = security_id`, drops `target_h20`, joins membership and bars, winsorises the 25 features with `winsorize_by_date` (q = 0.01), and adds `label`, `label_conservative`, `entry_filled`. `make_synthetic_foundation` writes through the same foundation APIs (`BarStore`, master tables, `derive_all`) so its dataset version is real.
- [ ] **Step 4:** Run the tests again. Expected: PASS. Run `python -m pytest tests/ml -q`. Expected: PASS.
- [ ] **Step 5:** Commit: `git add backend/ml/eval backend/tests/ml/ml_synthetic.py backend/tests/ml/test_eval_labels.py && git -c user.name="Yash Joshi" commit -m "feat(ml-eval): next-session labels with delisting returns and an unfiltered panel"`.

---

### Task 12: Cost model and next-session backtest

**Files:**
- Create: `backend/ml/eval/costs.py`, `backend/ml/eval/backtest.py`, `backend/tests/ml/test_eval_backtest.py`

**Interfaces:**
- Consumes: `Foundation.bars` and `Foundation.tri` (Task 11); `ml.phase9_ic.select_top_k`.
- Produces:
  - `costs.py`: `@dataclass(frozen=True) class CostModel: fee_bps: float = 1.0; half_spread_floor_bps: float = 1.0; half_spread_cap_bps: float = 200.0; impact_k: float = 1.0; aum_usd: float = 1_000_000.0`; `def abdi_ranaldo_spread(high: pd.Series, low: pd.Series, close: pd.Series, window: int = 63, min_pairs: int = 21) -> pd.Series`; `def half_spread_bps(spread: float | np.ndarray, model: CostModel) -> float | np.ndarray`; `def cost_inputs(bars: pd.DataFrame, window: int = 63) -> pd.DataFrame` (`bars` long `security_id, date, high, low, close, volume, tri, close_raw`; output `date, security_id, half_spread_bps, sigma_daily, adv_usd` with cross-sectional median fallbacks); `def trade_cost(dw: float, half_spread_bps: float, sigma_daily: float, adv_usd: float, model: CostModel) -> float`.
  - `backtest.py`: `def run_backtest(scores: pd.DataFrame, returns: pd.DataFrame, costs: pd.DataFrame, sector_map: Mapping[str, str], *, top_k: int, horizon: int, offset: int, model: CostModel, max_sector_weight: float = 0.25, select: str = "top_k") -> dict` (keys `dates, gross, net, turnover, symbol_contrib, sector_contrib`); `def run_offsets(scores, returns, costs, sector_map, *, top_k: int, horizon: int, offsets: int, model: CostModel, max_sector_weight: float = 0.25) -> dict` (keys `per_offset` (list of dicts with `active_ann, sharpe, mdd, ew_mdd, active_period_returns, max_symbol_share, max_sector_share, total_contribution`), `active_ann_mean, sharpe_mean, mdd_median, ew_mdd_median, max_symbol_share_median, max_sector_share_median, total_contribution_median`). `scores`: `date, security_id, pred`; `returns`: `date, security_id, ret, filled`.

- [ ] **Step 1: Write the failing tests** in `backend/tests/ml/test_eval_backtest.py`:

```python
import math

import pandas as pd
import pytest

from ml.eval.backtest import run_backtest, run_offsets
from ml.eval.costs import CostModel, abdi_ranaldo_spread, half_spread_bps, trade_cost

FLAT10 = CostModel(fee_bps=10.0, half_spread_floor_bps=0.0, half_spread_cap_bps=0.0, impact_k=0.0, aum_usd=1.0)
D = pd.bdate_range("2020-01-01", periods=4)


def _frames(filled_a=True):
    rows = [(D[0], "A", 3, 0.10), (D[0], "B", 2, 0.0), (D[0], "C", 1, -0.05),
            (D[1], "A", 3, 0.0), (D[1], "B", 2, 0.0), (D[1], "C", 1, 0.0),
            (D[2], "A", 1, 0.0), (D[2], "B", 3, 0.20), (D[2], "C", 2, 0.0),
            (D[3], "A", 1, 0.0), (D[3], "B", 3, 0.0), (D[3], "C", 2, 0.0)]
    df = pd.DataFrame(rows, columns=["date", "security_id", "pred", "ret"])
    rets = df[["date", "security_id", "ret"]].assign(filled=True)
    if not filled_a:
        rets.loc[(rets.date == D[0]) & (rets.security_id == "A"), "filled"] = False
    costs = df[["date", "security_id"]].assign(half_spread_bps=0.0, sigma_daily=0.0, adv_usd=1.0)
    return df[["date", "security_id", "pred"]], rets, costs


def test_abdi_ranaldo_alternating_and_constant_closes():
    idx = pd.bdate_range("2020-01-01", periods=63)
    hi, lo = pd.Series(101.0, index=idx), pd.Series(99.0, index=idx)
    s = abdi_ranaldo_spread(hi, lo, pd.Series([101.0 if i % 2 == 0 else 99.0 for i in range(63)], index=idx))
    assert s.iloc[-1] == pytest.approx(0.0200007, abs=1e-7)
    assert s.iloc[:21].isna().all() and not math.isnan(s.iloc[21])
    assert half_spread_bps(s.iloc[-1], CostModel()) == pytest.approx(100.003, abs=1e-3)
    flat = abdi_ranaldo_spread(hi, lo, pd.Series(math.sqrt(101 * 99), index=idx))
    assert flat.iloc[-1] == 0.0


def test_half_spread_clip_and_trade_cost():
    m = CostModel()
    assert half_spread_bps(0.0, m) == 1.0 and half_spread_bps(0.05, m) == 200.0
    assert trade_cost(0.05, 5.0, 0.02, 5_000_000, m) == pytest.approx(0.05 * (1.0 + 5.0 + 20.0) / 1e4)


def test_two_periods_with_drift_turnover():
    scores, rets, costs = _frames()
    s = run_backtest(scores, rets, costs, {}, top_k=1, horizon=2, offset=0, model=FLAT10)
    e = run_backtest(scores, rets, costs, {}, top_k=1, horizon=2, offset=0, model=FLAT10, select="all")
    assert s["dates"] == [D[0], D[2]]
    assert s["net"] == pytest.approx([0.099, 0.198])
    assert e["net"] == pytest.approx([0.0156667, 0.0666120], abs=1e-7)
    assert e["turnover"][1] == pytest.approx(0.0546448, abs=1e-7)


def test_unfilled_name_earns_zero_and_costs_nothing():
    scores, rets, costs = _frames(filled_a=False)
    s = run_backtest(scores, rets, costs, {}, top_k=1, horizon=2, offset=0, model=FLAT10)
    assert s["gross"][0] == 0.0 and s["net"][0] == 0.0


def test_offsets_aggregate():
    scores, rets, costs = _frames()
    out = run_offsets(scores, rets, costs, {}, top_k=1, horizon=2, offsets=2, model=FLAT10)
    assert len(out["per_offset"]) == 2
    first = out["per_offset"][0]
    assert first["active_period_returns"] == pytest.approx([0.0833333, 0.1313880], abs=1e-7)
    assert out["active_ann_mean"] == pytest.approx(
        sum(p["active_ann"] for p in out["per_offset"]) / 2)
```

- [ ] **Step 2:** Run `cd backend && python -m pytest tests/ml/test_eval_backtest.py -q`. Expected: FAIL (`ModuleNotFoundError: ml.eval.costs`).
- [ ] **Step 3:** Implement per spec 8.5 and 8.6. Annualisation `x 252 / horizon` for means and `sqrt(252 / horizon)` for Sharpe. `select="all"` holds every row on the date with equal weight and ignores the sector cap; `select="top_k"` uses `ml.phase9_ic.select_top_k` with `max_consecutive` large enough to be inactive (`10**9`) and no frequency rules.
- [ ] **Step 4:** Run the tests again. Expected: PASS. Run `python -m pytest tests/ml -q`. Expected: PASS.
- [ ] **Step 5:** Commit: `git add backend/ml/eval backend/tests/ml/test_eval_backtest.py && git -c user.name="Yash Joshi" commit -m "feat(ml-eval): spread and impact cost model, next-session backtest over 20 offsets"`.

---

### Task 13: Walk-forward with seed averaging, and the baseline suite

**Files:**
- Create: `backend/ml/eval/walkforward.py`, `backend/ml/eval/baseline_suite.py`, `backend/tests/ml/test_eval_walkforward.py`

**Interfaces:**
- Consumes: `ml.phase9_ic.generate_folds`; `ml.gate_pipeline.LGBM_PARAMS`; `build_eval_panel`, `training_target`, `FEATURES` (Task 11).
- Produces:
  - `walkforward.py`: `EXECUTION_LAG = 1`; `@dataclass(frozen=True) class WFSpec: train_min: int = 756; test_days: int = 63; step: int = 63; embargo: int = 5; train_every: int = 5; fold_offset: int = 0`; `def eval_folds(n_dates: int, spec: WFSpec, horizon: int = 20) -> list[dict]`; `def fit_predict_seeds(Xtr: np.ndarray, ytr: np.ndarray, Xte: np.ndarray, seeds: Sequence[int], params: Mapping, n_jobs: int = 4) -> np.ndarray` (shape `(len(seeds), len(Xte))`); `def run_walkforward(panel: pd.DataFrame, features: Sequence[str], spec: WFSpec, seeds: Sequence[int], params: Mapping, *, n_jobs: int = 4) -> tuple[pd.DataFrame, list[dict]]` (predictions `date, security_id, pred, seed_<s>...`; fold metadata).
  - `baseline_suite.py`: `BASELINES = ("random", "mom_12_1", "st_reversal_20d", "ew_universe")`; `def baseline_scores(panel: pd.DataFrame, name: str, seeds: Sequence[int]) -> pd.DataFrame` (`date, security_id, pred`; `ew_universe` raises `ValueError`).

- [ ] **Step 1: Write the failing tests** in `backend/tests/ml/test_eval_walkforward.py`:

```python
import numpy as np
import pandas as pd
import pytest

from ml.eval.baseline_suite import baseline_scores
from ml.eval.panel import FEATURES, build_eval_panel, load_foundation
from ml.eval.walkforward import WFSpec, eval_folds, fit_predict_seeds, run_walkforward
from ml.gate_pipeline import LGBM_PARAMS
from ml.pit_store import PitStore
from ml_synthetic import make_synthetic_foundation

PARAMS = {**LGBM_PARAMS, "n_estimators": 20}


def test_eval_folds_have_26_session_gap():
    f = eval_folds(1000, WFSpec(), horizon=20)
    assert f[0] == {"train_end": 729, "test_start": 756, "test_end": 818}
    assert len(f) == 3
    assert all(x["test_start"] - x["train_end"] == 27 for x in f)


def test_seed_rows_are_independent_single_seed_fits():
    rng = np.random.default_rng(0)
    X = rng.normal(size=(400, 3))
    y = X[:, 0] + rng.normal(scale=0.1, size=400)
    P = fit_predict_seeds(X[:300], y[:300], X[300:], (42, 1), PARAMS, n_jobs=1)
    assert P.shape == (2, 100)
    np.testing.assert_allclose(P[1], fit_predict_seeds(X[:300], y[:300], X[300:], (1,), PARAMS, n_jobs=1)[0])


def test_walkforward_pred_is_seed_mean(tmp_path):
    meta = make_synthetic_foundation(tmp_path)
    panel = build_eval_panel(load_foundation(PitStore(tmp_path), meta["data_end"], meta["rule"]))
    preds, folds = run_walkforward(panel, FEATURES, WFSpec(train_min=300), (42, 1), PARAMS, n_jobs=1)
    assert {"date", "security_id", "pred", "seed_42", "seed_1"} <= set(preds.columns)
    np.testing.assert_allclose(preds.pred, (preds.seed_42 + preds.seed_1) / 2)
    assert folds[0]["test_start_idx"] - folds[0]["train_end_idx"] == 27


def test_baselines():
    d = pd.Timestamp("2020-01-02")
    panel = pd.DataFrame({"date": [d, d], "security_id": ["A", "B"], "mom_12_1": [0.3, -0.1], "momentum_20d": [0.05, -0.02]})
    assert baseline_scores(panel, "mom_12_1", (42,)).pred.tolist() == [0.3, -0.1]
    assert baseline_scores(panel, "st_reversal_20d", (42,)).pred.tolist() == [-0.05, 0.02]
    assert baseline_scores(panel, "random", (42, 1)).pred.tolist() == baseline_scores(panel, "random", (42, 1)).pred.tolist()
    with pytest.raises(ValueError):
        baseline_scores(panel, "ew_universe", (42,))
```

- [ ] **Step 2:** Run `cd backend && python -m pytest tests/ml/test_eval_walkforward.py -q`. Expected: FAIL (`ModuleNotFoundError: ml.eval.walkforward`).
- [ ] **Step 3:** Implement per spec 8.3, 8.4 and 8.7. `eval_folds` calls `generate_folds(n_dates, spec.train_min + spec.fold_offset, spec.test_days, spec.step, horizon=horizon + EXECUTION_LAG, embargo=spec.embargo)`. Training rows: `label` not null, every `train_every`-th session index, target `training_target`. Fold metadata includes `train_end_idx`, `test_start_idx`, `test_end_idx` and their dates. Random baseline: one `numpy.random.default_rng(seed)` uniform draw per row in `(date, security_id)` order for each seed, averaged over seeds.
- [ ] **Step 4:** Run the tests again. Expected: PASS. Run `python -m pytest tests/ml -q`. Expected: PASS.
- [ ] **Step 5:** Commit: `git add backend/ml/eval backend/tests/ml/test_eval_walkforward.py && git -c user.name="Yash Joshi" commit -m "feat(ml-eval): purged walk-forward with seed-averaged predictions and baseline suite"`.

---

### Task 14: Trial registry and deflated Sharpe haircut

**Files:**
- Create: `backend/ml/eval/trials.py`, `backend/tests/ml/test_trials.py`

**Interfaces:**
- Consumes: `ml.gate_stats.deflated_sharpe`; `ml.pit_store.PitStore` (for `push("trials")` in the harness CLI only).
- Produces:
  - `def trial_id(config: Mapping) -> str`
  - `class TrialRegistry`: `__init__(self, root: Path)` (files in `root / "trials"`); `register(self, config: Mapping, *, kind: str, prereg_id: str, prereg_sha256: str, dataset_version: str) -> dict` (writes `status "started"` only if the id is new; returns the stored record); `complete(self, trial_id: str, result: Mapping) -> None`; `records(self) -> list[dict]`; `count(self, kind: str = "model") -> int`; `n_trials(self, historical_offset: int) -> int`; `sharpe_variance(self) -> float | None` (variance, `ddof=1`, of `mean/std(ddof=1)` of `result["active_period_returns"]` over completed model trials; `None` with fewer than 2); `pinned_prereg_sha(self, prereg_id: str) -> str | None`.
  - `def deflated_sharpe_haircut(period_returns: Sequence[float], registry: TrialRegistry, historical_offset: int) -> dict`.

- [ ] **Step 1: Write the failing tests** in `backend/tests/ml/test_trials.py`:

```python
import json

import numpy as np
import pytest

from ml.eval.trials import TrialRegistry, deflated_sharpe_haircut, trial_id

CFG = {"name": "m1", "features": ["a", "b"], "params": {"n_estimators": 300}}
KW = dict(prereg_id="gate-v3", prereg_sha256="aa", dataset_version="dv")


def test_trial_id_is_canonical():
    assert trial_id({"b": 1, "a": [1, 2]}) == trial_id({"a": [1, 2], "b": 1})
    assert len(trial_id(CFG)) == 16


def test_register_before_run_and_count(tmp_path):
    reg = TrialRegistry(tmp_path)
    r = reg.register(CFG, kind="model", **KW)
    assert json.loads((tmp_path / "trials" / f"{r['trial_id']}.json").read_text())["status"] == "started"
    reg.register(CFG, kind="model", **KW)
    reg.register({**CFG, "name": "m2"}, kind="model", **KW)
    reg.register({"name": "random"}, kind="baseline", **KW)
    assert reg.count("model") == 2
    assert reg.n_trials(historical_offset=40) == 42
    assert reg.pinned_prereg_sha("gate-v3") == "aa"


def test_sharpe_variance_from_completed(tmp_path):
    reg = TrialRegistry(tmp_path)
    a = reg.register(CFG, kind="model", **KW)["trial_id"]
    b = reg.register({**CFG, "name": "m2"}, kind="model", **KW)["trial_id"]
    assert reg.sharpe_variance() is None
    ra, rb = [0.01, 0.02, 0.0, 0.01], [0.03, -0.01, 0.02, 0.0]
    reg.complete(a, {"active_period_returns": ra})
    reg.complete(b, {"active_period_returns": rb})
    sr = [np.mean(x) / np.std(x, ddof=1) for x in (ra, rb)]
    assert reg.sharpe_variance() == pytest.approx(np.var(sr, ddof=1))
    assert {r["status"] for r in reg.records()} == {"completed"}


def test_dsr_haircut_uses_registry_count(tmp_path):
    reg = TrialRegistry(tmp_path)
    reg.register(CFG, kind="model", **KW)
    reg.register({**CFG, "name": "m2"}, kind="model", **KW)
    out = deflated_sharpe_haircut([0.01, 0.02, -0.005, 0.015, 0.0, 0.01, 0.02, -0.01, 0.005, 0.012, 0.008], reg, 40)
    assert out["n_trials"] == 42 and 0.0 <= out["dsr"] <= 1.0
```

- [ ] **Step 2:** Run `cd backend && python -m pytest tests/ml/test_trials.py -q`. Expected: FAIL (`ModuleNotFoundError: ml.eval.trials`).
- [ ] **Step 3:** Implement per spec 8.8: `trial_id` = first 16 hex of sha256 of `json.dumps(config, sort_keys=True, separators=(",", ":"))`; atomic writes (`tmp` then `os.replace`); record fields `trial_id, kind, config, prereg_id, prereg_sha256, dataset_version, status, started_at, completed_at, result`.
- [ ] **Step 4:** Run the tests again. Expected: PASS. Run `python -m pytest tests/ml -q`. Expected: PASS.
- [ ] **Step 5:** Commit: `git add backend/ml/eval/trials.py backend/tests/ml/test_trials.py && git -c user.name="Yash Joshi" commit -m "feat(ml-eval): trial registry counted before each run, deflated Sharpe haircut"`.

---

### Task 15: Pre-registration, gate v3 and the harness

**Files:**
- Create: `backend/ml/eval/prereg.py`, `backend/ml/eval/gate.py`, `backend/ml/eval/harness.py`, `backend/tests/ml/test_gate_v3.py`

**Interfaces:**
- Consumes: Tasks 11-14; `ml.phase9_ic.daily_spearman`, `nonoverlap_tstat`; `ml.gate_pipeline.publish`; `app.services.backtesting.robustness.pbo_cscv` (reported only).
- Produces:
  - `prereg.py`: `@dataclass(frozen=True) class Prereg: prereg_id: str; dataset_version: str; universe_rule: dict; label: dict; walk_forward: dict; seeds: tuple[int, ...]; portfolio: dict; costs: dict; trials: dict; gates: dict`; `def load_prereg(path: Path) -> Prereg` (`ValueError` naming the missing key); `def file_sha256(path: Path) -> str`; `class DatasetMismatch(Exception)`; `class PreregistrationChanged(Exception)`; `def assert_runnable(prereg: Prereg, sha256: str, registry: TrialRegistry, dataset_version: str) -> None`.
  - `gate.py`: `GATE_V3_CHECKS = ("G1_ic_mean", "G2_ic_tstat", "G3_ic_positive_years", "G4_net_active_return", "G5_deflated_sharpe", "G6_beats_baselines_return", "G7_beats_baselines_ic", "G8_drawdown", "G9_seed_stability", "G10_concentration", "G11_delisting_sensitivity")`; `def compute_metrics(preds: pd.DataFrame, panel: pd.DataFrame, costs: pd.DataFrame, sector_map: Mapping[str, str], prereg: Prereg, *, n_trials: int, sr_var: float | None) -> dict` (keys used by `evaluate_gate_v3`, plus `per_offset`, `spy` statistics, `pbo`); `def evaluate_gate_v3(model: Mapping, baselines: Mapping[str, Mapping], gates: Mapping[str, float]) -> dict` (`checks`, `gates_passed`, `verdict`); `def status_record(result: Mapping) -> dict` (spec 8.12).
  - `harness.py`: `def run_harness(store_root: Path, prereg_path: Path, model_config: Mapping, *, out_dir: Path, status_path: Path, n_jobs: int = 4) -> dict`; `def render_report(result: Mapping) -> str`; `def main(argv: Sequence[str] | None = None) -> int` (`--root`, `--prereg`, `--model-config <json file>`, `--out`, `--publish` (writes `backend/app/services/ml_promotion_status.json`), `--push-trials`).

  `model` metrics keys: `ic_mean, ic_tstat, ic_positive_years, seed_ics, active_ann, dsr_median, mdd_median, ew_mdd_median, max_symbol_share_median, max_sector_share_median, total_contribution_median, active_ann_conservative`. `baselines`: `{name: {"ic_mean", "active_ann"}}` for `random`, `mom_12_1`, `st_reversal_20d`.

- [ ] **Step 1: Write the failing tests** in `backend/tests/ml/test_gate_v3.py`:

```python
import json
from pathlib import Path

import pytest

from ml.eval.gate import GATE_V3_CHECKS, evaluate_gate_v3
from ml.eval.harness import run_harness
from ml.eval.prereg import DatasetMismatch, PreregistrationChanged, load_prereg
from ml.eval.trials import TrialRegistry
from ml.pit_store import PitStore
from ml_synthetic import make_synthetic_foundation

GATES = {"ic_mean_min": 0.02, "ic_tstat_min": 3.0, "ic_positive_years_min": 0.70, "dsr_min": 0.95,
         "maxdd_slack": 0.05, "seed_ic_ratio_min": 0.5, "max_symbol_contribution": 0.20,
         "max_sector_contribution": 0.35}
MODEL = {"ic_mean": 0.03, "ic_tstat": 3.2, "ic_positive_years": 0.8, "seed_ics": [0.028, 0.03, 0.031, 0.027, 0.029],
         "active_ann": 0.04, "dsr_median": 0.97, "mdd_median": -0.30, "ew_mdd_median": -0.28,
         "max_symbol_share_median": 0.05, "max_sector_share_median": 0.20, "total_contribution_median": 0.5,
         "active_ann_conservative": 0.02}
BASE = {"random": {"ic_mean": 0.0, "active_ann": -0.01}, "mom_12_1": {"ic_mean": 0.01, "active_ann": 0.01},
        "st_reversal_20d": {"ic_mean": 0.02, "active_ann": 0.02}}


def test_all_pass_is_ready():
    r = evaluate_gate_v3(MODEL, BASE, GATES)
    assert tuple(r["checks"]) == GATE_V3_CHECKS and all(r["checks"].values())
    assert (r["gates_passed"], r["verdict"]) == (11, "READY")


@pytest.mark.parametrize("key,value,check", [
    ("ic_mean", 0.019, "G1_ic_mean"), ("ic_tstat", 2.9, "G2_ic_tstat"),
    ("ic_positive_years", 0.6, "G3_ic_positive_years"), ("active_ann", -0.001, "G4_net_active_return"),
    ("dsr_median", 0.94, "G5_deflated_sharpe"), ("active_ann", 0.015, "G6_beats_baselines_return"),
    ("ic_mean", 0.02, "G7_beats_baselines_ic"), ("mdd_median", -0.34, "G8_drawdown"),
    ("seed_ics", [0.03, 0.03, 0.03, 0.03, -0.001], "G9_seed_stability"),
    ("max_symbol_share_median", 0.21, "G10_concentration"), ("total_contribution_median", 0.0, "G10_concentration"),
    ("active_ann_conservative", -0.001, "G11_delisting_sensitivity"),
])
def test_each_check_can_fail(key, value, check):
    r = evaluate_gate_v3({**MODEL, key: value}, BASE, GATES)
    assert r["checks"][check] is False and r["verdict"] == "NOT_READY"


def _prereg(tmp_path, dataset_version):
    p = tmp_path / "prereg.json"
    p.write_text(json.dumps({
        "prereg_id": "gate-v3-test", "dataset_version": dataset_version,
        "universe_rule": {"top_n": 30, "lookback": 20, "min_periods": 15, "min_price": 3.0, "min_history": 60},
        "label": {"horizon": 20, "execution_lag": 1, "fill": "close", "conservative_exit_return": -0.30},
        "walk_forward": {"train_min": 300, "test_days": 63, "step": 63, "embargo": 5, "train_every": 5, "fold_offset": 0},
        "seeds": [42, 1], "portfolio": {"top_k": 5, "max_sector_weight": 0.25, "offsets": 20},
        "costs": {"fee_bps": 1.0, "half_spread_floor_bps": 1.0, "half_spread_cap_bps": 200.0, "impact_k": 1.0,
                  "aum_usd": 1000000, "window": 63},
        "trials": {"historical_offset": 40}, "gates": GATES}))
    return p


MODEL_CFG = {"name": "test_lgbm", "family": "lightgbm", "features": "FEATURES", "params": {"n_estimators": 20}}


def test_harness_end_to_end(tmp_path):
    meta = make_synthetic_foundation(tmp_path / "store")
    status = tmp_path / "status.json"
    status.write_text(json.dumps({"verdict": "NOT_READY"}))
    res = run_harness(tmp_path / "store", _prereg(tmp_path, meta["dataset_version"]), MODEL_CFG,
                      out_dir=tmp_path / "out", status_path=status, n_jobs=1)
    report = (tmp_path / "out" / "report.md").read_text()
    for name in ("random", "mom_12_1", "st_reversal_20d", "ew_universe"):
        assert f"| {name} |" in report
    assert "seed_42" in report and "seed_1" in report
    rc = json.loads(status.read_text())["research_candidate"]
    assert (rc["gate_version"], rc["gates_total"], rc["gates_required"]) == ("v3", 11, 11)
    assert rc["dataset_version"] == meta["dataset_version"] and rc["n_trials"] == 41
    models = [r for r in TrialRegistry(tmp_path / "store").records() if r["kind"] == "model"]
    assert [r["status"] for r in models] == ["completed"]


def test_harness_refuses_wrong_dataset_and_changed_prereg(tmp_path):
    meta = make_synthetic_foundation(tmp_path / "store")
    kw = dict(out_dir=tmp_path / "out", status_path=tmp_path / "status.json", n_jobs=1)
    with pytest.raises(DatasetMismatch):
        run_harness(tmp_path / "store", _prereg(tmp_path, "0" * 64), MODEL_CFG, **kw)
    p = _prereg(tmp_path, meta["dataset_version"])
    run_harness(tmp_path / "store", p, MODEL_CFG, **kw)
    p.write_text(p.read_text().replace('"ic_tstat_min": 3.0', '"ic_tstat_min": 2.0'))
    with pytest.raises(PreregistrationChanged):
        run_harness(tmp_path / "store", p, MODEL_CFG, **kw)


def test_trial_is_recorded_when_fit_crashes(tmp_path):
    meta = make_synthetic_foundation(tmp_path / "store")
    bad = {**MODEL_CFG, "features": ["no_such_feature"]}
    with pytest.raises(KeyError):
        run_harness(tmp_path / "store", _prereg(tmp_path, meta["dataset_version"]), bad,
                    out_dir=tmp_path / "out", status_path=tmp_path / "status.json", n_jobs=1)
    assert [r["status"] for r in TrialRegistry(tmp_path / "store").records()] == ["started"]


def test_load_prereg_names_missing_key(tmp_path):
    p = tmp_path / "p.json"
    p.write_text(json.dumps({"prereg_id": "x"}))
    with pytest.raises(ValueError, match="dataset_version"):
        load_prereg(p)
```

  `"features": "FEATURES"` in a model config means the 25 panel features (`ml.eval.panel.FEATURES`); a list names them explicitly.

- [ ] **Step 2:** Run `cd backend && python -m pytest tests/ml/test_gate_v3.py -q`. Expected: FAIL (`ModuleNotFoundError: ml.eval.gate`).
- [ ] **Step 3:** Implement per spec 8.9, 8.10 and 8.12. `run_harness` order: load prereg and sha; load foundation with the prereg's universe rule; `assert_runnable`; `registry.register(..., kind="model")` (pins the sha on first use); build panel, cost inputs, labels for both conventions; walk-forward with prereg seeds; baselines (registered `kind="baseline"`); `compute_metrics` for the model and each baseline with `n_trials = registry.n_trials(prereg.trials["historical_offset"])` and `sr_var = registry.sharpe_variance()`; `evaluate_gate_v3`; `registry.complete`; write `out_dir/report.md` (`render_report`: gate table, model and baseline rows `| name | IC | t | net active ann | Sharpe | max DD |`, per-seed IC rows `| seed_<s> | IC |`, SPY row, PBO, counts) and `out_dir/result.json`; publish `status_record` into `status_path` with `ml.gate_pipeline.publish(record, status_path)`. `main --publish` uses `ml.gate_pipeline.STATUS_FILE`.
- [ ] **Step 4:** Run the tests again. Expected: PASS. Run `python -m pytest tests/ml -q`. Expected: PASS.
- [ ] **Step 5:** Commit: `git add backend/ml/eval backend/tests/ml/test_gate_v3.py && git -c user.name="Yash Joshi" commit -m "feat(ml-eval): pre-registration, all-must-pass gate v3 and evaluation harness"`.

---

### Task 16: One promotion authority

**Files:**
- Modify: `infra/lambdas/ml_auto_promote/handler.py`, `infra/lambdas/tests/test_auto_promote.py`, `infra/ml-pipeline-stack.yaml` (`AutoPromoteLambda` environment, lines 486-492), `backend/app/api/ml_runs.py` (`PromoteRunRequest` at `:734`, `promote_run_model` at `:741`), `.github/workflows/ml-tests.yml`
- Create: `backend/tests/ml/test_promotion_authority.py`

**Interfaces:**
- Consumes: nothing new.
- Produces: `handler.handler(event, context) -> dict` returning `{"promoted": False, "staged": True, "version": str, "avg_da": float, "avg_ic": float}` on success; `POST /api/v1/internal/ml/runs/{run_id}/promote` returns 409 for `promotion_status != "staging"`; `PromoteRunRequest.promotion_status` default `"staging"`.

- [ ] **Step 1: Write the failing tests.** Replace the four promotion tests in `infra/lambdas/tests/test_auto_promote.py` (`test_promotes_to_production_when_thresholds_met`, `test_registers_as_staging_when_thresholds_not_met`, `test_da_threshold_boundary`; keep `test_no_run_id_returns_not_promoted` and the module loader at lines 1-52) with:

```python
def test_never_promotes_to_production():
    with patch.object(handler.requests, "get", return_value=_mock_get(GOOD_ARTIFACTS)), \
         patch.object(handler.requests, "post", return_value=_mock_post()) as mock_post:
        result = handler.handler({"run_id": "run-good"}, None)
    assert result["promoted"] is False and result["staged"] is True
    assert mock_post.call_args.kwargs["json"]["promotion_status"] == "staging"
    assert result["avg_da"] == pytest.approx(0.555) and result["avg_ic"] == pytest.approx(0.065)


def test_handler_has_no_thresholds_or_cloudflare():
    src = Path(handler.__file__).read_text()
    assert not hasattr(handler, "DA_THRESHOLD") and not hasattr(handler, "_kv_put")
    assert "cloudflare" not in src.lower() and "PROMOTE_" not in src
```

  (add `import pytest` at the top of that file). And create `backend/tests/ml/test_promotion_authority.py`:

```python
from app.api.ml_runs import PromoteRunRequest


def test_promote_endpoint_rejects_production(client, monkeypatch):
    monkeypatch.setenv("ML_CALLBACK_SECRET", "s3cret")
    monkeypatch.setattr("app.api.ml_runs._cached_callback_secret", "", raising=False)
    r = client.post("/api/v1/internal/ml/runs/00000000-0000-0000-0000-000000000001/promote",
                    json={"model_version": "v1", "avg_da": 0.6, "avg_ic": 0.1, "promotion_status": "production"},
                    headers={"X-ML-Callback-Secret": "s3cret"})
    assert r.status_code == 409
    assert "gate verdict" in r.json()["detail"]


def test_promote_request_defaults_to_staging():
    assert PromoteRunRequest(model_version="v1", avg_da=0.5, avg_ic=0.0).promotion_status == "staging"
```

- [ ] **Step 2:** Run `cd backend && python -m pytest tests/ml/test_promotion_authority.py -q` and `cd .. && python -m pytest infra/lambdas/tests/test_auto_promote.py -q`. Expected: FAIL (409 test gets 200 or 404; handler still has thresholds).
- [ ] **Step 3:** Make the exact changes in spec 8.11 items 1-4. In `ml-tests.yml` add a job `lambda-unit-tests` (ubuntu-latest, Python 3.12, `pip install requests boto3 pytest`, run `python -m pytest infra/lambdas/tests -q` from the repository root).
- [ ] **Step 4:** Run both test commands again. Expected: PASS. Run `cd backend && python -m pytest tests/ml -q`. Expected: PASS.
- [ ] **Step 5:** Commit: `git add infra/lambdas backend/app/api/ml_runs.py backend/tests/ml/test_promotion_authority.py infra/ml-pipeline-stack.yaml .github/workflows/ml-tests.yml && git -c user.name="Yash Joshi" commit -m "fix(ml): gate verdict is the only promotion authority; Lambda registers staging only"`.
- [ ] **Step 6 (note for the owner):** merging this to `main` redeploys the Lambda through `ml-lambda-deploy.yml`. Applying the stack template change and deleting the old KV keys are owner decisions O5 and part of Task 17.

---

### Task 17 (OWNER): Freeze the pre-registration and run the first evaluation

Needs the Task 10 dataset, the owner's sign-off on thresholds (O3, O4), and about 1 to 3 hours of CPU on the self-hosted runner or the owner's machine. Do this before anyone runs a new model on the Phase 1 data.

- [ ] **Step 1:** Confirm A9 (cost formulas against Abdi and Ranaldo 2017 and a square-root impact source) and A10 (historical trial count). Adjust `trials.historical_offset` if more past trials should count.
- [ ] **Step 2:** Create `backend/ml/eval/prereg/gate_v3.json` with exactly the content of spec 8.9 and the `dataset_version` from Task 10. Run `cd backend && python -c "from pathlib import Path; from ml.eval.prereg import load_prereg; print(load_prereg(Path('ml/eval/prereg/gate_v3.json')))"`. Expected: the dataclass prints without error.
- [ ] **Step 3:** Commit it alone, before any run: `git add backend/ml/eval/prereg/gate_v3.json && git -c user.name="Yash Joshi" commit -m "ml: pre-register gate v3 on dataset <first 12 hex>; QC summary <counts>; requests <n>"`.
- [ ] **Step 4:** Write `/tmp/pit_ohlcv_v3.json`: `{"name": "pit_ohlcv_v3", "family": "lightgbm", "features": "FEATURES", "params": {}}`. Run `python -m ml.eval.harness --root /tmp/pit --prereg ml/eval/prereg/gate_v3.json --model-config /tmp/pit_ohlcv_v3.json --out /tmp/gate_v3_run --push-trials`. Expected: `report.md` with the gate table and the four baseline rows; a verdict either way.
- [ ] **Step 5:** If the result is accepted as the research record, rerun Step 4 with `--publish`, review the diff of `backend/app/services/ml_promotion_status.json` (only `research_candidate` changes), and commit it with the report path in the message.
- [ ] **Step 6:** Decide O5 (delete Cloudflare KV keys `model:lstm_h1:production`, `model:lstm_h7:production`) and whether to apply the `infra/ml-pipeline-stack.yaml` change to the deployed stack.

---

## Spec coverage check

| Spec requirement | Task |
|---|---|
| Thin Alpaca client, `asof` on every request, pacing, retries (7.1, 7.12) | 1 |
| Recorded-fixture approach incl. FB/Meta, BBBY, cash merger, split, bank failure | 2, 3 |
| Corporate actions (6.2, 7.5), EDGAR filer history (7.4, 7.11), 13F/OpenFIGI source (7.1) | 4 |
| Security master, fingerprint identity, dated ticker ranges, CIK, type (6.3-6.6, 7.1-7.4, 7.10) | 5 |
| Raw price store, vendor copy, idempotent incremental resumable backfill, version hash (6.7, 7.6, 7.12, 7.13) | 6 |
| PIT total return index, exit values and classes (6.8, 6.9, 7.7, 7.8) | 7 |
| Monthly PIT universe including later-delisted names (6.10, 7.9) | 8 |
| Quality checks that fail loudly, acceptance AC1-AC9, AC13 (7.11, 12) | 9 |
| Real backfill, AC1-AC12 on real data | 10 |
| Label with delisting returns, next-session fill, no label filtering, feature winsorising (8.1, 8.2) | 11 |
| Spread/impact cost model with turnover, offsets, EW benchmark (8.5, 8.6) | 12 |
| Purged walk-forward with lag, seed averaging, baseline suite (8.3, 8.4, 8.7) | 13 |
| Trial registry and DSR haircut (8.8) | 14 |
| Pre-registration, gate v3, harness, status record (8.9, 8.10, 8.12) | 15 |
| One promotion authority (8.11) | 16 |
| Prereg frozen before the first new model run; first evaluation (AC22) | 17 |
