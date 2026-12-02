# Database credential rotation runbook

## What happened on 2026-12-02

The production database is RDS PostgreSQL `quanttrade-prod` (us-east-2), master
user `quantadmin`, with an RDS-managed master user secret in Secrets Manager
(name pattern `rds!db-<uuid>`). RDS rotates that secret every 7 days. The first
rotation ran at 07:08-07:09 UTC. The app did not use that secret: it read a
static `DATABASE_URL` from the application secret `quanttrade/backend`, which
still held the old password. Connections that were already pooled kept working
(PostgreSQL checks the password only at login). From about 07:37 UTC the pool
recycled them, every new connection failed with `password authentication failed
for user "quantadmin"`, and database-backed endpoints returned 503 for 75
minutes until the new password was copied by hand and the containers restarted.

## How credentials are resolved now

Code: `backend/app/db/credentials.py`, hooked into the engine in
`backend/app/db/database.py`.

Guiding rule: adding Secrets Manager must never make the database less available
than the static URL was. The connect path never waits on AWS while it holds any
usable credential.

1. The engine is built from `DATABASE_URL` exactly as before (host, port,
   database, driver, statement timeout, pool settings).
2. A SQLAlchemy `do_connect` hook replaces `user` and `password` on every new
   connection. It uses the cached managed pair if there is one, even past its
   5 minute TTL, and otherwise the static pair from `DATABASE_URL`. It does not wait.
3. All AWS calls (endpoint discovery, `GetSecretValue`) run in a short-lived
   daemon thread started by the first connect and again whenever the TTL or a
   back-off has elapsed (stale-while-revalidate). Client settings: private boto3
   session, 2 s connect timeout, 3 s read timeout, exactly one attempt. After a
   failed fetch the retry waits 30 s, 60 s, 2 min, then 5 min.
4. Only a login the server REJECTED (SQLSTATE 28P01 or 28000, or "authentication
   failed" when psycopg gives no SQLSTATE while connecting) waits for AWS, for at
   most 5 s in total (`AUTH_WAIT_S`). It then tries, once each and skipping pairs
   already tried: the cached pair, a fresh AWSCURRENT, AWSPENDING (only if its
   version differs), the last pair that worked, the static URL pair. The pair the
   server accepts becomes the cached pair at once; the next background refresh
   reconciles with AWSCURRENT. If all are rejected, the original error is raised.
   A forced refresh runs at most every 3 s.
5. Open pooled connections are never touched. PostgreSQL keeps the sessions of
   the old password valid. A dead connection is replaced by `pool_pre_ping`, and
   the replacement goes through the hook.

Worst time one connection attempt spends in this hook, beyond the database's own
connect time (the engine now sets a libpq `connect_timeout` of 5 s, `DB_CONNECT_TIMEOUT_S`,
0 disables; every candidate attempt inherits it):

| Situation | Time in the hook |
| --- | --- |
| Healthy | none; the hook only reads the cache |
| Secrets Manager down, valid cached pair | none; the cached pair is used |
| Secrets Manager down at startup, valid static pair | none; the static pair is used |
| Rotation window (login rejected) | the rejected attempt (returns at once), up to 5 s waiting for the fetch, then up to four more attempts. A rejected password returns at once, so about 5 s; if the network also fails, one more attempt may take up to 5 s (connect timeout) and ends the sequence, so at most about 10 s |
| Database network black hole | up to 5 s (the connect timeout); no retries, a network error is not an auth failure |

A fetch thread that hangs longer than 30 s is abandoned (it is a daemon thread).
The count is of abandoned threads still alive, not a lifetime total: it drops when
a stale thread returns and resets on any successful refresh. While 3 are alive no
new background fetch starts and one ERROR is logged; it resumes by itself as soon as
one returns, or one fetch is allowed every 10 minutes regardless. A rejected login
may still make its one bounded 5 s attempt unless the cap is hit at that instant, in
which case it goes straight to pending, last-known-good and static. A thread that
dies with an exception backs off like a failed fetch.

The managed secret is found in this order: `DB_CREDENTIALS_SECRET_ID` (ARN or
name); otherwise `rds:DescribeDBInstances`, matching the instance whose endpoint
equals the host in `DATABASE_URL`, reading `MasterUserSecret.SecretArn`;
otherwise none, and the static credentials in `DATABASE_URL` are used.

Fallbacks (nothing breaks on deploy):

- `APP_ENV=development`, tests, CI, non-PostgreSQL URLs, non-RDS hosts: no AWS
  call is made; static credentials are used.
- First fetch fails: the app starts and serves with the static credentials and the
  background thread keeps trying with back-off.
- A later refresh fails: the previous pair is kept.
- No RDS instance matches the endpoint, or it has no managed secret, or the
  secret's `username` differs from the user in `DATABASE_URL` (for example a
  dedicated app user): final for the process. One WARNING is logged and the URL
  credentials are used. The master password is never substituted for another user.
- The managed secret is deleted or the instance is switched to unmanaged with a
  new password in `DATABASE_URL`: the stale managed pair is rejected, the static
  pair is accepted, and a WARNING says only the static credentials worked.

## Which engines are covered

Hooked, because they import `app.db.database`: the API, the embedded scheduler,
the news-worker, Celery, `symbol_identity_refresh`, `model_index`, the status
probe, and the migration scripts that `deploy.yml` runs through
`inject_aws_secrets()`.

Not hooked, and why:

- `backend/app/services/admin_db_explorer.py` (`ADMIN_DB_READONLY_URL`): a
  separate read-only role with its own static password, not the master user.
- ML Batch (`infra/ml-pipeline-stack.yaml` `DatabaseUrl`, `backend/ml/*`): the
  Batch image contains only `ml/` and `configs/` (no `app/`), `ml.entrypoint` talks
  to the backend over HTTP, and `batch_config.database_url` is read but never used
  to connect. So nothing breaks on 2026-12-09. Whether that URL holds the master
  user cannot be read from the repo (the parameter is `NoEcho`); if it does, its
  password is stale after every rotation. A WARNING sits at the parameter.
- `backend/ml/gate_pipeline.py` `load_ohlcv_postgres` and `backend/ml/experiments.py`
  fallback: manual research helpers; the weekly gate workflows use panels or
  synthetic data and set no database URL.
- `rag/vector_store_pg.py`: a standalone prototype that is not part of any image
  or deploy workflow in this repository (defaults to in-memory sqlite).
- Hand-run scripts (`backend/scratch*.py`, `debug_enum_db.py`, `fix_enums.py`,
  `backend/scripts/seed_local_db.py`): they take a URL from the operator.

A test fails if a new `create_engine(` or `psycopg.connect(` appears under
`backend/app` without the hook or an allowlist entry that states a reason.

## Settings

| Setting | Meaning |
| --- | --- |
| `DB_DYNAMIC_CREDENTIALS` | `0`, `false`, `off` or `no` forces the static `DATABASE_URL` credentials (kill switch). Blank or unset means on. |
| `DB_CONNECT_TIMEOUT_S` | libpq connect timeout in seconds for the app engine (default 5; blank is the default; 0 disables). Read at start-up, not a deploy variable. |
| `DB_CREDENTIALS_SECRET_ID` | Optional ARN or name of the managed secret. Blank means discover it from the RDS endpoint. |

Both are GitHub repository variables written to `.env` by `deploy.yml` only when
set. They take effect only with a deploy (the `.env` is rebuilt and the
containers are recreated), not instantly. The EC2 role needs
`secretsmanager:GetSecretValue` on the managed secret and
`rds:DescribeDBInstances` (it has both today through broader grants).

## Confirming a rotation was survived

- `GET /api/v1/system/status`, service `postgres`: detail contains
  `credentials: managed secret` and meta has `credential_source`. `static` means
  the hook is not in use. This endpoint is public, so it carries no secret id, no
  refresh time and no error class; those are in the logs. A failure reads
  `Authentication failed ...` (meta `failure: auth`), `Database unreachable ...`
  (`failure: unreachable`, a network problem) or `Database connection failed ...`
  (`failure: connection_failed`, for example too many clients or pg_hba).
  `/health` reports `database` as `ok`, `auth_failed`, `unreachable`,
  `connection_failed` or `degraded` (also used when the check exceeds 5 s). One check runs at a time in a worker
  thread; calls that arrive meanwhile get the last known value with `database_age_s`.
- Backend logs, each at most once a minute:
  `db credentials changed (secret version change detected)`;
  `db credentials: authentication failure on connect; refreshing from Secrets Manager`;
  `db credentials: refresh failed (<ErrorClass>)`;
  `db credentials: no RDS instance matched this endpoint ...` or
  `... only the static DATABASE_URL credentials were accepted` (WARNING: the
  static fallback is in use).
- CloudWatch alarm `quanttrade-prod-DatabaseConnections-zero` (monitoring stack)
  fires when the database has no connections for 10 minutes. It is a backstop: it
  only fires after the pools have drained.

## "degraded" with a credential refresh note

The `postgres` probe meta has `credential_refresh`: `ok`, `failing` or `paused`. The
probe reports `degraded` when the source is the managed secret and refreshes are
paused (fetch threads hung) or have been failing for more than 30 minutes. The
database still works on the cached credentials, but a password rotation in that state
would lock the app out. What to do: check DNS from the host and the instance role
(`rds:DescribeDBInstances`, `secretsmanager:GetSecretValue`), look for
`refresh failed (<ErrorClass>)` or the `fetch threads are hung` ERROR in the backend
logs, and if it does not clear, restart the `backend` and `news-worker` containers.

## Forcing a refresh

No restart is needed after a rotation. New connections pick up a changed secret
within 5 minutes by TTL, and within seconds after any rejected login. There is no
refresh endpoint; the only faster cut-over is restarting the `backend` and
`news-worker` containers.

## Post-deploy checklist

After the deploy that contains this change, check all of these:

1. The status page `postgres` row reads `credentials: managed secret`.
2. `/health` `database` is `ok`.
3. Logs show the managed secret was loaded (`db credentials: loaded from the managed
   secret`) and no `refresh failed` and no static-fallback WARNING.

If it reads `static`, the rotation on 2026-12-09 WILL repeat the outage. Check: the
instance role has `rds:DescribeDBInstances` and `secretsmanager:GetSecretValue` on the
managed secret; or set the repository variable `DB_CREDENTIALS_SECRET_ID` to the secret's
ARN and redeploy. The log line says which case it is (`refresh failed (<ErrorClass>)`,
`no RDS instance matched ...`).

## Rehearsal (do this before 2026-12-09, safely)

A failed rehearsal on production is a repeat of the 2026-12-02 incident (database
endpoints return 503) until it is recovered by hand. Rehearse like this:

1. If a non-production database with an RDS-managed secret exists, rehearse there
   first and stop if anything is unclear. Do not rehearse on production without it
   if you can avoid it.
2. On production, start only when `/api/v1/system/status` already shows
   `credentials: managed secret` for `postgres`, and in a quiet hour.
3. The OWNER runs the rotation (an assistant must not rotate production secrets).
   Use the RDS console (the instance, Configuration, the master credentials secret,
   then rotate immediately); this is the documented path. `aws secretsmanager
   rotate-secret` may not be accepted for an RDS-managed secret.
4. Watch for about 10 minutes: `/api/v1/system/status` and `/health` stay `ok`;
   backend logs show `db credentials changed (secret version change detected)`
   and possibly one `authentication failure on connect; refreshing` line; no 503s.
5. Recovery if it goes wrong (the procedure used on 2026-12-02): copy the managed
   secret's current password into `DATABASE_URL` inside the application secret
   `quanttrade/backend`, then restart the `backend` and `news-worker` containers.
   About two minutes once started. The kill switch (`DB_DYNAMIC_CREDENTIALS=0`)
   only takes effect with a deploy, and after any rotation the static
   `DATABASE_URL` password is stale unless someone has synced it, so the kill
   switch alone does not recover an outage.

## Manual fallback and a warning

`DATABASE_URL` in `quanttrade/backend` still carries a static master password.
It is used only when the provider is unavailable (or `DB_DYNAMIC_CREDENTIALS=0`),
and as the last candidate after a rejected login. After any rotation that
password is stale. If you must run on static credentials, copy the current
password from the managed secret into `DATABASE_URL` and restart. Do not rely on
the static value.

## Recommended follow-ups (not implemented)

1. Create a dedicated least-privilege application database user. The app connects
   as the RDS master user today. With a dedicated user, the master secret is only
   for administration.
2. Narrow the EC2 instance role from `secretsmanager:*` on `*` to read access
   (`GetSecretValue`, `DescribeSecret`) on `quanttrade/backend` and the managed
   secret only, plus `rds:DescribeDBInstances`.
