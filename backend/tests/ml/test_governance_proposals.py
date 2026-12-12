"""Change proposals: immutable record, forward-only state machine, human-only
decisions, and no way around the gates or the config lock. SQLite, no network.
Approver identities are fakes ("test-owner@example.invalid")."""
from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError

from app.models.ml_governance import GovernanceImmutableError, MLChangeProposal, MLChangeProposalEvent
from governance_fakes import FakeKV, approved_config
from governance_fixtures import (  # noqa: F401
    BOT, MODEL, OWNER, Session, cfg, db, engine, events, failing_inputs, pointer, register,
)
from ml.governance import edge, proposals, registry
from ml.governance import proposals as P

NO_WAIT = {"retry_delays": (0, 0), "sleep": lambda s: None}


def _open(db, kind="retrain", actor=BOT, **kw):
    args = dict(kind=kind, model_name=MODEL, summary="test proposal", reason="test reason", actor=actor,
                trigger="test")
    args.update(kw)
    return proposals.open_proposal(db, **args).proposal_id


def _justify(db, pid, actor=BOT):
    proposals.attach_evidence(db, pid, actor=actor, trigger="test", kind="justification", reference="test://note")


# ── state machine ────────────────────────────────────────────────────────────

def test_happy_path_and_every_move_is_audited(db):
    pid = _open(db)
    assert proposals.status(db, pid) == P.OPENED
    _justify(db, pid)
    assert proposals.status(db, pid) == P.EVIDENCE
    proposals.approve(db, pid, actor=OWNER, reason="reviewed")
    out = proposals.execute(db, pid, actor=OWNER, reason="retrained", reference="test://run/1")
    assert out["status"] == P.EXECUTED and out["edge"] is None
    d = proposals.describe(db, pid)
    assert [e["event"] for e in d["events"]] == ["opened", "evidence_attached", "approved", "executed"]
    assert [e["to_status"] for e in d["events"]] == [P.OPENED, P.EVIDENCE, P.APPROVED, P.EXECUTED]
    assert d["approval"]["approved_by"] == OWNER.id and d["approval"]["reason"] == "reviewed"
    assert d["approval"]["approved_at"] and d["allowed_next"] == []
    assert events(db) == ["proposal_opened", "proposal_evidence", "proposal_approved", "proposal_executed"]
    assert [e["audit_seq"] for e in d["events"]] == [1, 2, 3, 4]
    assert registry.verify_chain(db) == (True, None)


@pytest.mark.parametrize("path, move", [
    ([], "approve"),                         # no evidence yet
    ([], "execute"),
    (["evidence"], "execute"),               # not approved
    (["evidence", "reject"], "approve"),     # final states do not move
    (["evidence", "reject"], "execute"),
    (["evidence", "reject"], "evidence"),
    (["evidence", "approve"], "approve"),
    (["evidence", "approve"], "reject"),
    (["evidence", "approve"], "evidence"),
    (["evidence", "approve", "execute"], "execute"),
    (["evidence", "approve", "execute"], "withdraw"),
    (["withdraw"], "evidence"),
    (["withdraw"], "approve"),
])
def test_illegal_moves_raise_and_change_nothing(db, path, move):
    pid = _open(db)
    do = {
        "evidence": lambda: _justify(db, pid),
        "approve": lambda: proposals.approve(db, pid, actor=OWNER, reason="r"),
        "reject": lambda: proposals.reject(db, pid, actor=OWNER, reason="r"),
        "withdraw": lambda: proposals.withdraw(db, pid, actor=OWNER, reason="r"),
        "execute": lambda: proposals.execute(db, pid, actor=OWNER, reason="r", reference="test://x"),
    }
    for step in path:
        do[step]()
    before = proposals.describe(db, pid)
    with pytest.raises((P.IllegalTransition, P.ApprovalBlocked)):
        do[move]()
    assert proposals.describe(db, pid) == before


def test_approval_needs_the_required_evidence(db, cfg):
    register(db, cfg, "v1")
    pid = _open(db, "promote", target_version_id="v1")
    _justify(db, pid)                                        # evidence, but not the gate report
    with pytest.raises(P.ApprovalBlocked, match="gate_report"):
        proposals.approve(db, pid, actor=OWNER, reason="r")
    with pytest.raises(P.InvalidProposal):                   # the reference must be the target version
        proposals.attach_evidence(db, pid, actor=BOT, trigger="t", kind="gate_report", reference="v-other")
    proposals.attach_evidence(db, pid, actor=BOT, trigger="t", kind="gate_report", reference="v1")
    ev = proposals.describe(db, pid)["events"][-1]["details"]
    assert ev["gate"]["verdict"] == "PASS"                   # read from the registry, not from the caller
    proposals.approve(db, pid, actor=OWNER, reason="r")


def test_invalid_proposals_are_refused(db, cfg):
    for kw in ({"kind": "delete_everything"}, {"kind": "promote"}, {"kind": "promote", "target_version_id": "nope"},
               {"kind": "retrain", "target_version_id": "v1"}, {"kind": "threshold_change"},
               {"kind": "retrain", "reason": " "}, {"kind": "retrain", "summary": ""}):
        with pytest.raises(P.InvalidProposal):
            _open(db, **kw)
    assert db.query(MLChangeProposal).count() == 0
    with pytest.raises(P.ProposalNotFound):
        proposals.describe(db, "prop-missing")


def test_opener_can_require_more_evidence_but_not_less(db):
    pid = _open(db, required_evidence=["backtest"])
    assert proposals.describe(db, pid)["required_evidence"] == ["justification", "backtest"]
    _justify(db, pid)
    with pytest.raises(P.ApprovalBlocked, match="backtest"):
        proposals.approve(db, pid, actor=OWNER, reason="r")


# ── immutability ─────────────────────────────────────────────────────────────

def test_proposal_and_events_are_append_only(db, engine):
    pid = _open(db)
    prop = db.get(MLChangeProposal, pid)
    prop.reason = "rewritten"
    with pytest.raises(GovernanceImmutableError):
        db.commit()
    db.rollback()
    for sql in ("UPDATE ml_change_proposals SET reason = 'x'", "DELETE FROM ml_change_proposals",
                "UPDATE ml_change_proposal_events SET to_status = 'approved'",
                "DELETE FROM ml_change_proposal_events"):
        with pytest.raises(DBAPIError):
            with engine.begin() as conn:
                conn.execute(text(sql))
    assert proposals.status(db, pid) == P.OPENED


# ── separation of duties ─────────────────────────────────────────────────────

@pytest.mark.parametrize("actor", [
    BOT, proposals.automated("ci-bot"), proposals.automated("someone"),
    # claiming to be human does not help an automation identity
    proposals.human("monitoring-job"), proposals.human("auto-promote"), proposals.human("github-actions[bot]"),
    proposals.human("agent:claude"), proposals.human("workflow:ml-monitoring"), proposals.human("ci-bot"),
])
def test_an_automated_actor_cannot_approve_reject_or_execute(db, cfg, Session, actor):
    register(db, cfg, "v1")
    pid = _open(db, "promote", actor=actor, target_version_id="v1")      # opening is allowed
    proposals.attach_evidence(db, pid, actor=actor, trigger="t", kind="gate_report", reference="v1")  # so is evidence
    for act in (proposals.approve, proposals.reject):
        with pytest.raises(P.HumanRequired):
            act(db, pid, actor=actor, reason="self-approval")
    assert proposals.status(db, pid) == P.EVIDENCE
    proposals.approve(db, pid, actor=OWNER, reason="reviewed")
    with pytest.raises(P.HumanRequired):
        proposals.execute(db, pid, actor=actor, reason="go", gate_config=cfg, kv=FakeKV())
    assert proposals.status(db, pid) == P.APPROVED and pointer(Session) is None
    with pytest.raises(P.HumanRequired):                                 # nor withdraw what a human approved
        proposals.withdraw(db, pid, actor=actor, reason="undo")


def test_the_database_refuses_an_automated_decision_row(db, engine):
    pid = _open(db)
    for event, to in (("approved", "approved"), ("executed", "executed"), ("rejected", "rejected")):
        with pytest.raises(IntegrityError):
            with engine.begin() as conn:
                conn.execute(text(
                    "INSERT INTO ml_change_proposal_events (proposal_id, seq, event, from_status, to_status, actor, "
                    "actor_kind, reason, details, occurred_at, audit_seq) VALUES (:p, 2, :e, 'opened', :t, "
                    "'monitoring-job', 'automated', 'x', '{}', '2026-01-01', 1)"), {"p": pid, "e": event, "t": to})
    assert db.query(MLChangeProposalEvent).count() == 1


def test_cli_decisions_are_refused_inside_ci(db, cfg, Session, monkeypatch, capsys):
    from ml.governance import __main__ as cli
    from ml.governance import config as gconfig
    monkeypatch.setattr(cli, "_session", lambda: Session())
    monkeypatch.setattr(gconfig, "load_config", lambda *a, **k: cfg)
    monkeypatch.setattr(edge, "default_kv", lambda: FakeKV())
    for var in ("CI", "GITHUB_ACTIONS"):
        monkeypatch.delenv(var, raising=False)
    pid = _open(db)
    _justify(db, pid)

    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    assert cli.main(["proposal", "approve", pid, "--by", "test-owner@example.invalid", "--reason", "r"]) == 2
    assert "HumanRequired" in capsys.readouterr().err and proposals.status(db, pid) == P.EVIDENCE
    monkeypatch.delenv("GITHUB_ACTIONS")

    assert cli.main(["proposal", "approve", pid, "--by", "ci-bot", "--reason", "r"]) == 2
    assert cli.main(["proposal", "list", "--model", MODEL]) == 0
    assert pid in capsys.readouterr().out
    assert cli.main(["proposal", "approve", pid, "--by", "test-owner@example.invalid", "--reason", "ok"]) == 0
    assert cli.main(["proposal", "execute", pid, "--by", "test-owner@example.invalid", "--reason", "done",
                     "--reference", "test://run/7"]) == 0
    assert cli.main(["proposal", "show", pid]) == 0
    assert '"status": "executed"' in capsys.readouterr().out
    pid2 = _open(db)
    assert cli.main(["proposal", "reject", pid2, "--by", "test-owner@example.invalid", "--reason", "no"]) == 0
    assert proposals.status(db, pid2) == P.REJECTED


# ── nothing bypasses the gates or the config lock ────────────────────────────

def test_approved_promote_of_a_failing_version_is_still_blocked_by_the_gates(db, cfg, Session):
    kv = FakeKV()
    register(db, cfg, "v-bad", inputs=failing_inputs())
    pid = _open(db, "promote", actor=OWNER, target_version_id="v-bad")
    proposals.attach_evidence(db, pid, actor=OWNER, trigger="t", kind="gate_report", reference="v-bad")
    proposals.approve(db, pid, actor=OWNER, reason="approved anyway")      # a human insists
    with pytest.raises(P.ExecutionBlocked, match="PromotionBlocked"):
        proposals.execute(db, pid, actor=OWNER, reason="go", gate_config=cfg, kv=kv, **NO_WAIT)
    assert pointer(Session) is None and kv.puts == []
    d = proposals.describe(db, pid)
    assert d["status"] == P.APPROVED and d["events"][-1]["event"] == "execution_refused"
    assert "rejection" in events(db) and "promotion" not in events(db)


def test_approved_promote_is_blocked_while_the_gate_config_is_only_proposed(db, cfg, Session, tmp_path):
    """The repo's real state: promotion_gates.yaml is `proposed`. A proposal approval is not a config approval."""
    from ml.governance import config as gconfig
    register(db, cfg, "v1")
    pid = _open(db, "promote", actor=OWNER, target_version_id="v1")
    proposals.attach_evidence(db, pid, actor=OWNER, trigger="t", kind="gate_report", reference="v1")
    proposals.approve(db, pid, actor=OWNER, reason="ok")
    repo_cfg = gconfig.load_config()                          # the committed config + approvals file
    assert repo_cfg.approved is False
    with pytest.raises(P.ExecutionBlocked):
        proposals.execute(db, pid, actor=OWNER, reason="go", gate_config=repo_cfg, kv=FakeKV(), **NO_WAIT)
    assert pointer(Session) is None and proposals.status(db, pid) == P.APPROVED


def test_promote_and_rollback_proposals_move_pointer_event_and_edge_together(db, cfg, Session):
    kv = FakeKV()
    register(db, cfg, "v1")
    register(db, cfg, "v2")
    for v in ("v1", "v2"):
        pid = _open(db, "promote", target_version_id=v)
        proposals.attach_evidence(db, pid, actor=BOT, trigger="t", kind="gate_report", reference=v)
        proposals.approve(db, pid, actor=OWNER, reason="reviewed")
        out = proposals.execute(db, pid, actor=OWNER, reason="release", gate_config=cfg, kv=kv, **NO_WAIT)
        assert out["result"] == {"production_version": v} and out["edge"]["status"] == "ok"
        assert proposals.status(db, pid) == P.EXECUTED and pointer(Session)[0] == v
    promo = [e for e in registry.audit_entries(db, model_name=MODEL) if e["event_type"] == "promotion"][0]
    assert promo["inputs"]["proposal_id"] == pid and promo["actor"] == OWNER.id

    rb = _open(db, "rollback")
    _justify(db, rb)
    proposals.approve(db, rb, actor=OWNER, reason="live IC collapsed")
    out = proposals.execute(db, rb, actor=OWNER, reason="roll back", kv=kv, **NO_WAIT)
    assert out["result"] == {"production_version": "v1"} and pointer(Session)[0] == "v1"
    assert kv.store[edge.kv_key(MODEL)]["version"] == "v1"
    assert registry.verify_chain(db) == (True, None)


def test_a_failed_pointer_move_leaves_the_proposal_approved(db, cfg, Session):
    """Executed-event and pointer move are one transaction: a rollback with nothing to roll back to."""
    register(db, cfg, "v1")
    registry.promote(db, version_id="v1", actor="test-reviewer", trigger="cli", gate_config=cfg)
    rb = _open(db, "rollback")
    _justify(db, rb)
    proposals.approve(db, rb, actor=OWNER, reason="r")
    with pytest.raises(P.ExecutionBlocked, match="NoPreviousVersion"):
        proposals.execute(db, rb, actor=OWNER, reason="go", kv=FakeKV(), **NO_WAIT)
    assert proposals.status(db, rb) == P.APPROVED and pointer(Session)[0] == "v1"


def test_threshold_change_executes_only_through_the_config_approval_lock(db, tmp_path):
    def loosen(raw):
        raw["gates"][5]["thresholds"]["min_ic_hit_rate"] = 0.5
    _, cfg_path, appr_path = approved_config(tmp_path, mutate=loosen, approve=False)
    from ml.governance import config as gconfig
    proposed_sha = gconfig.content_hash(gconfig.read_raw(cfg_path))
    pid = _open(db, "threshold_change", actor=OWNER, payload={"proposed_config_sha256": proposed_sha})
    proposals.attach_evidence(db, pid, actor=OWNER, trigger="t", kind="config_diff", reference="test://pr/1")
    proposals.approve(db, pid, actor=OWNER, reason="agreed in review")

    # approved proposal, but the config has no approval record: the loader itself refuses
    with pytest.raises(gconfig.UnapprovedThresholdChange):
        gconfig.load_config(cfg_path, appr_path)
    unapproved = gconfig.load_config(cfg_path, appr_path, require_approval=False)
    with pytest.raises(P.ExecutionBlocked, match="approve-config"):
        proposals.execute(db, pid, actor=OWNER, reason="apply", gate_config=unapproved)
    # a different config on disk than the one proposed
    (tmp_path / "other").mkdir()
    other, _, _ = approved_config(tmp_path / "other")
    with pytest.raises(P.ExecutionBlocked, match="content hash"):
        proposals.execute(db, pid, actor=OWNER, reason="apply", gate_config=other)
    assert proposals.status(db, pid) == P.APPROVED

    gconfig.approve(approved_by="test-reviewer", reference="test://pr/1", summary="test", path=cfg_path,
                    approvals_path=appr_path)
    out = proposals.execute(db, pid, actor=OWNER, reason="apply", gate_config=gconfig.load_config(cfg_path, appr_path))
    assert out["result"] == {"config_sha256": proposed_sha} and proposals.status(db, pid) == P.EXECUTED
    done = proposals.describe(db, pid)["events"][-1]["details"]
    assert done["config_approval"]["approved_by"] == "test-reviewer"


def test_a_production_minimum_cannot_be_moved_through_a_proposal(db, tmp_path):
    from ml.governance import config as gconfig

    def lower_ic(raw):
        raw["gates"][4]["thresholds"]["min_information_coefficient"] = 0.01
    _, cfg_path, appr_path = approved_config(tmp_path, mutate=lower_ic, approve=False)
    pid = _open(db, "threshold_change", actor=OWNER,
                payload={"proposed_config_sha256": gconfig.content_hash(gconfig.read_raw(cfg_path))})
    proposals.attach_evidence(db, pid, actor=OWNER, trigger="t", kind="config_diff", reference="test://pr/2")
    proposals.approve(db, pid, actor=OWNER, reason="r")
    with pytest.raises(gconfig.ProductionMinimumViolation):
        gconfig.approve(approved_by="test-reviewer", reference="x", summary="x", path=cfg_path,
                        approvals_path=appr_path)
    assert gconfig.PRODUCTION_MINIMUMS == {("G04_directional_accuracy", "min_directional_accuracy"): 0.54,
                                           ("G05_information_coefficient", "min_information_coefficient"): 0.05}
    assert proposals.status(db, pid) == P.APPROVED


def test_retrain_execution_needs_a_reference_and_launches_nothing(db):
    pid = _open(db, "retrain")
    _justify(db, pid)
    proposals.approve(db, pid, actor=OWNER, reason="r")
    with pytest.raises(P.InvalidProposal, match="reference"):
        proposals.execute(db, pid, actor=OWNER, reason="done")
    assert proposals.status(db, pid) == P.APPROVED


# ── admin API ────────────────────────────────────────────────────────────────

@pytest.fixture
def api(Session, monkeypatch):
    from types import SimpleNamespace
    from app.api import auth, mlops
    from app.db.database import get_db
    user = SimpleNamespace(email="test-owner@example.invalid", username="test-owner", id=1)

    def override():
        s = Session()
        try:
            yield s
        finally:
            s.close()

    app = FastAPI()
    app.include_router(mlops.governance_router, prefix="/api/v1")
    app.dependency_overrides[get_db] = override
    app.dependency_overrides[auth.require_auth] = lambda: user
    app.dependency_overrides[auth.require_admin] = lambda: user
    monkeypatch.setattr(edge, "default_kv", lambda: FakeKV())
    c = TestClient(app)
    c.user = user
    return c


def test_admin_api_lists_shows_and_decides(api, db, cfg):
    register(db, cfg, "v1")
    pid = _open(db, "promote", target_version_id="v1")
    proposals.attach_evidence(db, pid, actor=BOT, trigger="t", kind="gate_report", reference="v1")
    base = "/api/v1/mlops/governance"
    assert [p["proposal_id"] for p in api.get(f"{base}/proposals").json()["proposals"]] == [pid]
    assert api.get(f"{base}/proposals/{pid}").json()["status"] == P.EVIDENCE
    assert api.get(f"{base}/proposals/prop-nope").status_code == 404
    assert api.post(f"{base}/proposals/{pid}/execute", json={"reason": "go"}).status_code == 409   # not approved
    r = api.post(f"{base}/proposals/{pid}/approve", json={"reason": "reviewed"})
    assert r.status_code == 200 and r.json()["approval"]["approved_by"] == "test-owner@example.invalid"
    r = api.post(f"{base}/proposals/{pid}/execute", json={"reason": "release"})
    assert r.status_code == 200 and r.json()["proposal"]["status"] == P.EXECUTED
    s = api.get(f"{base}/summary", params={"model": MODEL}).json()
    assert s["serving"]["version_id"] == "v1" and s["serving"]["governed"] is True
    assert s["edge"]["state"] == "in_sync" or s["edge"]["last_sync"]["status"] == "ok"
    pid2 = _open(db)
    assert api.post(f"{base}/proposals/{pid2}/reject", json={"reason": "no"}).json()["status"] == P.REJECTED
    assert api.post(f"{base}/proposals/{pid2}/approve", json={"reason": "late"}).status_code == 409


def test_admin_api_identity_comes_from_the_session_and_automation_is_403(api, db):
    pid = _open(db)
    _justify(db, pid)
    base = "/api/v1/mlops/governance"
    # a body cannot name the approver
    r = api.post(f"{base}/proposals/{pid}/approve", json={"reason": "r", "actor": "someone-else", "by": "x"})
    assert r.json()["approval"]["approved_by"] == "test-owner@example.invalid"
    # a service account signed in as admin is still not a human approver
    pid2 = _open(db)
    _justify(db, pid2)
    api.user.email, api.user.username = "ci-bot", "ci-bot"
    assert api.post(f"{base}/proposals/{pid2}/approve", json={"reason": "r"}).status_code == 403
    assert proposals.status(db, pid2) == P.EVIDENCE


def test_admin_api_requires_admin(Session):
    from app.api import auth, mlops
    from app.db.database import get_db
    from fastapi import HTTPException

    def deny():
        raise HTTPException(status_code=403, detail="Admin only")

    app = FastAPI()
    app.include_router(mlops.governance_router, prefix="/api/v1")
    app.dependency_overrides[get_db] = lambda: Session()
    app.dependency_overrides[auth.require_auth] = lambda: object()
    app.dependency_overrides[auth.require_admin] = deny
    c = TestClient(app)
    for method, path in (("get", "summary"), ("get", "proposals"), ("get", "monitoring/latest"),
                         ("get", "lineage?model=x"), ("post", "proposals/p/approve"), ("post", "proposals/p/execute"),
                         ("post", "edge/reconcile")):
        r = getattr(c, method)(f"/api/v1/mlops/governance/{path}", **({"json": {"reason": "r"}} if method == "post" else {}))
        assert r.status_code == 403, path
