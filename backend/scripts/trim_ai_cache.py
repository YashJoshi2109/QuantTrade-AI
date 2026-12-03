"""One-off: bring existing ``<prefix>:cache:*`` Redis keys in line with the new AI cache policy.

Gentle on a node that is already swapping: it never reads values and never rewrites anything. Per key it
asks only TTL and STRLEN (pipelined per batch) and then, with --apply:
  A. EXPIRE keys whose TTL is -1 (none) or above the cap (AI_CACHE_REDIS_MAX_TTL_S, default 24 h) to the cap.
  B. only with --delete-over BYTES: UNLINK keys whose STRLEN exceeds BYTES (cache entries; regenerable).
Nothing else is touched: the pattern is ``<prefix>:cache:*`` (not counters, rate limits, budget keys).
A dry run (the default) performs SCAN, TTL and STRLEN only. Output is counts and bytes, never keys or values.

Run inside the backend container, from the backend directory:
    python scripts/trim_ai_cache.py                              # dry run
    python scripts/trim_ai_cache.py --apply                      # cap every legacy entry to 24 h
    python scripts/trim_ai_cache.py --apply --delete-over 16384  # also free big (embedding) values now
Options: --batch N (200)  --pause S (0.2)  --retries N (3). Re-running is safe.
"""
from __future__ import annotations

import argparse
import os
import re
import sys
import time
from typing import Any, Callable, Dict, List, Optional

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

PROGRESS_EVERY = 2000


_PREFIX_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
MIN_DELETE_OVER = 1024


def _batches(cli, pattern: str, batch: int):
    cur: List[str] = []
    for key in cli.scan_iter(match=pattern, count=batch):
        cur.append(key)
        if len(cur) >= batch:
            yield cur
            cur = []
    if cur:
        yield cur


def _is_response_error(exc: Exception) -> bool:
    try:
        from redis.exceptions import ResponseError
    except Exception:  # noqa: BLE001
        return False
    return isinstance(exc, ResponseError)


def trim(cli, *, prefix: str, apply: bool, ttl_cap: int = 86400, delete_over: Optional[int] = None,
         batch: int = 200, pause: float = 0.2, retries: int = 3, sleep: Callable[[float], None] = time.sleep,
         out: Callable[[str], None] = print) -> Dict[str, int]:
    """errors counts only failures that were NOT recovered by a retry; retries counts the recovered ones."""
    if not _PREFIX_RE.match(prefix or ""):
        raise ValueError("unsafe prefix (allowed: letters, digits, _ . -)")
    st = {"scanned": 0, "would_expire": 0, "would_delete": 0, "expired": 0, "deleted": 0,
          "bytes_before": 0, "bytes_freed": 0, "errors": 0, "retries": 0}
    next_progress = PROGRESS_EVERY
    try:
        for keys in _batches(cli, f"{prefix}:cache:*", batch):
            keys = list(dict.fromkeys(keys))             # SCAN may return a key more than once
            for attempt in range(retries):
                try:
                    _do_batch(cli, keys, st, apply, ttl_cap, delete_over)
                    break
                except Exception as exc:  # noqa: BLE001
                    if _is_response_error(exc):
                        _do_per_key(cli, keys, st, apply, ttl_cap, delete_over, retries, sleep, out)
                        break
                    if attempt + 1 >= retries:
                        st["errors"] += 1
                        out(f"batch failed after {retries} attempts ({type(exc).__name__}); stopping cleanly")
                        return st
                    st["retries"] += 1
                    out(f"batch error ({type(exc).__name__}), retry {attempt + 1}/{retries - 1}")
                    sleep(min(30.0, 2.0 ** (attempt + 1)))
            if st["scanned"] >= next_progress:
                out(f"progress: scanned {st['scanned']} keys")
                next_progress += PROGRESS_EVERY
            sleep(pause)
    except Exception as exc:  # noqa: BLE001  (SCAN itself failed)
        st["errors"] += 1
        out(f"scan error ({type(exc).__name__}); stopping cleanly")
    finally:
        mode = "APPLY" if apply else "DRY RUN"
        out(f"[{mode}] summary: " + " ".join(f"{k}={v}" for k, v in st.items()))
    return st


def _plan_one(key: str, ttl: int, size: int, ttl_cap: int, delete_over: Optional[int]):
    if ttl == -2:
        return None
    if delete_over is not None and size > delete_over:
        return (key, "delete", size)
    if ttl == -1 or ttl > ttl_cap:
        return (key, "expire", size)
    return ("", "keep", size)


def _commit(cli, plan, st: Dict[str, int], apply: bool, ttl_cap: int) -> None:
    acts = [x for x in plan if x[1] in ("delete", "expire")]
    if apply and acts:
        w = cli.pipeline(transaction=False)
        for k, action, _ in acts:
            w.unlink(k) if action == "delete" else w.expire(k, ttl_cap)
        w.execute()
    for _, action, size in plan:
        st["bytes_before"] += size
        if action == "delete":
            st["deleted" if apply else "would_delete"] += 1
            st["bytes_freed"] += size
        elif action == "expire":
            st["expired" if apply else "would_expire"] += 1


def _do_batch(cli, keys: List[str], st: Dict[str, int], apply: bool, ttl_cap: int, delete_over: Optional[int]) -> None:
    p = cli.pipeline(transaction=False)
    for k in keys:
        p.ttl(k)
        p.strlen(k)
    res = p.execute()
    plan = [x for x in (_plan_one(k, int(res[2 * i]), int(res[2 * i + 1]), ttl_cap, delete_over)
                        for i, k in enumerate(keys)) if x]
    _commit(cli, plan, st, apply, ttl_cap)             # stats move only after the whole batch succeeded
    st["scanned"] += len(keys)


def _do_per_key(cli, keys, st, apply, ttl_cap, delete_over, retries, sleep, out) -> None:
    """A batch failed on a command error (for example WRONGTYPE): handle keys one by one so one bad key
    costs one counted error, not the batch."""
    for k in keys:
        for attempt in range(retries):
            try:
                p = cli.pipeline(transaction=False)
                p.ttl(k)
                p.strlen(k)
                ttl, size = p.execute()
                x = _plan_one(k, int(ttl), int(size), ttl_cap, delete_over)
                _commit(cli, [x] if x else [], st, apply, ttl_cap)
                st["scanned"] += 1
                break
            except Exception as exc:  # noqa: BLE001
                if _is_response_error(exc) or attempt + 1 >= retries:
                    st["scanned"] += 1
                    st["errors"] += 1
                    out(f"one key skipped after {type(exc).__name__}")
                    break
                st["retries"] += 1
                sleep(min(30.0, 2.0 ** (attempt + 1)))


def _client(timeout: float = 5.0):
    import redis
    url = os.getenv("AI_GUARD_REDIS_URL") or os.getenv("REDIS_URL") or "redis://localhost:6379/0"
    return redis.Redis.from_url(url, socket_timeout=timeout, socket_connect_timeout=timeout, decode_responses=True)


def _delete_over(raw: str) -> int:
    n = int(raw)
    if n < MIN_DELETE_OVER:
        raise argparse.ArgumentTypeError(f"must be at least {MIN_DELETE_OVER} so small state can never be deleted")
    return n


def main(argv=None, client_factory: Callable[[], Any] = _client) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--apply", action="store_true", help="write changes (default is a dry run)")
    ap.add_argument("--delete-over", type=_delete_over, default=None, metavar="BYTES",
                    help=f"UNLINK values larger than this (at least {MIN_DELETE_OVER})")
    ap.add_argument("--batch", type=int, default=200)
    ap.add_argument("--pause", type=float, default=0.2)
    ap.add_argument("--retries", type=int, default=3)
    a = ap.parse_args(argv)

    from app.services import ai_guard

    if not _PREFIX_RE.match(ai_guard._PREFIX or ""):
        print("refusing to run: AI_GUARD_PREFIX has characters outside letters, digits, _ . -")
        return 1
    try:
        cli = client_factory()
    except Exception as exc:  # noqa: BLE001
        print(f"cannot create Redis client ({type(exc).__name__})")
        return 1
    print(f"[{'APPLY' if a.apply else 'DRY RUN'}] prefix={ai_guard._PREFIX!r} ttl_cap={ai_guard._cache_redis_ttl_cap()}s "
          f"delete_over={a.delete_over}")
    st = trim(cli, prefix=ai_guard._PREFIX, apply=a.apply, ttl_cap=ai_guard._cache_redis_ttl_cap(),
              delete_over=a.delete_over, batch=a.batch, pause=a.pause, retries=a.retries)
    if not a.apply:
        print("dry run only; re-run with --apply to write")
    return 1 if st["errors"] else 0


if __name__ == "__main__":
    sys.exit(main())
