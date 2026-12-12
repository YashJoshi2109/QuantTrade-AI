"""Build and store a canonical point-in-time dataset over the research database. Offline.

    cd backend
    python -m ml.pit_dataset build [--knowledge-date YYYY-MM-DD] [--start YYYY-MM-DD] [--end YYYY-MM-DD]
        [--every N] [--price-source alpaca:sip:raw] [--config configs/pit_dataset_v1.yaml]
        [--universe-name NAME] [--dry-run] [--json]

What it does, in order:

1. pins a snapshot (``SnapshotStore.create``) of every security that has raw bars from
   ``--price-source``, as known on ``--knowledge-date`` (default: the last stored bar date)
2. builds the dataset over that snapshot on every ``--every``-th session between
   ``--start`` and ``--end`` (``ml.pit_dataset.adapter.build_dataset``; strict: any
   violation stops it)
3. runs the integrity gate and prints the authorization level
4. stores the snapshot and the manifest (``ml_dataset_manifests``) unless ``--dry-run``,
   and prints the manifest hash that ``python -m ml.research_eval run --manifest-hash``
   takes

Connection: ``RESEARCH_DATABASE_URL`` through ``data.research_db`` (its refusals apply:
never the production database). The dataset itself is not written anywhere: it is rebuilt
from the manifest whenever it is needed, and both hashes must match.

Exit codes: 0 ok (a dataset that is not authorized is a result, not an error); 1 a data
or usage error; 2 a refusal of the research database settings.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import date, timedelta
from typing import List, Optional, Sequence


def _sessions(calendar, start: date, end: date, every: int) -> List[date]:
    days = list(calendar.sessions(start, end))
    return days[::max(1, every)]


def build(session, *, knowledge_date: Optional[date], start: Optional[date], end: Optional[date], every: int,
          price_source: str, config_path: Optional[str], universe_name: str, save: bool,
          progress=print) -> dict:
    from sqlalchemy import func

    from app.models.security_master import RawPriceBar
    from data.security_master.market_data import PointInTimeMarketData
    from data.security_master.snapshot import SnapshotStore, UniverseDefinition
    from ml.pit_dataset.adapter import build_dataset
    from ml.pit_dataset.config import load_dataset_config
    from ml.pit_dataset.integrity import evaluate_dataset_integrity
    from ml.pit_dataset.manifest import DatasetManifestStore

    ids = tuple(sid for (sid,) in session.query(RawPriceBar.security_id)
                .filter(RawPriceBar.source == price_source).distinct().order_by(RawPriceBar.security_id))
    if not ids:
        raise ValueError(f"no security has raw bars from {price_source!r}: run the backfill's raw_bars stage first")
    first_bar, last_bar = (session.query(func.min(RawPriceBar.bar_date), func.max(RawPriceBar.bar_date))
                           .filter(RawPriceBar.source == price_source).one())
    # Default knowledge date: the newest day the store learned anything about this source. The
    # last bar date is too early: coverage is recorded when the bars are fetched (the next day
    # at the earliest), and a snapshot that does not know the coverage excludes every row.
    from app.models.pit_data import CoverageInterval

    newest_known = (session.query(func.max(CoverageInterval.known_at))
                    .filter(CoverageInterval.source == price_source).scalar())
    knowledge = knowledge_date or max(d for d in (last_bar, newest_known) if d is not None)
    config = load_dataset_config(config_path)
    t0 = time.monotonic()
    snapshot = SnapshotStore(session).create(
        knowledge_date=knowledge, price_source=price_source,
        universe=UniverseDefinition(universe_name, ids,
                                    f"every security with raw bars from {price_source} in the research database"))
    # No transaction stays open while the dataset is built (hours on full data): the research
    # role ends a session idle in a transaction after 60 s. The snapshot is committed now (it is
    # content-addressed and idempotent, so a failed build leaves nothing wrong behind); a dry
    # run discards it, since the build reads the stores through the manifest's high-water
    # marks, not through the snapshot row.
    if save:
        session.commit()
    else:
        session.rollback()
    from data.research_db.session import reads_outside_transactions

    with reads_outside_transactions(session):
        md = PointInTimeMarketData(session, snapshot)
        # The label needs horizon sessions after the signal; the features need their history first.
        lo = start or first_bar
        hi = end or knowledge
        dates = _sessions(md.calendar, lo, hi, every)
        if not dates:
            raise ValueError(f"no trading session between {lo} and {hi}")
        progress(f"snapshot {snapshot.snapshot_id[:12]}: {len(ids)} securities, knowledge date {knowledge}; "
                 f"{len(dates)} signal dates {dates[0]}..{dates[-1]} (every {every} session(s))")
        ds = build_dataset(md, dates, config=config)
        t_build = time.monotonic() - t0
        report = evaluate_dataset_integrity(ds, ds.manifest, md)
    stored = DatasetManifestStore(session).save(ds.manifest) if save else False
    if save:
        session.commit()
    return {
        "snapshot_id": snapshot.snapshot_id, "knowledge_date": str(knowledge), "securities": len(ids),
        "signal_dates": len(dates), "first_signal": str(dates[0]), "last_signal": str(dates[-1]),
        "rows": int(len(ds.table)), "features": list(ds.feature_names), "label": ds.label_column,
        "excluded": ds.exclusion_counts(), "notes": ds.notes, "manifest_hash": ds.manifest.manifest_hash,
        "content_hash": ds.content_hash, "integrity_level": report.level,
        "integrity_blocking": report.blocking(), "stored": stored, "saved": save,
        "build_seconds": round(t_build, 1),
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    p = argparse.ArgumentParser(prog="python -m ml.pit_dataset", description=__doc__.split("\n\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("build", help="pin a snapshot, build the dataset, run the integrity gate, store the manifest")
    day = date.fromisoformat
    a.add_argument("--knowledge-date", type=day, help="default: the last stored bar date")
    a.add_argument("--start", type=day, help="first signal date (default: the first stored bar date)")
    a.add_argument("--end", type=day, help="last signal date (default: the knowledge date)")
    a.add_argument("--every", type=int, default=5, help="use every N-th session as a signal date (default 5)")
    a.add_argument("--price-source", default="alpaca:sip:raw")
    a.add_argument("--config", help="dataset config (default configs/pit_dataset_v1.yaml)")
    a.add_argument("--universe-name", default="research-db-all-with-bars")
    a.add_argument("--dry-run", action="store_true", help="build and check, store nothing")
    a.add_argument("--json", action="store_true")
    args = p.parse_args(argv)

    from data.research_db.config import ResearchDatabaseConfigError
    from data.research_db.guard import CrossDatabaseError

    try:
        from data.research_db.session import session_factory

        session = session_factory()()
    except (ResearchDatabaseConfigError, CrossDatabaseError) as e:
        print(f"REFUSED: {e}", file=sys.stderr)
        return 2
    try:
        out = build(session, knowledge_date=args.knowledge_date, start=args.start, end=args.end, every=args.every,
                    price_source=args.price_source, config_path=args.config, universe_name=args.universe_name,
                    save=not args.dry_run, progress=(lambda _m: None) if args.json else print)
    except (ValueError, KeyError) as e:
        session.rollback()
        print(f"ERROR: {type(e).__name__}: {e}", file=sys.stderr)
        return 1
    finally:
        session.close()
    if args.json:
        print(json.dumps(out, indent=2, default=str))
        return 0
    print(f"dataset: {out['rows']} rows over {out['signal_dates']} signal dates, {out['securities']} securities, "
          f"{len(out['features'])} features, label {out['label']} (built in {out['build_seconds']} s)")
    for stage, reasons in out["excluded"].items():
        print(f"  excluded at {stage}: " + ", ".join(f"{r} {n}" for r, n in reasons.items()))
    print(f"integrity: {out['integrity_level']}" + "".join(f"\n  {b}" for b in out["integrity_blocking"]))
    verb = "stored" if out["stored"] else ("already stored" if out["saved"] else "NOT stored (--dry-run)")
    print(f"manifest {out['manifest_hash']} {verb}; snapshot {out['snapshot_id']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
