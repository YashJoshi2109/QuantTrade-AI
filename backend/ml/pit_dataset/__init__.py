"""Canonical point-in-time ML dataset: universe, features, labels, manifest, integrity gate.

Offline research code. It reads only through one pinned snapshot of the
point-in-time market data service (``data.security_master.market_data``), by
security ID:

    universe    who was an identified, tradable member on a signal date, as known that day
    features    built from the predictive information view only (what was knowable at the cutoff)
    labels      built from the realized-return accounting view only (next session close to exit close)
    adapter     the one strict builder of the (security_id, signal_date) modelling table
    manifest    what determined a dataset, a content hash and a manifest hash; stored append-only
    integrity   pass / fail / not_evaluated per rule, research and training authorization,
                and the evidence for governance gates G02 and G03
    training    the entry point that refuses a dataset without the required authorization
    sectors     point-in-time sector of a security (SIC as filed), capped at the snapshot's knowledge date

Nothing here is imported by the web request path (``app/``), starts a job,
touches a scheduler or reads the network; tests enforce the import boundary.
The legacy loaders in ``ml.dataset`` / ``ml.data_pipeline`` are ticker-keyed
and NOT point-in-time; they are unchanged and are not used by this package.

Submodules are imported explicitly (``from ml.pit_dataset.adapter import build_dataset``);
this ``__init__`` imports none of them, so importing the package is free.
"""

__all__ = ["adapter", "config", "features", "integrity", "labels", "manifest", "models", "sectors", "timing",
           "training", "universe"]
