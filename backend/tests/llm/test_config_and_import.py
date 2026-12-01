from __future__ import annotations

import subprocess
import sys
import textwrap
from pathlib import Path

from app.config import llm_settings
from app.services.llm import bedrock, health

BACKEND = Path(__file__).resolve().parents[2]


def test_defaults_need_no_configuration():
    s = llm_settings()
    assert s.bedrock_enabled is False and s.global_fallback is False and s.region == "us-east-2" and s.max_retries == 1
    assert s.tier_models["fast"][0] == "us.anthropic.claude-haiku-5-5"
    assert s.deadline_s == 45.0 and s.feature_budgets_usd == {} and s.disabled_features == ()


def test_blank_and_invalid_values_fall_back(monkeypatch):
    for k, v in {"LLM_MAX_RETRIES": "abc", "LLM_READ_TIMEOUT_S": "", "LLM_DEADLINE_S": "-4",
                 "LLM_BEDROCK_ENABLED": "maybe", "LLM_BREAKER_FAILURES": "1e99",
                 "LLM_FEATURE_BUDGETS_USD": "a:xx,b:-1,:3,c:2.5,noval", "LLM_FAST_MODELS": " , ,",
                 "LLM_DISABLED_FEATURES": "A, b ,", "LLM_BACKOFF_BASE_S": "nan"}.items():
        monkeypatch.setenv(k, v)
    s = llm_settings()
    assert s.max_retries == 1 and s.read_timeout_s == 30.0 and s.deadline_s == 45.0
    assert s.bedrock_enabled is False and s.breaker_failures == 3
    assert s.feature_budgets_usd == {"c": 2.5}
    assert s.tier_models["fast"] == llm_settings().tier_models["fast"] and s.tier_models["fast"]
    assert s.disabled_features == ("a", "b")
    assert s.backoff_base_s == 0.25


def test_flags_parse_common_spellings(monkeypatch):
    for raw, want in (("0", False), ("off", False), ("FALSE", False), ("1", True), ("yes", True)):
        monkeypatch.setenv("LLM_PROMPT_CACHE", raw)
        assert llm_settings().prompt_cache is want


def test_region_follows_aws_region(monkeypatch):
    monkeypatch.setenv("AWS_REGION", "us-west-2")
    assert llm_settings().region == "us-west-2"
    monkeypatch.setenv("LLM_BEDROCK_REGION", "us-east-1")
    assert llm_settings().region == "us-east-1"


def test_import_does_not_load_aws_sdks_or_build_clients():
    code = textwrap.dedent("""
        import sys
        from app.services import llm
        from app.services.llm import bedrock, anthropic_direct, health, breaker
        llm.plan  # attribute access only
        bad = [m for m in ("boto3", "botocore", "anthropic", "langchain_aws") if m in sys.modules]
        assert not bad, bad
        assert bedrock._clients == {}
        print("OK")
    """)
    out = subprocess.run([sys.executable, "-c", code], cwd=BACKEND, capture_output=True, text=True, timeout=60)
    assert out.returncode == 0 and "OK" in out.stdout, out.stderr[-800:]


def test_client_is_built_once_and_reused(monkeypatch):
    built = []

    class FakeSession:
        def client(self, name, config=None):
            built.append((name, config.read_timeout, config.retries))
            return object()

    import types
    fake_boto3 = types.SimpleNamespace(Session=lambda: FakeSession())
    monkeypatch.setitem(sys.modules, "boto3", fake_boto3)
    bedrock.reset_clients()
    a = bedrock.runtime_client(30.0)
    b = bedrock.runtime_client(30.0)
    c = bedrock.runtime_client(10.0)
    assert a is b and a is not c and len(built) == 2
    assert built[0][0] == "bedrock-runtime" and built[0][1] == 30.0 and built[0][2]["total_max_attempts"] == 1
    bedrock.reset_clients()


def test_health_status_without_credentials(monkeypatch):
    monkeypatch.setenv("LLM_BEDROCK_ENABLED", "1")
    monkeypatch.setattr(bedrock, "credentials_available", lambda: False)
    st, detail, meta = health.status()
    assert st == "not_configured" and "credentials" in detail
    assert "AKIA" not in str(meta)


def test_health_status_down_when_all_breakers_open(monkeypatch):
    from app.services.llm.breaker import breaker
    monkeypatch.setattr(bedrock, "credentials_available", lambda: True)
    monkeypatch.setenv("LLM_BEDROCK_ENABLED", "1")
    monkeypatch.setenv("LLM_BEDROCK_GLOBAL_FALLBACK", "1")
    s = llm_settings()
    for models in s.tier_models.values():
        for m in models:
            breaker.force_open(m, 60)
            breaker.force_open(bedrock.global_variant(m), 60)
    assert health.status()[0] == "down"
    breaker.reset()
    assert health.status()[0] == "ok"


def test_status_page_probe_registered_and_maps_status(monkeypatch):
    import asyncio

    from app.services import system_probes as sp
    from app.services.system_status import NOT_CONFIGURED, ProbeContext
    assert "bedrock_llm" in {p.id for p in sp.default_probes()}
    monkeypatch.setattr(bedrock, "credentials_available", lambda: False)
    probe = next(p for p in sp.default_probes() if p.id == "bedrock_llm")
    res = asyncio.run(sp.probe_llm_provider(ProbeContext(now=lambda: 0.0, meter={})))
    assert res.status == NOT_CONFIGURED and probe.can_cost is False


def test_botocore_client_config_yields_exactly_one_attempt():
    """max_attempts counts retries in botocore; total_max_attempts is the real cap."""
    import botocore.config
    from botocore.args import ClientArgsCreator  # noqa: F401  (documents where this is normalised)
    cfg = bedrock._config(30.0, llm_settings())
    assert cfg.retries["total_max_attempts"] == 1 and "max_attempts" not in cfg.retries
    # botocore normalises a retries dict exactly like its client creator does
    kw = {"retries": dict(cfg.retries)}
    ClientArgsCreator._compute_retry_max_attempts(object.__new__(ClientArgsCreator), kw)
    assert kw["retries"]["total_max_attempts"] == 1
