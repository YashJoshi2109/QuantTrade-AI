"""Cached, rate-limited downloads from www.sec.gov for the security-master providers.

* Fair access: every live request goes through ``app.services.sec_http`` (the
  repo's one door to SEC: a process-wide limiter under SEC's 10 requests/second and
  a circuit that opens on HTTP 403/429 for at least ten minutes, longer when
  ``Retry-After`` says so).  A blocked request is never retried here; the raw cache
  makes the next run resume where this one stopped.
* User-Agent: the ``EDGAR_USER_AGENT`` environment variable when set, otherwise
  ``FreeDataConfig.sec_user_agent``.
* Retries: network errors and HTTP 5xx, at most ``max_retries`` attempts with
  exponential backoff and jitter.  Other HTTP 4xx fail at once.
* Cache: raw bytes under ``raw_dir`` plus ``<name>.meta.json`` (url, fetch time,
  sha256).  A published data file never changes, so it is cached without expiry;
  index pages take a TTL.
* With ``APP_ENV=test`` the live path refuses to run; tests inject ``fetch``.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import random
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import urlsplit

from data.providers.http_retry import RetryPolicy, backoff_delay

log = logging.getLogger(__name__)

MAX_BYTES = 64 * 1024 * 1024


class SECFetchError(LookupError):
    """SEC could not be reached, refused the request, or returned an error status."""


def resolve_sec_user_agent(configured: str) -> str:
    """The declared SEC User-Agent: ``EDGAR_USER_AGENT`` if set, else the configured value."""
    return (os.getenv("EDGAR_USER_AGENT") or configured or "").strip()


_CONTACT_RE = re.compile(r"[A-Za-z0-9._%+-]+@([A-Za-z0-9-]+\.)+[A-Za-z]{2,}")
_PLACEHOLDER_DOMAINS = ("example.com", "example.org", "example.net")


def sec_user_agent_problem(user_agent: str) -> Optional[str]:
    """Why SEC will refuse this User-Agent, or None. SEC's fair-access policy asks for a
    name and a contact e-mail address; a User-Agent without one is answered with HTTP 403,
    which also trips the process-wide SEC circuit breaker for ten minutes. The reserved
    ``example.*`` domains (RFC 2606) are placeholders, never a real contact."""
    ua = (user_agent or "").strip()
    if not ua:
        return "no User-Agent is declared (set EDGAR_USER_AGENT)"
    m = _CONTACT_RE.search(ua)
    if m is None:
        return "the User-Agent has no contact e-mail address (EDGAR_USER_AGENT=\"Name contact@yourdomain\")"
    if m.group(0).lower().split("@", 1)[1] in _PLACEHOLDER_DOMAINS:
        return f"the User-Agent's contact address is a placeholder ({m.group(0)}); declare a real one"
    return None


def cache_name_for(url: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", Path(urlsplit(url).path).name) or "index"


class SECDownloader:
    def __init__(
        self,
        user_agent: str,
        raw_dir: Optional[str] = None,
        max_retries: int = 5,
        timeout: float = 60.0,
        max_bytes: int = MAX_BYTES,
        fetch: Optional[Callable[[str], bytes]] = None,
        sleep: Callable[[float], None] = time.sleep,
        rng: Optional[random.Random] = None,
    ) -> None:
        self.user_agent = resolve_sec_user_agent(user_agent)
        self.raw_dir = Path(raw_dir) if raw_dir else None
        self.policy = RetryPolicy(max_attempts=max(1, max_retries))
        self.timeout = timeout
        self.max_bytes = max_bytes
        self._fetch = fetch
        self._sleep = sleep
        self._rng = rng
        self.network_calls = 0

    # -- cache ---------------------------------------------------------------
    def cache_path(self, name: str) -> Optional[Path]:
        return (self.raw_dir / name) if self.raw_dir else None

    def _fresh(self, path: Path, ttl_h: Optional[float]) -> bool:
        try:
            return path.exists() and (ttl_h is None or time.time() - path.stat().st_mtime <= ttl_h * 3600)
        except OSError:
            return False

    def _store(self, path: Path, url: str, data: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + f".part{os.getpid()}")
        tmp.write_bytes(data)
        os.replace(tmp, path)
        meta = {"url": url, "fetched_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}
        path.with_name(path.name + ".meta.json").write_text(json.dumps(meta, indent=2))

    # -- public --------------------------------------------------------------
    def get(self, url: str, cache_name: Optional[str] = None, ttl_h: Optional[float] = None) -> bytes:
        """Bytes of ``url``: from the raw cache when present (and within ``ttl_h``),
        otherwise downloaded once and cached."""
        path = self.cache_path(cache_name or cache_name_for(url))
        if path is not None and self._fresh(path, ttl_h):
            return path.read_bytes()
        data = self._download(url)
        if path is not None:
            self._store(path, url, data)
        return data

    # -- network -------------------------------------------------------------
    def _download(self, url: str) -> bytes:
        self.network_calls += 1
        if self._fetch is not None:
            return self._fetch(url)
        if os.getenv("APP_ENV", "").lower() == "test":
            raise SECFetchError("network access is disabled in tests (inject fetch=)")
        if not self.user_agent:
            raise SECFetchError("SEC requires a declared User-Agent: set EDGAR_USER_AGENT or sec_user_agent")
        import requests
        from app.services import sec_http

        headers = {"User-Agent": self.user_agent, "Accept-Encoding": "gzip, deflate"}
        last = ""
        for attempt in range(self.policy.max_attempts):
            try:
                return sec_http.get_bytes(url, headers, timeout=self.timeout, max_bytes=self.max_bytes)
            except sec_http.SecBlocked as e:      # 403/429: the circuit is open, stop all SEC work
                raise SECFetchError(f"SEC blocked this client, retry after {e.retry_after_s:.0f} s: {url}") from e
            except sec_http.SecTooLarge as e:
                raise SECFetchError(f"{e}: {url}") from e
            except requests.HTTPError as e:
                status = e.response.status_code if e.response is not None else 0
                if status < 500:
                    raise SECFetchError(f"HTTP {status} for {url}") from e
                last = f"HTTP {status}"
            except (requests.RequestException, OSError) as e:
                last = type(e).__name__
            if attempt + 1 < self.policy.max_attempts:
                delay = backoff_delay(attempt, self.policy, self._rng)
                log.warning("sec download %s: %s, retry %d/%d in %.1f s", url, last, attempt + 1,
                            self.policy.max_attempts - 1, delay)
                self._sleep(delay)
        raise SECFetchError(f"{url} unavailable after {self.policy.max_attempts} attempts ({last})")
