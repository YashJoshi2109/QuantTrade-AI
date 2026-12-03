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

Tables: app/models/security_master.py, created by scripts/create_security_master_tables.py.
Submodules are imported explicitly (``from data.security_master.registry import ...``)
so importing ``data`` does not pull in SQLAlchemy models.
"""
