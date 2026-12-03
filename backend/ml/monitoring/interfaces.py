"""What the monitoring job reads, as small protocols with in-memory fakes.

The data layer (``backend/data/security_master``: coverage intervals, quality
events, quarantine) is being built separately. The job depends only on
``DataHealthSource`` below; an adapter over the real tables implements these
five methods and nothing else changes.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Mapping, Optional, Protocol, Sequence


class DataHealthSource(Protocol):
    """Freshness, coverage and quality of the inputs the live model reads."""

    def newest_input_at(self) -> Mapping[str, Optional[datetime]]:
        """Input name (for example ``price_bars``) -> timestamp of its newest
        row, or None when the input holds nothing."""

    def expected_universe(self) -> Sequence[str]:
        """Identifiers the model is expected to score today."""

    def covered(self) -> Sequence[str]:
        """The subset of the expected universe that has usable current data."""

    def open_quality_events(self) -> Optional[int]:
        """Open data-quality events. None = the data layer does not expose it."""

    def quarantined_items(self) -> Optional[int]:
        """Items held in quarantine. None = the data layer does not expose it."""


class OperationalSource(Protocol):
    def prediction_stats(self) -> Optional[dict]:
        """``{"requests": int, "errors": int | None, "p95_ms": float | None,
        "source": str}`` from what the app already records, or None when
        nothing is recorded."""


@dataclass
class InMemoryDataHealth:
    newest: Mapping[str, Optional[datetime]] = field(default_factory=dict)
    universe: Sequence[str] = ()
    covered_ids: Sequence[str] = ()
    quality_events: Optional[int] = None
    quarantined: Optional[int] = None

    def newest_input_at(self):
        return dict(self.newest)

    def expected_universe(self):
        return list(self.universe)

    def covered(self):
        return list(self.covered_ids)

    def open_quality_events(self):
        return self.quality_events

    def quarantined_items(self):
        return self.quarantined

    @classmethod
    def from_json(cls, d: dict) -> "InMemoryDataHealth":
        def ts(v):
            if not v:
                return None
            return datetime.fromisoformat(str(v).replace("Z", "+00:00"))
        return cls(newest={k: ts(v) for k, v in (d.get("newest_input_at") or {}).items()},
                   universe=list(d.get("expected_universe") or []), covered_ids=list(d.get("covered") or []),
                   quality_events=d.get("open_quality_events"), quarantined=d.get("quarantined_items"))


@dataclass
class StaticOperational:
    """Operational numbers handed in as a dict (a saved
    ``admin_metrics.request_summary()`` or a test)."""
    stats: Optional[dict] = None

    def prediction_stats(self):
        return dict(self.stats) if self.stats else None

    @classmethod
    def from_request_summary(cls, summary: dict) -> "StaticOperational":
        """Adapter for ``app.services.admin_metrics.request_summary()``. That
        ring buffer covers every /api request of one API process, not only
        predictions; the source label says so."""
        return cls({"requests": summary.get("requests"), "errors": summary.get("errors_5xx"),
                    "p95_ms": summary.get("p95_ms"),
                    "source": "admin_metrics.request_summary (all /api requests, one process)"})


class PredictionLogOperational:
    """Latency from ``ml.prediction_logger`` records. That logger stores no
    failures, so the error count is not recorded."""

    def __init__(self, limit: int = 2000):
        self.limit = limit

    def prediction_stats(self):
        from ml.prediction_logger import prediction_logger
        rows = prediction_logger.get_recent_predictions(limit=self.limit)
        lat = sorted(float(r["latency_ms"]) for r in rows if r.get("latency_ms") is not None)
        if not lat:
            return None
        return {"requests": len(lat), "errors": None, "p95_ms": lat[int(round(0.95 * (len(lat) - 1)))],
                "source": "ml.prediction_logger"}
