"""Semantic answer cache for the copilot (spec 2026-11-29 section 3).

The same question asked differently reuses a stored answer only when it is
provably the same question over the same data. Freshness beats caching: any
doubt is a miss.

Engine contract (not wired yet; flag ``COPILOT_ANSWER_CACHE``, default off)::

    ctx = RouteContext(lane="market_lookup", scope="shared",
                       tickers=resolution.symbols, ticker_names={...},
                       data_versions={"quote:AAPL": bucket}, prompt_version=PROMPT_VERSION,
                       model_family="claude-haiku", as_of=now)
    hit = answer_cache.lookup(message, ctx)          # CachedAnswer | None
    ...
    answer_cache.store(message, ctx, AnswerPayload(text=..., citations=..., as_of=...,
                       postcheck_ok=True, numbers_grounded=True, model=..., tokens_used=...))

Lookup = embed the normalized query (pinned, guarded EMBED_MODEL with its
30-day embedding cache) -> ANN top-5 in the same lane + scope with cosine >=
the lane threshold -> deterministic equivalence gate (same lane, scope,
identical entities, no negation flip, all data_versions current, not expired,
prompt_version / model family / embed model current). The gate, not the
threshold, is what keeps near-misses (other ticker, quarter, strike, expiry,
call vs put, negation, buy vs sell) out: the eval runs it at threshold 0.

Nothing here imports torch / onnxruntime / sentence_transformers.
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import threading
import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

logger = logging.getLogger(__name__)

FLAG = "COPILOT_ANSWER_CACHE"
DEFAULT_THRESHOLD = 0.92
TOP_K = 5
SQLITE_SCAN_LIMIT = 5000


def cache_enabled() -> bool:
    return os.getenv(FLAG, "0").strip().lower() in ("1", "true", "yes", "on")


# ── lane policy (config table) ──────────────────────────────────────────────


@dataclass(frozen=True)
class LanePolicy:
    cacheable: bool
    ttl_seconds: int
    threshold: float = DEFAULT_THRESHOLD
    shared: bool = True       # may be stored / served in shared scope
    per_user: bool = True     # may be stored / served in user:<id> scope


# TTL is a ceiling: the caller can shorten it (RouteContext.ttl_seconds), and
# data_versions invalidate earlier than TTL whenever the data moves.
LANE_POLICIES: Dict[str, LanePolicy] = {
    "canned": LanePolicy(False, 0, shared=False, per_user=False),
    "site_action": LanePolicy(False, 0, shared=False, per_user=False),
    "site_help": LanePolicy(True, 7 * 86400),
    "education": LanePolicy(True, 7 * 86400),
    "account": LanePolicy(True, 60, shared=False),
    "market_lookup": LanePolicy(True, 300),
    "analysis": LanePolicy(True, 3600),
    "deep": LanePolicy(True, 3600),
    "portfolio": LanePolicy(True, 300, shared=False),
}

PER_USER_LANES = frozenset(k for k, p in LANE_POLICIES.items() if p.cacheable and not p.shared)


def _env_float(name: str) -> Optional[float]:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return None
    try:
        return float(raw)
    except ValueError:
        return None


def lane_policy(lane: str) -> Optional[LanePolicy]:
    """Policy for a lane with env overrides; None for unknown lanes (never cached).

    COPILOT_ANSWER_CACHE_THRESHOLD           global cosine threshold
    COPILOT_ANSWER_CACHE_THRESHOLD_<LANE>    per-lane threshold
    COPILOT_ANSWER_CACHE_TTL_<LANE>          per-lane TTL ceiling (seconds)
    """
    base = LANE_POLICIES.get(lane or "")
    if base is None:
        return None
    up = lane.upper()
    thr = _env_float(f"{FLAG}_THRESHOLD_{up}")
    if thr is None:
        thr = _env_float(f"{FLAG}_THRESHOLD")
    ttl = _env_float(f"{FLAG}_TTL_{up}")
    return LanePolicy(base.cacheable, int(ttl) if ttl is not None else base.ttl_seconds,
                      thr if thr is not None else base.threshold, base.shared, base.per_user)


# ── public data types ───────────────────────────────────────────────────────

_SCOPE_RE = re.compile(r"^(shared|user:[A-Za-z0-9_\-.@]{1,64})$")


@dataclass
class RouteContext:
    """What the router knows about a message. Everything the gate compares."""

    lane: str
    scope: str = "shared"                                   # 'shared' | 'user:<id>'
    tickers: Sequence[str] = ()                             # resolver output (canonical symbols)
    ticker_names: Mapping[str, str] = field(default_factory=dict)   # symbol -> company name
    data_versions: Mapping[str, str] = field(default_factory=dict)  # current versions of the data used
    prompt_version: str = ""
    model_family: str = ""
    as_of: Optional[datetime] = None                        # resolves 'last quarter', 'today', ...
    personal_data: bool = False                             # answer depends on the user's own data
    ttl_seconds: Optional[int] = None                       # caller TTL (data freshness), <= lane TTL
    extra_entities: Mapping[str, Any] = field(default_factory=dict)  # e.g. {'kb_article': 'reset-password'}

    @classmethod
    def from_resolution(cls, resolution: Any, **kw: Any) -> "RouteContext":
        """Build from resolver.Resolution (tickers + names)."""
        tickers = list(getattr(resolution, "symbols", []) or [])
        names = {t.symbol: t.name for t in getattr(resolution, "tickers", []) or [] if getattr(t, "name", None)}
        return cls(tickers=tickers, ticker_names=names, **kw)

    @property
    def scope_kind(self) -> str:
        return "shared" if self.scope == "shared" else "user"


@dataclass
class AnswerPayload:
    text: str
    citations: List[Any] = field(default_factory=list)
    as_of: Optional[str] = None
    postcheck_ok: bool = False
    numbers_grounded: bool = False
    model: str = ""
    confidence: Optional[float] = None
    tokens_used: Optional[int] = None


@dataclass
class CachedAnswer:
    answer: str
    citations: List[Any]
    as_of: Optional[str]
    cache: Dict[str, Any]           # metadata for the SSE `done` event


@dataclass
class LookupDecision:
    outcome: str                    # hit | miss | reject | skip
    reason: str
    answer: Optional[CachedAnswer] = None
    similarity: Optional[float] = None
    candidates: List[Tuple[float, str]] = field(default_factory=list)   # (similarity, gate verdict)


# ── normalization + entity extraction ───────────────────────────────────────

_MONTHS = {m: i for i, m in enumerate(
    ["january", "february", "march", "april", "may", "june", "july", "august", "september",
     "october", "november", "december"], start=1)}
_MONTH_ABBR = {"jan": 1, "feb": 2, "mar": 3, "apr": 4, "jun": 6, "jul": 7, "aug": 8, "sep": 9,
               "sept": 9, "oct": 10, "nov": 11, "dec": 12}
_MONTH_WORDS = {**_MONTHS, **_MONTH_ABBR}
_MONTH_RE = "(" + "|".join(sorted(_MONTH_WORDS, key=len, reverse=True)) + r")\.?"
_ORDINAL_Q = {"first": 1, "1st": 1, "second": 2, "2nd": 2, "third": 3, "3rd": 3, "fourth": 4, "4th": 4}

_NAME_SUFFIX_RE = re.compile(
    r"\b(inc|incorporated|corp|corporation|co|company|ltd|limited|plc|holdings?|group|sa|ag|nv|"
    r"class [a-c]|common stock|the)\b\.?")
_GENERIC_FIRST_WORDS = frozenset(
    "american general united first international global advanced national bank new the us "
    "applied digital energy financial capital".split())

# Phrase canonicalization: true synonyms collapse to one token; the token also
# becomes a gate entity (metric/topic), so "pe" vs "eps" can never hit.
# Order matters: longer / more specific phrases first.
_LEXICON: List[Tuple[str, str, str]] = [
    # (regex, token, kind)
    # site help topics
    (r"\b(?:(?:forgot|forgotten|lost|reset|recover|can\s+not\s+remember)\s+(?:my\s+|the\s+)?password|"
     r"password\s+reset)\b", "password_reset", "topic"),
    (r"\b(?:change|update)\s+(?:my\s+|the\s+)?password\b", "password_change", "topic"),
    (r"\b(?:change|update)\s+(?:my\s+|the\s+)?email(?:\s+address)?\b", "email_change", "topic"),
    (r"\b(?:cancel|end|stop)\s+(?:my\s+)?(?:subscription|plan|membership)\b|\bunsubscribe\b",
     "cancel_subscription", "topic"),
    (r"\bupgrade\s+(?:my\s+)?(?:plan|account|subscription|to\s+pro)\b|\b(?:go|switch\s+to)\s+pro\b",
     "upgrade_plan", "topic"),
    (r"\b(?:delete|close|remove)\s+(?:my\s+)?account\b", "delete_account", "topic"),
    (r"\b(?:passkeys?|face\s+id|touch\s+id|webauthn)\b", "passkey", "topic"),
    (r"\b(?:price\s+alerts?|alerts?)\b", "alerts", "topic"),
    (r"\b(?:watch\s*lists?)\b", "watchlist", "topic"),
    (r"\b(?:dark\s+(?:mode|theme)|night\s+mode)\b", "theme_dark", "topic"),
    (r"\b(?:light\s+(?:mode|theme)|day\s+mode)\b", "theme_light", "topic"),
    (r"\b(?:themes?|appearance)\b", "theme", "topic"),
    (r"\b(?:billing|invoices?|payment\s+method|credit\s+card)\b", "billing", "topic"),
    (r"\b(?:log\s*in|sign\s*in|login|signin)\b", "login", "topic"),
    (r"\b(?:sign\s*up|signup|register|create\s+an?\s+account)\b", "signup", "topic"),
    (r"\bforward\s+(?:p\s*/\s*e|pe|price[\s-]*(?:to|/)?[\s-]*earnings)(?:\s+ratio)?\b", "forward_pe", "metric"),
    (r"\bpeg(?:\s+ratio)?\b", "peg_ratio", "metric"),
    (r"\b(?:p\s*/\s*e|p\.e\.|price[\s-]*(?:to|/)?[\s-]*earnings|pe|earnings\s+multiple)(?:\s+(?:ratio|multiple))?\b",
     "pe_ratio", "metric"),
    (r"\b(?:p\s*/\s*s|price[\s-]*(?:to|/)?[\s-]*sales|ps\s+ratio)(?:\s+ratio)?\b", "ps_ratio", "metric"),
    (r"\b(?:p\s*/\s*b|price[\s-]*(?:to|/)?[\s-]*book|pb\s+ratio)(?:\s+ratio)?\b", "pb_ratio", "metric"),
    (r"\b(?:eps|earnings\s+per\s+share)\b", "eps", "metric"),
    (r"\b(?:market\s+cap(?:italization|italisation)?|mkt\s+cap|marketcap)\b", "market_cap", "metric"),
    (r"\b(?:price\s+target|target\s+price|pt)s?\b", "price_target", "metric"),
    (r"\b(?:analyst\s+ratings?|analyst\s+consensus|wall\s+street\s+rating)s?\b", "analyst_rating", "metric"),
    (r"\b(?:dividend\s+yield|div\s+yield)\b", "dividend_yield", "metric"),
    (r"\b(?:dividends?|payouts?|div)\b", "dividend", "metric"),
    (r"\b(?:free\s+cash\s+flow|fcf)\b", "free_cash_flow", "metric"),
    (r"\b(?:debt[\s-]*(?:to|/)?[\s-]*equity|d\s*/\s*e)(?:\s+ratio)?\b", "debt_to_equity", "metric"),
    (r"\b(?:gross\s+margins?)\b", "gross_margin", "metric"),
    (r"\b(?:operating\s+margins?)\b", "operating_margin", "metric"),
    (r"\b(?:net\s+margins?|profit\s+margins?)\b", "net_margin", "metric"),
    (r"\b(?:return\s+on\s+equity|roe)\b", "roe", "metric"),
    (r"\b(?:net\s+income|bottom\s+line|net\s+profits?)\b", "net_income", "metric"),
    (r"\b(?:revenues?|sales|top\s+line|turnover)\b", "revenue", "metric"),
    (r"\b(?:next\s+earnings(?:\s+(?:date|report|call))?|earnings\s+(?:date|calendar)|"
     r"report(?:s|ing)?\s+(?:its\s+|their\s+)?(?:next\s+)?earnings)\b", "earnings_date", "metric"),
    (r"\b(?:dcf|discounted\s+cash\s+flows?)(?:\s+(?:model|analysis|valuation))?\b", "dcf", "metric"),
    (r"\b(?:earnings\s+(?:report|results|call)|quarterly\s+results)\b", "earnings_report", "metric"),
    (r"\b52\s*-?\s*(?:week|wk|w)\s+highs?\b", "high_52w", "metric"),
    (r"\b52\s*-?\s*(?:week|wk|w)\s+lows?\b", "low_52w", "metric"),
    (r"\b(?:all\s*-?\s*time\s+highs?|ath)\b", "all_time_high", "metric"),
    (r"\b(?:implied\s+volatility|iv)\b", "implied_volatility", "metric"),
    (r"\b(?:short\s+interest)\b", "short_interest", "metric"),
    (r"\b(?:relative\s+strength(?:\s+index)?|rsi)\b", "rsi", "metric"),
    (r"\bmacd\b", "macd", "metric"),
    (r"\bbeta\b", "beta", "metric"),
    (r"\b(?:trading\s+volume|volume)\b", "volume", "metric"),
    (r"\b(?:share\s+price|stock\s+price|price|quote|trading\s+at)s?\b", "price", "metric"),
    (r"\b(?:news|headlines)\b", "news", "metric"),
    (r"\b(?:guidance|outlook|forecast)s?\b", "guidance", "metric"),
    (r"\b(?:covered\s+calls?)\b", "covered_call", "metric"),
    (r"\b(?:protective\s+puts?)\b", "protective_put", "metric"),
    (r"\b(?:iron\s+condors?)\b", "iron_condor", "metric"),
]
_LEXICON_RE = [(re.compile(rx), tok, kind) for rx, tok, kind in _LEXICON]

_PHRASAL = [  # particles that would otherwise read as direction words
    (re.compile(r"\bset\s+up\b"), "setup"), (re.compile(r"\blook\s+up\b"), "lookup"),
    (re.compile(r"\bpick\s+up\b"), "pickup"), (re.compile(r"\bbreak\s*down\b"), "breakdown"),
    (re.compile(r"\bshut\s+down\b"), "shutdown"), (re.compile(r"\bwrite\s+up\b"), "writeup"),
    (re.compile(r"\bturn\s+on\b"), "enable"), (re.compile(r"\bturn\s+off\b"), "disable"),
]

# Polarity: words on the same axis with opposite sign are different questions.
_POLARITY: Dict[str, str] = {}
for _axis, _pos, _neg in [
    ("valuation", "overvalued overpriced expensive pricey", "undervalued underpriced cheap cheaper bargain"),
    ("action", "buy buying bought long purchase accumulate", "sell selling sold short shorting dump exit trim"),
    ("sentiment", "bullish bull optimistic", "bearish bear pessimistic"),
    ("direction", "up rise rising rose rally rallying gain gains gained jump jumped surge surged soar "
                  "soared climb climbed higher increase increased green",
     "down fall falling fell drop dropping dropped decline declined plunge plunged sink sank tank tanked "
     "slump slumped lower decrease decreased red selloff"),
    ("surprise", "beat beats exceeded topped", "miss missed misses"),
    ("relative", "outperform outperformed outperforming", "underperform underperformed underperforming"),
    ("movers", "gainers winners", "losers decliners"),
    ("rank", "best top most highest biggest largest strongest better", "worst bottom least lowest smallest "
                                                                       "weakest worse"),
    ("risk", "safe safer safest", "risky riskier riskiest"),
    ("bound", "above over exceed exceeds exceeding beyond", "below under beneath"),
]:
    for _w in _pos.split():
        _POLARITY[_w] = f"{_axis}:+"
    for _w in _neg.split():
        _POLARITY[_w] = f"{_axis}:-"
for _w in ("hold", "holding"):
    _POLARITY[_w] = "action:hold"
# One surface word per polarity value in the embedded text, so "overpriced" and
# "overvalued" embed alike. The gate compares the polarity values themselves.
_POLARITY_WORD = {
    "valuation:+": "overvalued", "valuation:-": "undervalued", "action:+": "buy", "action:-": "sell",
    "action:hold": "hold", "sentiment:+": "bullish", "sentiment:-": "bearish", "direction:+": "rising",
    "direction:-": "falling", "surprise:+": "beat", "surprise:-": "miss", "relative:+": "outperform",
    "relative:-": "underperform", "movers:+": "gainers", "movers:-": "losers", "risk:+": "safe",
    "risk:-": "risky", "bound:+": "above", "bound:-": "below",
}

_NEGATIONS = frozenset("not no never without neither nor none nothing nobody nowhere non".split())
_COMPARE = frozenset("vs versus compare compared comparing comparison against than difference differences "
                     "differ".split())
_SIDE = {"buy": "buy", "buying": "buy", "bought": "buy", "long": "buy", "purchase": "buy",
         "sell": "sell", "selling": "sell", "sold": "sell", "short": "sell", "write": "sell",
         "writing": "sell", "wrote": "sell"}
_OPT_TYPE = {"call": "call", "calls": "call", "put": "put", "puts": "put"}
_UNIT_MULT = {"k": 1e3, "thousand": 1e3, "m": 1e6, "mm": 1e6, "mln": 1e6, "million": 1e6,
              "b": 1e9, "bn": 1e9, "billion": 1e9, "t": 1e12, "tn": 1e12, "trillion": 1e12}
_PCT_UNITS = {"%", "percent", "pct", "per cent"}


def _fmt_num(v: float) -> str:
    if v == int(v) and abs(v) < 1e15:
        return str(int(v))
    return f"{v:.6g}"


def _tok(s: str) -> str:
    """Placeholder-safe token text: '1.5' -> '1d5', '-' -> 'm'."""
    return s.replace(".", "d").replace("-", "_").replace(":", "_").lower()


def _quarter_of(d: date) -> Tuple[int, int]:
    return d.year, (d.month - 1) // 3 + 1


def _prev_quarter(y: int, q: int) -> Tuple[int, int]:
    return (y - 1, 4) if q == 1 else (y, q - 1)


def _year4(y: str) -> int:
    n = int(y)
    return n + 2000 if n < 100 else n


@dataclass
class NormalizedQuery:
    text: str                       # what gets embedded + stored
    entities: Dict[str, Any]        # what the gate compares
    key: str                        # sha256(canonical entities)


class _Extractor:
    """One pass over a query: canonical text + entities."""

    def __init__(self, query: str, ctx: RouteContext):
        self.ctx = ctx
        self.as_of = (ctx.as_of or datetime.now(timezone.utc))
        if self.as_of.tzinfo is None:
            self.as_of = self.as_of.replace(tzinfo=timezone.utc)
        self.periods: List[str] = []
        self.numbers: List[str] = []
        self.metrics: List[str] = []
        self.topics: List[str] = []
        self.cashtags: List[str] = []
        self.s = self._clean(query)

    # -- stages --
    @staticmethod
    def _clean(q: str) -> str:
        s = unicodedata.normalize("NFKC", q or "")
        s = (s.replace("’", "'").replace("‘", "'").replace("“", '"').replace("”", '"')
             .replace("–", "-").replace("—", " - "))
        s = s.lower()
        s = re.sub(r"\bcan'?t\b", "can not", s)
        s = re.sub(r"\bwon'?t\b", "will not", s)
        s = re.sub(r"\b(is|are|was|were|do|does|did|has|have|had|should|would|could|must|need)n'?t\b",
                   r"\1 not", s)
        s = re.sub(r"\b(what|that|it|there|here|who|how|where|when|why)'s\b", r"\1 is", s)
        s = re.sub(r"\blet's\b", "let us", s)
        s = re.sub(r"'re\b", " are", s)
        s = re.sub(r"'ve\b", " have", s)
        s = re.sub(r"'ll\b", " will", s)
        s = re.sub(r"\bi'm\b", "i am", s)
        s = re.sub(r"'d\b", " would", s)
        s = re.sub(r"(\w)'s\b", r"\1", s)        # possessive: apple's -> apple
        s = re.sub(r"(\w)s'(?=\s|$)", r"\1s", s)
        return f" {s} "

    def _canon_tickers(self) -> None:
        s = self.s
        self.cashtags = [m.upper() for m in re.findall(r"\$([a-z]{1,5}(?:\.[a-z])?)\b", s)]
        s = re.sub(r"\$([a-z]{1,5}(?:\.[a-z])?)\b", r" \1 ", s)
        for sym in self.ctx.tickers or ():
            low = sym.lower()
            name = (self.ctx.ticker_names or {}).get(sym) or ""
            core = _NAME_SUFFIX_RE.sub(" ", re.sub(r"[,.&]", " ", name.lower()))
            words = [w for w in core.split() if w]
            phrases = []
            if words and len(" ".join(words)) >= 3:
                phrases.append(r"\s+".join(map(re.escape, words)))
                if len(words) > 1 and len(words[0]) >= 4 and words[0] not in _GENERIC_FIRST_WORDS:
                    phrases.append(re.escape(words[0]))
            for p in phrases:
                s = re.sub(rf"\b{p}(?:\s+(?:inc|corp|corporation|co|company|ltd|plc|holdings|group))?\b\.?",
                           f" {low} ", s)
            s = re.sub(rf"(?<![a-z0-9]){re.escape(low)}(?![a-z0-9])", f" {low} ", s)
        self.s = s

    def _canon_lexicon(self) -> None:
        s = self.s
        for rx, tok in _PHRASAL:
            s = rx.sub(f" {tok} ", s)
        # moving averages keep their window as part of the metric
        def _ma(kind):
            def sub(m):
                tok = f"{kind}_{m.group(1)}"
                self.metrics.append(tok)
                return f" {tok} "
            return sub
        s = re.sub(r"\b(\d+)\s*-?\s*(?:day|d)?\s*(?:exponential\s+moving\s+average|exponential|ema)\b", _ma("ema"), s)
        s = re.sub(r"\b(\d+)\s*-?\s*(?:day|d)?\s*(?:simple\s+)?(?:moving\s+average|sma|dma|ma)\b", _ma("sma"), s)
        for rx, tok, kind in _LEXICON_RE:
            def _sub(m, tok=tok, kind=kind):
                (self.metrics if kind == "metric" else self.topics).append(tok)
                return f" {tok} "
            s = rx.sub(_sub, s)
        # site-help verbs that mean the same action
        s = re.sub(r"\b(?:setup|create|make|add|configure)\b", " create ", s)
        s = re.sub(r"\b(?:enable|activate|switch\s+to|switch\s+on)\b", " enable ", s)
        s = re.sub(r"\b(?:more|greater|higher)\s+than\b", " above ", s)
        s = re.sub(r"\b(?:less|lower|fewer)\s+than\b", " below ", s)
        self.s = s

    def _period(self, canon: str) -> str:
        self.periods.append(canon)
        return f" per_{_tok(canon)} "

    def _canon_dates(self) -> None:
        s = self.s
        y, q = _quarter_of(self.as_of.date())
        today = self.as_of.date()
        P = self._period

        # explicit quarters (fiscal first)
        s = re.sub(r"\b(?:q([1-4])|([1-4])q)\s*(?:of\s+)?(?:fiscal\s+(?:year\s+)?|fy\s*'?)(\d{4}|\d{2})\b",
                   lambda m: P(f"FY{_year4(m.group(3))}-Q{m.group(1) or m.group(2)}"), s)
        s = re.sub(r"\bfy\s*'?(\d{4}|\d{2})\s*(?:q([1-4])|([1-4])q)\b",
                   lambda m: P(f"FY{_year4(m.group(1))}-Q{m.group(2) or m.group(3)}"), s)
        s = re.sub(r"\b(?:q([1-4])|([1-4])q)\s*(?:of\s+)?'?(\d{4}|\d{2})\b",
                   lambda m: P(f"{_year4(m.group(3))}-Q{m.group(1) or m.group(2)}"), s)
        s = re.sub(r"\b(\d{4})\s*q([1-4])\b", lambda m: P(f"{m.group(1)}-Q{m.group(2)}"), s)
        s = re.sub(r"\b(first|1st|second|2nd|third|3rd|fourth|4th)\s+(?:fiscal\s+)?quarter\s+(?:of\s+)?"
                   r"(fiscal\s+(?:year\s+)?|fy\s*)?'?(\d{4}|\d{2})\b",
                   lambda m: P(f"{'FY' if m.group(2) else ''}{_year4(m.group(3))}-Q{_ORDINAL_Q[m.group(1)]}"), s)
        s = re.sub(r"\b(first|1st|second|2nd|third|3rd|fourth|4th)\s+quarter\b",
                   lambda m: P(f"Q{_ORDINAL_Q[m.group(1)]}"), s)
        s = re.sub(r"\bq([1-4])\b", lambda m: P(f"Q{m.group(1)}"), s)
        # fiscal years
        s = re.sub(r"\b(?:fy|fiscal\s+(?:year\s+)?)\s*'?(\d{4}|\d{2})\b", lambda m: P(f"FY{_year4(m.group(1))}"), s)
        # relative periods: resolved against as_of but kept in their own namespace,
        # so 'last quarter' never equals an explicit quarter (company fiscal calendars differ)
        py, pq = _prev_quarter(y, q)
        rel = [
            (r"\b(?:last|previous|prior|most\s+recent|latest)\s+quarter(?:ly)?\b", f"LQ:{py}-Q{pq}"),
            (r"\b(?:this|current)\s+quarter\b", f"TQ:{y}-Q{q}"),
            (r"\b(?:next|upcoming)\s+quarter\b", f"NQ:{y + (q == 4)}-Q{1 if q == 4 else q + 1}"),
            (r"\b(?:ytd|year\s+to\s+date)\b", f"YTD:{y}"),
            (r"\b(?:last|previous|prior)\s+(?:fiscal\s+)?year\b", f"LY:{y - 1}"),
            (r"\b(?:this|current)\s+(?:fiscal\s+)?year\b", f"TY:{y}"),
            (r"\bnext\s+year\b", f"NY:{y + 1}"),
            (r"\b(?:last|previous)\s+month\b", f"LM:{(today.replace(day=1) - timedelta(days=1)).strftime('%Y-%m')}"),
            (r"\b(?:this|current)\s+month\b", f"TM:{today.strftime('%Y-%m')}"),
            (r"\b(?:last|previous)\s+week\b", f"LW:{(today - timedelta(days=7)).isocalendar()[0]}-"
                                                   f"W{(today - timedelta(days=7)).isocalendar()[1]:02d}"),
            (r"\b(?:this|current)\s+week\b", f"TW:{today.isocalendar()[0]}-W{today.isocalendar()[1]:02d}"),
            (r"\byesterday\b", f"D:{(today - timedelta(days=1)).isoformat()}"),
            (r"\btomorrow\b", f"D:{(today + timedelta(days=1)).isoformat()}"),
        ]
        for rx, canon in rel:
            s = re.sub(rx, lambda m, c=canon: P(c), s)
        # 'today' / 'now' add nothing beyond as_of (freshness is the data_versions' job)
        s = re.sub(r"\b(?:today|right\s+now|now|currently|at\s+the\s+moment)\b", " ", s)
        # rolling windows: 'past 30 days', '5-year', '1y', '6mo'
        unit = {"day": "D", "days": "D", "d": "D", "week": "W", "weeks": "W", "wk": "W", "w": "W",
                "month": "M", "months": "M", "mo": "M", "mos": "M", "year": "Y", "years": "Y",
                "yr": "Y", "yrs": "Y", "y": "Y"}
        s = re.sub(r"\b(?:(?:past|last|trailing|over\s+the\s+(?:past|last)|in\s+the\s+(?:past|last))\s+)?"
                   r"(\d{1,3})\s*-?\s*(days?|weeks?|wk|months?|mos?|years?|yrs?|y|d|w)\b",
                   lambda m: P(f"P{int(m.group(1))}{unit[m.group(2)]}"), s)
        s = re.sub(r"\b(?:past|last|trailing)\s+(day|week|month|year)\b",
                   lambda m: P(f"P1{unit[m.group(1)]}"), s)
        # calendar dates
        s = re.sub(r"\b(\d{4})-(\d{1,2})-(\d{1,2})\b",
                   lambda m: P(f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"), s)
        s = re.sub(r"\b(\d{1,2})/(\d{1,2})/(\d{4}|\d{2})\b",
                   lambda m: P(f"{_year4(m.group(3))}-{int(m.group(1)):02d}-{int(m.group(2)):02d}"), s)
        s = re.sub(r"\b(\d{1,2})/(\d{1,2})\b(?!\s*/)",
                   lambda m: P(f"--{int(m.group(1)):02d}-{int(m.group(2)):02d}")
                   if 1 <= int(m.group(1)) <= 12 and 1 <= int(m.group(2)) <= 31 else m.group(0), s)
        s = re.sub(rf"\b{_MONTH_RE}\s+(\d{{1,2}})(?:st|nd|rd|th)?(?:,?\s+(\d{{4}}))?\b",
                   lambda m: P(f"{m.group(3) or '-'}-{_MONTH_WORDS[m.group(1)]:02d}-{int(m.group(2)):02d}"), s)
        s = re.sub(rf"\b(\d{{1,2}})(?:st|nd|rd|th)?\s+(?:of\s+)?{_MONTH_RE}(?:,?\s+(\d{{4}}))?\b",
                   lambda m: P(f"{m.group(3) or '-'}-{_MONTH_WORDS[m.group(2)]:02d}-{int(m.group(1)):02d}"), s)
        s = re.sub(rf"\b{_MONTH_RE}\s+'?(\d{{4}}|\d{{2}})\b",
                   lambda m: P(f"{_year4(m.group(2))}-{_MONTH_WORDS[m.group(1)]:02d}"), s)
        # bare month names are ambiguous ('may'); only full names other than may, or abbreviations next to options
        s = re.sub(r"\b(january|february|march|april|june|july|august|september|october|november|december)\b",
                   lambda m: P(f"--{_MONTHS[m.group(1)]:02d}"), s)
        s = re.sub(r"\b(jan|feb|mar|apr|jun|jul|aug|sep|sept|oct|nov|dec)\.?(?=\s+(?:\d|calls?|puts?|expir))",
                   lambda m: P(f"--{_MONTH_ABBR[m.group(1)]:02d}"), s)
        s = re.sub(r"\b((?:19|20)\d{2})\b", lambda m: P(f"Y{m.group(1)}"), s)
        self.s = s

    def _canon_numbers(self) -> None:
        s = self.s
        # option shorthand 150c / 150p / 150.5c
        s = re.sub(r"\b(\d+(?:\.\d+)?)\s*([cp])\b",
                   lambda m: f" {m.group(1)} {'call' if m.group(2) == 'c' else 'put'} ", s)

        def _num(m):
            whole = m.group(1).replace(",", "")
            v = float(whole + ("." + m.group(2) if m.group(2) else ""))
            u = (m.group(3) or "").strip()
            if u in _PCT_UNITS:
                canon = _fmt_num(v) + "%"
            else:
                canon = _fmt_num(v * _UNIT_MULT.get(u, 1.0))
            if m.group(0).lstrip().startswith("-"):
                canon = "-" + canon
            self.numbers.append(canon)
            return f" num_{_tok(canon).replace('%', 'pct')} "

        s = re.sub(r"(?<![\w.])-?\$?(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d+))?\s*"
                   r"(%|percent|per\s+cent|pct|thousand|million|billion|trillion|mln|bn|tn|mm|k|m|b|t)?(?![\w])",
                   _num, s)
        self.s = s

    def _finish(self) -> Tuple[str, List[str]]:
        s = re.sub(r"[,;+&/]", " and ", self.s)
        s = re.sub(r"[^a-z0-9_ ]+", " ", s)
        toks = s.split()
        return " ".join(toks), toks

    # -- entities from tokens --
    def _legs(self, toks: List[str]) -> List[List[str]]:
        if not any(t in _OPT_TYPE for t in toks):
            return []
        segs: List[List[str]] = [[]]
        for t in toks:
            if t in ("and", "then", "plus", "while", "also") or (t in _SIDE and segs[-1]):
                segs.append([])
                if t in ("and", "then", "plus", "while", "also"):
                    continue
            segs[-1].append(t)
        legs: List[List[str]] = []
        for seg in segs:
            side = next((_SIDE[t] for t in seg if t in _SIDE), "")
            expiry = "|".join(t[4:] for t in seg if t.startswith("per_") and not re.match(r"per_p\d", t))
            for i, t in enumerate(seg):
                if t not in _OPT_TYPE:
                    continue
                strike = ""
                for j in (i - 1, i - 2):
                    if j >= 0 and seg[j].startswith("num_") and (j == i - 1 or seg[j + 1] in ("strike", "dollar", "usd")):
                        strike = seg[j][4:]
                        break
                if not strike:
                    for j in range(i + 1, min(i + 5, len(seg))):
                        if seg[j].startswith("num_") and any(w in seg[i + 1:j] for w in ("at", "strike", "struck")):
                            strike = seg[j][4:]
                            break
                qty = ""
                for j, w in enumerate(seg):
                    if w.startswith("num_") and w[4:] != strike:
                        nxt = seg[j + 1] if j + 1 < len(seg) else ""
                        prv = seg[j - 1] if j > 0 else ""
                        if nxt in ("contract", "contracts", "lot", "lots") or prv in _SIDE:
                            qty = w[4:]
                            break
                legs.append([side, qty, strike, _OPT_TYPE[t], expiry])
        # one expiry named once applies to every leg ("buy the 150 and sell the 160 calls, Jan 2027")
        expiries = {leg[4] for leg in legs if leg[4]}
        if len(expiries) == 1:
            only = next(iter(expiries))
            for leg in legs:
                leg[4] = leg[4] or only
        return sorted(legs)

    def run(self) -> NormalizedQuery:
        self._canon_tickers()
        self._canon_lexicon()
        self._canon_dates()
        self._canon_numbers()
        text, toks = self._finish()
        text = " ".join(_POLARITY_WORD.get(_POLARITY.get(t, ""), t) for t in toks)
        tickers = sorted({t.upper() for t in (self.ctx.tickers or ())} | set(self.cashtags))
        polarity = sorted({_POLARITY[t] for t in toks if t in _POLARITY})
        compare = any(t in _COMPARE for t in toks) and len(tickers) < 2   # 2+ tickers already imply it
        entities: Dict[str, Any] = {
            "tickers": tickers,
            "periods": sorted(set(self.periods)),
            "numbers": sorted(self.numbers),
            "option_legs": self._legs(toks),
            "negated": any(t in _NEGATIONS for t in toks),
            "polarity": polarity,
            "compare": compare,
            "metrics": sorted(set(self.metrics)),
            "topics": sorted(set(self.topics)),
            "extra": {k: self.ctx.extra_entities[k] for k in sorted(self.ctx.extra_entities or {})},
        }
        key = hashlib.sha256(json.dumps(entities, sort_keys=True, default=str).encode()).hexdigest()
        return NormalizedQuery(text=text, entities=entities, key=key)


def normalize_query(query: str, ctx: RouteContext) -> NormalizedQuery:
    """Canonical text (case, whitespace, punctuation, tickers, numbers, dates) + gate entities."""
    return _Extractor(query, ctx).run()


def extract_entities(query: str, ctx: RouteContext) -> Dict[str, Any]:
    return normalize_query(query, ctx).entities


# ── personal-data detection (shared scope must never hold it) ───────────────

_PERSONAL_Q = re.compile(
    r"\b(?:my|our)\s+(?:[a-z.]{1,6}\s+)?(?:portfolio|positions?|holdings?|account|plan|trial|subscription|balance|"
    r"watch\s*list|alerts?|orders?|trades?|p\s*&?\s*l|pnl|gains?|losses|cost\s+basis|shares|invoice|"
    r"billing|tier|usage)\b|\bi\s+(?:own|hold|bought|sold|have\s+\d)|\bam\s+i\b")
_PERSONAL_A = re.compile(
    r"\byour\s+(?:portfolio|positions?|holdings?|account|plan|trial|subscription|balance|watch\s*list|"
    r"alerts?|orders?|trades?|cost\s+basis|shares)\b|[\w.+-]+@[\w-]+\.[\w.]+|\+?\d[\d\s().-]{8,}\d", re.I)


_PII = re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+|\+?\d[\d\s().-]{8,}\d")
# Lanes whose answers are static KB / methodology text: "how do I cancel my
# subscription" is a generic how-to there, so only hard PII blocks sharing.
GENERIC_LANES = frozenset({"site_help", "education"})


def looks_personal(query: str, answer: str = "", lane: str = "") -> bool:
    if lane in GENERIC_LANES:
        return bool(_PII.search(query or "") or (answer and _PII.search(answer)))
    return bool(_PERSONAL_Q.search((query or "").lower()) or (answer and _PERSONAL_A.search(answer)))


# ── metrics ─────────────────────────────────────────────────────────────────


class CacheMetrics:
    """In-memory counters (+ structured log line per event) for hits / misses /
    near-miss rejections / stores / refusals. Shaped for later copilot_route_events
    integration: every event is {event, lane, scope_kind, reason, similarity, tokens_saved}."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._c: Counter = Counter()
        self._tokens_saved = 0

    def record(self, event: str, lane: str, scope_kind: str, reason: str = "",
               similarity: Optional[float] = None, tokens_saved: int = 0) -> Dict[str, Any]:
        rec = {"event": event, "lane": lane, "scope_kind": scope_kind, "reason": reason,
               "similarity": None if similarity is None else round(similarity, 4),
               "tokens_saved": int(tokens_saved or 0)}
        with self._lock:
            self._c[(event, lane, reason)] += 1
            self._tokens_saved += rec["tokens_saved"]
        logger.info("copilot.answer_cache %s", json.dumps(rec, sort_keys=True))
        return rec

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            items = list(self._c.items())
            saved = self._tokens_saved
        out: Dict[str, Any] = {"hits": 0, "misses": 0, "rejections": 0, "stores": 0, "refusals": 0,
                               "tokens_saved": saved, "by_lane": {}, "reasons": {}}
        plural = {"hit": "hits", "miss": "misses", "reject": "rejections", "store": "stores", "refuse": "refusals"}
        for (event, lane, reason), n in items:
            k = plural.get(event)
            if not k:
                continue
            out[k] += n
            lane_d = out["by_lane"].setdefault(lane, {v: 0 for v in plural.values()})
            lane_d[k] += n
            if reason:
                out["reasons"][f"{event}:{reason}"] = out["reasons"].get(f"{event}:{reason}", 0) + n
        return out

    def reset(self) -> None:
        with self._lock:
            self._c.clear()
            self._tokens_saved = 0


METRICS = CacheMetrics()


# ── embedder ────────────────────────────────────────────────────────────────


class GuardedEmbedder:
    """Production embedder: the pinned, guarded, cost-metered EMBED_MODEL with its
    30-day content-hash cache (bedrock_client.embed_query). Imported lazily."""

    @property
    def key(self) -> str:
        from app.services.agentic.bedrock_client import embedding_spec
        return embedding_spec().key

    def __call__(self, text: str) -> List[float]:
        from app.services.agentic.bedrock_client import embed_query
        return embed_query(text)


def cosine(a: Sequence[float], b: Sequence[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


# ── the cache ───────────────────────────────────────────────────────────────


def _utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def _versions_equal(stored: Mapping[str, Any], current: Mapping[str, Any]) -> bool:
    return ({str(k): str(v) for k, v in (stored or {}).items()}
            == {str(k): str(v) for k, v in (current or {}).items()})


def _bar(items: Sequence[str]) -> str:
    return "|" + "|".join(sorted(set(items))) + "|" if items else "|"


_GATE_FIELDS = ("tickers", "periods", "numbers", "option_legs", "negated", "polarity", "compare",
                "metrics", "topics", "extra")
_GATE_REASON = {"tickers": "ticker_mismatch", "periods": "period_mismatch", "numbers": "number_mismatch",
                "option_legs": "option_leg_mismatch", "negated": "negation_flip",
                "polarity": "polarity_mismatch", "compare": "comparative_mismatch",
                "metrics": "metric_mismatch", "topics": "topic_mismatch", "extra": "entity_mismatch"}


class AnswerCache:
    """Semantic answer cache. All methods fail soft: errors are logged and
    treated as a miss (lookup) or a refusal (store)."""

    def __init__(self, session_factory: Optional[Callable[[], Any]] = None,
                 embedder: Optional[Callable[[str], List[float]]] = None,
                 enabled: Optional[bool] = None,
                 clock: Optional[Callable[[], datetime]] = None,
                 metrics: Optional[CacheMetrics] = None,
                 persist_events: bool = True,
                 threshold: Optional[float] = None):
        self._session_factory = session_factory
        self.embedder = embedder or GuardedEmbedder()
        self._enabled = enabled
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.metrics = metrics or METRICS
        self.persist_events = persist_events
        self.threshold = threshold          # overrides every lane threshold (eval / calibration)
        self.last_refusal: Optional[str] = None

    # -- plumbing --
    @property
    def embed_key(self) -> str:
        return str(getattr(self.embedder, "key", "unknown"))

    def _sessions(self):
        if self._session_factory is None:
            from app.db.database import SessionLocal
            self._session_factory = SessionLocal
        return self._session_factory

    def enabled(self) -> bool:
        on = cache_enabled() if self._enabled is None else self._enabled
        if not on:
            return False
        from app.models import copilot_answer_cache as store_mod
        st = store_mod.storage_status()
        if st["ready"] is None:     # never bootstrapped in this process (scripts, workers)
            sf = self._sessions()
            if sf is None:
                return False
            s = sf()
            try:
                store_mod.ensure_answer_cache_storage(s.get_bind())
            finally:
                s.close()
            st = store_mod.storage_status()
        return bool(st["ready"])

    def _now(self) -> datetime:
        return _utc(self.clock())

    @staticmethod
    def _db_dt(session, dt: datetime) -> datetime:
        # SQLite has no tz support: store naive UTC there, aware UTC elsewhere.
        return dt.replace(tzinfo=None) if session.get_bind().dialect.name == "sqlite" else dt

    def _event(self, session, event: str, ctx: RouteContext, reason: str = "",
               similarity: Optional[float] = None, tokens_saved: int = 0, entry_id: Optional[int] = None) -> None:
        self.metrics.record(event, ctx.lane, ctx.scope_kind, reason, similarity, tokens_saved)
        if not self.persist_events or session is None:
            return
        try:
            from app.models.copilot_answer_cache import CopilotAnswerCacheEvent
            session.add(CopilotAnswerCacheEvent(
                created_at=self._db_dt(session, self._now()), lane=ctx.lane[:32], scope_kind=ctx.scope_kind,
                event=event, reason=(reason or None) and reason[:64], similarity=similarity,
                tokens_saved=tokens_saved or None, entry_id=entry_id))
            session.commit()
        except Exception as exc:  # noqa: BLE001
            session.rollback()
            logger.debug("answer cache event not persisted: %s", exc)

    # -- gate --
    def gate(self, row: Any, ctx: RouteContext, nq: NormalizedQuery, now: datetime) -> Optional[str]:
        """Deterministic equivalence gate. Returns None when equivalent, else the reason."""
        if row.lane != ctx.lane:
            return "lane_mismatch"
        if row.scope != ctx.scope:
            return "scope_mismatch"
        if row.embed_model != self.embed_key:
            return "embed_model_changed"
        if not ctx.prompt_version or row.prompt_version != ctx.prompt_version:
            return "prompt_version_changed"
        if not ctx.model_family or row.model_family != ctx.model_family:
            return "model_family_changed"
        exp = _utc(row.expires_at)
        if exp is None or exp <= now:
            return "expired"
        if not _versions_equal(row.data_versions or {}, ctx.data_versions or {}):
            return "stale_data_version"
        stored = row.entities or {}
        for f in _GATE_FIELDS:
            a = stored.get(f)
            b = nq.entities.get(f)
            if json.dumps(a, sort_keys=True, default=str) != json.dumps(b, sort_keys=True, default=str):
                return _GATE_REASON[f]
        if row.entity_key != nq.key:
            return "entity_mismatch"
        if not row.answer:
            return "empty_answer"
        return None

    def _usable(self, ctx: RouteContext, for_store: bool) -> Tuple[Optional[LanePolicy], str]:
        pol = lane_policy(ctx.lane)
        if pol is None or not pol.cacheable:
            return None, "lane_not_cacheable"
        if not _SCOPE_RE.match(ctx.scope or ""):
            return None, "bad_scope"
        if ctx.scope == "shared" and not pol.shared:
            return None, "lane_not_shareable"
        if ctx.scope != "shared" and not pol.per_user:
            return None, "lane_not_per_user"
        if not ctx.prompt_version or not ctx.model_family:
            return None, "missing_version"
        return pol, ""

    # -- candidates --
    def _candidates(self, session, ctx: RouteContext, vec: List[float], now: datetime) -> List[Tuple[float, Any]]:
        from app.models.copilot_answer_cache import CopilotAnswerCache as Row, PortableVector

        q = (session.query(Row)
             .filter(Row.lane == ctx.lane, Row.scope == ctx.scope, Row.embed_model == self.embed_key,
                     Row.expires_at > self._db_dt(session, now)))
        if session.get_bind().dialect.name == "postgresql":
            from pgvector.sqlalchemy import Vector
            from sqlalchemy import Float, cast, literal
            qvec = cast(literal(vec, type_=PortableVector(len(vec))), Vector(len(vec)))
            dist = Row.embedding.op("<=>", return_type=Float)(qvec)
            rows = q.add_columns(dist.label("dist")).order_by(dist).limit(TOP_K).all()
            return [(1.0 - float(d), r) for r, d in rows]
        rows = q.order_by(Row.id.desc()).limit(SQLITE_SCAN_LIMIT).all()
        scored = sorted(((cosine(vec, r.embedding or []), r) for r in rows), key=lambda x: -x[0])
        return scored[:TOP_K]

    # -- public API --
    def explain(self, query: str, ctx: RouteContext) -> LookupDecision:
        """Lookup with the full decision (outcome, reason, candidates). lookup() wraps it."""
        if not self.enabled():
            return LookupDecision("skip", "disabled")
        pol, why = self._usable(ctx, for_store=False)
        if pol is None:
            return LookupDecision("skip", why)
        session = None
        try:
            nq = normalize_query(query, ctx)
            try:
                vec = self.embedder(nq.text)
            except Exception as exc:  # noqa: BLE001  (EmbeddingUnavailable, budget, network)
                logger.info("answer cache: embed failed, miss: %s", exc)
                self.metrics.record("miss", ctx.lane, ctx.scope_kind, "embed_unavailable")
                return LookupDecision("miss", "embed_unavailable")
            now = self._now()
            session = self._sessions()()
            cands = self._candidates(session, ctx, vec, now)
            verdicts: List[Tuple[float, str]] = []
            first_reject: Optional[Tuple[str, float]] = None
            threshold = pol.threshold if self.threshold is None else self.threshold
            for sim, row in cands:
                if sim < threshold:
                    verdicts.append((sim, "below_threshold"))
                    break                                   # sorted: nothing better follows
                reason = self.gate(row, ctx, nq, now)
                verdicts.append((sim, reason or "ok"))
                if reason is None:
                    row.hits = (row.hits or 0) + 1
                    row.last_hit_at = self._db_dt(session, now)
                    session.commit()
                    hit = CachedAnswer(
                        answer=row.answer, citations=list(row.citations or []), as_of=row.as_of,
                        cache={"hit": True, "id": row.id, "similarity": round(sim, 4), "lane": row.lane,
                               "scope": row.scope, "stored_at": _utc(row.created_at).isoformat(),
                               "expires_at": _utc(row.expires_at).isoformat(), "hits": row.hits,
                               "prompt_version": row.prompt_version, "model": row.model,
                               "normalized_query": row.normalized_query})
                    self._event(session, "hit", ctx, "", sim, row.tokens_cost or 0, row.id)
                    return LookupDecision("hit", "equivalent", hit, sim, verdicts)
                if first_reject is None:
                    first_reject = (reason, sim)
            if first_reject is not None:
                self._event(session, "reject", ctx, first_reject[0], first_reject[1])
                return LookupDecision("reject", first_reject[0], None, first_reject[1], verdicts)
            top = cands[0][0] if cands else None
            self._event(session, "miss", ctx, "below_threshold" if cands else "no_candidates", top)
            return LookupDecision("miss", "below_threshold" if cands else "no_candidates", None, top, verdicts)
        except Exception as exc:  # noqa: BLE001
            logger.warning("answer cache lookup failed (miss): %s", exc)
            if session is not None:
                session.rollback()
            self.metrics.record("miss", ctx.lane, ctx.scope_kind, "error")
            return LookupDecision("miss", "error")
        finally:
            if session is not None:
                session.close()

    def lookup(self, query: str, ctx: RouteContext) -> Optional[CachedAnswer]:
        return self.explain(query, ctx).answer

    def store(self, query: str, ctx: RouteContext, answer: Any) -> bool:
        """Store a verified answer. Returns True when stored (callers may ignore it)."""
        if not self.enabled():
            return False
        if isinstance(answer, Mapping):
            answer = AnswerPayload(**{k: v for k, v in answer.items() if k in AnswerPayload.__dataclass_fields__})
        session = None
        try:
            pol, why = self._usable(ctx, for_store=True)
            if pol is None:
                return self._refuse(ctx, why)
            if not (answer.postcheck_ok and answer.numbers_grounded):
                return self._refuse(ctx, "not_verified")
            if not (answer.text or "").strip():
                return self._refuse(ctx, "empty_answer")
            if ctx.scope == "shared" and (ctx.personal_data or ctx.lane in PER_USER_LANES
                                          or looks_personal(query, answer.text, ctx.lane)):
                return self._refuse(ctx, "personal_data_shared")
            ttl = pol.ttl_seconds if ctx.ttl_seconds is None else min(pol.ttl_seconds, int(ctx.ttl_seconds))
            if ttl <= 0:
                return self._refuse(ctx, "ttl_zero")
            nq = normalize_query(query, ctx)
            try:
                vec = self.embedder(nq.text)
            except Exception as exc:  # noqa: BLE001
                logger.info("answer cache: embed failed, not stored: %s", exc)
                return self._refuse(ctx, "embed_unavailable")
            from app.models.copilot_answer_cache import CopilotAnswerCache as Row

            now = self._now()
            session = self._sessions()()
            qhash = hashlib.sha256(nq.text.encode()).hexdigest()
            (session.query(Row)
             .filter(Row.lane == ctx.lane, Row.scope == ctx.scope, Row.query_hash == qhash,
                     Row.entity_key == nq.key, Row.embed_model == self.embed_key)
             .delete(synchronize_session=False))
            versions = {str(k): str(v) for k, v in (ctx.data_versions or {}).items()}
            tokens = answer.tokens_used
            if tokens is None:
                from app.services import ai_guard
                tokens = ai_guard.estimate_tokens(answer.text)
            row = Row(created_at=self._db_dt(session, now), lane=ctx.lane, scope=ctx.scope,
                      normalized_query=nq.text, query_hash=qhash, entities=nq.entities, entity_key=nq.key,
                      tickers_key=_bar(nq.entities["tickers"]), data_versions=versions,
                      version_keys=_bar(list(versions)), embedding=vec, embed_model=self.embed_key,
                      model=answer.model or None, model_family=ctx.model_family,
                      prompt_version=ctx.prompt_version, answer=answer.text, citations=list(answer.citations or []),
                      as_of=answer.as_of, expires_at=self._db_dt(session, now + timedelta(seconds=ttl)),
                      confidence=answer.confidence, tokens_cost=int(tokens or 0), hits=0)
            session.add(row)
            session.commit()
            self.last_refusal = None
            self._event(session, "store", ctx, "", None, 0, row.id)
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning("answer cache store failed: %s", exc)
            if session is not None:
                session.rollback()
            self.metrics.record("refuse", ctx.lane, ctx.scope_kind, "error")
            return False
        finally:
            if session is not None:
                session.close()

    def _refuse(self, ctx: RouteContext, reason: str) -> bool:
        self.last_refusal = reason
        self.metrics.record("refuse", ctx.lane, ctx.scope_kind, reason)
        return False

    # -- invalidation --
    def _delete(self, build: Callable[[Any, Any], Any], keep: Optional[Callable[[Any], bool]] = None) -> int:
        from app.models.copilot_answer_cache import CopilotAnswerCache as Row

        session = self._sessions()()
        try:
            q = build(session.query(Row), Row)
            if keep is None:
                n = q.delete(synchronize_session=False)
            else:
                ids = [r.id for r in q.all() if not keep(r)]
                n = session.query(Row).filter(Row.id.in_(ids)).delete(synchronize_session=False) if ids else 0
            session.commit()
            return int(n or 0)
        except Exception as exc:  # noqa: BLE001
            session.rollback()
            logger.warning("answer cache invalidation failed: %s", exc)
            return 0
        finally:
            session.close()

    def invalidate_ticker(self, symbol: str) -> int:
        """Explicit purge of every entry that mentions ``symbol``."""
        sym = (symbol or "").upper().strip()
        if not sym:
            return 0
        return self._delete(lambda q, R: q.filter(R.tickers_key.like(f"%|{sym}|%")),
                            keep=lambda r: sym not in (r.entities or {}).get("tickers", []))

    def invalidate_data_version(self, key: str, current: str) -> int:
        """Drop entries built on a version of ``key`` other than ``current`` (new quote
        bucket, filing accession, bars date, KB version)."""
        return self._delete(lambda q, R: q.filter(R.version_keys.like(f"%|{key}|%")),
                            keep=lambda r: str((r.data_versions or {}).get(key)) == str(current))

    def invalidate_prompt_version(self, current: str, lane: Optional[str] = None) -> int:
        """Drop entries written under any prompt version other than ``current``."""
        def build(q, R):
            q = q.filter(R.prompt_version != current)
            return q.filter(R.lane == lane) if lane else q
        return self._delete(build)

    def purge_expired(self) -> int:
        now = self._now()

        def build(q, R):
            return q.filter(R.expires_at <= self._db_dt(q.session, now))
        return self._delete(build)

    def hit_counts(self, limit: int = 20) -> List[Dict[str, Any]]:
        """Most-hit entries (id, lane, scope, normalized_query, hits, last_hit_at)."""
        from app.models.copilot_answer_cache import CopilotAnswerCache as Row

        session = self._sessions()()
        try:
            rows = session.query(Row).order_by(Row.hits.desc(), Row.id).limit(limit).all()
            return [{"id": r.id, "lane": r.lane, "scope": r.scope, "normalized_query": r.normalized_query,
                     "hits": r.hits or 0, "last_hit_at": r.last_hit_at and _utc(r.last_hit_at).isoformat()}
                    for r in rows]
        finally:
            session.close()


_default: Optional[AnswerCache] = None
_default_lock = threading.Lock()


def default_cache() -> AnswerCache:
    global _default
    with _default_lock:
        if _default is None:
            _default = AnswerCache()
        return _default


def lookup(query: str, route_ctx: RouteContext) -> Optional[CachedAnswer]:
    """Engine entry point: a CachedAnswer only when provably equivalent, else None."""
    return default_cache().lookup(query, route_ctx)


def store(query: str, route_ctx: RouteContext, answer: Any) -> None:
    """Engine entry point: store a verified answer (no-op when refused or disabled)."""
    default_cache().store(query, route_ctx, answer)
