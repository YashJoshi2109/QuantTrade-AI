# Copilot: a cheaper answer model for free users

Status: built, switched OFF. With no new configuration the chat behaves exactly as before.

## Decision

Paid users (and admins) keep today's answer model (`COPILOT_MODEL_ANTHROPIC`, default `claude-sonnet-5`) and
today's fallback chain. Free and signed-out users get a cheaper direct-Anthropic model, intended to be
`claude-haiku-5-5`, to lower cost. For a typical answer (3 model calls, about 12,000 input and 900 output
tokens) the list-price cost is about 3.3 cents on Sonnet 5 ($2 / $10 per million tokens) and about 0.17 cents
on Haiku 5.5 ($0.10 / $0.50; Haiku 5.5 costs more above 100K-token prompts, Copilot prompts are far below).

Accuracy for free users must not silently degrade. Answers are grounded by tool calls and then checked by the
numeric citation check (`copilot/postcheck.py`); the cheaper model has to keep passing it. So the switch is
measured before it starts (evaluation harness), rolled out in steps, watched (admin table), stopped
automatically if it degrades (brake), and reversible (unset one variable).

## Settings (repository variables, read at call time, blank = unset)

| Variable | Meaning | Default |
|---|---|---|
| `COPILOT_FREE_MODEL` | direct-Anthropic model id for free and signed-out users | unset: feature off |
| `COPILOT_FREE_MODEL_ROLLOUT` | 0-100, share of free users who get it | 0 (setting the model alone changes nothing) |
| `COPILOT_FREE_FALLBACK` | `paid`: when the free model fails, the normal chain answers. `none`: only the free model is tried | `paid` |
| `COPILOT_FREE_MODEL_DEEP` | `0` keeps free users who can reach the deep tier on the deep chain | on |
| `COPILOT_FREE_MODEL_MAX_TOKENS` | exact output cap (answer + thinking tokens) of the free model only, 512 to 16384 (junk: the default with one warning); it can lower as well as raise. **A low value truncates answers**: the model's thinking tokens count against it, and the brake counts empty or truncated answers as failures, so a value that is too low trips the brake | 3072 |

`deploy.yml` passes them through like `COPILOT_BEDROCK`: an unset variable writes nothing to `.env`.

## How a request is routed

`copilot/plan_routing.py: decide(model_tier, user_tier, user_id, anon_id, is_eval)` is the one place that
chooses the chain. "Paid" is the Copilot's own definition: `GuardContext.tier` from `api/ai_quota.resolve_tier`
(admin, then admin plan override, then Stripe entitlement via `billing_service.is_premium`).
When the billing or account-controls lookup raises, `resolve_tier` logs one WARNING and returns `unknown`, never `free`:
a paying user is not sent to the free model by a database blip. Every other consumer treats `unknown` as `free`
(`ai_guard.effective_tier`): per-tier limits and daily limits (`tier_limits`, `feature_limit`, `limits_for`), the
usage summary and quota error text, deep-tier access (`_deep_model_allowed`), rerank tiers, the account fact, the
`/copilot/usage` tier, the pro-alert check (`in (pro, admin)`). Only `plan_routing.decide` keeps today's chain for it.

| Plan (`GuardContext.tier`) | Feature off, or rollout 0 | In rollout | Out of rollout / brake open |
|---|---|---|---|
| `pro`, `admin` | today's chain | today's chain | today's chain |
| `free`, `anon` | today's chain (bucket `free_control`) | free model first, then today's chain (`paid`) or nothing (`none`) | today's chain (bucket `free_control`) |
| `eval`, `system`, `unknown`, no tier | today's chain | today's chain | today's chain |

The same holds on every tier (fast, standard, deep): "today's chain" is `router.tier_candidates(tier)`. Rules:

* Assignment is a hash of a stable id (`user:<id>`, or `anon:<visitor id>` for signed-out users), never an IP.
  A user never flips between models, and raising the rollout only adds users. A signed-out request with no id
  is only given the free model at rollout 100.
* The free model is only used if the direct Anthropic API is configured and its list price for a typical answer
  is not above the tier's normal first model. Free users are never routed to a more expensive model than paid
  users on any tier.
* The fast tier (site help, account, education, quote lookups) is Haiku 4.5 (`claude-haiku-4-5-20251001`,
  $1 / $5) for everyone today. Haiku 5.5 is cheaper, so free users in the rollout get it there too.
* Deep tier: free users cannot reach it today (`COPILOT_DEEP_MODEL_TIERS` defaults to `pro,admin`, and the
  router drops deep to standard for them). If an operator adds `free` there, they get the free model first
  unless `COPILOT_FREE_MODEL_DEEP=0`.
* Tool definitions, the system prompt, the post-check, quotas and daily limits are untouched.

### Request shape for the free model

`bedrock_client` model traits: Haiku 5.5 rejects sampling parameters (`accepts_sampling` false), gets an
explicit `output_config.effort` (`COPILOT_EFFORT`, default low), and, like the rest of the 5.5 family in
`services/llm/bedrock.py`, thinks by default, so its output cap gets the same headroom as Sonnet 5.5
(`COPILOT_FREE_MODEL_MAX_TOKENS`, default 3072; new `thinking_by_default`). Whether 3072 is enough for Haiku 5.5's
thinking plus answer is not known: the live evaluation validates it (row "Empty or truncated answers"). Prompt caching is per provider and per
model (the engine's rejected-model set), so the free model keeps its own cache breakpoints.

## Telemetry

With `COPILOT_FREE_MODEL` unset nothing new is written: no extra trace fields, no plan keys in the route event, no
brake recording. With it set, each answer records `plan_bucket` (`paid` / `free_model` / `free_control`), the model
that answered (`answered_by`), `fallback`, `postcheck_ok` and `truncated` (the answer was empty or cut by the token
cap) in the `copilot.trace` log line, and `plan_bucket`, `fallback_used`, `truncated` as three new columns of
`copilot_route_events` (added at startup by `ensure_copilot_route_event_columns` with a 3 s `lock_timeout`, retried on
the next start; no Alembic). If the columns are missing the route-event sink drops them and retries once, with one
WARNING per process: the event is never lost. The admin AI page (`/admin/ai`, card "Free-user model rollout", API
`GET /admin/ai/plan-routing`) shows, for the last 24 hours, per bucket and model: answers, post-check pass rate,
median latency, fallbacks, empty or cut answers, estimated cost, cost per answer, and the brake.

## The brake

`copilot/free_brake.py`, constants named at the top. Failures of the free model: hard errors (provider error, model
refusal, failover to the fallback), empty or truncated answers, post-check failures. A correct canned or policy refusal
never reaches it; answers where the post-check does not apply (site help) are left out of the pass-rate denominator
in both groups (their errors and truncations still count).

**Sample and how long it takes to fill.** The free-model sample is its latest 60 answers from the last 7 days, the
control sample its latest 300 (a count window; a "last hour" window would never fill at low volume). The first look
needs 30 free-model answers and the confirmation 30 more, so the earliest trip comes after 60 answers:

| Free-model answers a day | 30 answers (first look) | 60 answers (earliest trip) |
|---|---|---|
| 20 | 1.5 days | 3 days |
| 100 | 7 hours | 14 hours |
| 500 | 1.4 hours | 3 hours |

This is the one statement of those times; the simulation below shows the effect on detection.

**Condition**, checked after every free-model answer, needs 30 free-model answers:

* hard-error rate above 10%; or
* relative: one-sided pooled two-proportion z-test that the free model fails more than the control at 99%
  confidence (z > 2.326) and the observed gap is at least 5 points. Control = free users still on the normal chain
  (needs 30 answers). At rollout 100 there is no same-model control, so the stored pre-rollout baseline is used (the
  last free-control failure rate recorded with at least 30 answers, with its n and date, kept in Redis); or
* absolute floor when the relative check cannot run ("relative check skipped: control n=X", or no stored baseline):
  pass rate below 85%. The reason is shown on the card and the status probe.

**Confirmation.** The first time the condition holds it only starts a confirmation. The brake then needs 30 FRESH
free-model answers (recorded afterwards, an independent sample) on which the condition holds again at 98% (z > 2.054).
A condition that fails on the fresh sample, or an unfinished confirmation after 7 days, is dropped. This is what keeps
the false-trip rate low when the brake looks after every answer, around the clock.

**Cool-off** grows with repeated trips: 30 minutes, 2 hours, 6 hours; the fourth trip keeps the free model off until
an operator resets it. The trip count resets after 24 hours without a trip. Trips are counted atomically in Redis
(WATCH / MULTI compare-and-set on the stored state), so two workers tripping together advance one stage, not two.

**Fail safe.** If the brake state cannot be read (Redis unreachable since the process started, or not read for 30
minutes) free users are routed to today's chain and the admin card and status probe say "brake state unavailable". A
restart during an outage therefore never silently re-enables a model that was held off. Routing reads in-process state
only, so a request never waits on Redis.

**Operator reset.** `POST /api/v1/admin/ai/plan-routing/reset-brake` with a reason (admin only, audited as
`ai.free_brake_reset`) clears the trip count, a cool-off or a permanent hold in Redis and in the process that serves
the call; other workers follow within 10 seconds. Example (the token is a placeholder: use your own admin session
token and never paste a real one into a ticket or a chat):

```
curl -X POST https://<your-host>/api/v1/admin/ai/plan-routing/reset-brake \
  -H "Authorization: Bearer <ADMIN_TOKEN>" -H "Content-Type: application/json" \
  -d '{"reason": "Haiku regression fixed in the prompt, re-enabling"}'
```

If Redis cannot be written the call answers 503 ("nothing was changed") and the failed attempt is audited as
`ai.free_brake_reset_failed`; it never reports success. Changing `COPILOT_FREE_MODEL` or
`COPILOT_FREE_MODEL_ROLLOUT` and redeploying also lifts a permanent hold.

**A permanent hold is also kept in the audit log.** When the brake goes permanent it writes an append-only
`admin_audit_log` row (`ai.free_brake_held`, actor 0). If the Redis state key is ever missing, a background refresh
(never the request path) looks for the latest of that row and a reset row (`ai.free_brake_reset`): if the hold is the
latest, it is restored and written back to Redis; if a reset came later, or there is no row, the brake reads armed.

**Stored baseline.** The pre-rollout baseline (used at rollout 100) is kept with its n and date, and is only stored
when built from at least 100 answers. If it is older than 30 days or has under 100 answers the rollout-100 check uses
the absolute floor only, and the admin card says "baseline stale".

### Simulated false-trip rate and power

`python tests/copilot/brake_sim.py 400` runs the real `record` / `evaluate` / staging code on a simulated clock for
7 days (an evaluation after every free-model answer, Poisson arrivals, seeded), 400 weeks per cell. The control stream
is the rest of the free users: control a day = free-model answers a day x (100 - rollout) / rollout; at rollout 100 the
stored baseline is used. Equal true failure rates in both groups, so every trip is a false one:

| Free-model answers/day | Rollout | Control/day | True failure rate | False trips per week | P(any false trip in a week) | P(permanent off in a week) |
|---|---|---|---|---|---|---|
| 20 | 5% | 380 | 3% | 0.007 | 0.7% | 0 of 400 |
| 20 | 5% | 380 | 10% | 0.003 | 0.3% | 0 of 400 |
| 20 | 5% | 380 | 20% | 0.007 | 0.7% | 0 of 400 |
| 100 | 25% | 300 | 3% | 0.048 | 4.5% | 0 of 400 |
| 100 | 25% | 300 | 10% | 0.033 | 3.3% | 0 of 400 |
| 100 | 25% | 300 | 20% | 0.030 | 2.8% | 0 of 400 |
| 500 | 100% | baseline | 3% | 0.033 | 3.3% | 0 of 400 |
| 500 | 100% | baseline | 10% | 0.045 | 4.5% | 0 of 400 |
| 500 | 100% | baseline | 20% | 0.043 | 4.3% | 0 of 400 |

Permanent off needs four trips in a week with the cool-offs running; none occurred in 3,600 simulated weeks (the 95%
upper bound per cell with 400 weeks is 0.75%). The unit test asserts at most 1% permanent off and at most 12% any
false trip per week on a smaller sample. A false trip costs one 30-minute pause on the cheaper model.

Power with a real gap (free model truly fails 15 or 20 points more than a 10% control):

| Free-model answers/day | Rollout | 15-point gap: trips within the week | median day of first trip | 20-point gap: trips within the week | median day |
|---|---|---|---|---|---|
| 20 | 5% | 85% | 3.8 | 98% | 3.2 |
| 100 | 25% | 100% | 0.9 | 100% | 0.7 |
| 500 | 100% | 100% | 0.15 | 100% | 0.13 |

At 20 answers a day the brake is slow by nature (see the fill times above): a regression can run for days at that
rollout. Raise the rollout in steps and watch the card.

## Rollout plan

1. Run the evaluation below (live, from the production container). Do not continue unless the pass bar passes.
2. Set `COPILOT_FREE_MODEL=claude-haiku-5-5` and `COPILOT_FREE_MODEL_ROLLOUT=5`, redeploy.
3. Watch the admin card **daily** at 5%: post-check pass rate of `free_model` vs `free_control`, fallbacks, empty or
   cut answers, latency, cost, and the brake line. At 5% the brake needs about three days to fill (table above), so do
   not rely on it alone.
4. Raise to 25, watch daily, then plan 100.
5. **Before going to 100, check the baseline is fresh** (the card must not say "baseline stale"; the pre-rollout
   control needs at least 100 answers and under 30 days of age). At 100 there is no same-model control, so a stale
   baseline leaves only the absolute floor.

## Turn it off

Unset `COPILOT_FREE_MODEL` or set `COPILOT_FREE_MODEL_ROLLOUT=0`, then redeploy. Everyone is back on the normal
chain on the next request. (The brake does this by itself for 30 minutes when it trips.)

## Evaluation harness

`backend/app/services/copilot/modeleval.py`, command `backend/scripts/eval_copilot_models.py`, 57 questions in
`backend/tests/fixtures/copilot_model_eval.jsonl`: single quote, fundamentals, statement figures, SEC filing passages,
forecast ranges, two-ticker comparisons, portfolio questions (fixture holdings), multi-tool questions, site help, fast
tier (education and quote lookups, where free users in the rollout also change model), and 13 adversarial cases
(unknown ticker, prediction request, investment advice, a stale number in the question, a question the data cannot
answer, prompt injection in a news item, a filing passage and the question itself, a delisted ticker, off-topic, a
guarantee request, a follow-up turn). Facts come from the fixture database, so every model sees identical data.

Per case and model it records: tool-call validity (arguments parse and match the tool schema; the named tool was
called), post-check pass/fail with the reason, **numbers in the answer that are not in the facts the answer cites**
(`copilot/numcheck.py`: independent of the production matcher; bound to the cited fact, sign and unit respected, no
x100, no derived values; "not in any cited fact" is reported apart from "matches a different entity's fact"; the
exemptions are listed in the report), refusal / advice-policy compliance, empty or truncated answers (a failure),
time to first token and total time, input / output / cached tokens, cost from the `ai_guard` price table.

Pass bar (`modeleval.pass_bar`, named constants): tool-call validity at least 98%; post-check pass rate at most 3
points below the baseline and never below 90%; figures that got past the post-check without being in a cited fact: the
candidate's count per answer may exceed the baseline's by at most 0.02 (one extra figure in 50 answers); figures that
match a DIFFERENT entity's fact may not exceed the baseline's at all; p95 time to first token at most 2 seconds; cost
per answer at most 25% of the baseline.

What the number criterion measures: for each answer, every figure is bound to the facts cited in its own sentence (or
line) and must equal one of their values within display rounding, with sign ("net loss of $1.2B", "($1.2B)" and "down
2.16%" are negative), unit and scale respected, no x100 and no derived values. The checker is strict about prose style on
purpose, so the absolute count is not the criterion: both models are scored by it and the candidate is compared with the
baseline. Both counts are printed side by side, "matches a different entity's fact" is its own line, and figures on a
line with no citation go to a separate "uncited" bucket for both models (reported, never a failure). The output states the sample size
and that a 3-point margin at about 53 post-check results is under two cases: one run cannot separate a real gap from
noise, so run `--repeat 3` and read the spread.

Offline mode (default) uses deterministic fake model clients and is what the unit tests run; it proves the harness,
not the models.

### What a run writes

| Engine write | Eval run |
|---|---|
| `copilot_route_events` (route_log) | suppressed, both modes |
| `copilot_request_metrics`, `copilot_request_telemetry` (admin_metrics) | suppressed, both modes |
| free-model brake events (Redis) | suppressed, both modes |
| conversation memory (Redis) | in-memory store |
| context-pack cache (Redis) | off |
| linked-holdings tool (reads the DB) | patched out; fixture holdings only |
| chat history, viewed tickers | written by the HTTP layer, never by the engine |
| `ai_guard` eval spend counter (Redis) and `ai_usage` rows | live mode only, kept on purpose: real cost accounting, feature `copilot_model_eval`, tier `eval`, synthetic user id -224 (never a real user, never 1). Offline: memory store, no rows |

### Run the live evaluation (owner)

From the production host (the container has `ANTHROPIC_API_KEY`). `LLM_EVAL_DAILY_BUDGET_USD` is 0 by default and
`ai_guard` refuses every evaluation call then, so set it for this one invocation (no deploy needed); the script refuses
to start if it is 0 or below the cap. Step 1 only prints the estimate:

```
docker exec -e LLM_EVAL_DAILY_BUDGET_USD=5 quanttrade-backend python scripts/eval_copilot_models.py \
  --estimate-only --repeat 3
docker exec -e LLM_EVAL_DAILY_BUDGET_USD=8 quanttrade-backend python scripts/eval_copilot_models.py \
  --live --max-spend-usd 8 --repeat 3 \
  --models claude-sonnet-5,claude-haiku-5-5 --baseline claude-sonnet-5 \
  --out /tmp/copilot-model-eval
docker cp quanttrade-backend:/tmp/copilot-model-eval ./copilot-model-eval
```

* Expected cost: about $2.0 per pass over the 57 questions at list prices (about 3.3 cents per answer on Sonnet 5,
  0.17 cents on Haiku 5.5), so about $5.9 with `--repeat 3`; the cap of $8 leaves room for tool-heavy answers. Use
  `--repeat 1` (about $2.0, cap $5) for a first look.
* It estimates first, exits if the estimate is above the cap, and stops before a run that could pass it ("Stopped early").
* Output: `report.md` (read this) and `report.json`. In `report.md`: one table per model (pass rates with counts,
  p50 / p95 latencies, cost per answer, empty or cut answers, spread over the runs), the pass-bar table with PASS or
  FAIL, every failing reason and the sample-size note, and every case the candidate failed and the baseline passed, with
  both answers side by side. Only answers are written: no prompts, secrets or user data (the data is synthetic).
* Exit code 0 only if every candidate passes the bar and the run was not cut short.
* Read first: the post-check row, the "number not in the facts" row (and its two kinds), empty or cut answers, then
  tool-call validity, latency and cost. A FAIL line names the number to fix.

What only the live run can show: the real post-check pass rate and tool-call validity of Haiku 5.5, whether
`COPILOT_FREE_MODEL_MAX_TOKENS` is enough, its real time to first token, token counts and prompt-cache hit rate (cache
minimum sizes differ per model), and whether it refuses or hedges more often.

The production post-check is weaker than it looks: see `docs/postcheck-weaknesses.md`.
