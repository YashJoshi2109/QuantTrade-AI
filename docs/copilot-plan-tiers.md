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

`deploy.yml` passes them through like `COPILOT_BEDROCK`: an unset variable writes nothing to `.env`.

## How a request is routed

`copilot/plan_routing.py: decide(model_tier, user_tier, user_id, anon_id, is_eval)` is the one place that
chooses the chain. "Paid" is the Copilot's own definition: `GuardContext.tier` from `api/ai_quota.resolve_tier`
(admin, then admin plan override, then Stripe entitlement via `billing_service.is_premium`).

| Plan (`GuardContext.tier`) | Feature off, or rollout 0 | In rollout | Out of rollout / brake open |
|---|---|---|---|
| `pro`, `admin` | today's chain | today's chain | today's chain |
| `free`, `anon` | today's chain (bucket `free_control`) | free model first, then today's chain (`paid`) or nothing (`none`) | today's chain (bucket `free_control`) |
| `eval`, `system`, unknown, no tier | today's chain | today's chain | today's chain |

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
(`LLM_MAX_TOKENS_THINKING`, default 3072; new `thinking_by_default`). Prompt caching is per provider and per
model (the engine's rejected-model set), so the free model keeps its own cache breakpoints.

## Telemetry

Each answer records `plan_bucket` (`paid` / `free_model` / `free_control`), the model that answered
(`answered_by`), whether a fallback happened (`fallback`) and `postcheck_ok` in the `copilot.trace` log line,
and `plan_bucket` + `fallback_used` as two new columns of `copilot_route_events` (added at startup by
`ensure_copilot_route_event_columns`; no Alembic). The admin AI page (`/admin/ai`, card "Free-user model
rollout", API `GET /admin/ai/plan-routing`) shows, for the last 24 hours, per bucket and model: answers,
post-check pass rate, median latency, fallbacks and estimated cost, plus the settings and the brake.

## The brake

`copilot/free_brake.py`. Over a rolling 60 minutes with at least 30 free-model requests, the brake trips when

* the free model's post-check failure rate is more than 5 percentage points above the control's (free users
  still on the normal chain; paid users when the rollout is 100), or
* more than 10% of free-model requests hit a hard error (an error, a refusal, or the free model failing over).

It then stops routing new free requests to the free model for 30 minutes, logs one WARNING, and shows on the
status probe (Copilot row) and the admin card. Afterwards the free-model window starts empty. State is in
Redis (the `ai_guard` store) with an in-process fallback; routing only reads in-process state and writes happen
on a worker thread, so a request never waits on it and Redis being down never breaks an answer. Constants are
named at the top of the module (`WINDOW_S`, `MIN_SAMPLE`, `GAP_MARGIN`, `ERROR_RATE_MAX`, `COOLOFF_S`).

## Rollout plan

1. Run the evaluation below (live, from the production container). Do not continue unless the pass bar passes.
2. Set `COPILOT_FREE_MODEL=claude-haiku-5-5` and `COPILOT_FREE_MODEL_ROLLOUT=5`, redeploy.
3. Watch the admin card for a day: post-check pass rate of `free_model` vs `free_control`, fallbacks, latency, cost.
4. Raise to 25, watch, then 100.

## Turn it off

Unset `COPILOT_FREE_MODEL` or set `COPILOT_FREE_MODEL_ROLLOUT=0`, then redeploy. Everyone is back on the normal
chain on the next request. (The brake does this by itself for 30 minutes when it trips.)

## Evaluation harness

`backend/app/services/copilot/modeleval.py`, command `backend/scripts/eval_copilot_models.py`, 53 questions in
`backend/tests/fixtures/copilot_model_eval.jsonl`: single quote, fundamentals, statement figures, SEC filing
passages, forecast ranges, two-ticker comparisons, portfolio questions (fixture holdings), multi-tool questions,
site help, and 13 adversarial cases (unknown ticker, prediction request, investment advice, a stale number in
the question, a question the data cannot answer, prompt injection in a news item, in a filing passage and in the
question itself, a delisted ticker, off-topic, a guarantee request, a follow-up turn). Facts come from the fixture
database, so every model sees identical data. Each case runs through the full pipeline (resolver, router, packs,
tool loop, post-check) once per model.

Per case and model it records: tool-call validity (arguments parse and match the tool's schema; the tool the case
names was called), post-check pass/fail with the reason, numbers in the final answer that match no fetched fact
(a second pass with 0.1% tolerance; figures the post-check already marked "(unverified)" do not count),
refusal / advice-policy compliance where the case requires it, time to first token and total time, input /
output / cached tokens and cost from the `ai_guard` price table.

Pass bar (`modeleval.pass_bar`, named constants): tool-call validity at least 98%; post-check pass rate at most 3
points below the baseline and never below 90%; zero cases where a number not in the facts got past the post-check;
p95 time to first token at most 2 seconds; cost per answer at most 25% of the baseline.

Offline mode (default) uses deterministic fake model clients and is what the unit tests run; it proves the harness,
not the models.

### Run the live evaluation (owner)

From the production host (the container has `ANTHROPIC_API_KEY`):

```
docker exec -it quanttrade-backend python scripts/eval_copilot_models.py \
  --live --max-spend-usd 5 \
  --models claude-sonnet-5,claude-haiku-5-5 --baseline claude-sonnet-5 \
  --out /tmp/copilot-model-eval
docker cp quanttrade-backend:/tmp/copilot-model-eval ./copilot-model-eval
```

* It refuses to start without both `--live` and `--max-spend-usd`. `--estimate-only` prints the estimate and exits.
* Expected cost: about $1.8 (53 cases x about 3.3 cents on Sonnet 5, about 0.17 cents on Haiku 5.5, list prices);
  the cap of $5 leaves room for tool-heavy answers. It estimates first, exits if the estimate is above the cap,
  and stops before a case that could pass it (the report then says "Stopped early").
* Output: `report.md` (read this) and `report.json` in `--out`. In `report.md`: one table per model (pass rates
  with counts, p50 / p95 latencies, cost per answer), the pass-bar table with PASS or FAIL and every failing
  reason, and every case the candidate failed and the baseline passed, with both answers side by side. Only
  answers are written: no prompts, secrets or user data (the data is synthetic fixtures).
* Exit code 0 only if every candidate passes the bar and the run was not cut short.
* Read the post-check and ungrounded-number rows first: they decide whether free users keep trustworthy figures.
  Then tool-call validity, then latency and cost. A FAIL line names the number to fix.
* Live latency is measured from the request start to the first streamed token on the machine running it.

What only the live run can show: the real post-check pass rate and tool-call validity of Haiku 5.5, its real
time to first token, token counts and prompt-cache hit rate (cache minimum sizes differ per model), and whether
it refuses or hedges more often.
