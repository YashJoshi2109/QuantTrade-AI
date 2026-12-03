"""Research backtest: explicit execution timing, turnover-based costs and
evidence-ranked terminal returns for securities that stopped trading.

Offline research code. It is separate from the product engine in
``app.services.backtesting`` (single-strategy, share-level, next-open fills,
stops, served from the web process) and must never be imported from the web
request path; a test enforces that ``app/`` does not import it and that it
does not import ``app``.

Entry points: ``run_backtest`` (the full grid), ``simulate`` (one cell),
``generate_signals`` (point-in-time signal construction), ``load_config``.
"""
from ml.research_backtest.config import BacktestConfig, ExecutionMode, load_config
from ml.research_backtest.data import (
    Bar,
    BarSource,
    InMemoryBarSource,
    LookaheadError,
    PointInTimeView,
    TradingCalendar,
    generate_signals,
)
from ml.research_backtest.engine import (
    Fill,
    NoFill,
    Rebalance,
    SimulationResult,
    TerminalEvent,
    TimingViolation,
    simulate,
)
from ml.research_backtest.report import (
    BacktestReport,
    CellResult,
    Exposure,
    ScenarioResult,
    compute_metrics,
    exposure_of,
    run_backtest,
)
from ml.research_backtest.terminal import (
    HistoryStatus,
    HistoryStatusProvider,
    InMemoryEvidenceProvider,
    InMemoryStatusProvider,
    SecurityStatus,
    TerminalBasis,
    TerminalEvidence,
    TerminalEvidenceProvider,
    TerminalOutcome,
    Treatment,
    resolve_terminal_outcome,
)

__all__ = [
    "BacktestConfig", "ExecutionMode", "load_config",
    "Bar", "BarSource", "InMemoryBarSource", "LookaheadError", "PointInTimeView",
    "TradingCalendar", "generate_signals",
    "Fill", "NoFill", "Rebalance", "SimulationResult", "TerminalEvent", "TimingViolation", "simulate",
    "BacktestReport", "CellResult", "Exposure", "ScenarioResult", "compute_metrics", "exposure_of",
    "run_backtest",
    "HistoryStatus", "HistoryStatusProvider", "InMemoryEvidenceProvider", "InMemoryStatusProvider",
    "SecurityStatus", "TerminalBasis", "TerminalEvidence", "TerminalEvidenceProvider",
    "TerminalOutcome", "Treatment", "resolve_terminal_outcome",
]
