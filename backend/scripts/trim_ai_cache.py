"""One-off: bring existing ``<prefix>:cache:*`` Redis keys in line with the new AI cache policy.

For each key: re-compress a legacy plain value, cap the TTL at AI_CACHE_REDIS_MAX_TTL_S (a key with no TTL
gets the cap), and delete values still larger than --max-bytes after compression (regenerable cache; the
Postgres copy of ``persistent`` entries re-warms on the next read).

Dry-run is the default; nothing is written without --apply. Keys are walked with SCAN in small batches with a
pause between batches (never KEYS, never FLUSHDB). Output is counts and bytes only, never values or key names.

Run inside the backend container:
    python -m scripts.trim_ai_cache                 # dry run
    python -m scripts.trim_ai_cache --apply
Options: --max-bytes N (default 16384)  --batch N (default 200)  --pause S (default 0.2)
Re-running is safe: already-trimmed keys are left alone.
"""
from __future__ import annotations

import argparse
import sys
import time
from typing import Dict


def trim(cli, *, prefix: str, apply: bool, max_bytes: int = 16384, ttl_cap: int = 86400,
         batch: int = 200, pause: float = 0.2, sleep=time.sleep) -> Dict[str, int]:
    from app.services.ai_guard import cache_decode, cache_encode

    st = {"scanned": 0, "bytes_before": 0, "bytes_after": 0, "deleted": 0, "bytes_deleted": 0,
          "recompressed": 0, "ttl_capped": 0, "unchanged": 0, "gone": 0}
    n = 0
    for key in cli.scan_iter(match=f"{prefix}:cache:*", count=batch):
        n += 1
        st["scanned"] += 1
        raw = cli.get(key)
        if raw is None:
            st["gone"] += 1
            continue
        ttl = cli.ttl(key)                       # -1 no expiry, -2 gone
        if ttl == -2:
            st["gone"] += 1
            continue
        before = len(raw)
        st["bytes_before"] += before
        value = raw
        if not raw.startswith("~z1~"):
            value = cache_encode(raw)
        elif cache_decode(raw) is None:
            value = raw                           # corrupt: leave to expire, still capped below
        if len(value) > max_bytes:
            st["deleted"] += 1
            st["bytes_deleted"] += before
            if apply:
                cli.delete(key)
        else:
            new_ttl = ttl_cap if ttl < 0 else min(ttl, ttl_cap)
            rewrite = value != raw
            cap_needed = ttl < 0 or ttl > ttl_cap
            st["bytes_after"] += len(value)
            st["recompressed"] += int(rewrite)
            st["ttl_capped"] += int(cap_needed)
            st["unchanged"] += int(not rewrite and not cap_needed)
            if apply and rewrite:
                cli.setex(key, max(1, new_ttl), value)
            elif apply and cap_needed:
                cli.expire(key, new_ttl)
        if n % batch == 0:
            sleep(pause)
    return st


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--apply", action="store_true", help="write changes (default is a dry run)")
    ap.add_argument("--max-bytes", type=int, default=16384)
    ap.add_argument("--batch", type=int, default=200)
    ap.add_argument("--pause", type=float, default=0.2)
    a = ap.parse_args(argv)

    from app.services import ai_guard

    cli = ai_guard._redis_client()
    if cli is None:
        print("no Redis connection (store is the in-process fallback); nothing to do")
        return 1
    mode = "APPLY" if a.apply else "DRY RUN"
    print(f"[{mode}] prefix={ai_guard._PREFIX!r} ttl_cap={ai_guard._cache_redis_ttl_cap()}s max_bytes={a.max_bytes}")
    st = trim(cli, prefix=ai_guard._PREFIX, apply=a.apply, max_bytes=a.max_bytes,
              ttl_cap=ai_guard._cache_redis_ttl_cap(), batch=a.batch, pause=a.pause)
    for k, v in st.items():
        print(f"{k}: {v}")
    if not a.apply:
        print("dry run only; re-run with --apply to write")
    return 0


if __name__ == "__main__":
    sys.exit(main())
