"""Command line of the research evaluation. Offline; nothing here approves or promotes.

    cd backend
    # evaluate a stored canonical dataset (read from the database that holds the security
    # master, the pinned snapshot and ml_dataset_manifests) and register the candidate in a
    # LOCAL SQLite registry
    python -m ml.research_eval run --snapshot-db <sqlalchemy url> --manifest-hash <sha256> \
        --out <dir> [--config configs/research_eval_v1.yaml] [--registry-db <file.sqlite>] \
        [--model-name pit_research_candidate] [--version-id <id>] [--actor <who>]

    # what a reviewer reads before anything is proposed or approved
    python -m ml.research_eval review --registry-db <file.sqlite> --version-id <id> [--json]

    # open a promote proposal (automated actor) with the gate report attached; a human
    # approves or rejects it later with `python -m ml.governance proposal ...`
    python -m ml.research_eval propose --registry-db <file.sqlite> --version-id <id> \
        --actor research-eval --reason "<why>"

Exit codes: 0 ok (a FAIL verdict is a result, not an error); 1 usage or data error.
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from typing import Optional, Sequence


def _run(a) -> int:
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from ml.research_eval.config import load_research_config
    from ml.research_eval.pipeline import (evaluate_stored_dataset, open_local_registry, register_candidate,
                                           write_evaluation_record)

    engine = create_engine(a.snapshot_db)
    session = sessionmaker(bind=engine)()
    try:
        result = evaluate_stored_dataset(session, a.manifest_hash, config=load_research_config(a.config),
                                         progress=print)
    finally:
        session.close()
        engine.dispose()
    path, sha = write_evaluation_record(result, a.out)
    s = result.summary()
    print(f"11-gate report: {s['verdict']} ({s['gates_passed']} pass, {s['gates_failed']} fail, "
          f"{s['gates_not_evaluated']} not evaluated); record {path}")
    for g in result.report["gates"]:
        print(f"  {g['id']}: {g['status']} - {g['reason']}")
    if a.registry_db:
        db, eng = open_local_registry(a.registry_db)
        try:
            vid = a.version_id or f"{a.model_name}-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S')}"
            rec = register_candidate(db, result, model_name=a.model_name, version_id=vid, artifact_path=path,
                                     artifact_sha256=sha, actor=a.actor)
            print(f"registered candidate {rec.version_id} (gate verdict {rec.gate_verdict}) in {a.registry_db}")
        finally:
            db.close()
            eng.dispose()
    return 0


def _review(a) -> int:
    from ml.research_eval.pipeline import open_local_registry
    from ml.research_eval.review import candidate_summary, render_markdown

    db, eng = open_local_registry(a.registry_db)
    try:
        s = candidate_summary(db, a.version_id)
    finally:
        db.close()
        eng.dispose()
    print(json.dumps(s, indent=2, default=str) if a.json else render_markdown(s))
    return 0


def _propose(a) -> int:
    from ml.research_eval.pipeline import open_local_registry
    from ml.research_eval.review import open_promotion_proposal

    db, eng = open_local_registry(a.registry_db)
    try:
        d = open_promotion_proposal(db, a.version_id, actor_id=a.actor, reason=a.reason)
    finally:
        db.close()
        eng.dispose()
    print(f"proposal {d['proposal_id']} is {d['status']}; a human approves or rejects it "
          "(python -m ml.governance proposal approve|reject ...). Nothing was approved.")
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m ml.research_eval", description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--snapshot-db", required=True)
    r.add_argument("--manifest-hash", required=True)
    r.add_argument("--out", required=True)
    r.add_argument("--config", default=None)
    r.add_argument("--registry-db", default=None, help="LOCAL SQLite file for the candidate version record")
    r.add_argument("--model-name", default="pit_research_candidate")
    r.add_argument("--version-id", default=None)
    r.add_argument("--actor", default="research-eval")
    v = sub.add_parser("review")
    v.add_argument("--registry-db", required=True)
    v.add_argument("--version-id", required=True)
    v.add_argument("--json", action="store_true")
    p = sub.add_parser("propose")
    p.add_argument("--registry-db", required=True)
    p.add_argument("--version-id", required=True)
    p.add_argument("--actor", default="research-eval")
    p.add_argument("--reason", required=True)
    a = ap.parse_args(argv)
    try:
        return {"run": _run, "review": _review, "propose": _propose}[a.cmd](a)
    except (ValueError, KeyError, RuntimeError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
