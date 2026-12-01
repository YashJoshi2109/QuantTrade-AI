# LLM provider layer: report (2026-12-01)

Resumed a partially completed task: a previous agent had left `config.py` settings and the `app/services/llm/` package (service, bedrock, anthropic_direct, breaker, health) uncommitted, with no design note, tests, call-site migration, deploy wiring, evidence script or recorded AWS findings. I kept that code (it was sound), redid the AWS checks, and fixed what testing exposed (listed below).

## Outcome

Every feature that called a model directly now goes through one layer, `backend/app/services/llm/`: lazy single Bedrock client, Converse API, tiered models, fallback chain, circuit breaker, per-feature budgets and kill switches, real-token accounting through `ai_guard`, structured logs and a status-page probe. 52 new tests with a fake Bedrock client pass. **Bedrock cannot serve any request from this account today** (see below), so until the owner acts, the layer skips Bedrock after one failed call per model and relies on the direct Anthropic API where a key is set. Pull request: opened against `main`, not merged (link in the final message).

## Map of today (origin/main before this branch) and after

| Feature | Before (provider, model) | Failure behavior before | After |
|---|---|---|---|
| Copilot chat | Bedrock `us.anthropic.claude-sonnet-5`, then `sonnet-4-6`, then direct Anthropic, then OpenAI (LangChain) | breaker only for not-enabled errors; botocore 2 attempts | same chain; shares the new breaker and one pooled client; botocore retries off |
| Router classifier (off by default) | Bedrock Haiku 4.5 via LangChain | None on error | `llm` fast tier |
| Moderation | direct Anthropic Haiku 4.5, needs key | keyword filter decides | `llm` fast tier (Bedrock then direct) |
| News AI notes | direct Anthropic Haiku else Bedrock Haiku | skip | `llm` fast tier |
| SEC filing insights | direct Anthropic Haiku 4.5 | rule-based text | `llm` fast tier, same rule-based text on failure |
| NL screener | direct Anthropic (`NL_SCREENER_MODEL`) | rule parser | `llm` fast tier; injected test client keeps the old path |
| Stock briefs | Anthropic Message Batches | batch retry | unchanged |

Credentials: boto3 default chain, so the EC2 instance role in production. Not verified without the production host: what is in the runtime `.env`.

## AWS findings (read-only, 2026-12-01, profile `quanttrade`, us-east-2)

- CLI identity is the account root user.
- `get-foundation-model-availability`: haiku-4-5 and sonnet-4-6 agreement AVAILABLE; haiku-5-5, sonnet-5-5, opus-5-5 agreement `NOT_AVAILABLE`.
- Real calls: haiku-5-5, sonnet-5-5, sonnet-5, opus-4-8, fable-5 returned `AccessDeniedException: ... is not available for this account`. haiku-4-5 (us. and global.), sonnet-4-6, sonnet-4-5, nova-lite returned `ThrottlingException: Too many tokens per day`. claude-3-haiku: end of life.
- Service Quotas: every Claude cross-Region and global tokens-per-minute and requests-per-minute quota has applied value 0.0 (the AWS default for Haiku 4.5 is 10000 rpm / 5000000 tpm).
- Instance role `QuantTradeEC2Role`: CloudWatchAgentServerPolicy, AmazonSSMManagedInstanceCore, SecretsManagerReadWrite, inline `EdgarCacheS3`. No Bedrock permission anywhere.
- Not checked: CloudWatch Bedrock metrics and Cost Explorer (no calls had succeeded, so no usage to read), live Bedrock pricing (the price table in `ai_guard.py`, dated 2026-11-03, was used and not re-verified).

## Model choices

| Tier | Bedrock order (us. profile, then global.) | Evidence |
|---|---|---|
| fast | haiku-5-5, haiku-4-5 | both listed ACTIVE; haiku-5-5 denied, haiku-4-5 quota 0 |
| standard | sonnet-5-5, sonnet-4-6, then fast tier | same |
| deep | opus-5-5, sonnet-5-5, sonnet-4-6 | same |

The 5.5 models are first because they are cheaper in the price table; the breaker skips a denied model for 10 minutes. Direct Anthropic fallback ids are the ids production already uses (Haiku 4.5, Sonnet 4.6, Sonnet 5).

## Measured latency, tokens, cost

`backend/scripts/llm_evidence.py` was run once with the CLI credentials. No model answered, so there are no latency or token numbers. Outcomes: every 5.5 model `not_enabled` in 0.1 to 0.3 s; every 4.x model `quota_day` in 0.5 to 1.3 s. Cost: $0. Re-run after the owner steps to get real numbers.

## Decisions made on the owner's behalf

- 5.5 models first in each tier: if wrong, one fast failed call per 10 minutes per model.
- `global.` profiles as throttle fallback (data may leave US Regions): switch off with `LLM_BEDROCK_GLOBAL_FALLBACK=0`.
- SEC insights on the fast tier (previously Haiku too): if wrong, summaries are less detailed than Sonnet.
- Copilot LangChain loop not rewritten: it shares breaker and client only; botocore retries removed (see round 2: now truly one attempt), so a transient throttle now falls to the next provider instead of retrying once.
- Quota-exhausted ("Too many tokens per day") is treated like not-enabled (10 minute breaker) so a dead quota does not add latency.
- Existing tests `test_ai_guard.py` (2 tests) and `test_nl_screener.py::test_endpoint` were changed to use a fake Bedrock client because the call sites now route through the layer.

## Fixed in the earlier agent's code

Package `health` function shadowed the `health` submodule (renamed `health_snapshot`); per-feature budgets were configured but never enforced (new `budget.py`); a cache-point retry consumed the retry budget; health status counted duplicate models; a denied model's `global.` profile was tried pointlessly; a streaming consumer disconnect left the budget reservation open; `breaker.reset()` left the shared Redis flags; direct Anthropic default ids were unverified 5.5 ids.

## Signatures changed

None of the public functions other code called were removed. Call-site edits in shared files: `sec_edgar_service.generate_filing_insights` (internal body only, same signature), `moderation_service._ai_analyze`, `nl_screener.call_model` / `interpret`, `news_intel/ai_notes._call_llm`, `copilot/router.llm_classify`, `agentic/bedrock_client` (breaker functions and `_bedrock_llm` internals). `sec_edgar_service.py` and `tests/test_ai_guard.py` are in the other agent's area: my edits are small and local to the LLM call.

## Tests run

- `cd backend && python -m pytest tests/llm -q`: 52 passed.
- `python -m pytest tests -q --ignore=tests/public_data`: 2736 passed, 2 skipped, 4 failed. The 4 failures also fail on a clean `origin/main` checkout: `test_claude_55_upgrade::test_opus_55_deep_direct_api`, `community_bots::test_register_bot_jobs_one_cron_per_slot_in_eastern_time` (module `apscheduler` missing), `copilot/test_site_kb::test_nav_allowlist_matches_frontend`, `linked::test_sync_exception_keeps_short_cooldown`. `tests/public_data` cannot be collected locally (module `defusedxml` missing), also on `origin/main`.
- Not run: any test against real Bedrock (nothing answers), the deploy workflow, the CloudFormation template through cfn-lint (not installed; YAML parsed only).

## Unverified

- Whether Converse accepts `output_config` (effort, json_schema) for each model; the 5.x thinking behavior assumed in `effective_max_tokens`; prompt-cache minimums per model; IAM resource and condition shape for global profiles in `infra/bedrock-access.yaml`. Verify by running `llm_evidence.py` and a staging call once access exists.
- Real Bedrock prices and the global-profile discount.

## Needs the owner

Status as of the review (2026-12-01): the Claude 5.5 Haiku and Sonnet model agreements were accepted today (status PENDING). Quota increase requests are pending for Haiku 4.5 and Sonnet 4.6 (requests and tokens per minute) and Haiku 5.5 and Sonnet 5.5 (tokens per minute). All applied quotas are still 0, so Bedrock calls still fail today.

1. Wait for the agreements to become active and the quota requests to be approved (check `aws bedrock get-foundation-model-availability --model-id anthropic.claude-haiku-5-5 --region us-east-2` and Service Quotas). Opus 5.5 and Sonnet 5 (Copilot primary) have no request recorded here.
2. IAM (after re-review): `aws cloudformation deploy --stack-name quanttrade-bedrock-access --template-file infra/bedrock-access.yaml --capabilities CAPABILITY_IAM --parameter-overrides AppInstanceRoleName=QuantTradeEC2Role` (add `AllowGlobalProfiles=true` only together with `LLM_BEDROCK_GLOBAL_FALLBACK=1`).
3. When 1 and 2 are done: set repository variable `LLM_BEDROCK_ENABLED=1`, deploy, run `cd backend && AWS_REGION=us-east-2 python scripts/llm_evidence.py`, and check the status page row "Amazon Bedrock (LLM provider layer)".
4. Other optional variables are listed in `docs/llm-provider.md`, section 9.

## Review fixes (PR 211 review, fix list 1 to 14)

1. Fixed: `LLM_BEDROCK_ENABLED` defaults to false; with it off every migrated feature takes its `origin/main` provider path (tests assert first provider, model, temperature and max tokens for moderation, news notes, screener, router).
2. Fixed: optional `temperature` on `complete` / `acomplete`, sent only to models that accept sampling; moderation 0.0, news notes 0.0 (as main).
3. Fixed: the screener passes `NL_SCREENER_MODEL` as the direct-Anthropic model; wrong comment in `config.py` corrected.
4. Fixed: per-feature deadlines (10 s moderation, screener, router; 30 s news notes and SEC insights), fast-tier read timeout 8 s, Bedrock capped at 60% of the deadline when a direct fallback exists.
5. Fixed: `quota_day` joins the denied set, sibling `us.` / `global.` profiles open together, the breaker is re-checked before each retry, zero-success double throttle opens for 600 s, single-probe half-open, repeated `bad_request` opens the feature+model pair.
6. Fixed: `LLM_BEDROCK_GLOBAL_FALLBACK` defaults to false; template has `AllowGlobalProfiles` (default false).
7. Fixed: template covers haiku-5-5, sonnet-5-5, opus-5-5, sonnet-5 (Copilot primary), haiku-4-5, sonnet-4-6; explicit statements (no `!Select`), profile ARNs plus wildcard-Region foundation-model ARNs.
8. Fixed by reverting: the `sec_edgar_service.py` edit and the SEC test change in `tests/test_ai_guard.py` match `origin/main`; `llm/adapters.py` provides `layer_chat_model(...)` with async `ainvoke` returning `.content` / `.usage_metadata`.
9. Fixed: dedicated 8-thread pool plus semaphore; late results are discarded; a timeout is not retried.
10. Fixed: news notes keep the `get_llm_haiku` (Bedrock, OpenAI, OpenRouter) last-resort chain.
11. Fixed: half-open lets one probe through (`breaker.blocked()` is the read-only check used by `bedrock_client`).
12. Fixed: see 5 (bad_request pair). Not verified: whether Converse accepts `output_config.format`; with Bedrock off this is unreachable.
13. Fixed: `stream()` and its tests removed (no production caller).
14. Fixed: docs (screener tier, wired and unwired settings); `LLM_BEDROCK_REGION`, `LLM_ANTHROPIC_FALLBACK`, `LLM_DEADLINE_S`, `LLM_TIER_FALLBACK` wired in `deploy.yml`.

Template checks (read-only): `aws cloudformation validate-template` succeeded. `aws iam simulate-custom-policy` on the rendered policy: us. profile allowed; foundation model in us-east-1 and us-west-2 allowed only with the matching profile ARN in context; foundation model without a profile, `global.` profile under the us-only policy, empty-Region global foundation-model ARN under the us-only policy, and an unlisted model all implicitDeny; with the global statements, the `global.` profile and the empty-Region foundation-model ARN (with context) are allowed.


## Review fixes, round 2

Merged `origin/main` (PR 210 and 212) into the branch first.

1. Botocore retries: config now uses `total_max_attempts: 1` (verified in botocore `args.py`: `max_attempts` counts retries, so the old value allowed 2 attempts). Test asserts one attempt; docs corrected.
2. Timeouts equal main with Bedrock off: moderation and news notes 60 s read (`LLM_TIMEOUT_S`), screener 20 s, one retry on 429, 5xx or timeout. The direct path now honors the configured timeout exactly (per-call `timeout=`); the 5 s bucket rounding applied only to Bedrock. Short deadlines and the 60% cap apply only with Bedrock on.
3. No breaker on direct Anthropic with Bedrock off; with Bedrock on only a 60 s cooldown after 3 consecutive failures, no zero-success rule. Both tested.
4. News notes with a key skip the note on failure; the `get_llm_haiku` chain runs only without a key. Tested.
5. Adapter: `.model`, `layer_chat_model` returns None without a provider, `temperature=0.0` default, exact timeout, working docstring example, exact max-tokens test, and a test through the real `stock_insights` shape (`messages_for_langchain` to `_text_of`, one `sec_insights` spend event). `default_llm_factory()` not switched; follow-up in `docs/llm-provider.md` section 10.
6. Docs: what `LLM_BEDROCK_ENABLED` controls (and that it does not disable Bedrock in the Copilot LangChain loop), the wrong "never called" sentence fixed in `config.py` and docs, Region and `AllowGlobalProfiles` stated in the template and docs.
7. Removed `iter_stream`, the `converse_stream` fixture and the semaphore; added the router-with-flag-on test.

Parity with defaults (Bedrock off), main versus this branch:

| feature | provider | model | temperature | read timeout | retries | on failure |
|---|---|---|---|---|---|---|
| moderation | direct Anthropic (both) | `ANTHROPIC_HAIKU_MODEL`, default haiku-4-5 (both) | 0.0 (both) | 60 s (both) | 1 on 429, 5xx, timeout (both) | keyword filter (both) |
| news notes, key set | direct Anthropic (both) | same | 0.0 (both) | 60 s (both) | 1 (both) | note skipped (both) |
| news notes, no key | `get_llm_haiku` chain (both) | chain default | chain default | chain default | chain default | next chain element (both) |
| NL screener | direct Anthropic (both) | `NL_SCREENER_MODEL`, default haiku-5-5 (both) | none (both) | 20 s (both) | 1 (both) | rule parser (both) |
| router classifier | `get_llm_haiku` chain (both) | chain default | chain default | chain default | chain default | None (both) |
| SEC insights | unchanged (not edited here) | n/a | n/a | n/a | n/a | n/a |
| Copilot chat | LangChain chain (both) | unchanged | unchanged | `LLM_TIMEOUT_S` bucketed | botocore attempts now 1 (main: 2) | next provider |

Known remaining differences: Copilot's Bedrock client uses one botocore attempt (main: two) and bucketed timeouts; moderation, news notes and the screener now write one `llm_call` log line and use the layer's accounting (the same `ai_guard` budgets).
