"""The pricing page states limits; these tests fail if they drift from what the
backend enforces (frontend/src/lib/pricing.ts PLAN_LIMITS)."""
import re
from pathlib import Path

PRICING = Path(__file__).resolve().parents[2] / "frontend" / "src" / "lib" / "pricing.ts"


def _num(block: str, key: str) -> int:
    m = re.search(rf"{key}:\s*([\d_]+)", block)
    assert m, f"{key} missing in pricing.ts"
    return int(m.group(1).replace("_", ""))


def _block(name: str) -> str:
    src = PRICING.read_text()
    m = re.search(rf"\b{name}:\s*\{{([^}}]*)\}}", src)
    assert m, f"PLAN_LIMITS.{name} missing"
    return m.group(1)


def test_ai_limits_match_ai_guard(monkeypatch):
    from app.services import ai_guard
    for k in [k for k in list(__import__("os").environ) if k.startswith(("LLM_", "AI_"))]:
        monkeypatch.delenv(k, raising=False)
    for tier in ("free", "pro"):
        lim, b = ai_guard.tier_limits(tier), _block(tier)
        assert _num(b, "aiRequestsPerDay") == lim["req_per_day"], tier
        assert _num(b, "aiRequestsPerMinute") == lim["req_per_min"], tier
        assert _num(b, "aiImagesPerDay") == lim["images_per_day"], tier
        assert _num(b, "voiceCharsPerDay") == lim["tts_chars_per_day"], tier


def test_shared_limits_match_enforced_constants():
    from app.api.alerts import MAX_ALERTS_PER_USER
    from app.api.portfolios import MAX_PORTFOLIOS_PER_USER
    from app.services.backtesting.limits import MAX_MC_SIMS
    from app.services.marketwatch import MAX_ITEMS_PER_LIST, MAX_LISTS_PER_USER
    b = _block("shared")
    assert _num(b, "watchlists") == MAX_LISTS_PER_USER
    assert _num(b, "symbolsPerWatchlist") == MAX_ITEMS_PER_LIST
    assert _num(b, "priceAlerts") == MAX_ALERTS_PER_USER
    assert _num(b, "portfolios") == MAX_PORTFOLIOS_PER_USER
    assert _num(b, "monteCarloRuns") == MAX_MC_SIMS


def test_no_unenforced_claims_in_plan_copy():
    src = PRICING.read_text().lower()
    for banned in ("unlimited", "priority support", "global monitor", "first 10 chapters", "3 copilot messages"):
        assert banned not in src, banned
