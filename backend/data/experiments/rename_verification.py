"""Drive real renames through the reconciliation workflow (live check).

Three measured renames (FB->META, ANTM->ELV, SQ->XYZ) and the BBBY ticker
reuse, each through ``AliasReconciler`` exactly as a job would run it:
registry mappings -> detection -> PENDING -> RECONCILING -> VERIFIED or
QUARANTINED, against a scratch SQLite database. Market-data GET requests only
(9 for the renames: three per rename; none for BBBY, which is refused before
any fetch).

The security IDs and ticker mappings are created here for the experiment; the
dates are reference values from general knowledge. The same function runs in
CI against a fake transport (tests/data/test_rename_verification.py).

Run it live with ``python scripts/alpaca_rename_verification.py``.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any, Dict, List, Optional, Sequence, Tuple

from app.models.security_master import RawPriceBar
from data.security_master.alias_reconcile import AliasReconciler, RetryPolicy, State
from data.security_master.identifiers import IdentifierMapping, IdentifierType, ValidationStatus
from data.security_master.registry import SecurityRegistry

RENAMES: Tuple[Tuple[str, str, str], ...] = (
    ("FB", "META", "2022-06-09"), ("ANTM", "ELV", "2022-06-28"), ("SQ", "XYZ", "2025-01-21"))
# (symbol, last day of the first company, first day of the company that reused the ticker)
REUSE: Tuple[str, str, str] = ("BBBY", "2023-05-02", "2025-08-29")


@dataclass
class VerificationRow:
    case: str
    expected: str
    result: str = ""
    verdict: str = "not_run"
    facts: List[str] = field(default_factory=list)
    requests: List[dict] = field(default_factory=list)
    checks: List[dict] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {"case": self.case, "expected": self.expected, "result": self.result, "verdict": self.verdict,
                "facts": self.facts, "requests": self.requests, "checks": self.checks}


class _Recording:
    """Wraps the provider to note every fetch (parameters and response shape, never credentials)."""

    def __init__(self, provider) -> None:
        self._provider = provider
        self.log: List[dict] = []

    def __getattr__(self, name):
        return getattr(self._provider, name)

    def fetch_raw(self, symbol, start_date, end_date, **kw):
        fetch = self._provider.fetch_raw(symbol, start_date, end_date, **kw)
        s = fetch.summary()
        self.log.append({"symbol": symbol, "start": start_date, "end": end_date, "feed": s["feed"],
                         "adjustment": s["adjustment"], "asof": s["asof"], "http_status": s["http_status"],
                         "fetch_status": s["status"], "bars": s["rows"], "first_bar": s.get("first_bar"),
                         "last_bar": s.get("last_bar"), "pagination_complete": s["pagination_complete"]})
        return fetch


def _ticker(registry: SecurityRegistry, sid: str, symbol: str, valid_from: Optional[date],
            valid_to: Optional[date]) -> None:
    registry.add_mapping(sid, IdentifierMapping(
        subject_key=f"rename-verification:{sid}", id_type=IdentifierType.TICKER, value=symbol,
        known_at=valid_from or valid_to, source="rename-verification",
        validation_status=ValidationStatus.VALIDATED, valid_from=valid_from, valid_to=valid_to))


def run_rename_verification(session, provider, *, renames: Sequence[Tuple[str, str, str]] = RENAMES,
                            reuse: Tuple[str, str, str] = REUSE, policy: Optional[RetryPolicy] = None,
                            now=None) -> List[VerificationRow]:
    recording = _Recording(provider)
    reconciler = AliasReconciler(session, recording, policy=policy, now=now)
    registry = SecurityRegistry(session)
    rows: List[VerificationRow] = []

    for old, new, change in renames:
        row = VerificationRow(f"{old} -> {new} ({change})", "VERIFIED: one security, one continuous raw series")
        eff = date.fromisoformat(change)
        sid = registry.create_security("rename-verification", f"{old}->{new}")
        _ticker(registry, sid, old, None, eff - timedelta(days=1))
        _ticker(registry, sid, new, eff, None)
        detections = reconciler.detect_from_registry(sid)
        again = reconciler.detect_from_registry(sid)
        if len(detections) != 1 or not detections[0].registered:
            row.result, row.verdict = "not detected", "fail"
            row.facts.append(f"detection: {[d.reason for d in detections]}")
            rows.append(row)
            continue
        tid = detections[0].transition_id
        row.facts.append(f"detected from the registry as transition {tid}; second detection: {again[0].reason}")
        start = len(recording.log)
        outcome = reconciler.advance(tid)
        row.requests = recording.log[start:]
        row.checks = [c.to_dict() for c in outcome.checks]
        row.result = outcome.state.value
        for r in row.requests:
            row.facts.append(f"{r['symbol']} {r['start']}..{r['end']} asof={r['asof']}: {r['fetch_status']} "
                             f"(HTTP {r['http_status']}), {r['bars']} bars"
                             + (f" {r['first_bar']}..{r['last_bar']}" if r["bars"] else ""))
        for c in outcome.checks:
            row.facts.append(f"{c.name}: {c.outcome} ({c.reason})")
        stored = session.query(RawPriceBar).filter_by(security_id=sid).order_by(RawPriceBar.bar_date).all()
        if outcome.state is State.VERIFIED:
            row.facts.append(f"{len(stored)} raw bars stored under {sid}, {stored[0].bar_date}..{stored[-1].bar_date}, "
                             f"{len({b.bar_date for b in stored})} distinct dates")
            rerun = reconciler.advance(tid)
            row.facts.append(f"re-run: changed={rerun.changed} ({rerun.detail})")
            row.verdict = "pass" if not rerun.changed else "fail"
        else:
            row.facts.append(f"{outcome.state.value}: {outcome.detail}; raw bars stored: {len(stored)}")
            if outcome.next_attempt_not_before:
                row.facts.append(f"next attempt not before {outcome.next_attempt_not_before} UTC")
            row.verdict = "inconclusive" if outcome.state is State.RECONCILING else "fail"
        rows.append(row)

    symbol, old_last, new_first = reuse
    row = VerificationRow(f"{symbol} reused ({old_last} / {new_first})",
                          "not a rename: no transition, nothing fetched, nothing stored")
    first_co, second_co = (registry.create_security("rename-verification", f"{symbol} original"),
                           registry.create_security("rename-verification", f"{symbol} reused"))
    _ticker(registry, first_co, symbol, None, date.fromisoformat(old_last))
    _ticker(registry, second_co, symbol, date.fromisoformat(new_first), None)
    start = len(recording.log)
    found = reconciler.detect_from_registry(first_co) + reconciler.detect_from_registry(second_co)
    forced = reconciler.register(first_co, symbol, symbol, date.fromisoformat(new_first), detected_by="manual")
    canonical, why = reconciler.canonical_security(symbol, symbol, date.fromisoformat(new_first))
    row.requests = recording.log[start:]
    stored = session.query(RawPriceBar).filter(RawPriceBar.security_id.in_([first_co, second_co])).count()
    row.facts.append(f"registry detection over both securities: {len(found)} transition(s)")
    row.facts.append(f"registering it by hand: registered={forced.registered} ({forced.reason})")
    row.facts.append(f"canonical security for {symbol} before and after: {canonical} ({why or 'one security'})")
    row.facts.append(f"requests sent: {len(row.requests)}; raw bars stored: {stored}")
    ok = not found and not forced.registered and canonical is None and not row.requests and stored == 0
    row.result, row.verdict = ("refused" if ok else "treated as a rename"), ("pass" if ok else "fail")
    rows.append(row)
    return rows


def to_markdown(rows: Sequence[VerificationRow]) -> str:
    out = ["| Case | Expected | Result | Verdict | Facts (measured in this run) |", "|---|---|---|---|---|"]
    for r in rows:
        facts = "<br>".join(f.replace("|", "\\|") for f in r.facts) or "-"
        out.append(f"| {r.case} | {r.expected} | {r.result} | {r.verdict} | {facts} |")
    return "\n".join(out)


def summary(rows: Sequence[VerificationRow]) -> Dict[str, Any]:
    return {"rows": [r.to_dict() for r in rows], "all_pass": all(r.verdict == "pass" for r in rows)}
