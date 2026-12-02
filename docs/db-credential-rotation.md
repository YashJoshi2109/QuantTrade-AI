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

1. The engine is built from `DATABASE_URL` exactly as before (host, port,
   database, driver, statement timeout, pool settings).
2. A SQLAlchemy `do_connect` hook replaces `user` and `password` on every new
   connection with the pair read from the RDS-managed secret. The pair is cached
   in memory for 5 minutes (`CREDENTIAL_TTL_S`).
3. If the server rejects a login (SQLSTATE 28P01 or 28000, or "authentication
   failed" when psycopg gives no SQLSTATE while connecting), the hook refreshes
   the pair once and retries once. Threads that fail together share one Secrets
   Manager call. A refresh happens at most every 10 seconds
   (`MIN_REFRESH_INTERVAL_S`). If the new pair is not accepted yet, the last pair
   that worked is tried. If everything is rejected, the original error is raised.
4. Open pooled connections are never touched. PostgreSQL keeps the sessions of
   the old password valid. A dead connection is replaced by `pool_pre_ping`,
   and the replacement goes through the hook.

The managed secret is found in this order: `DB_CREDENTIALS_SECRET_ID` (ARN or
name); otherwise `rds:DescribeDBInstances`, matching the instance whose endpoint
equals the host in `DATABASE_URL`, reading `MasterUserSecret.SecretArn`;
otherwise none, and the static credentials in `DATABASE_URL` are used.

Fallbacks (nothing breaks on deploy):

- `APP_ENV=development`, tests, CI, non-PostgreSQL URLs, non-RDS hosts: no AWS
  call is made; static credentials are used.
- First fetch fails: the app starts with the static credentials and tries again
  on later connects (every 30 seconds, `FETCH_RETRY_S`). Start-up never waits on
  Secrets Manager beyond the 3 s connect / 5 s read client timeouts.
- A later refresh fails: the previous pair is kept.
- The secret's `username` differs from the user in `DATABASE_URL` (for example
  after a dedicated app user is introduced): the secret is ignored and the URL
  credentials are used. The master password is never substituted for another user.

Processes: every engine for the app database comes from `app.db.database`, so the
API, the embedded scheduler, the news-worker, Celery, and the migration scripts
that `deploy.yml` runs through `inject_aws_secrets()` all use the hook. The admin
DB explorer's `ADMIN_DB_READONLY_URL` engine is a separate read-only role with its
own password and is deliberately left on its static URL.

## Settings

| Setting | Meaning |
| --- | --- |
| `DB_DYNAMIC_CREDENTIALS` | `0`, `false`, `off` or `no` forces the static `DATABASE_URL` credentials (kill switch). Blank or unset means on. |
| `DB_CREDENTIALS_SECRET_ID` | Optional ARN or name of the managed secret. Blank means discover it from the RDS endpoint. |

Both are GitHub repository variables written to `.env` by `deploy.yml` only when
set. The EC2 role needs `secretsmanager:GetSecretValue` on the managed secret and
`rds:DescribeDBInstances` (it has both today through broader grants).

## Confirming a rotation was survived

- `GET /api/v1/system/status`, service `postgres`: detail ends with
  `credentials: managed secret (refreshed <time>)`, and `meta` carries
  `credential_source`, `credentials_refreshed_at` and `last_refresh_error`.
  `static` means the hook is not in use. A failure reads either
  `Authentication failed: ...` (meta `failure: auth`) or
  `Database unreachable: ...` (meta `failure: unreachable`). `/health` reports
  `database` as `ok`, `auth_failed`, `unreachable` or `degraded`. The status
  endpoint is public, so it never shows the secret id.
- Backend logs, each at most once a minute:
  `db credentials changed (secret version change detected)` when a new version
  is picked up; `db credentials: authentication failure on connect; refreshing`
  when a login was rejected; `db credentials: refresh failed (<ErrorClass>)` when
  Secrets Manager could not be read.
- CloudWatch alarm `quanttrade-prod-DatabaseConnections-zero` (monitoring stack)
  fires when the database has no connections for 10 minutes.

## Forcing a refresh

No restart is needed after a rotation. New connections pick up a changed secret
within 5 minutes by TTL, and immediately after any rejected login. There is no
refresh endpoint; the only way to cut over earlier than that is to restart the
`backend` and `news-worker` containers, which also resets the cache.

## Manual fallback and a warning

`DATABASE_URL` in `quanttrade/backend` still carries a static master password.
It is used only when the provider is unavailable (or `DB_DYNAMIC_CREDENTIALS=0`).
After any rotation that password is stale, so a fallback to it will fail with
authentication errors. If you must run on static credentials, copy the current
password from the managed secret into `DATABASE_URL` and restart. Do not rely on
the static value.

## Recommended follow-ups (not implemented)

1. Create a dedicated least-privilege application database user. The app connects
   as the RDS master user today. With a dedicated user, the master secret is only
   for administration.
2. Narrow the EC2 instance role from `secretsmanager:*` on `*` to read access
   (`GetSecretValue`, `DescribeSecret`) on `quanttrade/backend` and the managed
   secret only, plus `rds:DescribeDBInstances`.
