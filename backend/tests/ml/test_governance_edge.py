"""The edge key (Cloudflare KV) follows the production pointer, and a failed
write is detected, audited and repairable. A fake KV client only: no network."""
from __future__ import annotations

import pytest

from governance_fakes import FakeKV
from governance_fixtures import MODEL, Session, cfg, db, engine, events, failing_inputs, pointer, register  # noqa: F401
from ml.governance import edge, registry

NO_WAIT = {"retry_delays": (0, 0), "sleep": lambda s: None}
KEY = edge.kv_key(MODEL)


def _promote(db, cfg, kv, version, **kw):
    return edge.governed_promote(db, version_id=version, actor="test-reviewer", trigger="cli", gate_config=cfg,
                                 kv=kv, **NO_WAIT, **kw)


def test_key_name_is_the_one_the_worker_reads():
    assert edge.kv_key("lstm_h7") == "model:lstm_h7:production"


def test_promotion_and_rollback_write_the_key_and_record_the_outcome(db, cfg, Session):
    kv = FakeKV()
    register(db, cfg, "v1")
    register(db, cfg, "v2")
    rec, out = _promote(db, cfg, kv, "v1")
    assert out["status"] == "ok" and out["attempts"] == 1
    assert kv.store[KEY]["version"] == "v1" and kv.store[KEY]["artifact_sha256"] == rec.artifact_sha256
    assert kv.store[KEY]["avg_da"] == 0.56 and kv.store[KEY]["avg_ic"] == 0.06     # the worker's legacy fields
    _promote(db, cfg, kv, "v2")
    assert kv.store[KEY]["version"] == "v2"
    rec, out = edge.governed_rollback(db, model_name=MODEL, actor="test-reviewer", trigger="cli",
                                      reason="test rollback", kv=kv, **NO_WAIT)
    assert rec.version_id == "v1" and out["status"] == "ok"
    assert kv.store[KEY]["version"] == "v1" == pointer(Session)[0]
    assert kv.store[KEY]["pointer_revision"] == pointer(Session)[1]
    assert events(db)[-6:] == ["promotion", "edge_sync", "promotion", "edge_sync", "rollback", "edge_sync"]
    assert edge.edge_status(db, MODEL)["state"] == edge.IN_SYNC
    assert registry.verify_chain(db) == (True, None)


def test_refused_promotion_writes_nothing_to_the_edge(db, cfg):
    kv = FakeKV()
    register(db, cfg, "v-bad", inputs=failing_inputs())
    with pytest.raises(registry.PromotionBlocked):
        _promote(db, cfg, kv, "v-bad")
    assert kv.puts == [] and kv.store == {}


def test_transient_kv_failure_is_retried(db, cfg):
    kv = FakeKV(fail_puts=2)
    register(db, cfg, "v1")
    _, out = _promote(db, cfg, kv, "v1")
    assert out["status"] == "ok" and out["attempts"] == 3 and kv.store[KEY]["version"] == "v1"


def test_kv_failure_after_the_pointer_moved_is_audited_detected_and_repaired(db, cfg, Session, caplog):
    kv = FakeKV()
    register(db, cfg, "v1")
    register(db, cfg, "v2")
    _promote(db, cfg, kv, "v1")
    kv.fail_puts = 99                                         # the edge store goes away
    rec, out = _promote(db, cfg, kv, "v2")

    # the pointer moved (the promotion is valid and committed) ...
    assert pointer(Session)[0] == "v2" and rec.version_id == "v2"
    # ... the key did not, and that is not silent: returned, logged, audited, visible in status
    assert out["status"] == "failed" and out["attempts"] == 3 and "ConnectionError" in out["error"]
    assert kv.store[KEY]["version"] == "v1"
    assert any("edge sync failed" in r.getMessage() for r in caplog.records)
    last = registry.audit_entries(db, model_name=MODEL)[0]
    assert last["event_type"] == "edge_sync" and last["outcome"]["status"] == "failed"
    assert last["outcome"]["version"] == "v2"
    st = edge.edge_status(db, MODEL)
    assert st["state"] == edge.PENDING and st["pointer_version"] == "v2" and st["last_sync"]["status"] == "failed"

    # reconcile reports the drift without changing anything
    kv.fail_puts = 0
    rows = edge.reconcile(db, kv, actor="test-reviewer", trigger="cli")
    assert len(rows) == 1 and rows[0]["in_sync"] is False and rows[0]["repaired"] is False
    assert any("version" in d for d in rows[0]["differences"]) and kv.store[KEY]["version"] == "v1"
    assert edge.edge_status(db, MODEL)["state"] == edge.PENDING

    # ... and repairs it from the pointer; the pointer itself is untouched
    before = pointer(Session)
    rows = edge.reconcile(db, kv, repair=True, actor="test-reviewer", trigger="cli", **NO_WAIT)
    assert rows[0]["repaired"] is True and kv.store[KEY]["version"] == "v2"
    assert pointer(Session) == before
    assert registry.audit_entries(db, model_name=MODEL)[0]["event_type"] == "edge_reconcile"
    assert edge.edge_status(db, MODEL)["state"] == edge.IN_SYNC
    assert edge.reconcile(db, kv, actor="test-reviewer", trigger="cli")[0]["in_sync"] is True


def test_no_kv_client_is_recorded_as_not_configured_not_as_success(db, cfg):
    register(db, cfg, "v1")
    _, out = _promote(db, cfg, None, "v1")
    assert out["status"] == "not_configured" and out["attempts"] == 0
    assert edge.edge_status(db, MODEL)["state"] == edge.PENDING
    with pytest.raises(registry.GovernanceError):
        edge.reconcile(db, None, actor="test-reviewer", trigger="cli")


def test_reconcile_finds_a_key_changed_behind_the_registry(db, cfg):
    kv = FakeKV()
    register(db, cfg, "v1")
    _promote(db, cfg, kv, "v1")
    kv.store[KEY] = {"version": "v-someone-typed-this", "avg_da": 0.9}
    row = edge.reconcile(db, kv, [MODEL], actor="test-reviewer", trigger="cli")[0]
    assert row["in_sync"] is False and row["edge"]["version"] == "v-someone-typed-this"
    # a key for a model with no pointer is drift too, repaired to an explicit tombstone
    kv.store[edge.kv_key("lstm_h1")] = {"version": "v-old"}
    row = edge.reconcile(db, kv, ["lstm_h1"], repair=True, actor="test-reviewer", trigger="cli", **NO_WAIT)[0]
    assert row["repaired"] is True
    assert kv.store[edge.kv_key("lstm_h1")] == {"version": None, "status": "no_governed_model",
                                                "model_name": "lstm_h1"}
    # an unreadable key is reported as drift, never as "in sync"
    kv.fail_gets = 1
    assert edge.reconcile(db, kv, [MODEL], actor="test-reviewer", trigger="cli")[0]["in_sync"] is False


def test_cloudflare_client_is_built_only_from_complete_configuration():
    assert edge.CloudflareKV.from_env({}) is None
    assert edge.CloudflareKV.from_env({"CF_ACCOUNT_ID": "a", "CF_KV_NAMESPACE_ID": "n"}) is None
    c = edge.CloudflareKV.from_env({"CF_ACCOUNT_ID": "acct", "CF_KV_NAMESPACE_ID": "ns", "CF_API_TOKEN": "t"})
    assert c._base.endswith("/accounts/acct/storage/kv/namespaces/ns/values/")
