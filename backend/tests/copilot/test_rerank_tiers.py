"""Rerank runs only for the tiers in COPILOT_RERANK_TIERS (default: pro, admin)."""
from app.services import ai_guard
from app.services.copilot import retrieval as r


def _mode(monkeypatch, tier, mode="haiku", tiers=None):
    monkeypatch.setenv("COPILOT_RERANK", mode)
    if tiers is None:
        monkeypatch.delenv("COPILOT_RERANK_TIERS", raising=False)
    else:
        monkeypatch.setenv("COPILOT_RERANK_TIERS", tiers)
    if tier is None:
        return r.effective_rerank_mode()
    with ai_guard.use_context(ai_guard.GuardContext(feature="copilot", user_id=1, tier=tier)):
        return r.effective_rerank_mode()


def test_paid_tiers_get_rerank_free_does_not(monkeypatch):
    assert _mode(monkeypatch, "pro") == "haiku"
    assert _mode(monkeypatch, "admin") == "haiku"
    assert _mode(monkeypatch, "free") == "off"


def test_no_user_context_is_off(monkeypatch):
    assert _mode(monkeypatch, None) == "off"


def test_tiers_configurable_and_off_wins(monkeypatch):
    assert _mode(monkeypatch, "free", tiers="free,pro,admin") == "haiku"
    assert _mode(monkeypatch, "pro", tiers="admin") == "off"
    assert _mode(monkeypatch, "pro", mode="off") == "off"
    assert _mode(monkeypatch, "pro", mode="bogus") == "off"


def test_eval_context_reranks(monkeypatch):
    # offline eval runs carry is_eval and must measure the reranker
    monkeypatch.setenv("COPILOT_RERANK", "cohere")
    with ai_guard.use_context(ai_guard.GuardContext(feature="eval", tier="free", is_eval=True)):
        assert r.effective_rerank_mode() == "cohere"
