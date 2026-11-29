"""Offline eval for the semantic answer cache (tests + scripts/calibrate_answer_cache.py).

Each pair in tests/copilot/answer_cache_eval.jsonl stores query ``a`` and then
looks up query ``b`` through the real store/lookup path on an in-memory SQLite
database. A pair is scored from two signals measured once, with the threshold
disabled so every pair reaches the equivalence gate:

* ``similarity``: cosine between the two normalized-query embeddings,
* ``gate``: the gate verdict ('ok' or the rejection reason), or the store
  refusal / skip reason when ``a`` was never stored.

Predicted hit at threshold t  <=>  gate == 'ok' and similarity >= t.

Pair schema (one JSON object per line)::

    {"id": "...", "expect": "hit"|"miss", "category": "...", "lane": "market_lookup",
     "a": "query stored", "b": "query looked up",
     "ctx": {...shared RouteContext fields...}, "a_ctx": {...}, "b_ctx": {...},
     "gate_only": true}      # near-miss the gate alone must reject (default true for misses)
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence

from app.services.copilot.answer_cache import AnswerCache, AnswerPayload, CacheMetrics, RouteContext

BACKEND = Path(__file__).resolve().parents[3]
EVAL_FILE = BACKEND / "tests" / "copilot" / "answer_cache_eval.jsonl"
DEFAULT_AS_OF = "2026-11-29T15:00:00+00:00"
NAMES = {
    "AAPL": "Apple Inc.", "MSFT": "Microsoft Corporation", "NVDA": "NVIDIA Corporation",
    "AMD": "Advanced Micro Devices, Inc.", "TSLA": "Tesla, Inc.", "AMZN": "Amazon.com, Inc.",
    "GOOGL": "Alphabet Inc.", "META": "Meta Platforms, Inc.", "JPM": "JPMorgan Chase & Co.",
    "KO": "The Coca-Cola Company", "NFLX": "Netflix, Inc.", "INTC": "Intel Corporation",
}

_STOP = frozenset(
    "a an the of for to in on at by do does did i me my we our you your is are was were be been am "
    "what whats which who whom how why when where can could should would will shall may might must "
    "please tell show give get let us it its this that these those there here and or so just about "
    "with as from into than then some any much many very really kind sort info information "
    "know want need like look quick quickly explain explained mean means stock stocks share shares "
    "company ticker latest recent settings setting page compare vs versus comparison doing performing "
    "going find expiring expires expiry expiration exp difference between".split())


def _stem(t: str) -> str:
    if len(t) > 4 and t.endswith("ies"):
        return t[:-3] + "y"
    if len(t) > 3 and t.endswith("s") and not t.endswith("ss") and "_" not in t:
        return t[:-1]
    return t


class HashingEmbedder:
    """Deterministic test embedder: signed feature hashing of the normalized
    query's content tokens, L2-normalized. No network, no model. It only knows
    exact tokens, so its paraphrase recall is a floor, not a forecast, for the
    real EMBED_MODEL."""

    def __init__(self, dim: int = 512, key: str = "test:hashing-bow:512"):
        self.dim = dim
        self.key = key

    def __call__(self, text: str) -> List[float]:
        v = [0.0] * self.dim
        for t in re.findall(r"[a-z0-9_]+", (text or "").lower()):
            if t in _STOP:
                continue
            h = hashlib.sha1(_stem(t).encode()).digest()
            idx = int.from_bytes(h[:4], "big") % self.dim
            v[idx] += 1.0 if h[4] & 1 else -1.0
        n = math.sqrt(sum(x * x for x in v))
        if not n:
            v[0] = 1.0
            return v
        return [x / n for x in v]


def load_pairs(path: Path = EVAL_FILE) -> List[Dict[str, Any]]:
    out = []
    for line in Path(path).read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("//"):
            out.append(json.loads(line))
    return out


def _ctx(pair: Dict[str, Any], side: str) -> RouteContext:
    raw: Dict[str, Any] = {"lane": pair["lane"], "scope": "shared", "prompt_version": "copilot-v2.0",
                           "model_family": "claude-haiku", "as_of": DEFAULT_AS_OF}
    raw.update(pair.get("ctx") or {})
    raw.update(pair.get(f"{side}_ctx") or {})
    tickers = list(raw.get("tickers") or [])
    as_of = raw.get("as_of")
    if isinstance(as_of, str):
        as_of = datetime.fromisoformat(as_of.replace("Z", "+00:00"))
    return RouteContext(
        lane=raw["lane"], scope=raw["scope"], tickers=tickers,
        ticker_names={t: NAMES[t] for t in tickers if t in NAMES} | dict(raw.get("ticker_names") or {}),
        data_versions=dict(raw.get("data_versions") or {}), prompt_version=raw["prompt_version"],
        model_family=raw["model_family"], as_of=as_of, personal_data=bool(raw.get("personal_data")),
        ttl_seconds=raw.get("ttl_seconds"), extra_entities=dict(raw.get("extra_entities") or {}))


@dataclass
class PairSignal:
    id: str
    category: str
    expect: str
    gate_only: bool
    similarity: Optional[float]
    gate: str                           # 'ok' | rejection / refusal reason

    def predicted_hit(self, threshold: float) -> bool:
        return self.gate == "ok" and self.similarity is not None and self.similarity >= threshold


def make_sqlite_cache(embedder: Callable[[str], List[float]], **kw: Any):
    """In-memory SQLite cache (engine, AnswerCache) for evals and tests."""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    from app.models.copilot_answer_cache import ensure_answer_cache_storage

    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    ensure_answer_cache_storage(engine)
    sf = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    kw.setdefault("metrics", CacheMetrics())
    kw.setdefault("enabled", True)
    return engine, AnswerCache(session_factory=sf, embedder=embedder, **kw)


def measure(pairs: Sequence[Dict[str, Any]], embedder: Callable[[str], List[float]]) -> List[PairSignal]:
    """Store a, look up b with the threshold disabled; record similarity + gate verdict."""
    from app.models.copilot_answer_cache import CopilotAnswerCache, CopilotAnswerCacheEvent

    engine, cache = make_sqlite_cache(embedder, threshold=-1.0, persist_events=False)
    out: List[PairSignal] = []
    try:
        for p in pairs:
            with engine.begin() as conn:
                conn.execute(CopilotAnswerCache.__table__.delete())
                conn.execute(CopilotAnswerCacheEvent.__table__.delete())
            ca, cb = _ctx(p, "a"), _ctx(p, "b")
            answer = AnswerPayload(text=p.get("answer") or f"Stored answer for: {p['a']}",
                                   citations=[f"fact:{p['id']}"], as_of=DEFAULT_AS_OF,
                                   postcheck_ok=True, numbers_grounded=True, model="test-model")
            stored = cache.store(p["a"], ca, answer)
            d = cache.explain(p["b"], cb)
            if not stored:
                gate = f"store_refused:{cache.last_refusal}"
            elif d.outcome == "hit":
                gate = "ok"
            elif d.outcome == "skip":
                gate = "skip:" + d.reason
            else:
                gate = d.reason
            out.append(PairSignal(p["id"], p.get("category", ""), p["expect"],
                                  bool(p.get("gate_only", p["expect"] == "miss")), d.similarity, gate))
    finally:
        engine.dispose()
    return out


def score(signals: Iterable[PairSignal], threshold: float) -> Dict[str, Any]:
    sig = list(signals)
    para = [s for s in sig if s.expect == "hit"]
    near = [s for s in sig if s.expect == "miss"]
    hits = [s for s in para if s.predicted_hit(threshold)]
    leaks = [s for s in near if s.predicted_hit(threshold)]
    gate_leaks = [s for s in near if s.gate_only and s.gate == "ok"]
    return {
        "threshold": threshold,
        "paraphrases": len(para), "paraphrase_hits": len(hits),
        "paraphrase_hit_rate": round(len(hits) / len(para), 4) if para else None,
        "near_misses": len(near), "near_miss_leaks": len(leaks),
        "near_miss_rejection_rate": round(1 - len(leaks) / len(near), 4) if near else None,
        "gate_only_leaks": [s.id for s in gate_leaks],
        "leaked_ids": [s.id for s in leaks],
        "missed_paraphrase_ids": [s.id for s in para if not s.predicted_hit(threshold)],
    }
