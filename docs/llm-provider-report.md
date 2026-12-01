# LLM provider layer: report (2026-12-01)

Resumed a partially completed task: a previous agent had left `config.py` settings and the `app/services/llm/` package (service, bedrock, anthropic_direct, breaker, health) uncommitted, with no design note, tests, call-site migration, deploy wiring, evidence script or recorded AWS findings. I kept that code (it was sound), redid the AWS checks, and fixed what testing exposed (listed below).

## Outcome

Every feature that called a model directly now goes through one layer, `backend/app/services/llm/`: lazy single Bedrock client, Converse API, tiered models, fallback chain, circuit breaker, per-feature budgets and kill switches, real-token accounting through `ai_guard`, structured logs and a status-page probe. 51 new tests with a fake Bedrock client pass. **Bedrock cannot serve any request from this account today** (see below), so until the owner acts, the layer skips Bedrock after one failed call per model and relies on the direct Anthropic API where a key is set. Pull request: opened against `main`, not merged (link in the final message).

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
- Copilot LangChain loop not rewritten: it shares breaker and client only; botocore retries removed, so a transient throttle now falls to the next provider instead of retrying once.
- Quota-exhausted ("Too many tokens per day") is treated like not-enabled (10 minute breaker) so a dead quota does not add latency.
- Existing tests `test_ai_guard.py` (2 tests) and `test_nl_screener.py::test_endpoint` were changed to use a fake Bedrock client because the call sites now route through the layer.

## Fixed in the earlier agent's code

Package `health` function shadowed the `health` submodule (renamed `health_snapshot`); per-feature budgets were configured but never enforced (new `budget.py`); a cache-point retry consumed the retry budget; health status counted duplicate models; a denied model's `global.` profile was tried pointlessly; a streaming consumer disconnect left the budget reservation open; `breaker.reset()` left the shared Redis flags; direct Anthropic default ids were unverified 5.5 ids.

## Signatures changed

None of the public functions other code called were removed. Call-site edits in shared files: `sec_edgar_service.generate_filing_insights` (internal body only, same signature), `moderation_service._ai_analyze`, `nl_screener.call_model` / `interpret`, `news_intel/ai_notes._call_llm`, `copilot/router.llm_classify`, `agentic/bedrock_client` (breaker functions and `_bedrock_llm` internals). `sec_edgar_service.py` and `tests/test_ai_guard.py` are in the other agent's area: my edits are small and local to the LLM call.

## Tests run

- `cd backend && python -m pytest tests/llm -q`: 51 passed.
- `python -m pytest tests -q --ignore=tests/public_data`: 2736 passed, 2 skipped, 4 failed. The 4 failures also fail on a clean `origin/main` checkout: `test_claude_55_upgrade::test_opus_55_deep_direct_api`, `community_bots::test_register_bot_jobs_one_cron_per_slot_in_eastern_time` (module `apscheduler` missing), `copilot/test_site_kb::test_nav_allowlist_matches_frontend`, `linked::test_sync_exception_keeps_short_cooldown`. `tests/public_data` cannot be collected locally (module `defusedxml` missing), also on `origin/main`.
- Not run: any test against real Bedrock (nothing answers), the deploy workflow, the CloudFormation template through cfn-lint (not installed; YAML parsed only).

## Unverified

- Whether Converse accepts `output_config` (effort, json_schema) for each model; the 5.x thinking behavior assumed in `effective_max_tokens`; prompt-cache minimums per model; IAM resource and condition shape for global profiles in `infra/bedrock-access.yaml`. Verify by running `llm_evidence.py` and a staging call once access exists.
- Real Bedrock prices and the global-profile discount.

## Needs the owner

1. **Model access for 5.5 models** (agreement shows `NOT_AVAILABLE`): Bedrock console, Model access, request the Anthropic models in us-east-2, submit the Anthropic use-case form if prompted. Check: `aws bedrock get-foundation-model-availability --model-id anthropic.claude-haiku-5-5 --region us-east-2`.
2. **Quota**: all Claude quotas are 0. Request via Service Quotas (adjustable), for example `aws service-quotas list-service-quotas --service-code bedrock --region us-east-2` to get the quota codes, then `aws service-quotas request-service-quota-increase --service-code bedrock --quota-code <L-...> --desired-value <n>` for "Cross-region model inference tokens per minute for Anthropic Claude Haiku 4.5" and Sonnet 4.6 (and the requests-per-minute pair). New or free-plan accounts may need an AWS Support case.
3. **IAM**: the instance role has no Bedrock permission. Deploy `infra/bedrock-access.yaml`: `aws cloudformation deploy --stack-name quanttrade-bedrock-access --template-file infra/bedrock-access.yaml --capabilities CAPABILITY_IAM --parameter-overrides AppInstanceRoleName=QuantTradeEC2Role`. It allows InvokeModel and InvokeModelWithResponseStream (which cover Converse) on the listed `us.` and `global.` profiles only.
4. Optional GitHub repository variables (all unset by default, nothing written when unset): `LLM_BEDROCK_ENABLED`, `LLM_BEDROCK_GLOBAL_FALLBACK`, `LLM_FAST_MODELS`, `LLM_STANDARD_MODELS`, `LLM_DEEP_MODELS`, `LLM_DISABLED_FEATURES`, `LLM_FEATURE_BUDGETS_USD`. No new secrets.
5. After 1 to 3: run `cd backend && AWS_REGION=us-east-2 python scripts/llm_evidence.py` and confirm each tier answers, then check the status page row "Amazon Bedrock (LLM provider layer)".
