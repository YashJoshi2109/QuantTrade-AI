"""INFO is on for the whole application (app/logging_setup.py), so what reaches the log must be safe:
credentials, tokens, database passwords and email addresses are masked wherever they come from."""
from __future__ import annotations

import ast
import io
import logging
import os
import re
import subprocess
import sys

import pytest

from app.logging_setup import (QUIET_LOGGERS, RedactingFilter, attach_redaction, configure_logging, exc_summary,
                               mask_email, redact)

BACKEND = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))


# ── patterns ────────────────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("text,gone,kept", [
    ("GET https://api.stlouisfed.org/fred?series_id=DTB3&api_key=abcdef123456&file_type=json", "abcdef123456", "series_id=DTB3"),
    ("url ?apikey=ZZZZ9999 failed", "ZZZZ9999", "apikey=***"),
    ("api-key=QQQQ1111 and API_KEY=RRRR2222", "QQQQ1111", "API_KEY=***"),
    ("https://finnhub.io/api/v1/candle?symbol=AAPL&token=c1d2e3f4g5", "c1d2e3f4g5", "symbol=AAPL"),
    ("access_token=tok123456 refresh", "tok123456", "access_token=***"),
    ("?key=GOOGLEKEY123&x=1", "GOOGLEKEY123", "x=1"),
    ("client_secret=shh-its-secret, next", "shh-its-secret", "next"),
    ("password=hunter2 user=bob", "hunter2", "user=bob"),
    ("signature=deadbeefcafebabe", "deadbeefcafebabe", "signature=***"),
    ('payload {"api_key": "abc123xyz", "n": 1}', "abc123xyz", '"n": 1'),
    ("payload {'token': 'tok_value_1', 'n': 1}", "tok_value_1", "'n': 1"),
    ('{"Password":"p4ss","ok":true}', "p4ss", '"ok":true'),
    ("Authorization: Bearer eyJhbGciOi.payload.sig123", "eyJhbGciOi", "Bearer ***"),
    ("using sk-ant-api03-ABCDEFGHIJKLMNOP now", "ABCDEFGHIJKLMNOP", "using"),
    ("openai sk-1234567890abcdefXYZ", "1234567890abcdef", "openai"),
    ("stripe pk_live_ABCDEFGHIJ12345 sk_live_ABCDEFGHIJ12345 rk_live_ABCDEFGHIJ12345", "ABCDEFGHIJ12345", "stripe"),
    ("hook whsec_abcdefghijklmnop1234", "abcdefghijklmnop1234", "hook"),
    ("aws AKIAIOSFODNN7EXAMPLE and ASIAIOSFODNN7EXAMPLE", "IOSFODNN7EXAMPLE", "aws"),
    ("postgresql://admin:hunter2@db.example.com:5432/quant", "hunter2", "db.example.com:5432/quant"),
    ("redis://:pw0rd@cache:6379/0 and mysql+pymysql://u:s3cr3t@h/db", "s3cr3t", "mysql+pymysql://u:***@h/db"),
    ("sent to john.doe@example.com ok", "john.doe", "j***@example.com"),
    ("a@b.io and Zed_9@mail.example.co.uk", "Zed_9", "Z***@mail.example.co.uk"),
])
def test_patterns_mask_the_secret_and_keep_the_rest(text, gone, kept):
    out = redact(text)
    assert gone not in out, out
    assert kept in out, out


@pytest.mark.parametrize("text", [
    "market_snapshot: pass stale=0 answered_by_batch=727 chained=0 still_stale=0 recovering=False",
    "max_tokens=100 total_tokens=5 token_count=3",
    "refreshed 727/727 quotes in 4.2s", "cache key: not an assignment", "monkey patch applied",
    "session_date=2026-12-02 coverage=1.0 user=17 symbol=AAPL",
    "Public.com batch failed (RuntimeError: Public.com down)", "", "email sent",
])
def test_normal_messages_pass_through_unchanged(text):
    assert redact(text) == text


def _record(msg, args=(), exc_info=None, name="app.x"):
    return logging.LogRecord(name, logging.INFO, __file__, 1, msg, args, exc_info)


def test_filter_masks_message_args_and_formatted_output():
    f = RedactingFilter()
    r = _record("fetch %s for %s", ("https://x.test/a?api_key=SECRETKEY99", "jane@example.com"))
    assert f.filter(r) is True
    out = r.getMessage()
    assert "SECRETKEY99" not in out and "jane@" not in out and "j***@example.com" in out


def test_filter_masks_exception_tracebacks_httpx_and_requests():
    import httpx
    import requests
    f = RedactingFilter()
    for build in (
        lambda: httpx.HTTPStatusError("Client error '403' for url 'https://api.x.test/v1?api_key=LEAKME123&a=1'",
                                      request=httpx.Request("GET", "https://api.x.test/v1?api_key=LEAKME123&a=1"),
                                      response=httpx.Response(403)),
        lambda: requests.ConnectionError("HTTPSConnectionPool(host='finnhub.io'): Max retries exceeded with url: "
                                         "/api/v1/candle?symbol=A&token=LEAKME123 (Caused by ...)"),
    ):
        try:
            raise build()
        except Exception:
            lg = logging.getLogger("test.redaction.exc")
            buf = io.StringIO()
            h = logging.StreamHandler(buf)
            attach_redaction(h)
            lg.addHandler(h)
            lg.propagate = False
            lg.setLevel(logging.INFO)
            try:
                lg.exception("call failed: %s", sys.exc_info()[1])
            finally:
                lg.removeHandler(h)
        text = buf.getvalue()
        assert "call failed" in text and "Traceback" in text
        assert "LEAKME123" not in text, text


def test_filter_never_raises_and_uses_a_placeholder():
    f = RedactingFilter()
    r = _record("bad %d format", ("not a number",), name="app.broken")        # getMessage() raises
    assert f.filter(r) is True
    assert "redaction failed in app.broken" in r.getMessage()

    class Boom:
        def __str__(self):
            raise RuntimeError("no text")
    r2 = _record("obj %s", (Boom(),), name="app.boom")
    assert f.filter(r2) is True and "withheld" in r2.getMessage()


def test_filter_is_cheap_when_nothing_matches(monkeypatch):
    calls = []
    import app.logging_setup as ls
    real = ls._RE_EMAIL
    monkeypatch.setattr(ls, "_RE_EMAIL", type("R", (), {"sub": lambda self, *a, **k: calls.append(1)})())
    assert redact("plain message with numbers 1 2 3") == "plain message with numbers 1 2 3" and calls == []
    monkeypatch.setattr(ls, "_RE_EMAIL", real)


def test_helpers():
    assert mask_email("jane@example.com") == "j***@example.com"
    assert mask_email("not-an-email") == "***"

    class E(Exception):
        pass
    e = E("https://x?api_key=SECRET")
    assert exc_summary(e) == "E"
    e.response = type("R", (), {"status_code": 429})()
    assert exc_summary(e) == "E status=429"


# ── wiring ──────────────────────────────────────────────────────────────────────────────────────────────

@pytest.fixture
def clean_root():
    root = logging.getLogger()
    saved = (list(root.handlers), root.level)
    for h in list(root.handlers):
        root.removeHandler(h)
    yield root
    for h in list(root.handlers):
        root.removeHandler(h)
    for h in saved[0]:
        root.addHandler(h)
    root.setLevel(saved[1])


def test_root_handler_redacts_everything_that_propagates(clean_root, monkeypatch):
    monkeypatch.setenv("LOG_LEVEL", "INFO")
    buf = io.StringIO()
    configure_logging(stream=buf)
    logging.getLogger("billing").info("customer jane@example.com paid; token=abc123def")
    logging.getLogger("app.api.auth").warning("bad header Bearer abcdefghijkl1234")
    out = buf.getvalue()
    assert "jane@" not in out and "abc123def" not in out and "abcdefghijkl1234" not in out
    assert out.count("customer j***@example.com paid") == 1


def test_quiet_list_covers_the_chatty_libraries(clean_root, monkeypatch):
    monkeypatch.setenv("LOG_LEVEL", "INFO")
    configure_logging(stream=io.StringIO())
    for name in ("langchain", "langchain_core", "langchain_community", "langchain_anthropic", "langchain_openai",
                 "sentence_transformers", "transformers", "huggingface_hub", "stripe", "redis", "sqlalchemy.pool",
                 "google", "celery", "kombu", "websockets", "multipart", "httpx", "apscheduler"):
        assert name in QUIET_LOGGERS, name
        assert not logging.getLogger(name).isEnabledFor(logging.INFO), name
        assert logging.getLogger(name).isEnabledFor(logging.WARNING), name


@pytest.mark.parametrize("order", ["configure_first", "telemetry_first"])
@pytest.mark.parametrize("level,expect", [(None, True), ("WARNING", False)])
def test_copilot_trace_logger_behaves_the_same_in_either_import_order(order, level, expect):
    code = (
        "import logging, os\n"
        "from app.logging_setup import configure_logging\n"
        + ("configure_logging()\nimport app.services.copilot.telemetry as t\n" if order == "configure_first"
           else "import app.services.copilot.telemetry as t\nconfigure_logging()\n")
        + "lg = logging.getLogger('copilot.trace')\n"
        "lg.info('TRACE-LINE email jane@example.com')\n"
        "print('handlers', len(lg.handlers), 'propagate', lg.propagate)\n"
    )
    env = {**os.environ, "LOG_LEVEL": "INFO"}
    env.pop("COPILOT_TRACE_LEVEL", None)
    if level:
        env["COPILOT_TRACE_LEVEL"] = level
    p = subprocess.run([sys.executable, "-c", code], cwd=BACKEND, env=env, capture_output=True, text=True, timeout=120)
    assert p.returncode == 0, p.stderr
    assert "handlers 1 propagate False" in p.stdout
    assert ("TRACE-LINE" in p.stderr) is expect, p.stderr
    assert p.stderr.count("TRACE-LINE") == (1 if expect else 0), "no duplicate line from the root handler"
    assert "jane@" not in p.stderr


def test_compose_prod_rotates_logs_for_every_service():
    import yaml
    with open(os.path.join(BACKEND, "..", "docker-compose.prod.yml")) as fh:
        doc = yaml.safe_load(fh)
    for name, svc in doc["services"].items():
        lg = svc.get("logging")
        assert lg and lg["driver"] == "json-file", name
        assert lg["options"] == {"max-size": "20m", "max-file": "5"}, name


# ── a new credential-interpolating log call fails CI ───────────────────────────────────────────────────

_LEVELS = {"info", "warning", "warn", "error", "exception", "debug", "critical"}
_SENS = re.compile(r"(email|phone|token|secret|passw|dsn|api_?key|apikey|headers|params|\burl\b|_url\b|\.text\b|\btext\b|"
                   r"body|authorization|cookie|jwt|credential|\bkey\b|_key\b)", re.I)
_SAFE_WRAPPERS = {"mask_email", "exc_summary", "redact", "type", "len"}

# (file relative to backend/app, source of the call) -> why it is safe. Keyed on the call text so line moves
# do not matter. A stale entry fails too, so the list cannot rot.
ALLOW = {
    ("api/billing.py", "logger.warning('Billing portal return_url uses http:// for a non-local host; Stripe may reject it: %s', return_url)"):
        "our own configured return URL (no credentials in it)",
    ("api/monitor_extended.py", "logger.warning('Cloudflare GraphQL HTTP %s: %s', r.status_code, r.text[:200])"):
        "provider error body, 200 chars, passes the root redaction filter",
    ("main.py", "print(f\"✅ Redis connected + cache service initialized: {(redis_url.split('@')[-1] if '@' in redis_url else redis_url)}\")"):
        "prints host:port only (credentials before the @ are dropped)",
    ("main.py", "_db_logger.exception('Database error %s %s', request.method, request.url.path)"): "request path only, no query string",
    ("main.py", "_db_logger.exception('Unhandled error %s %s: %s', request.method, request.url.path, type(exc).__name__)"):
        "request path only, exception class only",
    ("services/agentic/bedrock_client.py", "logger.info('Embedder pinned: %s', spec.key)"): "model identifier",
    ("services/agentic/bedrock_client.py", "logger.warning('COPILOT_FREE_MODEL_MAX_TOKENS is set (%d characters) but is not an integer in %d-%d; using %d', len(raw), lo, hi, FREE_MODEL_MAX_TOKENS_DEFAULT)"):
        "a token-count setting; logs the value's length and the allowed range, never the value",
    ("services/copilot/filings_rag/edgar.py", "logger.warning('edgar cache write failed for %s: %s', key, e)"): "cache key of a public filing",
    ("services/copilot/retrieval.py", "logger.error('dropping %s: embed_model %s != pinned %s', h.id, p.get('embed_model'), spec.key)"):
        "model identifier",
    ("services/exchange_universe_service.py", "logger.warning(f'Unknown exchange_key: {exchange_key}')"): "exchange code",
    ("services/exchange_universe_service.py", "logger.warning(f'No rows returned for {exchange_key}')"): "exchange code",
    ("services/exchange_universe_service.py", "logger.info(f'Synced {upsert_count} symbols for {exchange_key}')"): "exchange code",
    ("services/exchange_universe_service.py", "logger.error(f'Failed to sync {key}: {e}')"): "exchange code; exception text passes the filter",
    ("services/fal_service.py", "logger.warning('fal.ai %s: %s', r.status_code, r.text[:300])"):
        "provider error body, 300 chars, passes the root redaction filter",
    ("services/ipo_calendar.py", "logger.info('Nasdaq IPO calendar %s HTTP %s', key, r.status_code)"): "month key (YYYY-MM)",
    ("services/ipo_calendar.py", "logger.info('Nasdaq IPO calendar %s failed: %s', key, exc_summary(exc))"): "month key (YYYY-MM); class and status only",
    ("services/news_image_extractor.py", "print(f'Error fetching {url}: {e}')"): "public article URL",
    ("services/news_intel/publishers.py", "logger.debug('publisher feed parse failed (%s): %s', pub.key, type(e).__name__)"): "publisher id",
    ("services/news_intel/publishers.py", "logger.debug('publisher feed refresh failed (%s): %s', pub.key, type(e).__name__)"): "publisher id",
    ("services/public_data/finra.py", "logger.info('regsho %s unavailable: %s', key, e)"): "dataset key; exception text passes the filter",
    ("services/public_data/http.py", "logger.warning('public-data cache write failed for %s: %s', url, e)"):
        "URL of a public government dataset (no credentials), passes the filter",
    ("services/scheduler_guard.py", "logger.info('scheduler leader: %s (%s)', 'acquired' if self.is_leader else 'standby', self.token)"):
        "random lease owner id, not a credential",
    ("services/scheduler_guard.py", "logger.info('scheduler leader: %s (%s)', 'acquired' if self.is_leader else 'lost', self.token)"):
        "random lease owner id, not a credential",
    ("services/sec_edgar_service.py", "logger.warning('S3 put failed for %s: %s', key, e)"): "object key",
    ("services/swr_cache.py", "logger.warning('swr_cache: refresh of %s returned unusable data; keeping last-good', key)"): "cache key",
    ("services/tts_service.py", "logger.warning('ElevenLabs %s: %s', resp.status_code, resp.text[:200])"):
        "provider error body, 200 chars, passes the root redaction filter",
}


def _names(node):
    """Names used in a call's arguments, not looking inside mask_email(...) / exc_summary(...) / type(...)."""
    out = []

    def walk(n):
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in _SAFE_WRAPPERS:
            return
        if isinstance(n, ast.Name):
            out.append(n.id)
        elif isinstance(n, ast.Attribute):
            out.append(n.attr)
        elif isinstance(n, ast.keyword) and n.arg:
            out.append(n.arg)
        for c in ast.iter_child_nodes(n):
            walk(c)
    walk(node)
    return out


def _scan():
    root = os.path.join(BACKEND, "app")
    hits = {}
    for dp, _dn, files in os.walk(root):
        if "__pycache__" in dp:
            continue
        for f in files:
            if not f.endswith(".py"):
                continue
            path = os.path.join(dp, f)
            with open(path, encoding="utf8") as fh:
                tree = ast.parse(fh.read())
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                fn = node.func
                is_log = (isinstance(fn, ast.Attribute) and fn.attr in _LEVELS
                          and re.search(r"(log|logger|logging)$", ast.unparse(fn.value), re.I) is not None)
                is_print = isinstance(fn, ast.Name) and fn.id == "print"
                if not (is_log or is_print):
                    continue
                if any(_SENS.search(n) for a in list(node.args) + list(node.keywords) for n in _names(a)):
                    hits[(os.path.relpath(path, root), ast.unparse(node))] = node.lineno
    return hits


def test_no_log_call_interpolates_a_credential_or_email_without_masking():
    hits = _scan()
    new = sorted(k for k in hits if k not in ALLOW)
    assert not new, ("these log calls interpolate a credential-like value; mask it (mask_email / exc_summary) or add "
                     "an ALLOW entry with a reason:\n" + "\n".join(f"  {f}:{hits[(f, c)]}  {c}" for f, c in new))
    stale = sorted(k for k in ALLOW if k not in hits)
    assert not stale, "stale ALLOW entries (the call changed or went away):\n" + "\n".join(map(str, stale))


# ── N2: bounded cost ──

def _best_ms(fn, text, n=3):
    import time
    best = 1e9
    for _ in range(n):
        t = time.perf_counter()
        fn(text)
        best = min(best, (time.perf_counter() - t) * 1000)
    return best


REDACT_BOUND_MS = 50


@pytest.mark.parametrize("text", [
    "a." * 100_000 + "@",
    "a-" * 100_000 + "key",
    "a" * 200_000 + "@",
    "x" * 200_000 + "://",
    "a.a:" * 50_000 + "@",
    ("token=" + "z" * 50) * 4000,
    "Bearer " + "A" * 200_000,
])
def test_redaction_cost_is_bounded_on_pathological_input(text):
    assert _best_ms(redact, text) < REDACT_BOUND_MS


def test_text_beyond_the_scan_cap_is_truncated_not_passed_unmasked():
    from app.logging_setup import MAX_SCAN_CHARS
    text = "ok " * 10 + "api_key=SECRET1234 " + "filler " * 10_000 + "tail jane@example.com"
    out = redact(text)
    assert "SECRET1234" not in out and "jane@" not in out
    assert len(out) < MAX_SCAN_CHARS + 200 and "truncated" in out
    assert redact("short api_key=ABC") == "short api_key=***"


# ── N6: exceptions in files that put credentials in URLs ──

# Files whose outbound URLs carry a credential in the query string (FRED api_key, Finnhub / Twelve Data /
# Alpha Vantage token, Guardian api-key): the text of an exception raised by httpx / requests contains it.
CREDENTIAL_URL_FILES = (
    "services/quant/data.py", "services/backtesting/data.py", "services/valuation/data.py",
    "services/community_bots/data.py", "services/finnhub_fetcher.py", "api/monitor_extended.py", "api/prices.py",
    "services/ipo_calendar.py", "services/earnings_calendar.py", "services/dividend_calendar.py",
)
ALLOW_EXC: dict = {}


def _exc_hits():
    root = os.path.join(BACKEND, "app")
    hits = {}
    for rel in CREDENTIAL_URL_FILES:
        path = os.path.join(root, rel)
        with open(path, encoding="utf8") as fh:
            tree = ast.parse(fh.read())
        for h in ast.walk(tree):
            if not (isinstance(h, ast.ExceptHandler) and h.name):
                continue
            for c in ast.walk(h):
                if not (isinstance(c, ast.Call) and isinstance(c.func, ast.Attribute) and c.func.attr in _LEVELS
                        and re.search(r"(log|logger|logging)$", ast.unparse(c.func.value), re.I)):
                    continue
                found = []

                def walk(n):
                    if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in {"type", "exc_summary", "len"}:
                        return
                    if isinstance(n, ast.Name) and n.id == h.name:
                        found.append(n.id)
                    for k in ast.iter_child_nodes(n):
                        walk(k)
                for a in c.args:
                    walk(a)
                if found:
                    hits[(rel, ast.unparse(c))] = c.lineno
    return hits


def test_credential_url_files_never_log_a_bare_exception():
    hits = _exc_hits()
    new = sorted(k for k in hits if k not in ALLOW_EXC)
    assert not new, ("log exc_summary(exc) (class and status), not the exception: its text carries the request URL:\n"
                     + "\n".join(f"  {f}:{hits[(f, c)]}  {c}" for f, c in new))
    stale = sorted(k for k in ALLOW_EXC if k not in hits)
    assert not stale, stale


def test_unused_log_helpers_are_not_imported():
    root = os.path.join(BACKEND, "app")
    bad = []
    for dp, _d, files in os.walk(root):
        for f in files:
            if not f.endswith(".py") or f == "logging_setup.py":
                continue
            p = os.path.join(dp, f)
            src = open(p, encoding="utf8").read()
            m = re.search(r"^from app\.logging_setup import ([^\n]+)", src, re.M)
            if not m:
                continue
            if "noqa" in m.group(0):
                bad.append((f, "noqa on the import"))
            for name in [n.strip() for n in m.group(1).split("#")[0].split(",")]:
                if len(re.findall(r"\b" + name + r"\b", src)) < 2:
                    bad.append((f, name))
    assert not bad, bad
