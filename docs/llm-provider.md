# LLM provider layer

Package: `backend/app/services/llm/`. Settings: `llm_settings()` in `backend/app/config.py`.
Spend guard: `backend/app/services/ai_guard.py` (unchanged contract, see "Cost controls").

Findings below were read from AWS on 2026-12-01 with the `quanttrade` CLI profile
(account 208638972407, region us-east-2, read-only calls plus a few tiny `converse` calls).

## 1. AWS facts (verified 2026-12-01)

| Check | Result |
|---|---|
| Identity of the CLI profile | `arn:aws:iam::208638972407:root` |
| Claude inference profiles listed in us-east-2 | `us.` and `global.` profiles exist for haiku-4-5, sonnet-4-5, sonnet-4-6, opus-4-5..4-8, opus-5, sonnet-5, haiku-5-5, sonnet-5-5, opus-5-5, fable-5/5-1/5-2 (all ACTIVE; sonnet-4-5 and opus-4-1 are LEGACY). `claude-3-haiku` is end of life (ResourceNotFound). |
| `get-foundation-model-availability` | haiku-4-5 and sonnet-4-6: agreement AVAILABLE, authorization AUTHORIZED. haiku-5-5, sonnet-5-5, opus-5-5: agreement `NOT_AVAILABLE`, authorization AUTHORIZED, entitlement AVAILABLE. |
| Real `converse` call, `us.anthropic.claude-haiku-5-5`, `us.anthropic.claude-sonnet-5-5`, `us.anthropic.claude-sonnet-5`, `us.anthropic.claude-opus-4-8`, `us.anthropic.claude-fable-5` | `AccessDeniedException: ... is not available for this account` |
| Real `converse` call, `us.` and `global.` haiku-4-5, `us.` sonnet-4-6, `us.` sonnet-4-5, `us.amazon.nova-lite-v1:0` | `ThrottlingException: Too many tokens per day, please wait before trying again.` (after the CLI's own 2 retries) |
| Service Quotas (applied value) for every Claude cross-Region / global tokens-per-minute and requests-per-minute quota listed | **0.0** (adjustable). The AWS default for Haiku 4.5 cross-Region is 10000 requests/min and 5000000 tokens/min, so this account was set to zero (new / free-plan account). |
| Instance role `QuantTradeEC2Role` (profile of `i-01af5c8de530e7fd9`) | Managed: CloudWatchAgentServerPolicy, AmazonSSMManagedInstanceCore, SecretsManagerReadWrite. Inline: `EdgarCacheS3` only. **No `bedrock:*` statement anywhere**, so the instance role cannot call Bedrock even once quota exists. |

Conclusion: today no Bedrock model can serve a request from this account. 5.x models need the
model agreement/access step; 4.x models are enabled but have a zero token quota. The instance role
also lacks Bedrock permissions. All three are owner actions (see the report's "Needs the owner").
Until then the layer's circuit breaker skips the Bedrock models after the first failed round trip
and the direct Anthropic API (if `ANTHROPIC_API_KEY` is set) serves.

Not verified: the exact 5.5 prices on Bedrock (taken from the table in `ai_guard.py`, which says
it uses Anthropic list prices); whether the global profile discount applies on this account;
actual latency of a working Bedrock call (no model answered, so the evidence script reports
errors for now).

## 2. Map of today (origin/main, before this branch)

| Feature | Code path | Provider / model | Failure behavior |
|---|---|---|---|
| Copilot (chat) | `api/copilot.py` -> `copilot/engine.py` -> `agentic/bedrock_client.build_copilot_llm` (LangChain `ChatBedrockConverse`) | Bedrock `us.anthropic.claude-sonnet-5` then `...sonnet-4-6`, then direct Anthropic `claude-sonnet-5`, then OpenAI `gpt-4o` | per-model breaker (not-enabled only, 600 s), botocore `max_attempts=2`, provider fall-through |
| Copilot routing classifier | `copilot/router.py` `get_llm_haiku` | Bedrock Haiku 4.5 (`BEDROCK_HAIKU_MODEL`), OpenAI mini fallback | returns None on any error |
| Moderation | `moderation_service.py` `get_llm_anthropic` | direct Anthropic Haiku 4.5 (needs key) | fails open per module rules |
| News AI notes | `news_intel/ai_notes.py` | direct Anthropic Haiku else Bedrock Haiku | skip on error |
| SEC filing insights | `sec_edgar_service.py` `get_llm_anthropic` | direct Anthropic Haiku 4.5 | error result |
| NL screener | `nl_screener.py` `call_model` | direct Anthropic | error result |
| Stock briefs | `stock_briefs.py` | Anthropic Message Batches (50 % price), direct API | batch retry |
| Threat classification | `threat_classification.py` | Groq | out of scope |
| Embeddings / rerank | `bedrock_client.embed_*` | Titan v2 / Cohere | out of scope |
| Status probe | `system_probes.py` | Haiku `max_tokens=8` ping | status page |

Credentials: boto3 default chain (instance role in prod; `AWS_REGION=us-east-2` set in
`docker-compose.prod.yml`). `bedrock_client.REGION` defaults to us-east-1 when unset.
Cost per call: `ai_guard.estimate_cost` (table in `ai_guard.py`, section 6). Caching: Copilot
uses cachePoints (bedrock_client), briefs use batch + response cache, others none.

## 2b. After this branch

| Feature | Now goes through | Tier |
|---|---|---|
| Moderation (`moderation_service._ai_analyze`) | `llm.acomplete(feature="moderation")` | fast |
| News AI notes (`ai_notes._call_llm`) | `llm.complete(feature="news_notes")`, then the original `get_llm_haiku` chain (Bedrock, OpenAI, OpenRouter) as last resort | fast |
| SEC filing insights | unchanged here (the AI-insights PR replaces it); `llm.adapters.layer_chat_model` is the one-line switch for its `default_llm_factory()` | fast |
| NL screener (`nl_screener.call_model`, no injected client) | `llm.complete(feature="nl_screener")`, direct model `NL_SCREENER_MODEL` kept | fast (not standard) |
| Copilot routing classifier (`router.llm_classify`) | `llm.acomplete(feature="copilot_router")` only when Bedrock is on; otherwise the original `get_llm_haiku` chain | fast |
| Copilot chat (LangChain agent loop) | unchanged chain in `bedrock_client`, but it now shares this layer's circuit breaker and one pooled Bedrock client, and botocore retries are off | n/a |
| Stock briefs (Anthropic Message Batches) | unchanged | n/a |
| Status page | new probe `bedrock_llm` (no model call) | n/a |

Direct Anthropic fallback ids default to the ids production already uses (`ANTHROPIC_HAIKU_MODEL`
/ `ANTHROPIC_SONNET_MODEL` env names are honoured), because production already calls these ids. The screener keeps its own
`NL_SCREENER_MODEL` (default `claude-haiku-5-5`, which main already called directly).

## 3. Target design

One module family, `app.services.llm`:

- `complete()` / `acomplete()` / `stream()` take a `feature` and a tier (`fast`, `standard`,
  `deep`), build a Converse request, and return an `LLMResult` (text, usage incl. cache
  read/write tokens, cost, model, attempts). No raw provider error ever reaches the caller;
  failure is `ok=False` with `UNAVAILABLE_MESSAGE`.
- `bedrock.py`: lazy boto3 import, one shared client per read-timeout bucket (thread safe, pooled),
  botocore retries off (`total_max_attempts=1`: in botocore `max_attempts` counts retries, so it alone would allow two tries; the service retries so a deadline holds), explicit
  connect and read timeouts, request building (maxTokens always explicit, no sampling params,
  cachePoints on large stable prefixes, `output_config.effort` only on models that accept it),
  response and stream parsing, error classification.
- `breaker.py`: per-model circuit breaker, in process plus mirrored to Redis through the ai_guard cache.
- `anthropic_direct.py`: last model fallback, only with `ANTHROPIC_API_KEY`.
- `health.py`: outcome stats and `snapshot()` / `status()` for the status page.
- Config tolerance: every setting is read from the environment at call time, blank or invalid
  values fall back to the default with a single warning. Nothing new is required.

### Tier to model

| Tier | Used for | Bedrock order (each tried as `us.` profile then `global.` profile) |
|---|---|---|
| fast | moderation, classification, notes, short summaries | haiku-5-5, haiku-4-5 |
| standard | filing insights, screener, Copilot | sonnet-5-5, sonnet-4-6 |
| deep | pro / admin deep Copilot | opus-5-5, sonnet-5-5, sonnet-4-6 |

5.5 models are listed first because they are cheaper than the 4.x generation in the price table
and newer; they are denied on this account today, so the breaker skips them for 10 minutes after
one failure. Override per tier with `LLM_FAST_MODELS`, `LLM_STANDARD_MODELS`, `LLM_DEEP_MODELS`
(comma separated).

### Fallback order (per call)

1. tier models in order, `us.` geographic profile, then its `global.` profile
   (`LLM_BEDROCK_GLOBAL_FALLBACK=0` keeps data in US Regions only);
2. next smaller tier's models (`LLM_TIER_FALLBACK=0` disables);
3. direct Anthropic API, only when `ANTHROPIC_API_KEY` is set (`LLM_ANTHROPIC_FALLBACK=0` disables);
4. `ok=False` with "AI is temporarily unavailable".

Retries: throttling, timeouts and 5xx only, `LLM_MAX_RETRIES` (default 1) per model, full-jitter
backoff, never past the call deadline (`LLM_DEADLINE_S`, default 45 s). A bad request is not tried on
other Bedrock models. A model rejecting a cachePoint is retried once without cache points.

### Circuit breaker

`not_enabled` (AccessDenied, unknown profile, daily token quota exhausted): open for
`BEDROCK_BREAKER_TTL_S` (600 s). Transient: opens after 3 consecutive failures for 60 s, then one
half-open trial. Shared across workers via the ai_guard cache.

## 4. Cost controls

- Every attempt calls `ai_guard.reserve` before and `commit` after with real input, output,
  cache-read and cache-write tokens (global, hourly, provider, system, per-user limits).
- Per-feature budgets: `LLM_FEATURE_BUDGETS_USD` (`feature:usd,...`); kill switch per feature:
  `LLM_DISABLED_FEATURES` (`*` disables all). `LLM_BEDROCK_ENABLED` (default off) controls Bedrock only for the provider-layer features (moderation, news notes, NL screener) and the router classifier. It does NOT disable Bedrock for the Copilot chat's LangChain loop, which already tries Bedrock first on `origin/main`; that loop is governed by `PREFER_OPENAI` and the shared breaker.
- `PREFER_OPENAI` (an emergency switch) turns the provider layer's Bedrock off whatever `LLM_BEDROCK_ENABLED` says. If the Secrets Manager secret contains `PREFER_OPENAI=1`, `inject_aws_secrets()` puts it into the process environment at startup unless the container environment already sets the key. To override it without editing the secret, set the repository variable `PREFER_OPENAI` to `0` (deploy writes it into `.env`; an unset variable writes nothing). The status page names the flag that is responsible.
- Logs: one JSON line per attempt (feature, tier, provider, model, outcome, latency, tokens,
  cost); no prompt text, no user data, errors reduced to class and service code.

## 5. Settings

See `llm_settings()`; all `LLM_*` names are listed in the `LLMSettings` dataclass. Secrets are not
introduced: AWS access uses the instance role; `ANTHROPIC_API_KEY` already exists.

## 6. Price table

Single source: `TOKEN_PRICES` in `backend/app/services/ai_guard.py` (USD per million tokens,
dated 2026-11-03 in that file, Anthropic list prices used as the Bedrock estimate). Not
independently re-verified on 2026-12-01 (see section 1). Override with `AI_PRICES_JSON`.

## 7. Decisions not to do

- Copilot's LangChain agent loop (tool binding, LangGraph) is not rewritten onto Converse: it only
  shares the Bedrock client, breaker and model settings with this layer.
- No botocore `adaptive` retry mode: its client-side limiter can block a thread past the deadline.
- No provisioned throughput, no Bedrock Guardrails, no batch inference changes (briefs stay on
  Anthropic Message Batches, 50 % price).
- No AWS changes made: IAM policy, quota requests and model access are prepared for the owner
  (`infra/bedrock-access.yaml`, report).

## 8. Evidence run

`backend/scripts/llm_evidence.py` was run on 2026-12-01 (output in the report). No model answered:
5.5 models returned `not_enabled`, 4.x models returned `quota_day` (the account's token quota is 0).
The script will print latency, tokens and cost per tier once access and quota exist.


## 9. Defaults and switches (review fixes)

- **Bedrock is off by default** (`LLM_BEDROCK_ENABLED`). With it off each feature keeps the provider,
  model id, temperature and chain it had on `origin/main`; the layer only adds accounting and the
  shared breaker. Moderation sends `temperature=0.0` (only to models that accept sampling).
- `global.` profiles are off by default (`LLM_BEDROCK_GLOBAL_FALLBACK`); `infra/bedrock-access.yaml`
  has `AllowGlobalProfiles=false` to match.
- Deadlines: moderation, screener, router 10 s; SEC insights, news notes 30 s; default 45 s. The fast
  tier uses an 8 s read timeout. With a direct-Anthropic fallback in the plan, Bedrock attempts use at
  most 60% of the deadline (`LLM_ANTHROPIC_FLOOR`).
- Breaker: a denied or out-of-quota base model opens its `us.` and `global.` profiles; a model that
  never succeeded and throttles twice (any wording) opens for 600 s; one half-open probe at a time;
  two `bad_request` answers for the same feature and model open that pair for 600 s; a timeout is not
  retried (the slow call may still bill) and stops further Bedrock attempts for that call.
- LLM calls from `acomplete` run on a dedicated 8-thread pool with a semaphore, not the shared default
  executor.
- `stream()` was removed: nothing in production called it (Copilot streams through LangChain).

### Settings wired in `deploy.yml` (repository variables, unset writes nothing)

`LLM_BEDROCK_ENABLED`, `LLM_BEDROCK_REGION`, `LLM_BEDROCK_GLOBAL_FALLBACK`, `LLM_ANTHROPIC_FALLBACK`,
`LLM_TIER_FALLBACK`, `LLM_DEADLINE_S`, `LLM_FAST_MODELS`, `LLM_STANDARD_MODELS`, `LLM_DEEP_MODELS`,
`LLM_DISABLED_FEATURES`, `LLM_FEATURE_BUDGETS_USD`. Not wired (code defaults, set in the host `.env` or
Secrets Manager if ever needed): `LLM_CONNECT_TIMEOUT_S`, `LLM_READ_TIMEOUT_S`, `LLM_FAST_READ_TIMEOUT_S`,
`LLM_MAX_RETRIES`, `LLM_BACKOFF_*`, `LLM_BREAKER_*`, `BEDROCK_BREAKER_TTL_S`, `LLM_THINKING_MIN_TOKENS`,
`LLM_PROMPT_CACHE`, `LLM_CACHE_MIN_CHARS`, `LLM_MAX_POOL_CONNECTIONS`, `LLM_ANTHROPIC_FLOOR`,
`LLM_ANTHROPIC_<TIER>_MODEL`.

## 10. Parity with main while Bedrock is off, and the insights follow-up

With `LLM_BEDROCK_ENABLED` off the direct-Anthropic path equals main: moderation and news notes use a
60 s read timeout (`LLM_TIMEOUT_S`), the screener 20 s; one retry on 429, 5xx or timeout; no circuit
breaker on direct Anthropic (with Bedrock on: a 60 s cooldown after 3 consecutive failures only). The
shorter deadlines and the 60% Bedrock cap apply only with Bedrock on. News notes with an Anthropic key skip
the note on failure; the `get_llm_haiku` chain (Bedrock, OpenAI, OpenRouter) runs only without a key.

AI-insights follow-up (after both PRs are merged), in `stock_insights/service.py`:

```python
def default_llm_factory():
    from app.services.llm.adapters import layer_chat_model
    return layer_chat_model(max_tokens=MAX_OUTPUT_TOKENS, timeout=MODEL_TIMEOUT_S)
```

It returns None when no provider is configured (as `get_llm_anthropic` does), exposes `.model`, sends
`temperature=0.0` and honors the timeout exactly. Not switched in this PR.

Region: deploy `infra/bedrock-access.yaml` in us-east-2, the Region the app calls from. Keep
`AllowGlobalProfiles=false` unless the owner opts in (together with `LLM_BEDROCK_GLOBAL_FALLBACK=1`).

## 11. Copilot chat and Bedrock

Two separate switches decide where Bedrock is used:

- `LLM_BEDROCK_ENABLED` turns Bedrock on for the provider layer (`app/services/llm/`, background features).
- `COPILOT_BEDROCK` turns Bedrock on or off for the Copilot chat only: the answer chain, the deep model
  and the fast tier. It is read at call time. Unset or blank means on (the default, unchanged behaviour);
  `0`, `false`, `no` or `off` means off. With it off the chat uses the direct Anthropic model
  (`COPILOT_MODEL_ANTHROPIC`), then OpenAI, and the Copilot status probe reports that chain as `ok`
  instead of "unavailable". Other features that call `get_llm_sonnet` or `get_llm_haiku` are not affected.
- `PREFER_OPENAI=1` is the emergency off for both: no Bedrock anywhere in the legacy chains.

Recommended on a reduced-tier account (only Claude Haiku 4.5 and Sonnet 4.6 granted, 10 requests per
minute each; Claude 5 models return AccessDenied): `LLM_BEDROCK_ENABLED=1` and `COPILOT_BEDROCK=0`. One
chat answer makes about 3 model calls, so the quota is too small for the chat, and the direct API serves
the newer model. Set `COPILOT_BEDROCK` (and `COPILOT_MODEL_PRIMARY`, `COPILOT_MODEL_FALLBACK`,
`COPILOT_MODEL_ANTHROPIC` if needed) as repository variables; deploy writes them only when set.

### Stale Bedrock API key (2026-12-02)

`inject_aws_secrets()` copies every key of the application secret into the environment. A leftover
`AWS_BEARER_TOKEN_BEDROCK` from an old account was injected, and botocore prefers a Bedrock bearer token
over the instance role, so every Bedrock call failed with "Authentication failed: Please make sure your
API Key is valid" while the role itself worked.

Now `inject_aws_secrets()` does not inject these names from the secret: `AWS_BEARER_TOKEN_BEDROCK`
(unless `BEDROCK_API_KEY_AUTH=1`) and `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `AWS_SESSION_TOKEN`
(unless `AWS_STATIC_CREDENTIALS_FROM_SECRET=1`). Each opt-in is read from the real process environment.
When a blocked key is found in the secret, one WARNING names the key (never its value or length) once per
process. A value already set in the real process environment is never changed, so the ML jobs and
workflows that pass `AWS_ACCESS_KEY_ID` explicitly are unaffected. Remove the stale key from the secret.
The guard also blocks the web identity, container credential, profile, shared file and `AWS_ENDPOINT_URL*`
names (same opt-in as the static credentials), and never injects the two opt-in names themselves.

The Bedrock provider-layer row on the status page depends on `LLM_FAST_MODELS`, `LLM_STANDARD_MODELS` and
`LLM_DEEP_MODELS` listing only models the account is granted, not on `COPILOT_BEDROCK`.
