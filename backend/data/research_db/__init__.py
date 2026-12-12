"""The Research DB: a logical database separate from the production one.

    Production DB   users, subscriptions, watchlists, application records,
                    copilot metadata, approved predictions, ML governance
    Research DB     security master, raw OHLCV versions, corporate action
                    ledger, rename reconciliation, point-in-time tables
                    (coverage, quality events, action verifications,
                    snapshots), backfill work plan; later the dataset manifests

Both may live on one physical PostgreSQL instance. They are never the same
logical database, and this package is the only way offline code gets a
connection to the research one:

* ``data.research_db.identity``  compare two database URLs (host, port, name)
* ``data.research_db.config``    ``RESEARCH_DATABASE_URL`` and worker settings
* ``data.research_db.guard``     the refusals (same database, production
                                 tables present, non-research model in a
                                 research session, research store on the
                                 production database)
* ``data.research_db.session``   the research engine and session factory
* ``data.research_db.registry``  which table sets belong to the Research DB
* ``data.research_db.schema``    ``create_research_schema`` and the status report

The web application imports none of this (``tests/data/test_research_db_schema.py``
and ``tests/data/test_pit_seam_governance.py``). The production host does not
need ``RESEARCH_DATABASE_URL``.

Importing this package imports nothing else; import the submodule you need.
"""
