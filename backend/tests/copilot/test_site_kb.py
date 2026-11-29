"""Site knowledge base: articles, retrieval, plan-price parity, action allowlist."""
import re
from pathlib import Path

import pytest

from app.services.copilot import actions, site_kb
from app.services.copilot.site_kb import plan_facts

REPO = Path(__file__).resolve().parents[3]
FRONTEND = REPO / "frontend" / "src"

REQUIRED = {"reset-password", "profile-email", "passkeys", "sign-in-troubleshooting", "theme", "watchlist",
            "price-alerts", "portfolio-csv", "paper-trading", "backtesting", "screener", "outlook", "calendars",
            "copilot-limits", "plans-pricing", "billing-manage", "notifications", "data-sources", "contact-support"}


def test_articles_parse_and_cover_required_topics():
    arts = site_kb.load_articles()
    ids = {a.id for a in arts}
    assert REQUIRED <= ids
    for a in arts:
        assert a.title and a.summary and a.steps, a.id
        assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", a.last_reviewed), a.id
        assert "{{" not in a.body, f"unfilled placeholder in {a.id}"
        for link in a.links:
            path = link["path"].split("#")[0]
            assert actions.path_allowed(path), (a.id, path)
            if "#" in link["path"]:
                assert link["path"].split("#")[1] in actions.SETTINGS_SECTIONS


@pytest.mark.skipif(not FRONTEND.exists(), reason="frontend checkout not present")
def test_article_paths_are_real_routes():
    """Every /path an article mentions exists as a Next.js page."""
    routes = {"/" + str(p.parent.relative_to(FRONTEND / "app")).replace("\\", "/") for p in (FRONTEND / "app").rglob("page.tsx")}
    routes = {"/" if r == "/." else r for r in routes}
    for a in site_kb.load_articles():
        for path in re.findall(r"(?<![\w.@])(/[a-z][a-z\-/]*)", a.body):
            assert path.rstrip("/") in routes, (a.id, path)


@pytest.mark.skipif(not (FRONTEND / "lib" / "pricing.ts").exists(), reason="frontend checkout not present")
def test_plan_prices_match_frontend_pricing_ts():
    ts = (FRONTEND / "lib" / "pricing.ts").read_text()
    num = lambda name: float(re.search(rf"export const {name} = ([\d.]+)", ts).group(1))
    assert num("PRO_MONTHLY") == plan_facts.PRO_MONTHLY
    assert num("PRO_YEARLY_TOTAL") == plan_facts.PRO_YEARLY_TOTAL
    assert num("PRO_YEARLY_TRIAL_DAYS") == plan_facts.PRO_YEARLY_TRIAL_DAYS
    for tier, limits in plan_facts.PLAN_LIMITS.items():
        block = re.search(rf"\b{tier}: \{{([^}}]*)\}}", ts).group(1)
        parsed = {k: int(v.replace("_", "")) for k, v in re.findall(r"(\w+): ([\d_]+)", block)}
        assert parsed == limits, tier
    # literal (non-templated) lines must match word for word
    for name in ("FREE_INCLUDED", "PRO_HIGHLIGHTS"):
        block = re.search(rf"{name} = \[(.*?)\]", ts, re.S).group(1)
        assert set(re.findall(r"'([^']*)'", block)) <= set(getattr(plan_facts, name)), name


def test_plan_copy_has_no_retired_claims():
    from app.services.copilot.site_kb import plan_facts as pf
    text = " ".join(pf.FREE_INCLUDED + pf.PRO_HIGHLIGHTS + [a.body for a in site_kb.load_articles()]).lower()
    for banned in ("unlimited", "priority support", "global monitor", "first 10 chapters", "3 copilot messages"):
        assert banned not in text, banned


@pytest.mark.skipif(not (FRONTEND / "lib" / "copilot-actions.ts").exists(), reason="frontend checkout not present")
def test_nav_allowlist_matches_frontend():
    ts = (FRONTEND / "lib" / "copilot-actions.ts").read_text()
    block = re.search(r"NAV_PATHS[^=]*= new Set\(\[(.*?)\]\)", ts, re.S).group(1)
    assert set(re.findall(r"'([^']*)'", block)) == set(actions.NAV_PATHS)
    sections = re.search(r"SETTINGS_SECTIONS[^=]*= \[(.*?)\]", ts, re.S).group(1)
    assert set(re.findall(r"'([^']*)'", sections)) == set(actions.SETTINGS_SECTIONS)


def test_pricing_article_uses_plan_facts():
    a = site_kb.get_article("plans-pricing")
    assert f"${plan_facts.PRO_MONTHLY:.2f}" in a.body and f"${plan_facts.PRO_YEARLY_TOTAL}" in a.body
    from app.services import ai_guard
    lim = site_kb.get_article("copilot-limits").body
    assert f"{ai_guard.tier_limits('free')['req_per_day']} questions per day" in lim


PARAPHRASES = [
    ("reset pw", "reset-password"), ("I forgot my password", "reset-password"),
    ("lost my password", "reset-password"),
    ("how much is pro", "plans-pricing"), ("what does the subscription cost per year", "plans-pricing"),
    ("cancel my subscription", "billing-manage"), ("update my credit card", "billing-manage"),
    ("where do I download an invoice", "billing-manage"),
    ("turn the lights off", "theme"), ("switch to night mode", "theme"),
    ("set up face id login", "passkeys"), ("can't sign in", "sign-in-troubleshooting"),
    ("add NVDA to my watch list", "watchlist"), ("notify me when TSLA drops below 200", "price-alerts"),
    ("upload my trades from excel", "portfolio-csv"), ("practice trading with virtual money", "paper-trading"),
    ("test a strategy on historical data", "backtesting"), ("filter stocks by P/E", "screener"),
    ("when are the ex-dividend dates", "calendars"), ("how many questions can I ask per day", "copilot-limits"),
    ("are quotes delayed", "data-sources"), ("talk to a human", "contact-support"),
    ("change my email address", "profile-email"), ("hedge planner and scenarios", "outlook"),
    ("mark notifications as read", "notifications"),
]


@pytest.mark.parametrize("query,article", PARAPHRASES)
def test_retrieval_paraphrases(query, article):
    hits = site_kb.search(query, 3)
    assert hits and hits[0].article.id == article, (query, [(h.article.id, round(h.score, 1)) for h in hits])


def test_no_confident_match_for_unrelated_text():
    for q in ("write me a poem about my cat", "tell me a joke", "who won the football game"):
        assert site_kb.best(q) is None, q


def test_fact_registration_grounds_article_numbers():
    from app.services.copilot.postcheck import run_postcheck
    from app.services.copilot.registry import FactRegistry
    reg = FactRegistry()
    reg.add(site_kb.get_article("plans-pricing").fact())
    pc = run_postcheck(f"Pro is ${plan_facts.PRO_MONTHLY:.2f} per month [kb:plans-pricing].", reg)
    assert pc.unverified_numbers == [] and pc.cited_ids == ["kb:plans-pricing"]
    pc = run_postcheck("Pro is $12.49 per month [kb:plans-pricing].", reg)
    assert pc.unverified_numbers == ["$12.49"]


def test_action_allowlist():
    assert actions.validate({"type": "set_theme", "theme": "dark"})["theme"] == "dark"
    assert actions.validate({"type": "set_theme", "theme": "purple"}) is None
    assert actions.validate({"type": "navigate", "path": "/watchlist"})["label"] == "Open Watchlist"
    assert actions.validate({"type": "navigate", "path": "/stocks/AAPL"}) is not None
    for bad in ("/admin", "https://evil.example", "//evil.example", "/settings/../admin", "javascript:alert(1)"):
        assert actions.validate({"type": "navigate", "path": bad}) is None, bad
    assert actions.validate({"type": "open_settings", "section": "billing"})["path"] == "/settings#billing"
    assert actions.validate({"type": "open_settings", "section": "danger"}) is None
    for kind in ("cancel_subscription", "delete_account", "place_order", "send_message"):
        assert actions.validate({"type": kind}) is None
