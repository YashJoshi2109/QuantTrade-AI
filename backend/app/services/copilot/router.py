"""Copilot router: one Route per message.

  Route = (lane, model tier, tool profile, cache policy, reason)

Deterministic first: regex / keyword rules over the message, the resolver's
output (tickers, finance_related) and conversation memory (the previous
lane).  An optional cheap classifier (Haiku, guarded) is consulted only when
no rule matched and the message is not clearly finance (COPILOT_ROUTER_LLM=1).

Lanes (spec 2026-11-29 section 1):

  lane           tier       tools                cache policy
  canned         none       none                 n/a
  site_help      fast       site (site_help)     shared, long TTL
  site_action    none       none (rule)          never
  account        fast       site (account_status) per-user, 60s
  education      fast       core                 shared, long TTL
  market_lookup  fast       core                 shared, TTL = data freshness
  analysis       standard   core/portfolio/full  shared when no personal data
  deep           deep*      full + planner       shared when no personal data
  portfolio      standard   portfolio            per-user, never shared

  * deep only for pro / admin (and eval runs); everyone else gets standard.

Live adjustments (adjust_tier): the deep tier needs a pro/admin user; a
paused global budget or a nearly spent per-user token budget drops one tier;
an open circuit breaker on the tier's primary model drops one tier.  Whatever
the tier, numbers must still be grounded by tools / context (postcheck).

The semantic answer cache is a separate module; ``Route.cache_policy`` is the
only contract it needs from here.
"""
from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from app.services.copilot import actions as ui_actions

logger = logging.getLogger(__name__)

LANES = ("canned", "site_help", "site_action", "account", "education", "market_lookup", "analysis", "deep",
         "portfolio")
TIERS = ("fast", "standard", "deep")
SITE_LANES = frozenset({"site_help", "site_action", "account"})

# lane -> (model tier, tool profile, cache policy).  tool profile None = pick
# with tools.select_tool_profile (analysis).
LANE_TABLE: Dict[str, Tuple[Optional[str], Optional[str], str]] = {
    "canned": (None, None, "none"),
    "site_help": ("fast", "site", "shared_long"),
    "site_action": (None, None, "never"),
    "account": ("fast", "site", "user_60s"),
    "education": ("fast", "core", "shared_long"),
    "market_lookup": ("fast", "core", "shared_data_ttl"),
    "analysis": ("standard", None, "shared_no_personal"),
    "deep": ("deep", "full", "shared_no_personal"),
    "portfolio": ("standard", "portfolio", "user_never_shared"),
}


@dataclass(frozen=True)
class Route:
    lane: str
    model_tier: Optional[str]
    tool_profile: Optional[str]
    cache_policy: str
    reason: str
    action: Optional[Dict[str, Any]] = None          # site_action: the validated UI action
    canned: Optional[str] = None                     # canned: greeting | empty | abuse | off_topic
    adjustments: Tuple[str, ...] = ()

    def event(self, model: Optional[str] = None) -> Dict[str, Any]:
        return {"lane": self.lane, "tier": self.model_tier, "model_label": model_label(model),
                "reason": self.reason, "adjustments": list(self.adjustments)}


@dataclass
class RouteSignals:
    """Live inputs.  None = unknown (scripts / tests): no adjustment."""
    user_tier: Optional[str] = None            # free | pro | admin | eval | system
    is_eval: bool = False
    tokens_remaining: Optional[int] = None     # -1 unlimited
    tokens_limit: Optional[int] = None
    budget_paused: bool = False
    circuit_open: Optional[Callable[[str], bool]] = None   # tier -> primary model's breaker is open


# ── patterns ─────────────────────────────────────────────────────────────────
_I = re.I
GREETING = re.compile(
    r"^\s*(?:hi+|hello+|hey+|yo|hiya|howdy|sup|good (?:morning|afternoon|evening|night)|thanks?(?: you)?(?: so much)?|"
    r"thx|ty|cheers|ok(?:ay)?|cool|great|nice|awesome|bye|goodbye|see ya|gm)"
    r"(?:\s+(?:there|copilot|quanttrade|again|a lot|man|mate|buddy))*\s*[!.,?:)\s]*$", _I)
ABUSE = re.compile(r"\b(?:fuck (?:you|off)|f\*+k you|stfu|shut up|you suck|you'?re (?:useless|stupid|dumb)|"
                   r"stupid bot|dumb bot|idiot bot|kill yourself|kys)\b", _I)

HOWTO = re.compile(
    r"\b(?:how (?:do|can|could|should|would|will) (?:i|we|you|one)|how to|how'?d i|where (?:do|can|is|are|does|did|would)|"
    r"where'?s|can i|could i|may i|is it possible to|is there (?:a|any) (?:way|option|setting|page)|steps to|"
    r"help me|walk me through|show me how|i (?:can'?t|cannot|cant|am unable to|am not able to)|i forgot|forgot|"
    r"not working|doesn'?t work|won'?t (?:load|work|let)|unable to|trouble|problem with|issue with|"
    r"do you (?:have|support|offer)|does (?:quanttrade|the (?:site|app))|what happens (?:if|when) i)\b", _I)

# site features (words that, with a HOWTO cue, mean "how do I use the site")
SITE_FEATURE = re.compile(
    r"\b(?:password|pw|pwd|passcode|sign(?:ing)? ?(?:in|up|out)|log(?:ging)? ?(?:in|out)|login|logout|passkeys?|"
    r"face ?id|touch ?id|2fa|two.factor|account|e-?mail|username|profile|avatar|display name|"
    r"theme|dark ?mode|light ?mode|night mode|appearance|watch ?lists?|alerts?|notifications?|"
    r"portfolios?|holdings?|csv|import|paper trad\w*|backtest\w*|screener|outlook|calendar|dividend calendar|"
    r"earnings calendar|billing|subscri\w+|plans?|pricing|pro plan|premium|trial|cancel|refund|invoice|receipt|"
    r"upgrade|downgrade|payment|card|copilot|limits?|quota|support|contact|bug|feedback|settings|"
    r"data sources?|delay(?:ed)?|real.?time|quanttrade|this (?:site|app|website|page)|the (?:site|app|website)|"
    r"mobile|iphone|android|page|button|tab|menu|feature|coinrealm|community|glossary|methodology)\b", _I)

# site_help without any cue
SITE_DIRECT = [re.compile(p, _I) for p in (
    r"\breset (?:my |the )?(?:pw|pwd|password|passcode)\b",
    r"\b(?:forgot|lost|change|update) (?:my |the )?(?:pw|pwd|password|passcode)\b",
    r"\b(?:change|update|edit) (?:my )?(?:e-?mail|username|profile|display name|avatar)\b",
    r"\bdelete (?:my )?account\b",
    r"\b(?:cancel|end|stop|pause) (?:my )?(?:subscription|plan|pro|membership|trial|billing)\b",
    r"\bupgrade(?: (?:to|my) (?:pro|plan|account))?\b",
    r"\bdowngrade\b",
    r"\b(?:how much|what does) (?:is |does )?(?:pro|premium|quanttrade|the pro plan|a subscription)(?: cost)?\b",
    r"\bhow much (?:is|does|for) (?:pro|premium|quanttrade|the pro plan|a subscription|subscription|it cost|the plan)\b",
    r"\b(?:price|cost|pricing) (?:of|for) (?:pro|premium|quanttrade|the pro plan|a subscription|the subscription|plans?)\b",
    r"\b(?:pro|premium|subscription) (?:price|cost|pricing)\b",
    r"^\s*(?:plans?|pricing|plans and pricing|plans & pricing)\s*[?.!]*$",
    r"\bwhat(?:'s| is) (?:included|in) (?:pro|premium|the free plan|free|the pro plan)\b",
    r"\b(?:free|pro) (?:plan|tier) (?:features|limits?|include\w*)\b",
    r"\b(?:contact|email|reach|talk to) (?:support|customer support|a human|someone|the team)\b",
    r"\b(?:customer )?support (?:email|contact)\b",
    r"\bis (?:the |your )?(?:data|price data|market data|quotes?) (?:real.?time|live|delayed)\b",
    r"\b(?:data|quote) (?:delays?|sources?|providers?)\b",
    r"\bwhere does (?:the|your) data come from\b",
    r"^\s*(?:what can you do|what do you do|what are you|who are you|help|how does this work|"
    r"how do (?:i|you) use (?:this|you|copilot|quanttrade))\s*[?.!]*$",
    r"\b(?:can'?t|cannot|unable to) (?:log|sign) ?in\b",
    r"\b(?:sign|log) ?in (?:issue|problem|error|trouble)s?\b",
    r"\b(?:add|set ?up|register|create|remove|use) (?:a |my )?passkeys?\b",
    r"\b(?:import|upload) (?:a |my )?(?:csv|portfolio|holdings|trades|spreadsheet)\b",
    r"\bpaper trad\w*\b",
    r"\b(?:copilot|ai) (?:limits?|quota|usage limits?)\b",
    r"\bbilling portal\b",
)]

# "what is X" about a site-only concept (not a finance term)
SITE_ONLY = re.compile(r"\b(?:watch ?list|passkeys?|copilot|quanttrade|billing|subscription|pro plan|dark mode|"
                       r"light mode|settings|notifications|coinrealm|outlook page|screener|ideas lab|global monitor)\b", _I)

ACCOUNT = [re.compile(p, _I) for p in (
    r"\b(?:what|which) (?:plan|tier|subscription)(?: (?:am i|i'?m|do i)\b| is (?:mine|my account)\b)",
    r"\bmy (?:current )?(?:plan|tier|subscription|membership|trial|renewal|account status|quota|usage|ai usage|limits?)\b(?! to)",
    r"\bam i (?:on |a )?(?:pro|premium|free|paid|paying|subscribed)\b",
    r"\b(?:when|what day|what date) (?:does|will|is|do) (?:my|the) (?:trial|subscription|plan|renewal|membership|billing)\b",
    r"\bhow many (?:messages|questions|requests|prompts|credits|queries|copilot messages)\b",
    r"\b(?:messages|questions|requests|prompts|credits|queries) (?:do i have )?(?:left|remaining)\b",
    r"\bis my (?:subscription|plan|trial|payment|account) (?:active|valid|working|still)\b",
    r"\b(?:did|has) my (?:payment|renewal|subscription)\b",
)]

PORTFOLIO = re.compile(
    r"\b(?:my (?:portfolio|portfolios|holdings|positions|p&l|pnl|p/l|returns?|investments|gains|losses|allocation|"
    r"stocks|shares|account value)|how (?:am i|is my \w+(?: \w+)?|are my \w+) (?:doing|performing))\b", _I)

EDUCATION = re.compile(
    r"^\s*(?:what(?:'s| is| are| does)|explain|define|definition of|meaning of|eli5|teach me|tell me about|"
    r"how (?:does|do|is) (?:an? |the )?[\w/&\- ]+ (?:work|calculated|computed|measured)|what does [\w/&\- ]+ mean|"
    r"difference between)\b", _I)
FIN_TERMS = re.compile(
    r"\b(?:covered calls?|calls?|puts?|options?|straddle|strangle|iron condor|spreads?|greeks?|delta|gamma|theta|vega|"
    r"p/?e|pe ratio|eps|ebitda|ebit|dcf|wacc|cagr|roe|roa|roic|margin|dividends?|yield|bonds?|etfs?|index funds?|"
    r"mutual funds?|stocks?|shares?|market cap\w*|inflation|interest rates?|volatility|beta|alpha|sharpe|sortino|"
    r"short selling|short squeeze|leverage|liquidity|stop.loss|limit order|market order|bid|ask|spread|"
    r"rsi|macd|moving average|bollinger|candlestick|support level|resistance|bull market|bear market|recession|"
    r"free cash flow|balance sheet|income statement|cash flow|buyback|split|ipo|valuation|book value|"
    r"var|value at risk|drawdown|diversification|rebalanc\w+|hedg\w+|futures|forex|crypto\w*|bitcoin|"
    r"10-?k|10-?q|8-?k|13f|form 4|earnings|revenue|gdp|cpi|fed|treasury|yield curve)\b", _I)

LOOKUP = re.compile(
    r"\b(?:price|prices|quote|trading at|market cap\w*|volume|52.?week|p/?e(?: ratio)?|pe ratio|dividend yield|eps|"
    r"beta|close|closing|open(?:ing)? price|day range|day'?s range|change today|up or down|how much is|"
    r"what'?s \w+ at|ticker|last (?:price|trade)|current price|share price|stock price|high|low)\b", _I)
ANALYSIS = re.compile(
    r"\b(?:why|should|compare|comparison|vs\.?|versus|against|overvalued|undervalued|valuation|value|outlook|forecast|"
    r"predict\w*|risk\w*|analy\w+|thesis|bull\w*|bear\w*|buy|sell|hold|worth|fair value|explain|deep|dcf|growth|"
    r"margins?|guidance|news|catalysts?|moat|competition|better|best|worst|trend|technical|sentiment|earnings)\b", _I)

# live / current-data cues: a "what is" question about today is not education
LIVE = re.compile(r"\b(?:today|todays|today's|now|right now|current(?:ly)?|latest|this (?:week|month|morning)|"
                  r"yesterday|movers?|gainers?|losers?|trending|happening)\b", _I)
FOLLOWUP = re.compile(r"^\s*(?:and|also|ok(?:ay)?|then|what about|how about|what if|and if|but|same|still|"
                      r"it|that|on (?:mobile|my phone|desktop|iphone|android)|and on)\b", _I)

# ── UI actions ───────────────────────────────────────────────────────────────
ACTION_VERB = re.compile(r"\b(?:set|switch|turn|change|make|put|enable|activate|use|go|toggle|apply|flip|give me|"
                         r"i want|i'?d like|please|can you|could you|would you)\b", _I)
DARK = re.compile(r"\b(?:dark|night|black)\s*(?:mode|theme|ui|skin)\b|\bdarkmode\b|\b(?:lights?\s+(?:off|out)|"
                  r"turn (?:off|out) the lights?|kill the lights|dim (?:the )?(?:screen|lights|ui))\b", _I)
LIGHT = re.compile(r"\b(?:light|day|white|bright)\s*(?:mode|theme|ui|skin)\b|\blightmode\b|\b(?:lights?\s+on|"
                   r"turn on the lights?|brighten (?:the )?(?:screen|ui))\b", _I)
UNDO = re.compile(r"^\s*(?:undo(?: that)?|revert(?: that| it)?|(?:switch|change|put|turn) it back|go back|"
                  r"never ?mind|change it back)\s*[.!]*$", _I)

NAV_VERB = (r"(?:please\s+)?(?:(?:can|could|would) you\s+)?(?:open|go to|goto|take me to|navigate to|bring up|"
            r"launch|jump to|head to|show(?: me)?|load|pull up|i want to see|let me see)")
PAGE_ALIASES: Dict[str, str] = {
    "watchlist": "/watchlist", "watch list": "/watchlist", "watchlists": "/watchlist",
    "portfolio": "/portfolio", "portfolios": "/portfolio",
    "alerts": "/alerts", "price alerts": "/alerts", "alert": "/alerts",
    "notifications": "/notifications", "inbox": "/notifications",
    "screener": "/screener", "stock screener": "/screener",
    "backtest": "/backtest", "backtester": "/backtest", "backtesting": "/backtest",
    "outlook": "/outlook", "dividends": "/dividends", "dividend calendar": "/dividends",
    "earnings": "/earnings", "earnings calendar": "/earnings",
    "pricing": "/pricing", "plans": "/pricing", "pricing page": "/pricing",
    "markets": "/markets", "market": "/markets", "market movers": "/markets/movers", "movers": "/markets/movers",
    "compare": "/compare", "comparison": "/compare",
    "help": "/help", "help center": "/help", "faq": "/help",
    "status": "/status", "system status": "/status",
    "methodology": "/methodology", "glossary": "/glossary",
    "settings": "/settings", "account settings": "/settings", "preferences": "/settings",
    "profile": "/settings/profile", "my profile": "/settings/profile",
    "notification settings": "/settings/notifications",
    "community": "/community", "research": "/research", "ideas lab": "/ideas-lab",
    "home": "/", "homepage": "/", "dashboard": "/", "home page": "/",
    "monitor": "/monitor", "global monitor": "/monitor", "game": "/game", "coinrealm": "/game",
    "copilot": "/copilot",
}
SETTINGS_ALIASES: Dict[str, str] = {
    "billing": "billing", "subscription": "billing", "payment": "billing", "payment method": "billing",
    "billing settings": "billing", "subscription settings": "billing", "billing and subscription": "billing",
    "appearance": "appearance", "theme": "appearance", "theme settings": "appearance", "appearance settings": "appearance",
    "security": "security", "passkeys": "security", "passkey": "security", "security settings": "security",
    "passkey settings": "security", "copilot settings": "copilot", "ai settings": "copilot",
    "ai copilot settings": "copilot",
}


def _nav_regex() -> re.Pattern:
    names = sorted(set(PAGE_ALIASES) | set(SETTINGS_ALIASES), key=len, reverse=True)
    alt = "|".join(re.escape(n) for n in names)
    return re.compile(rf"^\s*{NAV_VERB}\s+(?:the\s+|my\s+)?(?P<page>{alt})"
                      rf"(?:\s+(?:page|tab|screen|section|settings|view))?\s*(?:please)?\s*[.!?]*\s*$", _I)


NAVIGATE = _nav_regex()


def detect_action(message: str, last_action: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    """A validated UI action for an imperative message, else None.  Questions
    ("how do I turn on dark mode?") are not actions: they get site_help."""
    msg = (message or "").strip()
    if not msg or HOWTO.search(msg):
        return None
    if last_action and last_action.get("type") == "set_theme" and UNDO.match(msg):
        return ui_actions.set_theme("light" if last_action.get("theme") == "dark" else "dark")
    words = len(msg.split())
    dark, light = DARK.search(msg), LIGHT.search(msg)
    if (dark or light) and not (dark and light) and (ACTION_VERB.search(msg) or words <= 4):
        if not re.match(r"^\s*(?:what|why|is|are|does|do|which)\b", msg, _I):
            return ui_actions.set_theme("dark" if dark else "light")
    m = NAVIGATE.match(msg)
    if m:
        page = m.group("page").lower()
        tail = msg[m.end("page"):].lower()
        if page in SETTINGS_ALIASES and (page not in PAGE_ALIASES or "settings" in tail):
            return ui_actions.open_settings(SETTINGS_ALIASES[page])
        if page in PAGE_ALIASES:
            return ui_actions.navigate(PAGE_ALIASES[page])
    return None


# ── classification ───────────────────────────────────────────────────────────
def _site_help(message: str) -> Optional[str]:
    """Reason string when the message is a question about using the site."""
    msg = message or ""
    for rx in SITE_DIRECT:
        if rx.search(msg):
            return f"site_direct:{rx.pattern[:40]}"
    if HOWTO.search(msg) and SITE_FEATURE.search(msg):
        return "howto+site_feature"
    if EDUCATION.search(msg) and SITE_ONLY.search(msg):
        return "definition_of_site_feature"
    return None


def _account(message: str) -> bool:
    return any(rx.search(message or "") for rx in ACCOUNT)


def classify(message: str, res: Any = None, prev_lane: Optional[str] = None,
             last_action: Optional[Dict[str, Any]] = None, deep: Optional[bool] = None,
             kb_best: Optional[Callable[[str], Any]] = None) -> Tuple[str, str, Optional[Dict[str, Any]], Optional[str]]:
    """(lane, reason, action, canned_kind) from rules only."""
    msg = (message or "").strip()
    tickers = list(getattr(res, "tickers", None) or [])
    # tickers the user typed (not inherited from memory or the pinned UI symbol)
    typed = [t for t in tickers if getattr(t, "source", "") not in ("memory", "explicit")]
    finance = bool(getattr(res, "finance_related", False))
    if not msg:
        return "canned", "empty message", None, "empty"
    if ABUSE.search(msg):
        return "canned", "abusive message", None, "abuse"
    if GREETING.match(msg):
        return "canned", "greeting", None, "greeting"

    action = detect_action(msg, last_action)
    if action is not None:
        return "site_action", f"ui_action:{action['type']}", action, None

    site = _site_help(msg)
    if site and not (typed and not HOWTO.search(msg) and not any(rx.search(msg) for rx in SITE_DIRECT)):
        return "site_help", site, None, None
    if _account(msg):
        return "account", "account question", None, None

    is_deep = deep if deep is not None else _is_deep(msg)
    if is_deep and (tickers or finance):
        return "deep", "multi-part question (planner)", None, None

    if PORTFOLIO.search(msg) and not typed:
        return "portfolio", "personal portfolio question", None, None

    if prev_lane in SITE_LANES and not typed and len(msg.split()) <= 10 and FOLLOWUP.search(msg):
        return ("account" if prev_lane == "account" else "site_help"), f"follow-up to {prev_lane}", None, None

    if tickers:
        words = len(msg.split())
        if len(tickers) <= 2 and LOOKUP.search(msg) and not ANALYSIS.search(msg) and words <= 12:
            return "market_lookup", "simple quote / stat lookup", None, None
        if PORTFOLIO.search(msg):
            return "portfolio", "personal portfolio question", None, None
        return "analysis", "ticker question", None, None

    if EDUCATION.search(msg) and (FIN_TERMS.search(msg) or finance) and not LIVE.search(msg):
        return "education", "concept question", None, None
    if finance or FIN_TERMS.search(msg):
        return "analysis", "market / macro question", None, None

    # Not clearly finance: a confident help-center match still counts as site help.
    if kb_best is not None:
        try:
            hit = kb_best(msg)
        except Exception:  # noqa: BLE001
            hit = None
        if hit is not None:
            return "site_help", f"kb_match:{hit.article.id}", None, None
    return "canned", "off topic", None, "off_topic"


def _is_deep(msg: str) -> bool:
    try:
        from app.services.copilot import planner
        return planner.is_deep(msg)
    except Exception:  # noqa: BLE001
        return False


def _kb_best(msg: str):
    from app.services.copilot import site_kb
    return site_kb.best(msg)


# ── tier adjustments ─────────────────────────────────────────────────────────
def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except ValueError:
        return default


def deep_allowed(user_tier: Optional[str], is_eval: bool) -> bool:
    from app.services.agentic.bedrock_client import _deep_model_allowed
    return _deep_model_allowed(user_tier, is_eval)


def _lower(tier: str) -> str:
    return TIERS[max(0, TIERS.index(tier) - 1)]


def adjust_tier(tier: Optional[str], sig: Optional[RouteSignals]) -> Tuple[Optional[str], List[str]]:
    notes: List[str] = []
    if tier is None or sig is None:
        return tier, notes
    if tier == "deep" and not deep_allowed(sig.user_tier, sig.is_eval):
        tier = "standard"
        notes.append(f"deep model is pro/admin only (tier={sig.user_tier})")
    low = _env_int("COPILOT_ROUTER_LOW_BUDGET_TOKENS", 20_000)
    rem = sig.tokens_remaining
    if sig.budget_paused or (rem is not None and 0 <= rem < low):
        if tier != "fast":
            tier = _lower(tier)
            notes.append("budget low: dropped one tier")
    if sig.circuit_open is not None:
        try:
            open_ = sig.circuit_open(tier)
        except Exception:  # noqa: BLE001
            open_ = False
        if open_ and tier != "fast":
            new = _lower(tier)
            notes.append(f"{tier} primary model circuit open: dropped to {new}")
            tier = new
    return tier, notes


def default_circuit_open(tier: str) -> bool:
    """True when the tier's primary Bedrock model is tripped (bedrock_client breaker)."""
    from app.services.agentic import bedrock_client as bc
    if not bc.copilot_bedrock_allowed():
        return False   # the chat is not using Bedrock: another feature's breaker must not lower its tier
    if tier == "deep":
        raw = os.getenv("COPILOT_MODEL_DEEP", "").strip()
        provider, _, model = raw.partition(":")
        return bool(provider == "bedrock" and model and not bc.bedrock_model_available(model))
    if tier == "standard":
        return bool(bc.COPILOT_MODEL_PRIMARY) and not bc.bedrock_model_available(bc.COPILOT_MODEL_PRIMARY)
    if tier == "fast":
        return not bc.bedrock_model_available(fast_model_id())
    return False


def fast_model_id() -> str:
    from app.services.agentic import bedrock_client as bc
    return os.getenv("COPILOT_MODEL_FAST", "").strip() or bc.BEDROCK_HAIKU_MODEL


# ── optional LLM classifier (ambiguous messages only) ────────────────────────
CLASSIFIER_LANES = ("site_help", "account", "education", "analysis", "canned")
CLASSIFIER_PROMPT = (
    "Classify the user's message for the QuantTrade app (a stock research website with a markets copilot). "
    "Reply with exactly one word:\n"
    "site_help = how to use the website, its features, settings, plans or pricing\n"
    "account = the user's own plan, trial, renewal or usage limits\n"
    "education = a finance or investing concept\n"
    "analysis = markets, stocks, the economy\n"
    "canned = anything else\n\nMessage: ")


def llm_classifier_enabled() -> bool:
    return os.getenv("COPILOT_ROUTER_LLM", "0").lower() in ("1", "true", "yes")


async def llm_classify(message: str) -> Optional[str]:
    """One fast-tier call through app.services.llm; None on any problem."""
    try:
        from app.services import llm
        if llm.bedrock_on():
            r = await llm.acomplete(feature="copilot_router", tier="fast", prompt=CLASSIFIER_PROMPT + message[:500],
                                    max_tokens=5, effort="low", temperature=0.0)
            if not r.ok:
                return None
            word = r.text.strip().lower().split()[0].strip(".:,")
        else:   # Bedrock off: the original guarded Haiku chain, unchanged
            from app.services.agentic.bedrock_client import get_llm_haiku
            out = await get_llm_haiku(max_tokens=5).ainvoke(CLASSIFIER_PROMPT + message[:500])
            word = str(getattr(out, "content", out) or "").strip().lower().split()[0].strip(".:,")
        return word if word in CLASSIFIER_LANES else None
    except Exception as e:  # noqa: BLE001
        logger.debug("router classifier skipped: %s", e)
        return None


# ── decide ───────────────────────────────────────────────────────────────────
def build_route(lane: str, reason: str, message: str = "", *, action=None, canned=None,
                signals: Optional[RouteSignals] = None) -> Route:
    tier, profile, policy = LANE_TABLE[lane]
    if lane == "analysis":
        from app.services.copilot.tools import select_tool_profile
        profile = select_tool_profile(message, False)
    tier, notes = adjust_tier(tier, signals)
    return Route(lane=lane, model_tier=tier, tool_profile=profile, cache_policy=policy, reason=reason,
                 action=action, canned=canned, adjustments=tuple(notes))


def decide(message: str, res: Any = None, *, prev_lane: Optional[str] = None,
           last_action: Optional[Dict[str, Any]] = None, signals: Optional[RouteSignals] = None,
           deep: Optional[bool] = None, use_kb: bool = True) -> Route:
    lane, reason, action, canned = classify(message, res, prev_lane, last_action, deep,
                                            _kb_best if use_kb else None)
    return build_route(lane, reason, message, action=action, canned=canned, signals=signals)


async def decide_async(message: str, res: Any = None, *, prev_lane: Optional[str] = None,
                       last_action: Optional[Dict[str, Any]] = None, signals: Optional[RouteSignals] = None,
                       deep: Optional[bool] = None, classifier: Optional[Callable[[str], Any]] = None) -> Route:
    """decide() plus the optional classifier for messages the rules called off-topic."""
    route = decide(message, res, prev_lane=prev_lane, last_action=last_action, signals=signals, deep=deep)
    if route.lane != "canned" or route.canned != "off_topic":
        return route
    if classifier is None and llm_classifier_enabled():
        classifier = llm_classify
    if classifier is None:
        return route
    lane = await classifier(message)
    if lane in (None, "canned") or lane not in LANE_TABLE:
        return route
    return build_route(lane, f"llm_classifier:{lane}", message, signals=signals)


# ── models per tier ──────────────────────────────────────────────────────────
def fast_candidates() -> list:
    """Haiku first (COPILOT_MODEL_FAST, default BEDROCK_HAIKU_MODEL), then the
    direct-API small models, then the normal answer chain as a last resort."""
    from app.services.agentic import bedrock_client as bc
    out = []
    if bc.copilot_bedrock_allowed():
        mid = fast_model_id()
        if bc.bedrock_model_available(mid):
            out.append(bc.LLMCandidate("bedrock", mid))
    if bc.anthropic_configured():
        out.append(bc.LLMCandidate("anthropic", os.getenv("COPILOT_MODEL_FAST_ANTHROPIC", "") or bc.ANTHROPIC_HAIKU_MODEL))
    if os.getenv("OPENAI_API_KEY"):
        out.append(bc.LLMCandidate("openai", bc.OPENAI_HAIKU_EQUIV))
    for c in bc.copilot_llm_candidates():
        if c not in out:
            out.append(c)
    return out


def tier_candidates(tier: Optional[str], user_tier: Optional[str] = None, is_eval: bool = False) -> list:
    from app.services.agentic import bedrock_client as bc
    if tier == "fast":
        return fast_candidates()
    if tier == "deep":
        return bc.copilot_deep_candidates(tier=user_tier, is_eval=is_eval)
    return bc.copilot_llm_candidates()


_LABELS: Sequence[Tuple[str, str]] = (
    ("opus-5-5", "Claude Opus 5.5"), ("opus-5", "Claude Opus 5"), ("opus", "Claude Opus"),
    ("sonnet-5-5", "Claude Sonnet 5.5"), ("sonnet-5", "Claude Sonnet 5"), ("sonnet-4-6", "Claude Sonnet 4.6"),
    ("sonnet", "Claude Sonnet"), ("haiku-5-5", "Claude Haiku 5.5"), ("haiku-4-5", "Claude Haiku 4.5"),
    ("haiku", "Claude Haiku"),
    ("gpt-4o-mini", "GPT-4o mini"), ("gpt-4o", "GPT-4o"), ("nova", "Amazon Nova"),
)


def model_label(model: Optional[str]) -> Optional[str]:
    if not model:
        return None
    m = model.lower()
    for key, label in _LABELS:
        if key in m:
            return label
    return model
