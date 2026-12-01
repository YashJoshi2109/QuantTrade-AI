# Linked brokerage accounts: operator runbook

This document is for the person who runs QuantTrade AI in production. It covers how the read-only brokerage connection feature works, how to switch it on, and what to do when something goes wrong.

A "linked account" is a brokerage account a user connects so the app can read their holdings. The feature never trades and never moves money. Plaid is live on a free Trial plan with 10 lifetime connections. SnapTrade is built but switched off.

## Architecture

- Tables (`backend/app/services/linked/models.py`): `linked_connections`, `linked_accounts`, `linked_holdings`, `linked_transactions`, `link_consents`, `provider_slots`, `linked_user_budgets` (per-user lifetime count), `linked_pending_removals` (provider removals still to retry), `linked_settings` (the admin-set access mode), `linked_access_grants` (allowlist), `linked_events` (append-only lifecycle trail), and a SnapTrade user table. The three newest tables are created by `create_all` at startup; nothing existing was altered.
- Provider adapters: `plaid_adapter.py` and `snaptrade_adapter.py` implement one shared interface (`types.py`). `catalog.py` lists supported brokers and routes each to a provider.
- Routes (`backend/app/api/linked.py`, prefix `/api/v1/linked`): `/brokers`, `/consent`, `/link`, `/plaid/exchange`, `/snaptrade/complete`, `/connections`, `/connections/{id}/sync`, `DELETE /connections/{id}`, `/holdings`, `/transactions`.
- Daily job: `linked_daily_sync` runs at 22:30 UTC in the backend scheduler and refreshes every connection in status `active`, `error` or `pending_disconnect`, then retries up to 5 pending removals (see "Pending removals"). There is no separate container.
- Webhooks: `POST /api/v1/linked/plaid/webhook` (verified with Plaid's signed JWT and a body hash; see "Webhook verification keys") and `POST /api/v1/linked/snaptrade/webhook` (verified with the SnapTrade signature; returns 404 while SnapTrade is off).
- Accounts: only Plaid accounts of type `investment` or `brokerage` are stored. Checking, savings, credit and loan accounts that come with the same Item are dropped, and rows stored for them earlier are deleted at the next sync.
- Which broker a connection is: Link opens on the picked broker when the catalog knows its Plaid institution id, but the user can still choose another institution inside Plaid. After the exchange the app asks Plaid (`/item/get`) which institution the new Item belongs to and stores that institution id, name and matching broker. The values the browser sent are used only when that lookup fails. When no catalog broker matches, `broker_slug` is `other`. The broker list marks a broker "Linked" by institution id. A stored slug counts only for a broker that has no catalog institution id, and `other` never counts. Brokers without a catalog id therefore show "Linked" only for connections made before this rule. Duplicates are still blocked by institution id at exchange, first on the browser's value and again on Plaid's (see "Slot accounting").
- Credentials: the provider access token is encrypted with Fernet (`crypto.py`) and stored in `linked_connections.credential_enc`. Brokerage passwords and account numbers are never stored. The Plaid and SnapTrade SDK loggers are pinned to WARNING when their clients are built, and the database engine hides bound parameters from logs and errors.
- Responses: `/holdings`, `/transactions` and `/connections` are sent with `Cache-Control: no-store`. `/holdings` carries `as_of`, the time of the newest successful sync across the user's connections.
- Copilot tool: `get_my_linked_holdings` (`backend/app/services/copilot/linked_tools.py`) runs only when the model calls it for the signed-in user.
- Frontend: the Connect flow is in `frontend/src/components/linked/`, used on Settings (section "Brokerage") and Portfolio.

## Settings

All settings are environment variables read by `backend/app/config.py`. The deploy workflow writes them to `/opt/quanttrade/.env`.

| Setting | Code default | Meaning |
| --- | --- | --- |
| `LINKED_ENABLED` | `False` | Master switch. When false, or when the feature is not ready (see "Readiness"), every linked route returns 404, the daily job does nothing and the Copilot tool is not offered. |
| `LINKED_TOKEN_KEYS` | empty | Comma-separated Fernet keys. The first key encrypts; all keys can decrypt. Required before any connection can be saved. |
| `PLAID_CLIENT_ID` | empty | Plaid client id. |
| `PLAID_SECRET` | empty | Plaid secret for the environment in `PLAID_ENV`. |
| `PLAID_ENV` | `sandbox` | `sandbox` or `production`. Surrounding spaces and letter case are ignored (`Production ` works). Any other value fails settings validation and stops the entire backend at startup, not just this feature. |
| `PLAID_ITEM_LIMIT` | `10` | Lifetime Plaid connection budget. See "Slot accounting". A value that is not a whole number of 0 or more is ignored with a warning in the log and the default is used. |
| `PLAID_USER_ITEM_LIMIT` | `2` | Lifetime Plaid connections one user may spend. Same fallback rule as `PLAID_ITEM_LIMIT`. See "Per-user limit". |
| `LINKED_BETA_USER_IDS` | empty | Production only. Comma-separated user ids allowed to make new connections. Empty means admins only. Since the admin page exists it is only the fallback and an extra allowlist; see "Production beta" and "Admin page and access modes". |
| `PLAID_WEBHOOK_URL` | empty | Sent to Plaid with each link token so Plaid knows where to post events. |
| `PLAID_REDIRECT_URI` | empty | Sent with each link token for OAuth institutions. Must match the Plaid Dashboard exactly. |
| `LINKED_TRANSACTIONS_ENABLED` | `False` | Also pull investment transactions. See "Transactions switch". |
| `SNAPTRADE_ENABLED` | `False` | Turns on SnapTrade routing and its webhook. |
| `SNAPTRADE_CLIENT_ID` | empty | SnapTrade client id. |
| `SNAPTRADE_CONSUMER_KEY` | empty | SnapTrade consumer key. Also verifies SnapTrade webhooks. |

`LINKED_ENABLED`, `LINKED_TRANSACTIONS_ENABLED` and `SNAPTRADE_ENABLED` accept `1`/`0`, `true`/`false`, `yes`/`no`, `on`/`off` (any case). A blank or unrecognised value is logged as a warning and treated as false, so it never stops the backend.

### Readiness

The feature is live only when all of these hold: `LINKED_ENABLED` is true, `PLAID_CLIENT_ID` and `PLAID_SECRET` are non-empty, and `LINKED_TOKEN_KEYS` holds at least one key and every key in it is a valid Fernet key. The check is `linked_ready()` in `backend/app/services/linked/readiness.py`. It gates every linked route (404 with detail `Not found`), the daily job and the Copilot tool. The frontend treats that 404 as "feature off": it hides the Settings "Brokerage" card and the Portfolio "Linked accounts" section. A half-configured deployment therefore shows nothing and cannot spend a slot.

### What the deploy workflow does

`.github/workflows/deploy.yml` passes these through. A value is written to `.env` only when it is non-empty.

- Secrets (GitHub Secrets of the same name): `LINKED_TOKEN_KEYS`, `PLAID_CLIENT_ID`, `PLAID_SECRET`, `PLAID_ENV`, `PLAID_WEBHOOK_URL`, `PLAID_REDIRECT_URI`, `SNAPTRADE_ENABLED`, `SNAPTRADE_CLIENT_ID`, `SNAPTRADE_CONSUMER_KEY`.
- Repository variables with literal fallbacks: `LINKED_ENABLED` (falls back to `0`), `PLAID_ITEM_LIMIT` (`10`), `PLAID_USER_ITEM_LIMIT` (`2`), `LINKED_BETA_USER_IDS` (empty), `LINKED_TRANSACTIONS_ENABLED` (`0`).

Both the workflow and the code default to off. Before anything is copied to the server, the step "Check linked account settings" fails the deploy if any of these values contains a line break (a line break would split the value across `.env` lines). It names the setting but never prints the value. Store the value on one line and deploy again.

## Default behavior and the half-configured state

With none of the new secrets and variables set, the workflow writes `LINKED_ENABLED=0`. Every linked route returns 404, the daily job returns immediately, and the Copilot tool is absent. Production behaves as it did before this feature. Deploying the code changes nothing for users.

With `LINKED_ENABLED=1` but `LINKED_TOKEN_KEYS` or a `PLAID_*` value empty (or a key that does not parse), the readiness gate keeps the feature off exactly as if the flag were 0: every route returns 404, nothing is shown to users, and no slot can be spent. Fix the missing value and deploy again.

Two cases the gate does not catch:

- A `PLAID_CLIENT_ID` or `PLAID_SECRET` that is set but wrong. `POST /link` then fails at Plaid with 502 `provider_error` and the user sees a "could not start the link" error. No slot is used, because the slot is taken later, at exchange.
- With `LINKED_ENABLED=1` and `PLAID_ENV` left unset, the app talks to Plaid Sandbox.

Set `LINKED_ENABLED=1` only after all of the launch checklist below is done.

## Owner launch checklist

Only the account owner can do these. Nobody else should handle the values.

1. Create the Plaid team on the Trial plan.
2. In the Plaid Dashboard, add the redirect URI `https://www.quanttrade.us/linked/oauth`.
3. In the Plaid Dashboard, add the webhook `https://www.quanttrade.us/api/v1/linked/plaid/webhook`. The same URL goes into `PLAID_WEBHOOK_URL`.
4. Check the Plaid OAuth institutions page to see whether Fidelity is listed and what registration it needs.
5. Generate the encryption key on your own machine:

   ```
   python -c "from cryptography.fernet import Fernet;print(Fernet.generate_key().decode())"
   ```

6. Store the secrets in two places: GitHub Secrets (used by the deploy workflow) and the AWS Secrets Manager secret `quanttrade/backend`. Keys to store: `LINKED_TOKEN_KEYS`, `PLAID_CLIENT_ID`, `PLAID_SECRET`, `PLAID_ENV`, `PLAID_WEBHOOK_URL`, `PLAID_REDIRECT_URI`.
7. First run in Sandbox. Set `PLAID_ENV=sandbox` with the Sandbox secret, set the repository variable `LINKED_ENABLED=1`, and deploy. Connect "First Platypus Bank" with the test login `user_good` / `pass_good`. Check that holdings appear, then disconnect.
   Sandbox connections do not count against the plan at Plaid, but the app counts them in `provider_slots` in whatever database the backend is using. Disconnecting never lowers the count. A Sandbox run against the production database therefore leaves `provider_slots.used` at 1 or more. A local development database is separate from production, so local Sandbox testing does not change the production count.
8. Before switching to production, delete any remaining Sandbox test connections and reset the counter in the production database (the UPDATE is in "Correcting `provider_slots.used` by hand", with `used` set to 0 for provider `plaid`).
9. Switch to production: store the production `PLAID_SECRET`, set `PLAID_ENV=production`, deploy, and make one real connection. In production only admins (or the users in `LINKED_BETA_USER_IDS`) can start a new connection until an admin sets an access mode; see "Production beta" and "Admin page and access modes".
10. Send the written questions in "Open questions" before real users are invited.

## Slot accounting

The Trial plan allows 10 Plaid Items for the life of the account. An Item is one user's connection to one institution. Plaid counts an Item when the public token is exchanged, and disconnecting does not free it.

How the app tracks this:

- Table `provider_slots`, row `plaid`, column `used`. `PLAID_ITEM_LIMIT` is the cap; the stored `limit` column follows it.
- `POST /plaid/exchange` reserves a slot and inserts a placeholder connection with status `pending` in one committed step, then calls Plaid. The placeholder has a 10-minute time to live. After that, a second attempt for the same institution removes it. The unique key on user, provider and institution stops a double submit from exchanging twice. Users never see `pending` rows.
- The slot is refunded in one case only: Plaid answers the exchange with a 4xx and a real `error_code`. Then Plaid refused the call and no Item exists. A 5xx, a timeout or a non-JSON reply may arrive after Plaid acted, so the slot stays spent.
- Disconnecting never touches `provider_slots`.
- When no slots are left, `/link` returns 409 `slots_full` and the broker shows as waitlist.
- After the exchange the app asks Plaid which institution the Item belongs to. If it is an institution this user already has a connection for, the new Item is removed at Plaid (or recorded as a pending removal if that fails), the placeholder is deleted, and the user gets 409 `already_linked` ("<institution> is already linked."). Plaid counted the Item, so the global slot and the user's count both stay spent.

### Per-user limit

Table `linked_user_budgets` (one row per user and provider) counts the lifetime Plaid connections each user has spent. It moves in lock-step with `provider_slots`: it is incremented in the same transaction as the slot reservation and decremented only in the same refund (a definitive Plaid rejection). Disconnecting never lowers it, so disconnecting and reconnecting counts again. When `used` reaches `PLAID_USER_ITEM_LIMIT`, `/link` (new links) and `/plaid/exchange` return 409 `user_limit` with "You have reached the limit of brokerage connections for your account." Fixing an existing connection (update mode) is never limited.

To give one user a different allowance, set a limit (1 to 5) on their allowlist row on the admin Brokerage page; no deploy is needed and their counter is not changed. To change the allowance for everyone, set the repository variable `PLAID_USER_ITEM_LIMIT` and deploy. Lowering a user's count by hand (`UPDATE linked_user_budgets SET used = used - 1 ...`) is still possible but is no longer the way to do it; it does not change the global slot count, which caps the whole plan.

### Production beta

When `PLAID_ENV=production`, only some users may start a new connection (`/link` without a connection id, `/plaid/exchange`, and a new SnapTrade connection). Everyone else gets 403 `beta_only`, and `GET /brokers` shows every broker as `waitlist` for them. Existing connections of any user keep working, whatever the rule: list, holdings, sync, "Fix connection" and disconnect. In sandbox everyone may connect.

Who may is decided by the access mode an admin sets on the Brokerage admin page (see "Admin page and access modes"). **Until an admin sets a mode, nothing has changed:** a non-empty `LINKED_BETA_USER_IDS` admits exactly the users listed (admins not on the list may not), and an empty one admits admins only (`ADMIN_EMAILS`).

### Admin page and access modes

Admins open **Brokerage** in the admin console (`/admin/brokerage`; non-admins get a 404 as for the rest of the console). The backend is `backend/app/api/admin_linked.py`, mounted at `/api/v1/admin/linked/*`. The page loads even when linked accounts are not ready and says which requirement is missing (the switch, the Plaid keys or the encryption key; yes or no only, never a value).

Access mode (table `linked_settings`, key `access_mode`), applied to creating NEW connections in production:

| Mode | Who may create a new connection |
| --- | --- |
| no mode set (default) | Exactly the old rule: users in `LINKED_BETA_USER_IDS` if it lists any (admins not on it may not), otherwise admins only. |
| `admins_only` | Admins only. The env list and the allowlist are ignored. |
| `allowlist` | Admins (all of them, unlike the default rule), users with an allowlist row, and users in `LINKED_BETA_USER_IDS`. The env list and the allowlist add up. |
| `everyone` | Any signed-in user whose email is verified, and admins. |

Opening to `everyone` needs an explicit confirmation: the page shows how many Plaid slots remain and the API refuses unless the request carries that same number (`confirm_slots_remaining`), so a stale page cannot open the beta by accident. Changing a mode never touches existing connections, and no mode changes the global slot limit, the per-user cap, consent, duplicate checks or the rate limits: `everyone` only lets more people reach those checks.

**Per-user limit.** An allowlist row can carry a lifetime limit of 1 to 5 that replaces `PLAID_USER_ITEM_LIMIT` for that user. It changes the cap only; the user's counter (`linked_user_budgets.used`) is never lowered, and the shared 10 slots still run out for everyone. Removing the row clears the override. The override applies in every mode while the row exists. This replaces the hand-written `UPDATE linked_user_budgets` shown above.

**Emails are masked** on this page (`a•••@e•••.com`), as everywhere in the console. A typed email still works in the add form and the search box matches real addresses on the server; to see a real address use the console's reveal flow, which asks for a reason and is audited.

**What an admin sees.** Overview (feature state, provider environment, slots used and left, users and connections, connections by status, pending removals, the newest successful sync of any kind, the transactions switch), connections (user id, email and username, institution, broker, provider, status, created, last synced, last error code, number of accounts and holdings, the user's lifetime count against their limit), the allowlist, pending removals (including the provider item id, which is needed to clean up in the provider's dashboard) and the latest 100 events. Connection detail also shows the provider item id and is audited.

**What an admin does not see, on purpose.** No holding, quantity, cost basis, account name, balance or market value, not even a total per connection. An operator does not need users' wealth to run the feature, and the privacy policy says holdings are used to answer the user's own questions. No credential, access token or sealed value is ever returned or logged. In-progress (`pending`) placeholders are not listed; they are counted on the overview.

**Actions.** Sync now (shares the users' cooldown), disconnect (the same removal as a user's own: provider first or a pending-removal record, then the stored data; it never frees a slot or lowers the user's count), change mode, add, change or remove an allowlist user, retry a pending removal. Every action writes one row to `admin_audit_log` (actor, action, target, reason, no secrets; actions named `linked.*`; adding or changing an allowlist user needs a reason of at least 5 characters like the other changes) and one row to `linked_events`. The audit row is committed just after the change, in a separate commit, as elsewhere in the console. An event is written in a savepoint or after the change is committed, so a failure to record an event can never undo or block the change it describes (it is logged as `linked_event_not_recorded`). If the access mode cannot be read in production the app admits admins only. Nothing emails or notifies users.

**Activity trail.** `linked_events` records connected, disconnected (by the user, by an admin, or because the provider revoked it), status changes and the admin actions above. It holds the event, user, connection id, provider, institution display name and one short detail (a status change, an error code, a mode); no credential and no portfolio data. Events start with this release. When a user deletes their account, the event rows keep only the event type, provider and time: the institution name and connection id are cleared and the user link is removed. Admin audit rows for a disconnect hold ids only.

#### Opening the beta: checklist

1. Open Brokerage in the admin console. Check the overview says ready, `plaid_env` is `production`, and read "Plaid slots left". Every connection spends one slot for good, so decide how many people to admit before you start.
2. Check "Pending provider removals" is empty or understood. Retry any row; for one that keeps failing, remove the item id in the Plaid Dashboard by hand.
3. Choose `allowlist` and add the first users by email or id. Raise one user's limit only when there is a reason; leave the default otherwise.
4. Choose `everyone` only if you accept that anyone verified can use the remaining slots. The page asks you to confirm the number of slots left.
5. Watch the overview and the activity list. When the slots left reach 0, new links return 409 `slots_full` and users see the waitlist. Switch back to `admins_only` to stop admitting people sooner.

### Request limits per user

Counted per user in Redis (or in process memory when Redis is down), each answered with 429 `rate_limited` when exceeded. The exchange and link limits count only real provider attempts: a request refused earlier (403 `beta_only`, 428 consent, 409 duplicate or in progress, 409 `user_limit` or `slots_full`) is not counted. An exchange that reaches Plaid counts even if Plaid fails it.

- `/plaid/exchange`: 3 per 24 hours.
- `/link` for a new connection: 10 per hour.
- `/link` in update mode ("Fix connection"): 6 per hour per connection.
- `/consent`: 10 per hour.
- The Plaid and SnapTrade webhooks: 60 per minute per client IP. The Redis counter is created with its expiry in one step, so it cannot be left without one.

### Log codes

- `linked_slot_spent_unbacked`: the slot was spent but the connection could not be saved (for example the database write failed; a missing or invalid encryption key cannot cause it, because the readiness gate keeps the feature off). The user saw an error. What to do: nothing is lost beyond one slot, because the placeholder is removed. Find the cause from the exception class in the log line (`code=`) and fix it. If you are sure no Item exists at Plaid, you may refund the slot by hand.
- `linked_orphan_item_not_removed`: the app also failed to remove the Item at Plaid after a failed save (or after a duplicate found by the `/item/get` check). The line carries `item=` (the Plaid item id, not a secret). The app records it in `linked_pending_removals` and the daily job retries the removal; see "Pending removals". It still counts as a slot, and `used` already reflects that.
- `linked_pagination_capped`: a transactions fetch stopped after 50 pages. The sync keeps what it read. Repeated lines for one connection point to a provider paging bug.

### Correcting `provider_slots.used` by hand

Compare `used` to the number of Items Plaid shows in the Dashboard. If `used` is too high because of a known refund that did not happen:

```
UPDATE provider_slots SET used = <correct number> WHERE provider = 'plaid';
```

Never set it below the number of Items that exist at Plaid, or the app will let users exceed the plan.

### Raising `PLAID_ITEM_LIMIT` after an upgrade

Upgrading from Trial to a paid plan is one-way and starts per-Item billing. After upgrading, set the repository variable `PLAID_ITEM_LIMIT` to the new cap and deploy. The stored limit updates at the next reservation. Do not edit `used`.

## Pending removals

Disconnecting asks the provider to remove the Item. If that fails for any reason (outage, wrong keys, SnapTrade switched off), the app first writes a row to `linked_pending_removals` (provider, provider item id, the sealed credential, attempt count, last error code), then deletes the connection and its accounts, holdings and transactions as usual. The table has no link to users, so rows survive account deletion. A revocation webhook removes nothing at the provider and writes no row.

The daily job retries up to 5 rows per run, fewest attempts first and then oldest, so rows that keep failing never block newer ones (SnapTrade rows wait while SnapTrade is off). Pending placeholders (no Item exists) are deleted without a provider call and never recorded. A row is deleted when the removal succeeds or the provider says the item no longer exists (`ITEM_NOT_FOUND`). Each failure logs `linked pending removal failed item=<id> code=<code>`; a cleared row logs only its own row id. After 30 attempts the job logs `linked_pending_removal_gave_up` once and stops retrying, but keeps the row.

The admin Brokerage page lists these rows (provider, provider item id, attempts, last error code, created) and has a Retry now action, which makes one removal attempt even for a row that gave up. To clear rows by hand: remove the Item in the Plaid Dashboard (search by item id), then delete the row:

```
SELECT id, provider, provider_item_id, attempts, last_error_code, created_at FROM linked_pending_removals;
DELETE FROM linked_pending_removals WHERE id = '<id>';
```

To retry a given-up row, set `attempts = 0` for it. Never copy `credential_enc` anywhere; it is a sealed access token.

## Transactions switch

`LINKED_TRANSACTIONS_ENABLED` defaults to off. On paid Plaid plans the first call to the investments transactions endpoint adds a second subscription for that Item, and it is billed per Item. Holdings alone are enough for the current screens. Turn it on only after you have decided to pay for it. When it is on, the first sync reads a longer history and later syncs read a shorter window.

## Key rotation

1. Generate a new key (command in the checklist).
2. Put it first in `LINKED_TOKEN_KEYS`, followed by the existing key, comma-separated: `NEWKEY,OLDKEY`.
3. Update GitHub Secrets and the AWS secret, then deploy. New tokens are encrypted with the new key. Old tokens still open with the old key.
4. Tokens are not re-encrypted automatically. The preferred path is a one-off script that opens each `credential_enc` with the old key and seals it with the new key. The app has no such command yet, so it must be written. The old key can be dropped only after every stored token has been re-sealed.
5. Asking users to disconnect and reconnect also works, but each reconnect is a new Plaid exchange and spends one lifetime slot per connection. Treat it as a last resort.

Dropping a key that still protects a token makes that connection fail to open. The connection then shows as a sync problem. If you are unsure, keep the old key.

## Connection states

| State | Meaning | What the user sees |
| --- | --- | --- |
| `active` | Syncing normally. | Connected |
| `login_required` | The institution needs the user to sign in again. Set by webhook or a failed sync. The daily job skips it. After "Fix connection" the app syncs at once, which sets it back to `active`. | Sign-in needed, with a reconnect action |
| `pending_disconnect` | Plaid warns the connection will expire soon. The daily job still syncs it. | Expiring soon, with a reconnect action |
| `error` | A sync or webhook error. The daily job retries it. | Sync problem |
| `revoked` | The user withdrew permission at the institution. The app deletes the connection and its data at once, so this state is not stored. | The connection disappears |
| `pending` | Internal placeholder while an exchange is in flight. | Never shown |

"Sync now" (`POST /connections/{id}/sync`) has a cooldown per connection. After a successful sync it is 10 minutes. After any other outcome (a failed sync, an error) it is 60 seconds; it is never released outright, so repeated failing syncs stay bounded. Issuing a "Fix connection" link token shortens a running cooldown to at most 30 seconds (it never creates or lengthens one), so a user who has just repaired a connection can sync again shortly.

## Webhook verification keys

Plaid signs each webhook with a key named by the `kid` in the token header. The app rejects a `kid` that is empty, longer than 64 characters or contains anything other than letters, digits, `.`, `_` and `-`, before any lookup. Keys are fetched from Plaid's `/webhook_verification_key/get` and cached per process. A cached key is refreshed after 24 hours when the fetch budget allows. If no fetch is available, or the refresh fails, the cached key keeps being served (it was not expired when stored); it is replaced only by a successful fetch and dropped only when that fetch shows Plaid has expired it. A `kid` whose fetch failed is not fetched again for 60 seconds (an unknown `kid` is refused meanwhile; a known one is served from cache). All fetches share a budget of 10 per minute, of which unknown `kid`s may use at most 8, so 2 are always left for refreshing known keys; an unknown `kid` beyond that is answered 401 without calling Plaid, and Plaid retries later. A token whose `iat` is not a finite number is rejected.

## Incident steps

### Suspected credential exposure

1. Rotate `PLAID_SECRET` in the Plaid Dashboard. Update GitHub Secrets and AWS Secrets Manager, then deploy.
2. Rotate `LINKED_TOKEN_KEYS` as above, with the exposed key removed once tokens are replaced.
3. Call Plaid's `/item/access_token/invalidate` for each Item. Per Plaid's documentation, it rotates the access token for the same Item: it returns a new token, the old one stops working, and the Item and its slot are kept. Verify this against the Plaid API reference before relying on it. Seal the returned token and store it in `credential_enc` for that connection. No user action and no new slot are needed. The app has no built-in command for this yet, so it needs a one-off script. Until the new token is stored, the connection fails to sync. Do not ask users to disconnect and reconnect unless there is no other way, because each reconnect spends a lifetime slot.
4. If the database may have been exposed, treat stored tokens as compromised. Without the key they cannot be read, but do steps 1 to 3 anyway.

### SnapTrade breach notice

If SnapTrade is enabled and you suspect a breach affecting SnapTrade data or credentials, notify SnapTrade within 24 hours. Keep their security contact on file before enabling.

### Turning the feature off

Set the repository variable `LINKED_ENABLED=0` and deploy. (Removing a required secret has the same effect through the readiness gate, but use the flag.) Routes return 404, the daily job stops, and the Copilot tool is not offered. Stored data and slot counts stay. While the flag is 0 the Plaid webhook returns 404. Plaid retries and then gives up, so status changes in that window are missed. That includes revocation events that would have deleted stored data. After turning the feature back on, run a manual sync for each connection and check the Plaid Dashboard for revoked Items.

## Compliance guardrails in force

- Read-only. No code path places an order or moves money.
- Pull-based only. Nothing sends notifications built on linked data. SnapTrade's policy requires analysis to be user-requested. Do not add alerts, emails or digests that use linked holdings.
- Consent first. The user must tick the consent checkbox (unchecked every time the step is shown) and press "Agree and Continue". A click carried over from the previous screen, such as the second click of a double click on a broker, is ignored. The server stores one record per user, provider and copy version (`link_consents`), with a hashed IP; accepting again refreshes the time and hash. Only a consent to the current copy version counts (`CONSENT_COPY_VERSION` in `backend/app/api/linked.py`, now `2026-11-30`; the frontend must send the same value). `/consent` rejects any other version with 422 `consent_outdated`. `/link` and `/plaid/exchange` return 428 without a current consent. When the consent copy changes, bump the constant in both places; every user then consents again.
- The AI model receives only ticker, name, type, quantity, market value, weight and cost basis per holding, plus portfolio totals (also registered as the `linked:totals` fact so a quoted total is not marked unverified), an as-of time (the broker's price date, else the last successful sync) and a `needs_reconnect` flag. It never receives account names, institution names, ids or tokens. The tool's description tells the model to describe and analyze, not to give trade instructions.
- No "buy" or "sell" advice. Screen copy reads "Read-only. Informational only, not investment advice." The privacy page has a "Linked brokerage accounts" section.

## Open questions to send in writing before production

1. Plaid and SnapTrade: is it permitted for an LLM service provider to process the user's holdings (tickers, quantities, values) to answer that user's questions? Ask each in writing and keep the replies.
2. Plaid: is Fidelity available on the Trial plan, and is OAuth registration needed first?
3. SnapTrade: the broker slugs in `backend/app/services/linked/catalog.py` are unverified guesses. Confirm each against SnapTrade's brokerage list. SnapTrade's free plan is for personal use only, so enabling it for users needs the paid Launch plan.

## Not yet verified

These need Plaid Sandbox keys and have not been run against the real service:

- The real Plaid SDK response shapes. The normalizers are tested against fixtures written from the documentation.
- The browser Link flow end to end.
- Whether the Content Security Policy in `frontend/next.config.js` allows everything Plaid Link loads. It allows `cdn.plaid.com` for scripts and frames, and `connect-src` has no Plaid host. Check the browser console during the Sandbox run.
- The OAuth redirect round trip through `/linked/oauth`.
- Whether Plaid accepts `institution_id` on `/link/token/create` for US institutions (used to open Link on the picked broker). If Plaid rejects it with a 4xx, the app logs `plaid link preselect rejected` and retries once without it, so Link opens on the normal institution search.
