"""Site knowledge base: help articles about using QuantTrade.

Articles are Markdown files in this directory with a small front matter
block::

    ---
    id: reset-password
    title: Reset your password
    synonyms: forgot password, reset pw, lost password
    route: site_help
    links: Reset password=/auth/forgot-password, Sign in=/auth
    last_reviewed: 2026-11-29
    ---
    One-line summary.

    1. Go to /auth and choose "Forgot password?".
    2. ...

Values are plain strings (comma-separated lists); no YAML dependency.
``{{NAME}}`` placeholders are filled from plan_facts.template_values() so
prices and limits come from one place.

Retrieval is BM25 in-process (a few dozen short documents; no embeddings),
with the title and synonyms weighted above the body, plus a query-side
synonym table for words users type that articles do not ("pw", "lights").
Each hit becomes a SiteHelpFact (id ``kb:<article id>``) so the normal
citation and numeric-grounding post-checks apply to site answers.
"""
from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from app.services.copilot.bm25 import tokenize as _bm25_tokenize
from app.services.copilot.models import Fact

_EXTRA_STOP = frozenset("me my mine i im i'm you your yours please want need get got just like know tell".split())


def tokenize(text: str) -> List[str]:
    return [t for t in _bm25_tokenize(text) if t not in _EXTRA_STOP]


KB_DIR = Path(__file__).resolve().parent
KB_VERSION_FIELD = "last_reviewed"
K1, B = 1.4, 0.6
TITLE_WEIGHT, SYNONYM_WEIGHT = 3, 3

# Words users type -> words the articles use.  Applied to the query only.
QUERY_SYNONYMS: Dict[str, str] = {
    "pw": "password", "pwd": "password", "passwd": "password", "passcode": "password",
    "login": "sign in", "log": "sign", "logon": "sign in", "signin": "sign in",
    "lights": "theme dark light", "night": "dark theme", "dim": "dark theme", "bright": "light theme",
    "darkmode": "dark theme", "lightmode": "light theme", "colour": "theme", "color": "theme",
    "cost": "price pricing", "costs": "price pricing", "pay": "billing price", "paid": "billing",
    "subscription": "billing plan subscription", "sub": "subscription billing", "premium": "pro plan",
    "refund": "billing cancel refund", "invoice": "billing receipt", "receipt": "billing receipt",
    "card": "payment billing", "unsubscribe": "cancel subscription",
    "faceid": "passkey", "touchid": "passkey", "biometric": "passkey", "biometrics": "passkey",
    "fingerprint": "passkey", "webauthn": "passkey",
    "mail": "email", "e-mail": "email", "username": "profile", "avatar": "profile", "name": "profile",
    "watch": "watchlist", "favourites": "watchlist", "favorites": "watchlist",
    "alarm": "alert", "notify": "alert notification", "ping": "alert notification",
    "holdings": "portfolio holding", "positions": "portfolio holding", "spreadsheet": "csv import",
    "upload": "import csv", "excel": "csv import",
    "paper": "paper trading", "simulated": "paper trading", "virtual": "paper trading",
    "quota": "limit copilot", "limits": "limit", "credits": "limit copilot", "messages": "copilot limit",
    "delayed": "delay data", "realtime": "real-time data delay", "live": "real-time data",
    "help": "support", "bug": "support contact", "contact": "support contact", "human": "support contact",
}


class SiteHelpFact(Fact):
    kind: str = "site_help"
    title: str
    summary: str = ""
    steps: List[str] = []
    links: List[Dict[str, str]] = []
    path: Optional[str] = None
    last_reviewed: Optional[str] = None

    def label(self) -> str:
        return f"Help: {self.title}"

    def ui(self) -> Dict[str, Any]:
        d = super().ui()
        d["snippet"] = self.summary[:160]
        if self.path:
            d["path"] = self.path
        return d


@dataclass
class Article:
    id: str
    title: str
    synonyms: List[str]
    route: str
    links: List[Dict[str, str]]
    last_reviewed: str
    summary: str
    steps: List[str]
    body: str
    tokens: List[str] = field(default_factory=list)
    key_tokens: frozenset = frozenset()

    @property
    def path(self) -> Optional[str]:
        return self.links[0]["path"] if self.links else None

    def fact(self) -> SiteHelpFact:
        return SiteHelpFact(id=f"kb:{self.id}", source="QuantTrade help center", as_of=self.last_reviewed,
                            title=self.title, summary=self.summary, steps=self.steps, links=self.links,
                            path=self.path, last_reviewed=self.last_reviewed)

    def render(self) -> str:
        """Plain walkthrough (used when no model is available)."""
        out = [f"**{self.title}**", "", self.summary] if self.summary else [f"**{self.title}**"]
        if self.steps:
            out.append("")
            out += [f"{i}. {s}" for i, s in enumerate(self.steps, 1)]
        notes = [ln for ln in self.body.splitlines() if ln.strip() and not _STEP.match(ln) and ln.strip() != self.summary]
        if notes:
            out += [""] + notes
        out.append(f"\n[kb:{self.id}]")
        return "\n".join(out)


_STEP = re.compile(r"^\s*\d+[.)]\s+(.*)$")
_FM = re.compile(r"\A---\s*\n(.*?)\n---\s*\n(.*)\Z", re.S)
_PLACEHOLDER = re.compile(r"\{\{([A-Z_]+)\}\}")


def _split_list(v: str) -> List[str]:
    return [x.strip() for x in v.split(",") if x.strip()]


def parse_article(text: str, values: Optional[Dict[str, str]] = None) -> Article:
    m = _FM.match(text)
    if not m:
        raise ValueError("article has no front matter")
    meta: Dict[str, str] = {}
    for line in m.group(1).splitlines():
        if ":" in line:
            k, _, v = line.partition(":")
            meta[k.strip()] = v.strip()
    for req in ("id", "title", "route", "last_reviewed"):
        if not meta.get(req):
            raise ValueError(f"article front matter missing {req!r}")
    body = m.group(2).strip()
    if values:
        body = _PLACEHOLDER.sub(lambda mm: values.get(mm.group(1), mm.group(0)), body)
    lines = body.splitlines()
    steps = [_STEP.match(ln).group(1).strip() for ln in lines if _STEP.match(ln)]
    summary = next((ln.strip() for ln in lines if ln.strip() and not _STEP.match(ln)), "")
    links = []
    for item in _split_list(meta.get("links", "")):
        label, _, path = item.rpartition("=")
        if path.startswith("/"):
            links.append({"label": label.strip() or path, "path": path.strip()})
    synonyms = _split_list(meta.get("synonyms", ""))
    a = Article(id=meta["id"], title=meta["title"], synonyms=synonyms, route=meta["route"], links=links,
                last_reviewed=meta["last_reviewed"], summary=summary, steps=steps, body=body)
    key = tokenize(" ".join([a.title] + synonyms))
    a.tokens = key * TITLE_WEIGHT + tokenize(body)
    a.key_tokens = frozenset(key)
    return a


@lru_cache(maxsize=1)
def load_articles() -> Tuple[Article, ...]:
    from app.services.copilot.site_kb.plan_facts import template_values
    values = template_values()
    arts = [parse_article(p.read_text(encoding="utf-8"), values) for p in sorted(KB_DIR.glob("*.md"))]
    ids = [a.id for a in arts]
    if len(set(ids)) != len(ids):
        raise ValueError("duplicate KB article ids")
    return tuple(arts)


def kb_version() -> str:
    """Changes whenever any article is reviewed/edited (data version for caches)."""
    return max((a.last_reviewed for a in load_articles()), default="0")


def get_article(article_id: str) -> Optional[Article]:
    return next((a for a in load_articles() if a.id == article_id), None)


def expand_query(query: str) -> List[str]:
    toks: List[str] = []
    for raw in re.findall(r"[a-z0-9][a-z0-9\-']*", (query or "").lower()):
        toks += tokenize(raw)
        if raw in QUERY_SYNONYMS:
            toks += tokenize(QUERY_SYNONYMS[raw])
    return toks


@dataclass
class Hit:
    article: Article
    score: float
    key_overlap: int          # query terms found in title / synonyms


class _Index:
    def __init__(self, arts: Tuple[Article, ...]):
        self.arts = arts
        self.n = len(arts)
        self.avg = sum(len(a.tokens) for a in arts) / max(1, self.n)
        df: Counter = Counter()
        for a in arts:
            df.update(set(a.tokens))
        self.idf = {t: math.log(1 + (self.n - c + 0.5) / (c + 0.5)) for t, c in df.items()}
        self.tf = [Counter(a.tokens) for a in arts]

    def search(self, query: str, k: int = 3) -> List[Hit]:
        q = list(dict.fromkeys(expand_query(query)))
        if not q:
            return []
        hits = []
        for a, tf in zip(self.arts, self.tf):
            s = 0.0
            norm = K1 * (1 - B + B * len(a.tokens) / self.avg)
            for t in q:
                n = tf.get(t)
                if n:
                    s += self.idf.get(t, 0.0) * n * (K1 + 1) / (n + norm)
            if s > 0:
                hits.append(Hit(a, s, len(set(q) & a.key_tokens)))
        hits.sort(key=lambda h: (-h.score, h.article.id))
        return hits[:k]


@lru_cache(maxsize=1)
def _index() -> _Index:
    return _Index(load_articles())


def search(query: str, k: int = 3) -> List[Hit]:
    return _index().search(query, k)


MIN_SCORE = 3.0


def best(query: str) -> Optional[Hit]:
    """Top hit when it is a confident match (title/synonym overlap and score)."""
    hits = search(query, 2)
    if not hits or hits[0].key_overlap == 0 or hits[0].score < MIN_SCORE:
        return None
    return hits[0]


def reload() -> None:
    load_articles.cache_clear()
    _index.cache_clear()
