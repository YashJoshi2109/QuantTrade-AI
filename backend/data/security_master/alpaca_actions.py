"""Alpaca corporate actions -> ``CorporateActionRecord``, with an honest ``known_at``.

Endpoint: GET https://data.alpaca.markets/v1/corporate-actions (docs read
2026-12-03). The response groups records by type under ``corporate_actions``
(``forward_splits``, ``cash_dividends``, ...) with a ``next_page_token``.

What the vendor does not give
-----------------------------
No record type has a declaration or announcement date. The dates are
``ex_date``, ``record_date``, ``payable_date``, ``effective_date`` (mergers,
reorganisations) and ``process_date`` ("the date when the corporate action is
processed by Alpaca"), and Alpaca states it has "no guarantees on the creation
time of corporate actions". So the date an action became public, which is what
``known_at`` means in the corporate action store, cannot be read from a record.

What ``known_at`` is therefore set to
-------------------------------------
* ``OBSERVED``: the day this system first saw the record, when that day is on
  or before the action's effective date. That is first-hand and true: we knew
  it then. This is the only mode used by default, so it only ever records
  upcoming actions collected going forward.
* ``EFFECTIVE_DATE_UPPER_BOUND`` (opt-in, for history): the effective date
  itself. An ex-date is published before it arrives, so the action was public
  no later than that day. It is an upper bound, not the announcement date, and
  each such record says so in ``note`` and in ``source``. It gives no
  look-ahead in a return computed on or after the ex-date, and it must not be
  used for anything that depends on when an action was announced.

A record seen only after its effective date is skipped unless the caller opts
in to the upper bound. Types that cannot be expressed in the store's units are
skipped and counted, never approximated.

Units follow ``data.security_master.corporate_actions``: a split ratio is new
shares per old share (``new_rate / old_rate``).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from enum import Enum
from typing import Any, Dict, Iterable, List, Optional, Tuple

from data.security_master.corporate_actions import ActionType, CorporateActionRecord

SOURCE = "alpaca:corporate-actions"
SOURCE_UPPER_BOUND = "alpaca:corporate-actions:known_at=effective_date"

# group name in the response -> how to map it
_SPLITS = ("forward_splits", "reverse_splits")
_MERGERS = ("cash_mergers", "stock_mergers", "stock_and_cash_mergers")
SUPPORTED_GROUPS = _SPLITS + _MERGERS + ("cash_dividends", "stock_dividends", "spin_offs", "name_changes")


class KnownAtPolicy(str, Enum):
    OBSERVED = "observed"
    EFFECTIVE_DATE_UPPER_BOUND = "effective_date_upper_bound"


@dataclass
class MappedAction:
    symbol: str                       # the symbol the action applies to (old symbol / acquiree / parent)
    record: CorporateActionRecord


@dataclass
class ActionMappingReport:
    mapped: List[MappedAction] = field(default_factory=list)
    skipped: Dict[str, int] = field(default_factory=dict)      # reason -> count

    def skip(self, reason: str) -> None:
        self.skipped[reason] = self.skipped.get(reason, 0) + 1


def _d(value: Any) -> Optional[date]:
    try:
        return date.fromisoformat(str(value)[:10]) if value else None
    except ValueError:
        return None


def _f(value: Any) -> Optional[float]:
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _fields(group: str, r: Dict[str, Any]) -> Optional[Tuple[str, ActionType, Optional[date], dict]]:
    """(symbol, type, effective date, record fields) or None when the record lacks what the type needs."""
    if group in _SPLITS:
        old, new = _f(r.get("old_rate")), _f(r.get("new_rate"))
        if not old or not new or old <= 0 or new <= 0:
            return None
        return r.get("symbol"), ActionType.SPLIT, _d(r.get("ex_date")), {"ratio": new / old}
    if group == "cash_dividends":
        rate = _f(r.get("rate"))
        if rate is None or rate < 0:
            return None
        flags = [k for k in ("special", "foreign") if r.get(k)]
        return r.get("symbol"), ActionType.CASH_DIVIDEND, _d(r.get("ex_date")), {
            "cash_amount": rate, "currency": r.get("currency"),
            "extra_note": ("; ".join(flags) if flags else "")}
    if group == "stock_dividends":
        rate = _f(r.get("rate"))
        if not rate or rate <= 0:
            return None
        return r.get("symbol"), ActionType.STOCK_DIVIDEND, _d(r.get("ex_date")), {"ratio": rate}
    if group == "spin_offs":
        # The vendor gives share rates, not the value received; the store's
        # distribution_value stays empty and returns over that day are NaN.
        return r.get("source_symbol"), ActionType.SPIN_OFF, _d(r.get("ex_date")), {
            "new_symbol": r.get("new_symbol"),
            "extra_note": f"rates source={r.get('source_rate')} new={r.get('new_rate')}; value not provided"}
    if group == "name_changes":
        if not r.get("new_symbol"):
            return None
        return r.get("old_symbol"), ActionType.SYMBOL_CHANGE, _d(r.get("process_date")), {
            "old_symbol": r.get("old_symbol"), "new_symbol": r.get("new_symbol"),
            "extra_note": "effective date is the vendor's process_date; no other date is given"}
    if group in _MERGERS:
        acquirer_rate, acquiree_rate = _f(r.get("acquirer_rate")), _f(r.get("acquiree_rate"))
        ratio = (acquirer_rate / acquiree_rate) if acquirer_rate and acquiree_rate else None
        cash = _f(r.get("cash_rate")) if group == "stock_and_cash_mergers" else _f(r.get("rate"))
        return r.get("acquiree_symbol"), ActionType.MERGER, _d(r.get("effective_date")), {
            "ratio": ratio, "cash_amount": cash, "currency": r.get("currency"),
            "new_symbol": r.get("acquirer_symbol"), "old_symbol": r.get("acquiree_symbol")}
    return None


def map_corporate_actions(
    pages: Iterable[Dict[str, Any]],
    *,
    observed_on: date,
    policy: KnownAtPolicy = KnownAtPolicy.OBSERVED,
) -> ActionMappingReport:
    """Response pages -> records ready for ``CorporateActionStore.record``.

    ``observed_on`` is the day the pages were fetched. See the module
    docstring for what ``known_at`` becomes under each policy."""
    policy = KnownAtPolicy(policy)
    report = ActionMappingReport()
    for body in pages:
        groups = (body or {}).get("corporate_actions") or {}
        for group, items in groups.items():
            for r in items or []:
                if group not in SUPPORTED_GROUPS:
                    report.skip(f"unsupported type: {group}")
                    continue
                mapped = _fields(group, r)
                if mapped is None or not r.get("id"):
                    report.skip(f"incomplete record: {group}")
                    continue
                symbol, action_type, effective, kw = mapped
                if not symbol or effective is None:
                    report.skip(f"no symbol or effective date: {group}")
                    continue
                note = kw.pop("extra_note", "")
                if observed_on <= effective:
                    known_at, source = observed_on, SOURCE
                elif policy is KnownAtPolicy.EFFECTIVE_DATE_UPPER_BOUND:
                    known_at, source = effective, SOURCE_UPPER_BOUND
                    note = ("known_at is an upper bound (the effective date): the vendor gives no "
                            "announcement date" + (f"; {note}" if note else ""))
                else:
                    report.skip("seen after its effective date: no honest known_at")
                    continue
                report.mapped.append(MappedAction(str(symbol).upper(), CorporateActionRecord(
                    action_key=f"alpaca:{r['id']}", action_type=action_type, effective_date=effective,
                    known_at=known_at, source=source, note=note or None, **kw)))
    return report
