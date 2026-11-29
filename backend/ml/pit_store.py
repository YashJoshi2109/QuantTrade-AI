"""Offline point-in-time research store (parquet), local disk with optional S3 mirror.

The ML research data never goes into the production database. Bulk SEC data
sets are downloaded once (SEC fair access: declared User-Agent, <= 8 req/s,
disk cache; see ``app.services.public_data.http``), filtered, and written as
one parquet file per source period:

    <root>/
      _manifest/<dataset>.json      per key: status, rows, bytes, sha256, seconds, url (resumability)
      fsds/sub/<2019q3>.parquet     SEC Financial Statement Data Sets: submissions
      fsds/num/<2019q3>.parquet     SEC FSDS: numeric facts (feature tags, no segments)
      form4/<2019q3>.parquet        SEC Insider Transactions Data Sets (Forms 3/4/5)
      f13/<window>.parquet          SEC Form 13F data sets, aggregated per CUSIP
      lang/<TICKER>.parquet         10-K / 10-Q text similarity (Lazy Prices)
      prices/<TICKER>.parquet       daily OHLCV
      panels/<panel_id>/            versioned feature panels (panel.parquet + meta.json)

``root`` is a local directory (default ``$ML_PIT_STORE`` or
``backend/ml/data_cache/pit_store``, not in git). ``push``/``pull`` mirror a
sub-tree to ``s3://$ML_S3_BUCKET/pit-store/...``.
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from pathlib import Path
from typing import Any, Dict, Iterable, Optional

DEFAULT_ROOT = Path(os.getenv("ML_PIT_STORE", str(Path(__file__).resolve().parent / "data_cache" / "pit_store")))
S3_PREFIX = "pit-store"


def sha256_file(path: str | Path, chunk: int = 1 << 20) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for b in iter(lambda: fh.read(chunk), b""):
            h.update(b)
    return h.hexdigest()


class PitStore:
    def __init__(self, root: str | Path | None = None):
        self.root = Path(root or DEFAULT_ROOT)
        self.root.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    # ── paths ────────────────────────────────────────────────────────────
    def path(self, dataset: str, key: str, ext: str = ".parquet") -> Path:
        p = self.root / dataset / f"{key}{ext}"
        p.parent.mkdir(parents=True, exist_ok=True)
        return p

    def keys(self, dataset: str) -> list[str]:
        d = self.root / dataset
        return sorted(p.stem for p in d.glob("*.parquet")) if d.exists() else []

    @property
    def raw_dir(self) -> Path:
        p = self.root / "raw"
        p.mkdir(parents=True, exist_ok=True)
        return p

    # ── manifest (resumability) ──────────────────────────────────────────
    # One JSON file per top-level dataset under _manifest/, updated under an
    # exclusive file lock, so parallel backfills (fsds + prices) never lose entries.
    def _mpath(self, dataset: str) -> Path:
        d = self.root / "_manifest"
        d.mkdir(parents=True, exist_ok=True)
        return d / f"{dataset.split('/', 1)[0]}.json"

    def manifest(self, dataset: Optional[str] = None) -> Dict[str, Dict[str, Any]]:
        paths = [self._mpath(dataset)] if dataset else sorted((self.root / "_manifest").glob("*.json"))
        out: Dict[str, Dict[str, Any]] = {}
        for p in paths:
            try:
                out.update(json.loads(p.read_text()))
            except (OSError, ValueError):
                pass
        return out

    def entry(self, dataset: str, key: str) -> Optional[Dict[str, Any]]:
        return self.manifest(dataset).get(f"{dataset}/{key}")

    def done(self, dataset: str, key: str) -> bool:
        e = self.entry(dataset, key)
        if not e or e.get("status") not in ("done", "missing"):
            return False
        files = e.get("files") or []
        return all((self.root / f).exists() for f in files)

    def mark(self, dataset: str, key: str, **info: Any) -> None:
        import fcntl
        p = self._mpath(dataset)
        with self._lock, open(p.with_suffix(".lock"), "w") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            try:
                m = json.loads(p.read_text()) if p.exists() else {}
            except ValueError:
                m = {}
            m[f"{dataset}/{key}"] = {**info, "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
            tmp = p.with_suffix(f".tmp{os.getpid()}")
            tmp.write_text(json.dumps(m, indent=1, sort_keys=True))
            os.replace(tmp, p)

    def write_parquet(self, df, dataset: str, key: str) -> Dict[str, Any]:
        p = self.path(dataset, key)
        tmp = p.with_suffix(".parquet.tmp")
        df.to_parquet(tmp, index=False, compression="zstd")
        os.replace(tmp, p)
        return {"file": str(p.relative_to(self.root)), "rows": int(len(df)), "bytes": p.stat().st_size,
                "sha256": sha256_file(p)}

    def read(self, dataset: str, keys: Optional[Iterable[str]] = None, columns=None):
        import pandas as pd
        ks = list(keys) if keys is not None else self.keys(dataset)
        frames = [pd.read_parquet(self.path(dataset, k), columns=columns) for k in ks
                  if self.path(dataset, k).exists()]
        return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame(columns=columns or [])

    # ── S3 mirror ────────────────────────────────────────────────────────
    def push(self, sub: str = "", *, bucket: Optional[str] = None, dry_run: bool = False) -> list[str]:
        """Upload ``root/sub`` (files whose size differs from S3) to s3://bucket/pit-store/sub."""
        from ml.s3_artifacts import _get_bucket, _get_s3_client
        bucket = bucket or _get_bucket()
        s3 = None if dry_run else _get_s3_client()
        base = self.root / sub
        sent = []
        files = [base] if base.is_file() else [p for p in base.rglob("*") if p.is_file()]
        for p in files:
            if p.relative_to(self.root).parts[0] in ("raw",) or p.suffix in (".lock", ".tmp"):
                continue                                   # never mirror the raw ZIP cache
            key = f"{S3_PREFIX}/{p.relative_to(self.root).as_posix()}"
            if s3 is not None:
                try:
                    if s3.head_object(Bucket=bucket, Key=key)["ContentLength"] == p.stat().st_size:
                        continue
                except Exception:
                    pass
                s3.upload_file(str(p), bucket, key)
            sent.append(key)
        return sent

    def pull(self, sub: str, *, bucket: Optional[str] = None) -> list[str]:
        from ml.s3_artifacts import _get_bucket, _get_s3_client
        bucket = bucket or _get_bucket()
        s3 = _get_s3_client()
        prefix = f"{S3_PREFIX}/{sub}".rstrip("/")
        got = []
        for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix):
            for o in page.get("Contents", []):
                rel = o["Key"][len(S3_PREFIX) + 1:]
                dst = self.root / rel
                if dst.exists() and dst.stat().st_size == o["Size"]:
                    continue
                dst.parent.mkdir(parents=True, exist_ok=True)
                s3.download_file(bucket, o["Key"], str(dst))
                got.append(rel)
        return got


# ── versioned panels ────────────────────────────────────────────────────

def save_panel(store: PitStore, panel, meta: Dict[str, Any], panel_id: Optional[str] = None) -> Dict[str, Any]:
    """Write a feature panel under panels/<panel_id>/ with its sha256 + metadata.
    ``panel_id`` defaults to ``<date>-<sha256[:12]>`` so equal content = equal id."""
    import pandas as pd  # noqa: F401
    tmp = store.root / "panels" / "_tmp_panel.parquet"
    tmp.parent.mkdir(parents=True, exist_ok=True)
    panel.to_parquet(tmp, index=False, compression="zstd")
    digest = sha256_file(tmp)
    pid = panel_id or f"{time.strftime('%Y%m%d')}-{digest[:12]}"
    d = store.root / "panels" / pid
    d.mkdir(parents=True, exist_ok=True)
    os.replace(tmp, d / "panel.parquet")
    full = {**meta, "panel_id": pid, "sha256": digest, "rows": int(len(panel)),
            "bytes": (d / "panel.parquet").stat().st_size,
            "columns": [str(c) for c in panel.columns],
            "s3_uri": f"s3://{os.getenv('ML_S3_BUCKET', 'quanttrade-ml-artifacts-208638972407')}/{S3_PREFIX}/panels/{pid}/"}
    (d / "meta.json").write_text(json.dumps(full, indent=2, default=str))
    return full
