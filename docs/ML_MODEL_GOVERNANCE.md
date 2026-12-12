# ML model governance

One promotion framework, one place for thresholds, one registry.

| What | Where |
|---|---|
| Gate list and thresholds (the single source of truth) | `backend/configs/promotion_gates.yaml` |
| Approval records for that file | `backend/configs/promotion_gates.approvals.json` |
| Framework code | `backend/ml/governance/` (`config`, `gates`, `adapters`, `registry`, CLI) |
| Tables | `backend/app/models/ml_governance.py`, created by `backend/scripts/create_ml_governance_tables.py` |
| Tests | `backend/tests/ml/test_governance_gates.py`, `backend/tests/ml/test_governance_registry.py` |

A model becomes production only through `ml.governance.registry.promote`, and
only when its stored report passes **all 11 gates** under the current,
**approved** gate configuration.

## The 11 gates

Each gate reads one section of an evidence bundle (schema in
`ml/governance/gates.py`) and ends as `pass`, `fail` or `not_evaluated`.
Missing or non-finite input is `not_evaluated`. `not_evaluated` is never a
pass. The verdict is `PASS` only with 11 of 11 `pass`.

| Id | Rule | Thresholds | Input section | Evidence in the report |
|---|---|---|---|---|
| G01_walk_forward_validation | Out-of-sample walk-forward: enough folds, every fold trains strictly before its test window, purge + embargo >= horizon | `min_folds` 3, `min_gap_horizon_multiple` 1.0 | `walk_forward` | folds, gap, overlapping folds, test span |
| G02_leakage_prevention | Timing audit checked >= 1 feature; no feature available after the decision time; no label starting at or before it; abs(placebo IC) below the limit | 0 feature violations, 0 label violations, `max_abs_placebo_ic` 0.02 | `leakage` | features checked, violation counts, placebo IC |
| G03_survivorship_bias_control | Universe is point-in-time and provably contains delisted securities | `require_point_in_time`, `min_delisted_securities` 1 | `universe` | counts, source |
| G04_directional_accuracy | Mean out-of-sample DA >= minimum | **`min_directional_accuracy` 0.54** | `metrics` | DA |
| G05_information_coefficient | Mean out-of-sample IC (Spearman) >= minimum | **`min_information_coefficient` 0.05** | `metrics` | IC |
| G06_ic_consistency | Share of out-of-sample periods with positive IC > minimum | `min_ic_hit_rate` 0.55 | `metrics` | IC hit rate |
| G07_cost_adjusted_performance | Fills at the next session's close; net of costs at a base >= 10 bps per side, cumulative return > 0 and Sharpe > 0; 5 / 25 / 50 bps scenarios reported | `required_execution` next_close, `min_base_cost_bps_per_side` 10, `min_net_cumulative_return` 0, `min_net_sharpe` 0, `required_sensitivity_bps` [5, 25, 50] | `cost` | cost model id, execution, base case, every scenario |
| G08_benchmark_comparison | Net return and Sharpe beat the market benchmark, drawdown no deeper, and a supported edge over the naive (random-walk) benchmark | four `require_*` checks (cannot be switched off) | `benchmark` | both sides of each comparison |
| G09_concentration_limits | Symbol frequency, symbol return share and sector return share within limits | 0.40 / 0.20 / 0.35 | `concentration` | the three values |
| G10_regime_robustness | Correction-regime IC > minimum; share of regimes with positive IC >= minimum | `min_correction_ic` -0.05, `min_regime_positive_fraction` 0.60 | `regimes` | values, regime count |
| G11_robustness_reruns | Enough seed / fold-offset re-runs planned and all ran; each meets the G05 IC minimum and has net Sharpe > 0 | `min_runs` 9, `min_run_net_sharpe` 0 | `robustness` | run count, worst IC, worst Sharpe |

Results built on estimated data carry the flag: `data_flags.estimated`, a
section's own `"estimated": true`, or the research backtest's `estimated`
field. The report shows it overall (`estimated_data`, `estimated_sections`,
`estimated_fields`) and per gate, and it is copied to the version record and
the audit entry. `estimated_data: null` means the evidence did not say. The
flag never turns a gate into a pass; whether estimated data should also
*block* promotion is an owner decision (today it is reported, not blocking).

## Where the thresholds came from

| Threshold | Origin |
|---|---|
| DA >= 0.54, IC >= 0.05 | Deployed auto-promote thresholds (`infra/ml-pipeline-stack.yaml` `PROMOTE_DA_THRESHOLD` / `PROMOTE_IC_THRESHOLD`). Unchanged. |
| placebo IC < 0.02 | `ml/ci_gate.py` invariant |
| IC hit rate > 55%, symbol frequency <= 40%, symbol contribution <= 20%, sector contribution <= 35%, correction IC > -0.05, >= 60% regimes positive, beats SPY return / Sharpe / drawdown | 10-condition research scorecard (`ml/phase9_ic.py`) |
| edge over ARIMA(0,1,0) | `app/services/model_status.py` (was: "not shown to be worse"; a missing test now blocks) |
| 10 bps per side base, 5 / 25 / 50 sensitivity, next-close execution | research backtest methodology (`backend/configs/research_backtest_v1.yaml`) |
| `min_folds` 3, gap >= 1 x horizon, `min_delisted_securities` 1, net return > 0, net Sharpe > 0, `min_runs` 9, per-run Sharpe > 0 | **New in this framework.** Structural minimums; the owner should confirm them. |

Stricter than before: all 11 gates are required (the research scorecard
needed 8 of 10), and the research IC bar of 0.03 does not promote anything
(the production minimum 0.05 does).

## Changing a threshold

1. Edit `backend/configs/promotion_gates.yaml` in a pull request.
2. The loader now raises `UnapprovedThresholdChange` (naming the changed
   keys) everywhere: tests, CI (`python -m ml.governance verify-config`),
   every evaluation, every promotion.
3. The reviewer who approves the change records it in the same pull request:
   `python -m ml.governance approve-config --approved-by <reviewer> --reference <PR url> --summary "<why>"`.
   This appends `{status: approved, config_sha256, approved_by, approved_at,
   reference, threshold_changes, thresholds}` to the approvals file.
4. The first evaluation under the new config writes a `threshold_change`
   entry (old hash, new hash, approval, full thresholds) to the audit log.

Only the newest record counts: restoring an older file needs a new approval.
A record with `status: proposed` lets gates be *evaluated* under that content
but blocks every promotion (`config_approved: false` in reports).

The two production minimums are additionally pinned in
`ml/governance/config.py` (`PRODUCTION_MINIMUMS`). A config that states any
other value raises `ProductionMinimumViolation`, approval record or not, and
`approve-config` refuses it. Moving one therefore takes a code change, a test
change and an approval, all visible in review.

The approvals file is a repo file, so its integrity is git history plus
review. Protect `backend/configs/promotion_gates*` with a CODEOWNERS rule and
branch protection (not set up here: it needs a GitHub handle and repo
settings).

## State: what lives where, and why

| State | Store | Why |
|---|---|---|
| Gates, thresholds, approvals | Repo files | Reviewed, versioned, diffable; a change is a pull request |
| Version records, audit log, production pointer | Database (`ml_model_version_records`, `ml_governance_audit_log`, `ml_production_pointer`) | Transactions make promote / rollback atomic; triggers enforce append-only; the file registry under `ml/registry/` is wiped on every deploy |
| Model artifacts | Object storage (the existing `ML_S3_BUCKET` artifacts bucket; paths in `ml/s3_artifacts.py`) | Large binaries; the version record stores the URI and the artifact's sha256 |

**Version record** (immutable): `version_id`, `model_name`, `artifact_uri`,
`artifact_sha256`, `code_commit`, `data_snapshots`, `config`, `feature_list`,
`gate_framework_version`, `gate_config_sha256`, `gate_verdict`, the full
`gate_report`, `estimated_data`, `record_sha256`. All are required. A version
id is never reused; re-evaluating means registering a new version id.

**Audit log** (append-only): one row per `evaluation`, `promotion`,
`rejection`, `threshold_change`, `rollback`, `edge_sync`, `edge_reconcile`,
`monitoring_report` and each proposal move, with `actor` (who), `trigger`
(what: `admin_api`, `auto_promote`, `workflow`, `cli`), `occurred_at`,
`inputs`, `outcome`, and a hash chain (`prev_hash`, `entry_hash`).

Append-only is enforced three ways:

1. ORM listeners raise `GovernanceImmutableError` on update or delete.
2. Database triggers reject `UPDATE` / `DELETE` (and `TRUNCATE` on
   PostgreSQL) on both tables, including raw SQL. Installed on startup and by
   the migration script (`install_governance_guards`).
3. The hash chain (`python -m ml.governance audit`) shows tampering by someone
   privileged enough to drop a trigger.

A fourth trigger refuses any production-pointer row whose version has no
stored `PASS` verdict, so a direct database write cannot promote a failed
model either.

**Production pointer**: one row per model name. Promotion and rollback write
the audit entry, move the pointer (compare-and-swap on `revision`) and mirror
the legacy `model_versions.promotion_status` column in a single commit. A
crash or a concurrent writer leaves all of it unchanged.

## Rollback

One operation, one of:

```
POST /api/v1/mlops/models/{model_name}/rollback?reason=<why>     (admin)
cd backend && python -m ml.governance rollback --model <name> --actor <who> --reason "<why>"
```

It makes the version that was production immediately before the current one
current again (derived from the audit log: a promotion pushes, a rollback
pops) and writes a `rollback` audit entry with from / to / reason / actor in
the same transaction. A reason is required. With no previous promoted version
it is refused and the refusal is logged. Rollback does not read the gate
config, so it works even when that file is broken. Repeating it steps back
one promotion at a time.

Rollback moves the registry pointer, and with it every serving surface: the
API resolves the pointer on each request, and the Cloudflare KV key the edge
worker reads is rewritten in the same governed operation (see "Serving").

## Serving

The registry's production pointer is the only answer to "which version is
live". `ml/governance/serving.py` `resolve(db, model_name)` returns one of:

| Status | Meaning | What is served |
|---|---|---|
| `governed` | pointer -> version record with a passing stored report, record hash intact, pointer explained by a promotion / rollback audit entry, artifact present and its sha256 equal to the record's | that version |
| `no_pointer` | nothing was ever promoted | nothing |
| `no_version_record`, `gate_report_not_passing`, `record_hash_mismatch`, `pointer_not_audited` | the registry state is not trustworthy | nothing |
| `artifact_missing`, `artifact_hash_mismatch` | the file on this host is absent or is not the promoted artifact | nothing |
| `registry_unavailable` | the database could not be read | nothing |

There is no fallback to the newest file on disk. Model names: `lstm_h{horizon}`
for `/api/v1/predictions` (the same name as the edge key).

* `GET /api/v1/predictions/{symbol}`: resolves the pointer per request (two
  primary-key reads), verifies the artifact hash whenever the file is loaded
  (first use, version change, file change), and adds `served_version_id` and
  `governance` to the response. Anything but `governed` returns the existing
  200 `not_ready` body with `governance.status` saying why. `model_version`
  is now the registry version id. The 1-hour result cache is reused only
  while the pointer still names the version that produced the result.
* `app/services/lstm_prediction_service.py`: loads only the governed
  checkpoint; otherwise its existing untrained path.
* The stored report is not re-evaluated under today's gate config on the
  request path. Promotion did that; a later threshold change reaches serving
  through a proposal, not as a silent outage.

**Edge key.** `ml/governance/edge.py` mirrors the pointer to Cloudflare KV
(`model:<model_name>:production`). Every promote and rollback path (admin
API, auto-promote callback, CLI, proposal execution) goes through
`governed_promote` / `governed_rollback`: the registry operation, then the
KV write with up to 3 attempts, then an `edge_sync` audit entry with the
outcome (`ok`, `failed`, `not_configured`). The auto-promote Lambda no longer
writes KV itself.

A KV write cannot be in the database transaction. When it fails after the
pointer moved: the pointer stays (the promotion was valid), the caller's
result and the log say so, the audit log records it, `edge_status` reports
`pending`, and the worker detects it on its own (it compares the KV version
with the version the origin says it served; on a mismatch it returns the
origin's version, flags `edge.consistent: false` and does not cache).
Repair:

```
cd backend && python -m ml.governance edge-reconcile            # report drift, exit 3 if any
cd backend && python -m ml.governance edge-reconcile --repair --actor <who>
POST /api/v1/mlops/governance/edge/reconcile?repair=true        (admin)
```

Repair rewrites the key from the pointer; it cannot move the pointer.
Client configuration: `CF_ACCOUNT_ID`, `CF_KV_NAMESPACE_ID`, `CF_API_TOKEN`.

## Monitoring

`python -m ml.monitoring run --model <name> [--bundle evidence.json]
[--shadow-history <dir>]` (offline; never scheduled inside the API process)
computes for the live version and stores one immutable row in
`ml_monitoring_reports` plus a `monitoring_report` audit entry:

| Check | Statistic | Threshold source |
|---|---|---|
| `freshness` | age of the newest row per input | `configs/monitoring_thresholds.yaml` |
| `coverage` | share of the expected universe with data | same |
| `data_quality` | open quality events, quarantined items (or `not_exposed`) | same |
| `input_drift` | per-feature PSI (10 quantile bins of the training snapshot) and two-sample KS; a feature drifts only when PSI crosses a band and KS rejects | same |
| `prediction_drift` | PSI + KS on the score distribution | same |
| `realized_quality` | rolling daily cross-sectional Spearman IC, IC hit rate, directional accuracy (`ml.phase9_ic.daily_spearman`, `ml.evaluate.compute_metrics`), judged by the gates' own evaluators G04 / G05 / G06 | `configs/promotion_gates.yaml` |
| `operational` | p95 latency, error rate | `configs/monitoring_thresholds.yaml` |

The monitoring thresholds are provisional (conventional values, not
calibrated on live data) and say so in the file and in every report. Status:
`breach` if any check breaches, `warn` if any warns or could not be evaluated
(missing evidence is never `ok`), else `ok`; `no_live_model` without a
governed version. The shadow scorer (`ml/shadow_scorer.py`,
`ml-shadow-score.yml`) stays the producer of scores and realized daily IC;
`--shadow-history` reads its history files.

A breach never moves the production pointer. It opens a proposal as the
automated identity `monitoring-job` (rollback when a previous promoted
version exists and realized quality or operations breached, retrain for
drift, data_source_change for data health) or adds the report as evidence to
the one already open.

## Change proposals

`ml/governance/proposals.py`. `ml_change_proposals` is the immutable record;
`ml_change_proposal_events` is its append-only history. Status only moves
`opened -> evidence_attached -> approved -> executed`, with `rejected` from
`opened` / `evidence_attached` and `withdrawn` from any non-final state. Any
other move raises `IllegalTransition`. Every move is an audit entry.

| Act | Who |
|---|---|
| open, attach evidence, withdraw own unapproved proposal | anyone, including automation |
| approve, reject, execute | a human only |

"Human" is enforced in four places: `Actor.kind` plus a reserved list of
automation identities in the library (`HumanRequired`); a CHECK constraint on
the events table; the admin API takes the identity from the signed-in admin,
never from the request; the CLI treats any run inside CI (`CI` /
`GITHUB_ACTIONS` set) as automation. What code cannot prove is that the
person holding an admin session or a shell is a person.

Approval needs the required evidence (`promote`: `gate_report`, read from the
registry; `threshold_change`: `config_diff`; others: `justification`).
Executing bypasses nothing: `promote` calls `registry.promote` (11 gates
re-verified under an approved gate config), `rollback` calls
`registry.rollback`, `threshold_change` only verifies that the config on disk
has the proposed hash and an `approve-config` record, `retrain` and
`data_source_change` record a reference to work a person carried out.

```
python -m ml.governance proposal list | show <id>
python -m ml.governance proposal approve|reject <id> --by <person> --reason "<why>"
python -m ml.governance proposal execute <id> --by <person> --reason "<why>" [--reference <ref>]
GET  /api/v1/mlops/governance/proposals[/{id}]                  (admin)
POST /api/v1/mlops/governance/proposals/{id}/approve|reject|execute   (admin)
```

The MLOps page shows the live version, the edge state, the newest report and
the proposals, with Approve / Reject. It has no execute button.

## Lineage

```
python -m ml.governance lineage --model <name> | --version-id <id>
GET /api/v1/mlops/governance/lineage?model=<name> | ?version_id=<id>   (admin)
```

One document: code commit, config, feature list, data snapshots, dataset
manifest, gate report, gate config and its approval, promotions and
rollbacks, proposals and approvals, edge writes, monitoring reports. A
reference that was never recorded is `{"status": "not_recorded"}`. The
dataset manifest slot is a `data_snapshots` entry
`{"id", "kind": "dataset_manifest", "sha256"}`; the hash is required for that
kind and is covered by the record hash.

## Old mechanisms

| Old mechanism | Now |
|---|---|
| `infra/lambdas/ml_auto_promote` own thresholds (code default 0.51 / -0.05, deployed 0.54 / 0.05) | Removed. The Lambda forwards metrics; the backend decides; KV is written only on `promoted: true`. |
| `ml-train-nightly.yml` inline thresholds (0.51 / -0.05) | Removed. Same server-side decision. |
| `POST /internal/ml/runs/{id}/promote` trusted the caller's `promotion_status` | Evaluates the 11 gates server-side; registers staging unless they pass. |
| Admin promote endpoints (`/internal/ml/models/versions/{v}/promote`, `/mlops/models/{name}/promote`, `/rollback`) with no gate | Call `ml.governance.registry`. 409 without a passing report. |
| `ml_metadata_service.promote_model_version` | Removed. |
| `ml/model_registry.py` `promote(production)` / `rollback` | Raise `PromotionNotAllowed`. |
| `ml/pipeline.py` stage 5 auto-promote (no threshold at all) | Removed. |
| `ml/model_evaluator.py` floors 0.50 / -0.10 / -0.5 | Removed; uses the framework minimums; `floor_passed` is the 11-gate verdict. |
| `ml/phase9_ic.py` 10-condition scorecard, `ml/gate_pipeline.py` verdict | Scorecard kept as a research diagnostic; shared thresholds read from the gate config; `verdict: READY` needs a passing 11-gate report. |
| `ml/ci_gate.py` | Also checks the record carries an 11-gate report and READY implies PASS. |
| `ml/free_data_experiment.py` gate (conditions 7 and 8 hardcoded `True`) | 7 and 8 are `None` (not evaluated); `production_candidate` is always `False`. |
| `app/services/model_status.py` (`READY` and 8 of 10) | Needs a passing 11-gate report in the status file. |
| `app/services/model_status.py` `ml_model_promoted()` / `ranker_servable()` decided "promoted" from the committed status file alone | Also need a governed production pointer (`ml.governance.serving`, `governed_pointer_live`). The file can only make a model look less ready. The ranker additionally needs `registry_model_name` in its record. |
| `ml-train-nightly.yml` wrote the Cloudflare KV serving key itself after a `promoted: true` answer | Removed; the workflow has no Cloudflare credentials. The backend writes the key inside the governed promotion (`edge.governed_promote`) and returns `edge_sync`. |
| `ml/model_registry.py` `get_production_model` (returned a stage `production` entry, else the newest staging version) and its use in `/mlops/models`, `/mlops/models/{name}/card`, `/mlops/overview` | Removed. The file registry is staging / archived bookkeeping only; `/mlops/overview` takes production from `model_versions`, which only the governance registry sets to `production`. |
| `ml/phase9_ic.py` `production_candidate` (8 of 10) and `promotion_status.json` | `production_candidate` is always `False` (`research_candidate` carries the 8-of-10 result); the file is `research_status.json` with `research_only: true`. |

### Results produced under the old conventions

The existing research pipelines compute returns in ways the approved backtest
methodology does not allow. The numbers are not changed here; the framework
labels and refuses them:

* `ml/gate_pipeline.py` and `ml/phase9_ic.py` score `close(t+h) - close(t)`:
  the position is entered at the signal bar's own close. The adapter reports
  `execution: signal_close`; G07 requires `next_close`, so it fails.
* They charge 15 bps per side at one cost level. 15 >= the 10 bps base, but no
  5 / 25 / 50 scenarios exist, so G07 is `not_evaluated`.
* `ml/free_data_experiment.py` charges 15 bps on entries only; it can no
  longer mark anything a production candidate.

So every existing research result is `NOT_READY` under this framework until
it is re-run through the research backtest (`ml/research_backtest`,
`gate_payload()`), which `adapters.from_backtest_gate_payload` converts into
the `cost` section, estimated flag included.

## Feeding the gates

```python
from ml.governance import adapters, evaluate
bundle = adapters.merge(
    adapters.from_gate_pipeline(best_summary, robustness, meta, cost_bps_per_side=15.0),
    adapters.from_backtest_gate_payload(backtest_report.gate_payload()),   # cost + estimated
    adapters.universe_evidence(point_in_time=True, n_securities=n, n_delisted=k, source="security_master"),
    {"leakage": {**adapters.timing_audit(rows), "placebo_ic": placebo}},
    {"metrics": {"directional_accuracy": da}},
    {"benchmark": {"naive_benchmark": {"name": "ARIMA(0,1,0)", "edge": edge}}},
)
report = evaluate(bundle)
```

## Workflows

| Workflow | Trigger | Cloud | Change |
|---|---|---|---|
| `ml-tests.yml` | push / PR | none | + `verify-config` step, + auto-promote Lambda tests |
| `ml-gate-weekly.yml` | weekly cron (already there) + manual | reads the PIT panel from S3, records the run | + `verify-config`; run now includes `promotion_gate_report.json`. Never promotes. |
| `ml-train-nightly.yml` | **manual only** (cron stays commented out) | runner hours, S3, production API | inline thresholds removed; backend decides |
| `ml-shadow-score.yml` | cron gated by repo variable `ML_SHADOW_ENABLED` (off) + manual | S3 | unchanged (no promotion logic) |
| `ml-lambda-deploy.yml` | push to `main` touching `infra/lambdas/**` | **deploys Lambda code** | unchanged; any merge that touches `infra/lambdas/**` (tests included) redeploys the Lambdas |
| `ml-worker-deploy.yml` | push to `main` touching `workers/ml-inference/**` | **deploys the edge worker** | unchanged; a merge that touches the worker redeploys it |
| `ml-monitoring.yml` | **manual only** | governance database; S3 read with a shadow model id | new. Runs `python -m ml.monitoring run`. Cannot approve or execute a proposal. |

`ml-tests.yml` also runs `python -m ml.monitoring verify-config`, the whole
`infra/lambdas/tests` directory and the edge worker's unit tests.

## Not done

* Nothing copies a promoted artifact onto the API host. Serving looks for the
  version record's file name in `ml/checkpoints/`; until a deploy step puts it
  there the answer is `artifact_missing` (fail closed), never another file.
* The backend host has no Cloudflare credentials, so an edge write from the
  API is recorded as `not_configured` until the owner provides them or runs
  `edge-reconcile --repair` from a machine that has them.
* The monitoring job has no adapter over the real data-layer tables yet
  (coverage intervals, quality events and quarantine are being built in
  `backend/data/security_master`). It reads `DataHealthSource`
  (`ml/monitoring/interfaces.py`); evidence is handed in as a JSON bundle.
* The app records no per-prediction error count. `operational` uses the
  request ring buffer summary or the prediction logger when given, and says
  `not_recorded` otherwise.
* `app/services/model_status.py` (the committed status JSON) still decides
  the `experimental` label and whether a confidence is shown. It is a second,
  stricter label, not a second source of "which version is live".
* The untrained LSTM fallback in `app/services/lstm_prediction_service.py`
  is unchanged (labelled `model_source="untrained"`).
* No pipeline yet produces a complete evidence bundle: directional accuracy
  for the ranker, a feature / label timing audit, universe proof with delisted
  names and a naive-benchmark test are not emitted by `ml/gate_pipeline.py`.
* Governance state is not mirrored to object storage.

## Proposed infrastructure (not applied)

An S3 bucket with Object Lock (compliance mode) for a daily export of the
audit log and version manifests would make the record tamper-proof against a
database administrator. Storage only, no always-on compute. Sketch, to add to
`infra/ml-pipeline-stack.yaml` after review:

```yaml
  MLGovernanceAuditBucket:
    Type: AWS::S3::Bucket
    DeletionPolicy: Retain
    Properties:
      BucketName: !Sub quanttrade-ml-governance-audit-${AWS::AccountId}
      ObjectLockEnabled: true
      ObjectLockConfiguration:
        ObjectLockEnabled: Enabled
        Rule: { DefaultRetention: { Mode: COMPLIANCE, Years: 7 } }
      VersioningConfiguration: { Status: Enabled }
      PublicAccessBlockConfiguration:
        { BlockPublicAcls: true, BlockPublicPolicy: true, IgnorePublicAcls: true, RestrictPublicBuckets: true }
      BucketEncryption:
        ServerSideEncryptionConfiguration:
          - ServerSideEncryptionByDefault: { SSEAlgorithm: AES256 }
```
