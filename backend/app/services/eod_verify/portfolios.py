"""Portfolio checks for one NYSE session: the ledger replay is the truth.

For every portfolio:
  * the ledger replays (LedgerError, e.g. an unsupported SPLIT row, is critical);
  * each SELL's stored ``transactions.realized_pnl`` equals the replay's (0.01 USD);
  * stored ``positions`` (quantity, avg cost) equal the replay's open lots;
  * the stored cash balance equals the replay's (paper; tracked portfolios hold 0);
  * the session's snapshot (total value, total P&L, daily return in USD and %)
    equals a recomputation from the ledger at the session's verified closes
    (0.01 USD / 1 bp). A holding without a session close is flagged as unpriced
    and the value comparison is skipped: it is never valued at cost here. A
    snapshot that valued a holding at cost (``missing_symbols``) is flagged;
  * snapshots written on non-trading days in the lookback window are flagged.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date, timedelta, timezone
from typing import Dict, List, Optional, Set, Tuple

from app.services import market_calendar as mc
from app.services.eod_verify.common import (CRITICAL, INFO, PCT_TOLERANCE, QTY_TOLERANCE, USD_TOLERANCE, WARNING,
                                            Issue, as_utc_date, day_start, recent_sessions)
from app.services.portfolio_ledger import KIND_PAPER, LedgerError, LedgerState, LedgerTxn, replay

logger = logging.getLogger(__name__)


@dataclass
class LoadedPortfolio:
    portfolio: object
    kind: str
    txns: List[LedgerTxn]
    state: Optional[LedgerState] = None     # full-ledger replay (None when it fails)
    error: Optional[str] = None


@dataclass
class PortfolioCheckResult:
    issues: List[Issue] = field(default_factory=list)
    counts: Dict[str, int] = field(default_factory=dict)


def _starting_cash(lp: LoadedPortfolio) -> float:
    return float(lp.portfolio.initial_cash or 0) if lp.kind == KIND_PAPER else 0.0


def load_portfolios(db) -> List[LoadedPortfolio]:
    """Every portfolio with its ledger replayed (held tickers come from here)."""
    from app.api.portfolios import _kind, _ledger_rows, _to_ledger
    from app.models.portfolio import Portfolio

    out = []
    for p in db.query(Portfolio).order_by(Portfolio.id.asc()).all():
        txns = [_to_ledger(t, s) for t, s in _ledger_rows(db, p.id)]
        lp = LoadedPortfolio(p, _kind(p), txns)
        try:
            lp.state = replay(txns, starting_cash=_starting_cash(lp))
        except LedgerError as e:
            lp.error = str(e)
        out.append(lp)
    return out


def held_tickers(loaded: List[LoadedPortfolio]) -> Set[str]:
    return {lot.symbol for lp in loaded if lp.state for lot in lp.state.open_lots()}


def _txn_day(t: LedgerTxn) -> date:
    return t.date.astimezone(timezone.utc).date()


def _external_flow(t: LedgerTxn) -> float:
    from app.services.portfolio_history import _external_flow as f

    return f(t)


def _diff(a: Optional[float], b: Optional[float], tol: float) -> bool:
    if a is None and b is None:
        return False
    if a is None or b is None:
        return True
    return abs(float(a) - float(b)) > tol


def _check_ledger(db, lp: LoadedPortfolio, issues: List[Issue]) -> None:
    from app.models.portfolio import Position, Transaction, TransactionType
    from app.models.symbol import Symbol

    p, state = lp.portfolio, lp.state
    # realized P&L per SELL
    sells = (db.query(Transaction)
             .filter(Transaction.portfolio_id == p.id, Transaction.transaction_type == TransactionType.SELL).all())
    for t in sells:
        exp = state.sell_pnl.get(t.id)
        act = None if t.realized_pnl is None else float(t.realized_pnl)
        if _diff(exp, act, USD_TOLERANCE):
            issues.append(Issue(CRITICAL, "realized_pnl_mismatch",
                                f"SELL #{t.id}: stored realized P&L {act} vs ledger replay "
                                f"{None if exp is None else round(exp, 4)}",
                                portfolio_id=p.id, expected=exp, actual=act))
    # positions
    stored = {sym: pos for pos, sym in db.query(Position, Symbol.symbol)
              .join(Symbol, Symbol.id == Position.symbol_id).filter(Position.portfolio_id == p.id).all()}
    lots = {lot.symbol: lot for lot in state.open_lots()}
    for sym in sorted(set(stored) | set(lots)):
        pos, lot = stored.get(sym), lots.get(sym)
        if lot is None:
            issues.append(Issue(CRITICAL, "position_mismatch",
                                f"{sym}: stored position of {pos.quantity:g} shares but the ledger holds none",
                                ticker=sym, portfolio_id=p.id, expected=0.0, actual=float(pos.quantity or 0)))
            continue
        if pos is None:
            issues.append(Issue(CRITICAL, "position_mismatch",
                                f"{sym}: ledger holds {lot.quantity:g} shares but no position row is stored",
                                ticker=sym, portfolio_id=p.id, expected=lot.quantity, actual=0.0))
            continue
        if _diff(lot.quantity, pos.quantity, QTY_TOLERANCE):
            issues.append(Issue(CRITICAL, "position_mismatch",
                                f"{sym}: stored quantity {pos.quantity:g} vs ledger {lot.quantity:g}",
                                ticker=sym, portfolio_id=p.id, expected=lot.quantity, actual=float(pos.quantity)))
        if _diff(lot.avg_cost, pos.avg_cost_basis, USD_TOLERANCE):
            issues.append(Issue(CRITICAL, "avg_cost_mismatch",
                                f"{sym}: stored average cost {pos.avg_cost_basis:g} vs ledger {lot.avg_cost:.4f}",
                                ticker=sym, portfolio_id=p.id, expected=lot.avg_cost,
                                actual=float(pos.avg_cost_basis)))
    # cash
    exp_cash = state.cash if lp.kind == KIND_PAPER else 0.0
    act_cash = float(p.cash_balance or 0)
    if _diff(exp_cash, act_cash, USD_TOLERANCE):
        issues.append(Issue(CRITICAL, "cash_mismatch",
                            f"stored cash {act_cash:,.2f} vs ledger replay {exp_cash:,.2f}",
                            portfolio_id=p.id, expected=exp_cash, actual=act_cash))


def _snapshot_rows(db, portfolio_id: int, start: date, end: date):
    from app.models.portfolio import PortfolioSnapshot

    return (db.query(PortfolioSnapshot)
            .filter(PortfolioSnapshot.portfolio_id == portfolio_id,
                    PortfolioSnapshot.snapshot_date >= day_start(start),
                    PortfolioSnapshot.snapshot_date < day_start(end + timedelta(days=1)))
            .order_by(PortfolioSnapshot.snapshot_date.asc()).all())


def _prev_snapshot(db, portfolio_id: int, session: date):
    from app.models.portfolio import PortfolioSnapshot

    return (db.query(PortfolioSnapshot)
            .filter(PortfolioSnapshot.portfolio_id == portfolio_id,
                    PortfolioSnapshot.snapshot_date < day_start(session))
            .order_by(PortfolioSnapshot.snapshot_date.desc()).first())


def expected_snapshot(lp: LoadedPortfolio, session: date, closes: Dict[str, float],
                      prev_value: Optional[float]) -> Tuple[Optional[dict], List[str]]:
    """Recompute the session snapshot from the ledger. Returns (values, unpriced);
    values is None when a holding has no verified close (never valued at cost)."""
    paper = lp.kind == KIND_PAPER
    start_cash = _starting_cash(lp)
    txns = [t for t in lp.txns if _txn_day(t) <= session]
    state = replay(txns, starting_cash=start_cash)
    unpriced = sorted(lot.symbol for lot in state.open_lots() if not closes.get(lot.symbol))
    if unpriced:
        return None, unpriced
    mv = sum(lot.quantity * closes[lot.symbol] for lot in state.open_lots())
    cost = sum(lot.cost for lot in state.open_lots())
    total = mv + (state.cash if paper else 0.0)
    if paper:
        flow = start_cash if prev_value is None else 0.0
    else:
        flow = sum(_external_flow(t) for t in txns if _txn_day(t) == session)
    base = start_cash if paper else cost
    out = {"total_value": total, "total_pnl": total - base, "daily_return": None, "daily_return_percent": None}
    if prev_value is not None:
        out["daily_return"] = total - prev_value - flow
        denom = prev_value + max(flow, 0.0)
        if denom > 1e-9:
            out["daily_return_percent"] = (total - prev_value - flow) / denom * 100.0
    return out, []


def _check_snapshot(db, lp: LoadedPortfolio, session: date, closes: Dict[str, float],
                    retired: Set[str], issues: List[Issue], counts: Dict[str, int]) -> None:
    p = lp.portfolio
    rows = _snapshot_rows(db, p.id, session, session)
    row = rows[0] if rows else None
    if row is None:
        if lp.txns or lp.kind == KIND_PAPER:
            issues.append(Issue(WARNING, "snapshot_missing", f"No snapshot stored for {session.isoformat()}",
                                portfolio_id=p.id))
        return
    if row.missing_symbols:
        issues.append(Issue(WARNING, "snapshot_valued_at_cost",
                            f"Snapshot valued {row.missing_symbols} at cost basis (no price when it was written)",
                            portfolio_id=p.id))
    prev = _prev_snapshot(db, p.id, session)
    prev_value = None if prev is None else float(prev.total_value)
    exp, unpriced = expected_snapshot(lp, session, closes, prev_value)
    if unpriced:
        for sym in unpriced:
            issues.append(Issue(WARNING if sym in retired else CRITICAL, "unpriced_holding",
                                f"{sym} has no verified {session.isoformat()} close"
                                + (" (retired ticker)" if sym in retired else "")
                                + ": snapshot value not verified (holding is not valued at cost)",
                                ticker=sym, portfolio_id=p.id))
        counts["snapshots_unverifiable"] += 1
        return
    counts["snapshots_checked"] += 1
    checks = (("total_value", USD_TOLERANCE), ("total_pnl", USD_TOLERANCE),
              ("daily_return", USD_TOLERANCE), ("daily_return_percent", PCT_TOLERANCE))
    for fld, tol in checks:
        act = getattr(row, fld)
        act = None if act is None else float(act)
        if _diff(exp[fld], act, tol):
            issues.append(Issue(WARNING, "snapshot_mismatch",
                                f"{fld}: stored {act} vs ledger at verified closes "
                                f"{None if exp[fld] is None else round(exp[fld], 4)}",
                                portfolio_id=p.id, expected=exp[fld], actual=act))


def check_portfolios(db, session: date, loaded: List[LoadedPortfolio], closes: Dict[str, float],
                     *, retired: Set[str] = frozenset()) -> PortfolioCheckResult:
    res = PortfolioCheckResult()
    counts = {"portfolios": len(loaded), "ledger_errors": 0, "snapshots_checked": 0, "snapshots_unverifiable": 0}
    window = recent_sessions(session)
    for lp in loaded:
        p = lp.portfolio
        if lp.error:
            counts["ledger_errors"] += 1
            res.issues.append(Issue(CRITICAL, "ledger_invalid", f"Ledger does not replay: {lp.error}",
                                    portfolio_id=p.id))
            continue
        try:
            _check_ledger(db, lp, res.issues)
            _check_snapshot(db, lp, session, closes, retired, res.issues, counts)
            for r in _snapshot_rows(db, p.id, window[0], session):
                d = as_utc_date(r.snapshot_date)
                if d is not None and not mc.is_trading_day(d):
                    res.issues.append(Issue(WARNING, "snapshot_non_trading_day",
                                            f"Snapshot stored for {d.isoformat()}, which is not an NYSE trading day "
                                            f"({mc.holiday_name(d) or 'weekend'}, source={r.source})",
                                            portfolio_id=p.id))
        except LedgerError as e:
            counts["ledger_errors"] += 1
            res.issues.append(Issue(CRITICAL, "ledger_invalid", f"Ledger does not replay: {e}", portfolio_id=p.id))
        except Exception as e:  # noqa: BLE001  one bad portfolio never stops the run
            logger.exception("eod verify: portfolio %s check crashed", p.id)
            res.issues.append(Issue(INFO, "portfolio_check_error", f"{type(e).__name__}: {str(e)[:200]}",
                                    portfolio_id=p.id))
    res.counts = counts
    return res
