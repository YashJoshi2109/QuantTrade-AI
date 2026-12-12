"""Versioned configuration of the canonical point-in-time dataset.

The defaults here and ``backend/configs/pit_dataset_v1.yaml`` are kept identical
(a test asserts it). Every dataset manifest embeds ``to_dict()`` of the config
that built it, so a reader can tell which membership rule, eligibility filters,
feature list and label definition produced a table. Bump the version strings on
any change of meaning.

Execution and cost conventions are NOT configured here. The label takes them
from the research backtest's own config (``ml.research_backtest.config``), so a
label and a backtest fill cannot disagree about when an order executes.
"""
from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Tuple, Union

CONFIG_VERSION = "pit-dataset/1.0.0"
UNIVERSE_VERSION = "pit-universe/1.0.0"
LABEL_VERSION = "pit-label/1.0.0"
DEFAULT_CONFIG_PATH = Path(__file__).resolve().parents[2] / "configs" / "pit_dataset_v1.yaml"

# Security-level identifiers only. A CIK identifies an issuer; a ticker is a
# trading symbol that moves between securities, so neither defines membership.
MEMBERSHIP_IDENTIFIER_TYPES = ("cusip", "figi")


def _opt_float(v: Any) -> Optional[float]:
    return None if v is None else float(v)


def _opt_tuple(v: Any) -> Optional[Tuple[str, ...]]:
    return None if v is None else tuple(str(x) for x in v)


@dataclass(frozen=True)
class UniverseConfig:
    """Membership rule and eligibility filters. Everything is evaluated with
    information dated and known on or before the signal date.

    Membership: the security has a VALIDATED identifier mapping of one of
    ``identifier_types`` (from one of ``identifier_sources`` when given) that
    is valid on the signal date and was known on or before it.

    Eligibility, in this order (the first that fails is the recorded reason):

    * its history has not ended (no terminal status known and effective by the date)
    * ``require_bar_on_signal_date``  it has a raw bar on the signal date
    * ``min_history_sessions``        at least that many raw bars up to the date
    * ``min_price``                   raw close on the signal date >= this
    * ``min_median_dollar_volume``    median of raw close x raw volume over the last
                                      ``dollar_volume_lookback_sessions`` bars >= this
    * ``security_classes``            its class, from an injected point-in-time
                                      classifier, is in this list (the security
                                      master stores no class; None = no filter)
    """
    version: str = UNIVERSE_VERSION
    name: str = "pit_identified_tradable"
    identifier_types: Tuple[str, ...] = ("cusip", "figi")
    identifier_sources: Optional[Tuple[str, ...]] = None
    require_bar_on_signal_date: bool = True
    min_history_sessions: int = 60
    min_price: Optional[float] = None
    min_median_dollar_volume: Optional[float] = None
    dollar_volume_lookback_sessions: int = 20
    security_classes: Optional[Tuple[str, ...]] = None

    def __post_init__(self) -> None:
        if not self.identifier_types:
            raise ValueError("identifier_types must name at least one identifier type")
        bad = sorted(set(self.identifier_types) - set(MEMBERSHIP_IDENTIFIER_TYPES))
        if bad:
            raise ValueError(f"identifier_types {bad} cannot define membership (a CIK identifies an issuer, "
                             f"not a security; a ticker is reused across securities); allowed: "
                             f"{list(MEMBERSHIP_IDENTIFIER_TYPES)}")
        if self.min_history_sessions < 1:
            raise ValueError("min_history_sessions must be >= 1")
        if self.dollar_volume_lookback_sessions < 1:
            raise ValueError("dollar_volume_lookback_sessions must be >= 1")
        for name in ("min_price", "min_median_dollar_volume"):
            v = getattr(self, name)
            if v is not None and (not math.isfinite(v) or v < 0):
                raise ValueError(f"{name} must be a finite number >= 0 or None")

    def to_dict(self) -> Dict[str, Any]:
        return {
            "version": self.version, "name": self.name,
            "membership": {
                "identifier_types": list(self.identifier_types),
                "identifier_sources": None if self.identifier_sources is None else list(self.identifier_sources),
                "require_validated": True, "knowledge_cutoff": "signal_date",
            },
            "eligibility": {
                "require_bar_on_signal_date": self.require_bar_on_signal_date,
                "min_history_sessions": self.min_history_sessions,
                "min_price": self.min_price,
                "min_median_dollar_volume": self.min_median_dollar_volume,
                "dollar_volume_lookback_sessions": self.dollar_volume_lookback_sessions,
                "security_classes": None if self.security_classes is None else list(self.security_classes),
            },
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "UniverseConfig":
        d = cls()
        unknown = set(raw) - {"version", "name", "membership", "eligibility"}
        if unknown:
            raise ValueError(f"unknown universe config keys: {sorted(unknown)}")
        me, el = raw.get("membership") or {}, raw.get("eligibility") or {}
        bad = (set(me) - {"identifier_types", "identifier_sources", "require_validated", "knowledge_cutoff"}) | (
            set(el) - {"require_bar_on_signal_date", "min_history_sessions", "min_price",
                       "min_median_dollar_volume", "dollar_volume_lookback_sessions", "security_classes"})
        if bad:
            raise ValueError(f"unknown universe config keys: {sorted(bad)}")
        if me.get("require_validated", True) is not True:
            raise ValueError("membership.require_validated cannot be turned off: an unvalidated mapping "
                             "does not resolve an identity")
        if me.get("knowledge_cutoff", "signal_date") != "signal_date":
            raise ValueError("membership.knowledge_cutoff must be 'signal_date'")
        return cls(
            version=str(raw.get("version", d.version)), name=str(raw.get("name", d.name)),
            identifier_types=tuple(str(x) for x in me.get("identifier_types", d.identifier_types)),
            identifier_sources=_opt_tuple(me.get("identifier_sources", d.identifier_sources)),
            require_bar_on_signal_date=bool(el.get("require_bar_on_signal_date", d.require_bar_on_signal_date)),
            min_history_sessions=int(el.get("min_history_sessions", d.min_history_sessions)),
            min_price=_opt_float(el.get("min_price", d.min_price)),
            min_median_dollar_volume=_opt_float(el.get("min_median_dollar_volume", d.min_median_dollar_volume)),
            dollar_volume_lookback_sessions=int(el.get("dollar_volume_lookback_sessions",
                                                       d.dollar_volume_lookback_sessions)),
            security_classes=_opt_tuple(el.get("security_classes", d.security_classes)),
        )


@dataclass(frozen=True)
class LabelConfig:
    """The label: total return from the close of the next eligible session
    after the signal date to the close of the session ``horizon_sessions``
    sessions after that entry."""
    version: str = LABEL_VERSION
    horizon_sessions: int = 20

    def __post_init__(self) -> None:
        if self.horizon_sessions < 1:
            raise ValueError("horizon_sessions must be >= 1")

    @property
    def column(self) -> str:
        return f"fwd_total_return_next_close_h{self.horizon_sessions}"

    def to_dict(self) -> Dict[str, Any]:
        return {"version": self.version, "horizon_sessions": self.horizon_sessions, "column": self.column,
                "kind": "simple_total_return", "entry": "close_of_next_session_after_signal",
                "exit": "close_of_session_horizon_sessions_after_entry",
                "source_view": "realized_return_accounting"}


@dataclass(frozen=True)
class DatasetConfig:
    config_version: str = CONFIG_VERSION
    universe: UniverseConfig = field(default_factory=UniverseConfig)
    label: LabelConfig = field(default_factory=LabelConfig)
    # None = every registered price/volume feature (see ml.pit_dataset.features).
    price_volume_features: Optional[Tuple[str, ...]] = None
    # A feature row whose look-back window holds a session nobody vouches for is excluded.
    require_feature_window_coverage: bool = True

    def to_dict(self) -> Dict[str, Any]:
        return {
            "config_version": self.config_version,
            "universe": self.universe.to_dict(),
            "label": {"version": self.label.version, "horizon_sessions": self.label.horizon_sessions},
            "features": {
                "price_volume": None if self.price_volume_features is None else list(self.price_volume_features),
                "require_feature_window_coverage": self.require_feature_window_coverage,
            },
        }

    def config_hash(self) -> str:
        blob = json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(blob.encode()).hexdigest()

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "DatasetConfig":
        d = cls()
        unknown = set(raw) - {"config_version", "universe", "label", "features"}
        if unknown:
            raise ValueError(f"unknown dataset config keys: {sorted(unknown)}")
        la, fe = raw.get("label") or {}, raw.get("features") or {}
        bad = (set(la) - {"version", "horizon_sessions"}) | (
            set(fe) - {"price_volume", "require_feature_window_coverage"})
        if bad:
            raise ValueError(f"unknown dataset config keys: {sorted(bad)}")
        return cls(
            config_version=str(raw.get("config_version", d.config_version)),
            universe=UniverseConfig.from_dict(raw.get("universe") or {}),
            label=LabelConfig(version=str(la.get("version", d.label.version)),
                              horizon_sessions=int(la.get("horizon_sessions", d.label.horizon_sessions))),
            price_volume_features=_opt_tuple(fe.get("price_volume", d.price_volume_features)),
            require_feature_window_coverage=bool(fe.get("require_feature_window_coverage",
                                                        d.require_feature_window_coverage)),
        )


def load_dataset_config(path: Optional[Union[str, Path]] = None) -> DatasetConfig:
    """Load the versioned YAML config (default: configs/pit_dataset_v1.yaml)."""
    import yaml  # already a backend dependency

    with open(Path(path) if path else DEFAULT_CONFIG_PATH) as f:
        raw = yaml.safe_load(f) or {}
    return DatasetConfig.from_dict(raw)


__all__ = ["CONFIG_VERSION", "DEFAULT_CONFIG_PATH", "DatasetConfig", "LABEL_VERSION", "LabelConfig",
           "MEMBERSHIP_IDENTIFIER_TYPES", "UNIVERSE_VERSION", "UniverseConfig", "load_dataset_config"]
