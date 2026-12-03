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
import sys
import time
from typing import Any, Callable, Dict, List, Optional

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

PROGRESS_EVERY = 2000


def _batches(cli, pattern: str, batch: int):
    cur: List[str] = []
    for key in cli.scan_iter(match=pattern, count=batch):
        cur.append(key)
        if len(cur) >= batch:
            yield cur
            cur = []
    if cur:
        yield cur


def trim(cli, *, prefix: str, apply: bool, ttl_cap: int = 86400, delete_over: Optional[int] = None,
         batch: int = 200, pause: float = 0.2, retries: int = 3, sleep: Callable[[float], None] = time.sleep,
         out: Callable[[str], None] = print) -> Dict[str, int]:
    st = {"scanned": 0, "would_expire": 0, "would_delete": 0, "expired": 0, "deleted": 0,
          "bytes_before": 0, "bytes_freed": 0, "errors": 0}
    next_progress = PROGRESS_EVERY
    try:
        for keys in _batches(cli, f"{prefix}:cache:*", batch):
            for attempt in range(retries):
                try:
                    _do_batch(cli, keys, st, apply, ttl_cap, delete_over)
                    break
                except Exception as exc:  # noqa: BLE001
                    st["errors"] += 1
                    out(f"batch error ({type(exc).__name__}), attempt {attempt + 1}/{retries}")
                    if attempt + 1 >= retries:
                        out("giving up after repeated errors; stopping cleanly")
                        return st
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


def _do_batch(cli, keys: List[str], st: Dict[str, int], apply: bool, ttl_cap: int, delete_over: Optional[int]) -> None:
    p = cli.pipeline(transaction=False)
    for k in keys:
        p.ttl(k)
        p.strlen(k)
    res = p.execute()
    plan = []                                    # (key, action, strlen); stats are applied only after the batch succeeds
    seen_bytes = 0
    for i, k in enumerate(keys):
        ttl, size = int(res[2 * i]), int(res[2 * i + 1])
        if ttl == -2:
            continue
        seen_bytes += size
        if delete_over is not None and size > delete_over:
            plan.append((k, "delete", size))
        elif ttl == -1 or ttl > ttl_cap:
            plan.append((k, "expire", size))
    if apply and plan:
        w = cli.pipeline(transaction=False)
        for k, action, _ in plan:
            w.unlink(k) if action == "delete" else w.expire(k, ttl_cap)
        w.execute()
    st["scanned"] += len(keys)
    st["bytes_before"] += seen_bytes
    for _, action, size in plan:
        if action == "delete":
            st["deleted" if apply else "would_delete"] += 1
            st["bytes_freed"] += size
        else:
            st["expired" if apply else "would_expire"] += 1


def _client(timeout: float = 5.0):
    import redis
    url = os.getenv("AI_GUARD_REDIS_URL") or os.getenv("REDIS_URL") or "redis://localhost:6379/0"
    return redis.Redis.from_url(url, socket_timeout=timeout, socket_connect_timeout=timeout, decode_responses=True)


def main(argv=None, client_factory: Callable[[], Any] = _client) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--apply", action="store_true", help="write changes (default is a dry run)")
    ap.add_argument("--delete-over", type=int, default=None, metavar="BYTES", help="UNLINK values larger than this")
    ap.add_argument("--batch", type=int, default=200)
    ap.add_argument("--pause", type=float, default=0.2)
    ap.add_argument("--retries", type=int, default=3)
    a = ap.parse_args(argv)

    from app.services import ai_guard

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
