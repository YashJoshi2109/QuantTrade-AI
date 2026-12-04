"""Security master: immutable security IDs and point-in-time history (offline pipeline).

Modules
-------
identifiers        boundary dataclass/protocol for identifier mappings from discovery
registry           ID allocation, dated mappings, (identifier, as-of) resolution
fingerprint        first-20-raw-bars fingerprint (secondary validation only)
raw_prices         append-only, versioned raw price bars
corporate_actions  versioned corporate actions with effective and knowledge dates
returns            point-in-time total returns derived on read
status             history-status classification with evidence, terminal return, universe query
trading_calendar   the pipeline's one trading calendar, with a recorded source per special day
quality            coverage intervals and typed data-quality events (append-only), coverage query
action_reconcile   reported corporate actions against the actions the prices imply
snapshot           immutable snapshot manifests (high-water marks + hashes) and pinned reads
market_data        point-in-time service: predictive view (features) and realized return (labels)
pit_policy         versioned thresholds (confirmable multiple, unconfirmed error bound limit)
data_health        freshness / coverage / quality in the shape the monitoring job reads

Tables: app/models/security_master.py, created by scripts/create_security_master_tables.py.
        app/models/pit_data.py, created by scripts/create_pit_data_tables.py.
Submodules are imported explicitly (``from data.security_master.registry import ...``)
so importing ``data`` does not pull in SQLAlchemy models.
"""
