"""Strict canonical adapter (B), immutable manifest (E) and the integrity gate (F) of ``ml.pit_dataset``.

World: ``ml_dataset_fixture``. Two datasets are used:

* FULL   all ten securities, eight signal dates. It holds rows that were dropped
         because a delisting outcome is unavailable, so it is authorized for
         research and NOT for training.
* CLEAN  DIVI, PLAIN, HALT, FAIL, LATE on four signal dates. Nothing is flagged
         and FAIL is a delisted member, so it is authorized for training.

Every "must refuse" test changes one thing and asserts the one refusal it causes.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import date
from types import SimpleNamespace

import pandas as pd
import pytest
from sqlalchemy import text

import ml_dataset_fixture as fx
from app.models.security_master import ImmutableRecordError, RawPriceBar
from ml.pit_dataset import timing
from ml.pit_dataset.adapter import (KEY_COLUMNS, META_COLUMNS, ManifestMismatch, StrictDatasetError, assert_strict,
                                    build_dataset, find_violations, rebuild_from_manifest)
from ml.pit_dataset.config import DatasetConfig, LabelConfig, UniverseConfig
from ml.pit_dataset.features import PRICE_VOLUME_FEATURES, SEC_FUNDAMENTAL_FEATURES, SecFilingSource
from ml.pit_dataset.integrity import (FAIL, NOT_EVALUATED, PASS, RESEARCH_CHECKS, TRAINING_CHECKS,
                                      evaluate_dataset_integrity)
from ml.pit_dataset.manifest import (MANIFEST_SCHEMA, DatasetManifest, DatasetManifestStore,
                                     ManifestIntegrityError)
from ml.pit_dataset.models import DatasetManifestRecord
from ml.pit_dataset.training import DatasetNotAuthorized, research_frame, training_frame
from ml.research_backtest.config import BacktestConfig

D = date
CLEAN_NAMES = ("DIVI", "PLAIN", "HALT", "FAIL", "LATE")
CLEAN_DATES = [D(2024, 5, 13), D(2024, 5, 17), D(2024, 5, 20), D(2024, 5, 22)]


def sec_source(scale: float = 2.0) -> SecFilingSource:
    return SecFilingSource(fx.filing_snapshots({fx.CIK["DIVI"]: 1.0, fx.CIK["PLAIN"]: scale}))


def build(md, dates=None, **kw):
    kw.setdefault("config", fx.CONFIG)
    kw.setdefault("sec_source", sec_source())
    kw.setdefault("git_commit", fx.GIT_COMMIT)
    kw.setdefault("git_dirty", False)
    return build_dataset(md, dates or fx.SIGNAL_DATES, **kw)


def make_env():
    session, engine = fx.make_session()
    world = fx.build_world(session)
    md = fx.service(session, world)
    clean_md = fx.service(session, world, CLEAN_NAMES)
    return SimpleNamespace(session=session, engine=engine, world=world, md=md, clean_md=clean_md,
                           full=build(md), clean=build(clean_md, CLEAN_DATES))


@pytest.fixture(scope="module")
def env():
    e = make_env()
    yield e
    e.session.close()
    e.engine.dispose()


@pytest.fixture
def fresh():
    """A private world for tests that write to the stores."""
    e = make_env()
    yield e
    e.session.close()
    e.engine.dispose()


def strict(env, ds, table=None, availability=None, md=None):
    assert_strict(ds.table if table is None else table, ds.availability if availability is None else availability,
                  md=md or env.md, config=ds.config, feature_names=ds.feature_names, label_column=ds.label_column)


def with_row(ds, source_index: int, **changes):
    """The dataset's frames with one extra row: a copy of row ``source_index`` with ``changes``."""
    row, times = ds.table.iloc[[source_index]].copy(), ds.availability.iloc[[source_index]].copy()
    for k, v in changes.items():
        row[k] = [v]
        if k in times.columns:
            times[k] = [v]
    return (pd.concat([ds.table, row], ignore_index=True), pd.concat([ds.availability, times], ignore_index=True))


# ---------------------------------------------------------------------------
# B. The canonical table
# ---------------------------------------------------------------------------

def test_the_table_is_keyed_by_security_id_and_signal_date_and_carries_no_ticker(env):
    ds = env.full
    features = list(PRICE_VOLUME_FEATURES) + list(SEC_FUNDAMENTAL_FEATURES)
    assert list(ds.table.columns) == KEY_COLUMNS + META_COLUMNS + [ds.label_column] + features
    assert ds.label_column == "fwd_total_return_next_close_h5" and ds.feature_names == tuple(features)
    assert list(ds.availability.columns) == KEY_COLUMNS + features
    assert not ds.table.duplicated(KEY_COLUMNS).any()
    assert ds.keys == sorted(ds.keys, key=lambda k: (k[1], k[0]))
    assert all(s.startswith("QS") for s in ds.table["security_id"])
    assert not any("ticker" in c.lower() or "symbol" in c.lower() for c in ds.table.columns)

    labelled = {}
    for sid, t in ds.keys:
        labelled.setdefault(env.world.name(sid), []).append(t.isoformat()[5:])
    assert labelled == {
        "DIVI": ["05-13", "05-17", "05-20", "05-22", "05-23", "05-24", "05-28", "05-29"],
        "PLAIN": ["05-13", "05-17", "05-20", "05-22", "05-23", "05-24", "05-28", "05-29"],
        "HALT": ["05-17", "05-22", "05-23", "05-24", "05-28", "05-29"],
        "LATE": ["05-22", "05-23", "05-24", "05-28", "05-29"],
        "FAIL": ["05-13", "05-17", "05-20", "05-22", "05-23"],
        "GONE": ["05-13"],
    }
    terminal = ds.table[ds.table["label_includes_terminal"]]
    assert {env.world.name(s) for s in terminal["security_id"]} == {"FAIL"} and len(terminal) == 4
    assert set(terminal["label_terminal_basis"]) == {"final_trading_price"}


def test_every_candidate_that_is_not_a_row_is_counted_and_listed_by_reason(env):
    ds = env.full
    assert ds.exclusion_counts() == {
        "label": {"entry_no_bar": 3, "entry_not_tradable": 1, "exit_not_tradable": 1,
                  "open_quality_exclusion": 2, "terminal_return_unavailable": 4},
        "quality": {"open_quality_exclusion": 13},
        "universe": {"history_ended": 2, "identity_ambiguous": 16, "identity_not_known_on_date": 3,
                     "identity_unresolved": 8, "no_bar_on_signal_date": 2},
    }
    # Nothing disappears: candidates x dates = rows + listed exclusions, with no key in both.
    n_candidates = len(env.world.ids) * len(fx.SIGNAL_DATES)
    assert len(ds.table) + len(ds.excluded) == n_candidates == 88
    excluded_keys = {(e.security_id, e.signal_date) for e in ds.excluded}
    assert len(excluded_keys) == len(ds.excluded) and not excluded_keys & set(ds.keys)
    assert all(e.detail for e in ds.excluded)

    quality = {(env.world.name(e.security_id), e.signal_date.isoformat()[5:]) for e in ds.excluded
               if e.stage == "quality"}
    assert {n for n, _ in quality} == {"QEXC", "GAPP"} and ("GAPP", "05-20") not in quality
    flagged = sorted((env.world.name(e.security_id), e.signal_date.isoformat()[5:], e.reason) for e in ds.flagged)
    assert flagged == [("GONE", "05-17", "terminal_return_unavailable"),
                       ("GONE", "05-20", "terminal_return_unavailable"),
                       ("GONE", "05-22", "terminal_return_unavailable"),
                       ("GONE", "05-23", "terminal_return_unavailable")]


def test_rows_join_features_known_at_the_cutoff_to_labels_from_after_it(env):
    ds, cal = env.full, env.md.calendar
    for row, times in zip(ds.table.to_dict("records"), ds.availability.to_dict("records")):
        t = row["signal_date"]
        close, pre_open = timing.iso(timing.session_close(cal, t)), timing.iso(timing.pre_open(t))
        assert row["entry_session"] == cal.next_session(t) > t
        assert row["exit_session"] == cal.shift(row["entry_session"], 5) <= fx.KNOWLEDGE
        assert row["feature_window_start"] <= t
        for f in ds.feature_names:
            assert pd.isna(row[f]) == (times[f] is None), f
            if times[f] is not None:
                assert times[f] <= close, f
        assert all(times[f] <= pre_open for f in ("accruals", "cfo_to_assets", "asset_growth", "days_since_earn")
                   if times[f] is not None)
    sec = ds.table[ds.table["security_id"].isin([env.world.sid("DIVI"), env.world.sid("PLAIN")])]
    # Members without a validated CIK on their date: 57 member-dates, 22 of them DIVI / PLAIN / FAIL.
    assert sec["accruals"].notna().all() and ds.notes == {"sec_issuer_cik_unresolved": 35}


def test_build_refuses_signal_dates_that_are_not_sessions_distinct_or_known(env):
    for dates, message in (([D(2024, 5, 27)], "not a trading session"),
                           ([D(2024, 5, 20), D(2024, 5, 20)], "distinct"),
                           ([D(2024, 7, 3)], "after the snapshot's knowledge date"),
                           ([], "at least one")):
        with pytest.raises(ValueError, match=message):
            build_dataset(env.md, dates, config=fx.CONFIG, git_commit=fx.GIT_COMMIT, git_dirty=False)


# ---------------------------------------------------------------------------
# B. Strict: raise, do not tolerate
# ---------------------------------------------------------------------------

def test_strict_passes_on_what_the_builder_produced(env):
    strict(env, env.full)
    strict(env, env.clean, md=env.clean_md)


def test_strict_raises_on_a_duplicate_key(env):
    table, availability = with_row(env.full, 0)
    with pytest.raises(StrictDatasetError) as e:
        strict(env, env.full, table, availability)
    assert e.value.codes == ("duplicate_key",)


def test_strict_raises_on_a_row_outside_the_universe_of_its_date(env):
    ds = env.full
    for name, why in (("AMB1", "identity_ambiguous"), ("UNRS", "identity_unresolved"),
                      ("LATE", "identity_not_known_on_date")):
        table, availability = with_row(ds, 0, security_id=env.world.sid(name))       # row 0 is dated 05-13
        with pytest.raises(StrictDatasetError) as e:
            strict(env, ds, table, availability)
        assert e.value.codes == ("outside_universe",) and why in str(e.value)
    # A security the snapshot does not hold at all.
    table, availability = with_row(env.clean, 0, security_id=env.world.sid("GONE"))
    with pytest.raises(StrictDatasetError) as e:
        strict(env, env.clean, table, availability, md=env.clean_md)
    assert e.value.codes == ("outside_universe",) and "not a candidate" in str(e.value)


def test_strict_raises_on_a_feature_timestamp_later_than_its_cutoff(env):
    ds, cal = env.full, env.md.calendar
    t = ds.table["signal_date"].iloc[0]
    one_second_late = timing.iso(timing.session_close(cal, t) + pd.Timedelta(seconds=1))
    availability = ds.availability.copy()
    availability.loc[0, "momentum_20d"] = one_second_late
    with pytest.raises(StrictDatasetError) as e:
        strict(env, ds, availability=availability)
    assert e.value.codes == ("feature_after_cutoff",) and "momentum_20d" in str(e.value)

    # A filing feature that became available at noon: before the close, AFTER its own 09:30 cutoff.
    noon = timing.iso(timing.pre_open(t) + pd.Timedelta(hours=2, minutes=30))
    availability = ds.availability.copy()
    availability.loc[0, "accruals"] = noon
    with pytest.raises(StrictDatasetError) as e:
        strict(env, ds, availability=availability)
    assert e.value.codes == ("feature_after_cutoff",) and "pre_open_0930_et" in str(e.value)
    # The same time is fine for a valuation ratio, whose cutoff is the close.
    availability = ds.availability.copy()
    availability.loc[0, "ep"] = noon
    strict(env, ds, availability=availability)

    availability = ds.availability.copy()
    availability.loc[0, "rsi_14" if not pd.isna(ds.table["rsi_14"].iloc[0]) else "momentum_5d"] = None
    with pytest.raises(StrictDatasetError) as e:
        strict(env, ds, availability=availability)
    assert e.value.codes == ("feature_without_availability",)


def test_strict_raises_on_a_label_whose_window_is_not_fully_in_the_past(env):
    ds = env.full
    # The same rows under a snapshot that knows less: windows ending after 05-30 are not over.
    # (That snapshot also predates the coverage records, so other rules fail too; only the label rule is asserted.)
    earlier = fx.service(env.session, env.world, knowledge=D(2024, 5, 30))
    with pytest.raises(StrictDatasetError) as e:
        strict(env, ds, md=earlier)
    beyond = [v for v in e.value.violations if v.code == "label_window_beyond_knowledge"]
    assert len(beyond) == int((ds.table["exit_session"] > D(2024, 5, 30)).sum()) > 0
    assert all(v.check == "label_timing" for v in beyond)

    table = ds.table.copy()
    table.loc[0, "entry_session"] = table.loc[0, "signal_date"]          # a fill at the signal bar's own close
    with pytest.raises(StrictDatasetError) as e:
        strict(env, ds, table)
    assert e.value.codes == ("label_not_after_signal",)

    table = ds.table.copy()
    table.loc[0, "exit_session"] = env.md.calendar.shift(table.loc[0, "exit_session"], 1)
    with pytest.raises(StrictDatasetError) as e:
        strict(env, ds, table)
    assert e.value.codes == ("label_sessions_mismatch",)


def test_strict_raises_on_a_row_touching_an_open_quality_exclusion(env):
    ds = env.full
    # QEXC is a universe member; its look-back window holds an open fingerprint mismatch.
    # (The copied label is not QEXC's / GAPP's, so ``label_not_reproduced`` is raised as well.)
    table, availability = with_row(ds, 0, security_id=env.world.sid("QEXC"))
    with pytest.raises(StrictDatasetError) as e:
        strict(env, ds, table, availability)
    quality = [v for v in e.value.violations if v.check == "quality_exclusion_compliance"]
    assert {v.code for v in quality} == {"open_quality_exclusion"} and "fingerprint_mismatch" in quality[0].detail
    assert set(e.value.codes) == {"open_quality_exclusion", "label_not_reproduced"}
    # GAPP on 05-13: the look-back is clean, the HOLDING period holds the missing session.
    table, availability = with_row(ds, 0, security_id=env.world.sid("GAPP"))
    with pytest.raises(StrictDatasetError) as e:
        strict(env, ds, table, availability)
    quality = [v for v in e.value.violations if v.check == "quality_exclusion_compliance"]
    assert [v.code for v in quality] == ["open_quality_exclusion"] and "holding period" in quality[0].detail
    assert set(e.value.codes) == {"open_quality_exclusion", "label_not_reproduced"}


def test_strict_raises_on_a_label_the_realized_view_does_not_reproduce(env):
    ds = env.full
    table = ds.table.copy()
    table.loc[2, ds.label_column] = table.loc[2, ds.label_column] + 1e-6
    with pytest.raises(StrictDatasetError) as e:
        strict(env, ds, table)
    assert e.value.codes == ("label_not_reproduced",) and len(e.value.violations) == 1
    # The flag that a label rests on unconfirmed actions is checked as well.
    table = ds.table.copy()
    table.loc[2, "label_rests_on_unconfirmed_actions"] = True
    with pytest.raises(StrictDatasetError) as e:
        strict(env, ds, table)
    assert e.value.codes == ("label_not_reproduced",) and "unconfirmed-action columns" in str(e.value)
    # A row that has no label at all: HALT on 05-20 (zero volume on the entry session).
    halt = ds.table.index[ds.table["security_id"] == env.world.sid("HALT")][0]
    table, availability = with_row(ds, int(halt), signal_date=D(2024, 5, 20))
    table.loc[len(table) - 1, ["entry_session", "exit_session"]] = [D(2024, 5, 21), D(2024, 5, 29)]
    with pytest.raises(StrictDatasetError) as e:
        strict(env, ds, table, availability)
    assert e.value.codes == ("label_not_reproduced",) and "entry_not_tradable" in str(e.value)


def test_a_quality_event_opened_after_the_build_condemns_the_old_rows_under_the_new_snapshot(fresh):
    from data.security_master.quality import QualityEventType, QualityStore

    ds, plain = fresh.clean, fresh.world.sid("PLAIN")
    QualityStore(fresh.session).open_event(
        plain, fx.SOURCE, QualityEventType.FETCH_UNRESOLVED, D(2024, 5, 9), D(2024, 5, 9), known_at=fx.KNOWN_ON,
        reason="fixture: the fetch of this day was never confirmed", evidence={"fixture": True})
    strict(fresh, ds, md=fresh.clean_md)                      # the old snapshot does not see the new event
    newer = fx.service(fresh.session, fresh.world, CLEAN_NAMES)
    assert newer.snapshot_id != fresh.clean_md.snapshot_id
    violations = find_violations(ds.table, ds.availability, md=newer, config=ds.config,
                                 feature_names=ds.feature_names, label_column=ds.label_column)
    assert {v.code for v in violations} == {"open_quality_exclusion"}
    assert len(violations) == int((ds.table["security_id"] == plain).sum())
    rebuilt = build(newer, CLEAN_DATES)
    assert plain not in set(rebuilt.table["security_id"])
    assert rebuilt.exclusion_counts()["quality"] == {"open_quality_exclusion": 4}


# ---------------------------------------------------------------------------
# E. Manifest
# ---------------------------------------------------------------------------

def test_the_manifest_records_everything_that_determined_the_dataset(env):
    ds, body = env.full, env.full.manifest.body
    assert body["schema"] == MANIFEST_SCHEMA
    assert body["snapshot"] == {
        "snapshot_id": env.md.snapshot_id, "knowledge_date": "2024-07-02", "price_source": fx.SOURCE,
        "calendar_ruleset": "nyse-rule-7.2+special-days:v1", "calendar_version": env.md.manifest.calendar_version,
        "universe_name": "ml-dataset-fixture", "n_candidates": 11}
    assert body["config"] == fx.CONFIG.to_dict() and body["config_hash"] == fx.CONFIG.config_hash()
    assert (body["universe"]["version"], body["universe"]["name"]) == ("pit-universe/1.0.0", "pit_identified_tradable")
    assert body["universe"]["outcome_status_counts"] == {"active": 5, "delisted": 2, "unresolved": 1}
    assert [d["n_members"] for d in body["universe"]["per_signal_date"]] == [7, 7, 7, 8, 8, 8, 6, 6]
    assert [f["name"] for f in body["features"]] == list(ds.feature_names)
    assert all(f["availability_rule"] and f["version"] and f["cutoff"] for f in body["features"])
    assert body["label"]["column"] == ds.label_column and body["label"]["horizon_sessions"] == 5
    assert body["label"]["source_view"] == "realized_return_accounting"
    assert body["execution"]["config_version"] == "research-backtest/1.0.0"
    assert (body["execution"]["base_mode"], body["execution"]["base_cost_bps_per_side"]) == ("next_close", 10.0)
    assert body["algorithms"]["git_commit"] == fx.GIT_COMMIT and body["algorithms"]["git_dirty"] is False
    assert "ml/pit_dataset/labels.py" in body["algorithms"]["source_sha256"]
    assert "missing" not in body["algorithms"]["source_sha256"].values()
    assert body["external_inputs"]["sec_filings_sha256"] == sec_source().content_hash()
    assert body["signal_dates"] == [d.isoformat() for d in fx.SIGNAL_DATES]
    assert body["rows"] == {"n_rows": 33, "n_securities": 6, "n_signal_dates": 8, "n_candidate_rows": 88,
                            "n_universe_rows": 57, "n_excluded_rows": 55, "n_rows_with_terminal_label": 4,
                            "n_labels_on_unconfirmed_actions": 0}
    assert body["pit_policy"] == {"version": "pit-policy:2026-12-04.1", "max_unconfirmed_error_bound_per_period": 0.002}
    assert body["exclusions"]["by_stage_and_reason"] == ds.exclusion_counts()
    assert len(body["exclusions"]["flagged"]) == 4
    assert [(q["event_type"], q["start"], q["end"]) for q in body["quality_exclusions"]] == [
        ("fingerprint_mismatch", "2024-05-06", "2024-05-08"), ("missing_session", "2024-05-21", "2024-05-21")]
    assert body["content_hash"] == ds.content_hash == ds.manifest.content_hash
    assert len(ds.manifest.manifest_hash) == 64 and ds.manifest.manifest_hash != ds.content_hash


def test_building_twice_and_rebuilding_from_the_manifest_give_the_same_hashes(env):
    first = env.full.manifest
    again = build(env.md)
    assert (again.content_hash, again.manifest.manifest_hash) == (first.content_hash, first.manifest_hash)
    assert again.manifest.to_json() == first.to_json()

    # From the manifest alone: the snapshot is loaded by id, config and dates come from the manifest.
    rebuilt = rebuild_from_manifest(env.session, DatasetManifest.from_json(first.to_json()), sec_source=sec_source())
    assert (rebuilt.content_hash, rebuilt.manifest.manifest_hash) == (first.content_hash, first.manifest_hash)
    pd.testing.assert_frame_equal(rebuilt.table, env.full.table)
    # A second service over the same pinned snapshot is the same data.
    other = build(fx.service(env.session, env.world))
    assert other.manifest.manifest_hash == first.manifest_hash


def test_changing_any_input_changes_the_manifest_hash(env):
    base = env.full
    changed = {
        "horizon": build(env.md, config=replace(fx.CONFIG, label=LabelConfig(horizon_sessions=4))),
        "universe rule": build(env.md, config=replace(fx.CONFIG, universe=UniverseConfig(min_history_sessions=61))),
        "universe filter": build(env.md, config=replace(fx.CONFIG, universe=UniverseConfig(
            min_history_sessions=60, min_price=45.0))),
        "feature list": build(env.md, config=replace(fx.CONFIG, price_volume_features=("momentum_20d", "rsi_14"))),
        "signal dates": build(env.md, fx.SIGNAL_DATES[:-1]),
        "sec input": build(env.md, sec_source=sec_source(scale=3.0)),
        "no sec input": build(env.md, sec_source=None),
        "git commit": build(env.md, git_commit="f" * 40),
        "dirty tree": build(env.md, git_dirty=True),
        "cost config": build(env.md, execution=BacktestConfig(base_cost_bps_per_side=12.0)),
        "snapshot knowledge date": build(fx.service(env.session, env.world, knowledge=D(2024, 7, 1))),
        "snapshot universe": build(fx.service(env.session, env.world, [n for n in env.world.ids if n != "UNRS"])),
    }
    hashes = {name: ds.manifest.manifest_hash for name, ds in changed.items()}
    assert base.manifest.manifest_hash not in hashes.values()
    assert len(set(hashes.values())) == len(hashes)

    # What alters a row, an availability time or an exclusion also changes the content hash ...
    for name in ("horizon", "universe filter", "feature list", "signal dates", "sec input", "no sec input",
                 "snapshot universe"):
        assert changed[name].content_hash != base.content_hash, name
    # ... what only describes how it was built does not.
    for name in ("git commit", "dirty tree", "cost config", "universe rule", "snapshot knowledge date"):
        assert changed[name].content_hash == base.content_hash, name
    assert changed["universe rule"].manifest.body["config_hash"] != base.manifest.body["config_hash"]
    assert changed["snapshot knowledge date"].snapshot_id != base.snapshot_id


def test_the_content_hash_moves_with_any_cell_and_not_with_the_last_bit_of_a_float(env):
    from ml.pit_dataset.manifest import dataset_content_hash

    ds = env.full
    excluded = [(e.security_id, e.signal_date, e.stage, e.reason) for e in ds.excluded]
    base = dataset_content_hash(ds.table, ds.availability, excluded)
    assert base == ds.content_hash

    table = ds.table.copy()
    table.loc[3, ds.label_column] = table.loc[3, ds.label_column] * (1 + 1e-15)
    assert dataset_content_hash(table, ds.availability, excluded) == base
    table.loc[3, ds.label_column] = table.loc[3, ds.label_column] + 1e-6
    assert dataset_content_hash(table, ds.availability, excluded) != base
    availability = ds.availability.copy()
    availability.loc[3, "momentum_5d"] = "2024-05-13T20:00:01+00:00"
    assert dataset_content_hash(ds.table, availability, excluded) != base
    assert dataset_content_hash(ds.table, ds.availability, excluded[:-1]) != base
    assert dataset_content_hash(ds.table.iloc[:-1], ds.availability.iloc[:-1], excluded) != base
    assert dataset_content_hash(ds.table, ds.availability, list(reversed(excluded))) == base


def test_a_rebuild_that_does_not_reproduce_the_manifest_is_refused(env):
    manifest = env.full.manifest
    with pytest.raises(ManifestMismatch, match="SEC filing frames"):
        rebuild_from_manifest(env.session, manifest, sec_source=sec_source(scale=3.0))
    with pytest.raises(ManifestMismatch, match="SEC filing frames"):
        rebuild_from_manifest(env.session, manifest)
    edited = manifest.with_changes(content_hash="0" * 64)
    assert edited.manifest_hash != manifest.manifest_hash and manifest.content_hash == env.full.content_hash
    with pytest.raises(ManifestMismatch, match=r"section\(s\) \['content_hash'\] differ"):
        rebuild_from_manifest(env.session, edited, sec_source=sec_source())
    other_costs = manifest.body["execution"]
    other_costs["config_hash"] = "0" * 16
    with pytest.raises(ManifestMismatch, match="execution config on disk"):
        rebuild_from_manifest(env.session, manifest.with_changes(execution=other_costs), sec_source=sec_source())
    with pytest.raises(KeyError, match="no snapshot"):
        rebuild_from_manifest(env.session, manifest.with_changes(
            snapshot={**manifest.body["snapshot"], "snapshot_id": "0" * 64}), sec_source=sec_source())
    with pytest.raises(ManifestIntegrityError, match="unknown manifest schema"):
        DatasetManifest.from_json('{"schema": "something-else"}')


def test_manifests_are_stored_append_only(fresh):
    store, manifest = DatasetManifestStore(fresh.session), fresh.full.manifest
    assert store.save(manifest) is True and store.save(manifest) is False
    assert store.save(fresh.clean.manifest) is True
    loaded = store.load(manifest.manifest_hash)
    assert loaded == manifest and loaded.to_json() == manifest.to_json()
    assert store.for_snapshot(fresh.md.snapshot_id) == [manifest.manifest_hash]
    with pytest.raises(KeyError, match="no dataset manifest"):
        store.load("0" * 64)

    row = fresh.session.get(DatasetManifestRecord, manifest.manifest_hash)
    assert (row.content_hash, row.snapshot_id, row.n_rows, row.knowledge_date, row.config_version) == (
        manifest.content_hash, fresh.md.snapshot_id, 33, fx.KNOWLEDGE, "pit-dataset/1.0.0")
    row.n_rows = 1
    with pytest.raises(ImmutableRecordError, match="append-only"):
        fresh.session.flush()
    fresh.session.rollback()
    store.save(manifest)
    fresh.session.delete(fresh.session.get(DatasetManifestRecord, manifest.manifest_hash))
    with pytest.raises(ImmutableRecordError, match="append-only"):
        fresh.session.flush()
    fresh.session.rollback()

    # A row changed behind the ORM's back is detected on load.
    store.save(manifest)
    fresh.session.execute(text("UPDATE ml_dataset_manifests SET manifest = replace(manifest, 'next_close', "
                               "'same_close') WHERE manifest_hash = :h"), {"h": manifest.manifest_hash})
    fresh.session.expire_all()
    with pytest.raises(ManifestIntegrityError, match="the row was altered"):
        store.load(manifest.manifest_hash)


def test_the_manifest_exposes_one_lineage_reference(env):
    manifest = env.clean.manifest
    ref = manifest.lineage_reference()
    assert ref["dataset_manifest_hash"] == manifest.manifest_hash
    assert ref["dataset_content_hash"] == manifest.content_hash == env.clean.content_hash
    assert (ref["snapshot_id"], ref["knowledge_date"]) == (env.clean_md.snapshot_id, "2024-07-02")
    assert (ref["label"], ref["git_commit"], ref["n_rows"]) == ("fwd_total_return_next_close_h5", fx.GIT_COMMIT,
                                                                 len(env.clean.table))
    assert set(ref) >= {"universe_version", "label_version", "feature_set_version", "execution_config_version",
                        "execution_config_hash", "calendar_version", "config_version", "dataset_manifest_schema",
                        "pit_policy_version"}
    import json
    assert json.loads(json.dumps(ref)) == ref                 # plain JSON, safe to store in a lineage record


# ---------------------------------------------------------------------------
# F. Integrity gate and the trainer entry point
# ---------------------------------------------------------------------------

def statuses(report) -> dict:
    return {c.id: c.status for c in report.checks}


def test_the_clean_dataset_is_authorized_for_training_and_the_trainer_entry_releases_it(env):
    ds = env.clean
    report = evaluate_dataset_integrity(ds, ds.manifest, env.clean_md)
    assert list(statuses(report)) == list(TRAINING_CHECKS) and set(statuses(report).values()) == {PASS}
    assert (report.authorized_for_research, report.authorized_for_training, report.level) == (True, True, "training")
    assert report.check("survivorship").observed["n_delisted"] == 1
    assert report.check("feature_timing").observed["features_checked"] >= 20
    assert (report.manifest_hash, report.content_hash) == (ds.manifest.manifest_hash, ds.content_hash)

    frame = training_frame(ds, ds.manifest, env.clean_md)
    assert frame.level == "training" and frame.manifest_hash == ds.manifest.manifest_hash
    assert frame.lineage == ds.manifest.lineage_reference()
    assert list(frame.X.columns) == list(ds.feature_names) and frame.X.index.names == KEY_COLUMNS
    assert frame.y.name == ds.label_column and len(frame.X) == len(frame.y) == len(ds.table)
    assert frame.y.notna().all() and frame.X.index.is_unique
    assert not set(frame.X.columns) & {ds.label_column, "entry_session", "exit_session", "exit_bar_date"}


def test_research_and_training_are_two_levels_and_dropped_delisting_outcomes_block_training(env):
    ds = env.full
    report = evaluate_dataset_integrity(ds, ds.manifest, env.md)
    assert {c: statuses(report)[c] for c in RESEARCH_CHECKS} == {c: PASS for c in RESEARCH_CHECKS}
    assert statuses(report)["terminal_outcomes_resolved"] == FAIL and statuses(report)["survivorship"] == PASS
    assert (report.authorized_for_research, report.authorized_for_training, report.level) == (True, False, "research")
    assert report.check("terminal_outcomes_resolved").observed["flagged_rows"] == 4
    assert set(TRAINING_CHECKS) > set(RESEARCH_CHECKS)
    assert report.to_dict()["level"] == "research" and len(report.to_dict()["checks"]) == 9

    with pytest.raises(DatasetNotAuthorized) as e:
        training_frame(ds, ds.manifest, env.md)
    assert e.value.level == "training" and "terminal_outcomes_resolved: fail" in str(e.value)
    assert e.value.report.level == "research"
    released = research_frame(ds, ds.manifest, env.md)
    assert released.level == "research" and len(released.X) == 33


def test_a_universe_that_cannot_show_inactive_members_is_not_authorized_for_training(env):
    survivors = fx.service(env.session, env.world, ("DIVI", "PLAIN", "HALT"))
    ds = build(survivors, CLEAN_DATES)
    report = evaluate_dataset_integrity(ds, ds.manifest, survivors)
    check = report.check("survivorship")
    assert check.status == FAIL and "it cannot be shown that inactive members are included" in check.reasons[0]
    assert check.observed["n_delisted"] == 0
    assert (report.authorized_for_research, report.authorized_for_training) == (True, False)
    with pytest.raises(DatasetNotAuthorized, match="survivorship: fail"):
        training_frame(ds, ds.manifest, survivors)


@pytest.mark.parametrize("case,failing", [
    ("duplicate key", "key_integrity"),
    ("row outside the universe", "universe_membership"),
    ("feature after its cutoff", "feature_timing"),
    ("label at the signal close", "label_timing"),
    ("row on an open quality exclusion", "quality_exclusion_compliance"),
    ("table edited after the build", "snapshot_consistency"),
    ("another snapshot", "snapshot_consistency"),
    ("unnamed code", "reproducible_code"),
    ("dirty tree", "reproducible_code"),
])
def test_a_dataset_that_fails_a_check_cannot_be_trained_on(env, case, failing):
    ds, md, manifest = env.clean, env.clean_md, env.clean.manifest
    table, availability = ds.table.copy(), ds.availability.copy()
    if case == "duplicate key":
        table, availability = with_row(ds, 0)
    elif case == "row outside the universe":
        table.loc[0, "security_id"] = availability.loc[0, "security_id"] = env.world.sid("LATE")   # 05-13: not known yet
    elif case == "feature after its cutoff":
        availability.loc[0, "momentum_5d"] = "2024-05-14T20:00:00+00:00"                          # tomorrow's close
    elif case == "label at the signal close":
        table.loc[0, "entry_session"] = table.loc[0, "signal_date"]
    elif case == "row on an open quality exclusion":
        md = env.md                                           # the full snapshot holds QEXC
        ds = env.full
        table, availability = with_row(ds, 0, security_id=env.world.sid("QEXC"))
        manifest = ds.manifest
    elif case == "table edited after the build":
        table.loc[0, ds.label_column] = 0.25
    elif case == "another snapshot":
        md = fx.service(env.session, env.world, CLEAN_NAMES, knowledge=D(2024, 7, 1))
    elif case == "unnamed code":
        manifest = build(env.clean_md, CLEAN_DATES, git_commit="unknown").manifest
    elif case == "dirty tree":
        manifest = build(env.clean_md, CLEAN_DATES, git_dirty=True).manifest
    tampered = replace(ds, table=table, availability=availability)

    report = evaluate_dataset_integrity(tampered, manifest, md)
    assert report.check(failing).status == FAIL and report.check(failing).reasons, statuses(report)
    assert report.authorized_for_training is False
    with pytest.raises(DatasetNotAuthorized) as e:
        training_frame(tampered, manifest, md)
    assert f"{failing}: fail" in str(e.value)
    if failing in RESEARCH_CHECKS:
        assert report.authorized_for_research is False and report.level == "none"
        with pytest.raises(DatasetNotAuthorized):
            research_frame(tampered, manifest, md)
    else:
        assert report.authorized_for_research is True


def test_what_cannot_be_checked_is_not_evaluated_and_authorizes_nothing(env):
    ds = env.clean
    blind = evaluate_dataset_integrity(ds, ds.manifest, None)
    assert {statuses(blind)[c] for c in ("key_integrity", "universe_membership", "feature_timing", "label_timing",
                                         "snapshot_consistency", "quality_exclusion_compliance", "survivorship")} \
        == {NOT_EVALUATED}
    assert (blind.authorized_for_research, blind.authorized_for_training, blind.level) == (False, False, "none")
    assert blind.evidence == {}
    with pytest.raises(DatasetNotAuthorized):
        research_frame(ds, ds.manifest, None)

    no_manifest = evaluate_dataset_integrity(ds, None, env.clean_md)
    assert statuses(no_manifest)["snapshot_consistency"] == NOT_EVALUATED
    assert statuses(no_manifest)["reproducible_code"] == NOT_EVALUATED and no_manifest.level == "none"
    with pytest.raises(DatasetNotAuthorized):
        training_frame(ds, None, env.clean_md)

    # A dataset with no feature value at all: the timing rule has nothing to pass on.
    empty = replace(ds, table=ds.table.assign(**{f: float("nan") for f in ds.feature_names}),
                    availability=ds.availability.assign(**{f: None for f in ds.feature_names}))
    report = evaluate_dataset_integrity(empty, ds.manifest, env.clean_md)
    assert statuses(report)["feature_timing"] == NOT_EVALUATED and report.authorized_for_research is False


def test_stores_altered_after_the_snapshot_fail_snapshot_consistency(fresh):
    ds, md = fresh.clean, fresh.clean_md
    assert evaluate_dataset_integrity(ds, ds.manifest, md).level == "training"
    bar = (fresh.session.query(RawPriceBar).filter_by(security_id=fresh.world.sid("PLAIN"))
           .order_by(RawPriceBar.id.desc()).first())
    fresh.session.execute(text("UPDATE security_raw_price_bars SET close = close + 1 WHERE id = :i"), {"i": bar.id})
    fresh.session.expire_all()
    report = evaluate_dataset_integrity(ds, ds.manifest, md)
    check = report.check("snapshot_consistency")
    assert check.status == FAIL and "no longer reproduce the snapshot" in check.reasons[0]
    with pytest.raises(DatasetNotAuthorized, match="snapshot_consistency: fail"):
        training_frame(ds, ds.manifest, md)


def test_the_legacy_label_or_any_other_column_is_refused_as_a_training_target(env):
    ds = env.clean
    with pytest.raises(ValueError, match="legacy label kept for comparison only"):
        training_frame(ds, ds.manifest, env.clean_md, target="legacy_same_close_log_return")
    with pytest.raises(ValueError, match="canonical target"):
        training_frame(ds, ds.manifest, env.clean_md, target="momentum_20d")
    assert training_frame(ds, ds.manifest, env.clean_md, target=ds.label_column).level == "training"
