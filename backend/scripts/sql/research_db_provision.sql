-- Research DB provisioning. Run ONCE, by the owner, as the RDS master user, with psql.
-- Nothing in the repository runs this file.
--
-- What it creates, on the existing RDS instance (no new instance, no new cost):
--   database  quanttrade_research          (a second logical database next to production)
--   role      quanttrade_research_rw       LOGIN: the offline research worker (creates and writes research tables)
--   role      quanttrade_research_ro       LOGIN: read-only access to the research tables (notebooks, review)
--
-- Isolation it sets up:
--   * CONNECT on the research database is revoked from PUBLIC and granted to the two research roles only.
--     The production application role is not granted it.
--   * CONNECT on the production database is revoked from PUBLIC and granted back to the production
--     application role (and any role you list below), so the research roles cannot connect to it.
--   * Server-side timeouts on the research roles (defence in depth; the worker also sets them per session).
--   * Small connection limits on the research roles, so the worker can never take the production
--     application's connection slots.
--
-- Limits, stated plainly: the RDS master user administers the instance and can always grant itself access
-- to either database. These grants stop ACCIDENTAL cross-access (a wrong URL, a wrong role), which is
-- what the application-level refusals in backend/data/research_db also stop.
--
-- Passwords are psql variables, never written in this file or in the repository. Example:
--
--   psql "host=<rds-endpoint> port=5432 dbname=postgres user=<master-user> sslmode=require" \
--        -v prod_db=<production-database-name> \
--        -v prod_app_role=<role-the-application-logs-in-as> \
--        -v research_rw_password="$(openssl rand -base64 30)" \
--        -v research_ro_password="$(openssl rand -base64 30)" \
--        -f backend/scripts/sql/research_db_provision.sql
--
-- Generate the two passwords in your shell as above and store them where you keep secrets (see
-- "Credentials" in the pull request that added this file). Do not paste them into a terminal history
-- that is synced anywhere.
--
-- Read the output of step 0 before step 3 runs: every role it lists, other than the research roles, needs
-- CONNECT on the production database. The script grants it back to :prod_app_role. If any OTHER role in
-- that list needs production access (a monitoring or replication role, for example), stop the script
-- (it pauses on \prompt) and add a GRANT for it first.

\set ON_ERROR_STOP on

-- 0. Who can connect to the production database today (before anything changes).
SELECT r.rolname AS can_connect_to_production_now
FROM pg_roles r
WHERE r.rolcanlogin
  AND has_database_privilege(r.rolname, :'prod_db', 'CONNECT')
ORDER BY 1;

\prompt 'Every role above that must keep production access other than the application role has been noted. Press Enter to continue, Ctrl-C to stop. ' _continue

-- 1. Roles. LOGIN, no inheritance of other roles, small connection limits.
CREATE ROLE quanttrade_research_rw LOGIN NOINHERIT CONNECTION LIMIT 3 PASSWORD :'research_rw_password';
CREATE ROLE quanttrade_research_ro LOGIN NOINHERIT CONNECTION LIMIT 2 PASSWORD :'research_ro_password';

ALTER ROLE quanttrade_research_rw SET statement_timeout = '30s';
ALTER ROLE quanttrade_research_rw SET lock_timeout = '5s';
ALTER ROLE quanttrade_research_rw SET idle_in_transaction_session_timeout = '60s';
ALTER ROLE quanttrade_research_ro SET statement_timeout = '60s';
ALTER ROLE quanttrade_research_ro SET default_transaction_read_only = on;
ALTER ROLE quanttrade_research_ro SET idle_in_transaction_session_timeout = '60s';

-- 2. The research database. Only the research roles may connect.
CREATE DATABASE quanttrade_research;
REVOKE ALL ON DATABASE quanttrade_research FROM PUBLIC;
GRANT CONNECT ON DATABASE quanttrade_research TO quanttrade_research_rw, quanttrade_research_ro;
GRANT TEMPORARY ON DATABASE quanttrade_research TO quanttrade_research_rw;

-- 3. The production database: no PUBLIC connect, so the research roles cannot reach it.
GRANT CONNECT ON DATABASE :"prod_db" TO :"prod_app_role";
REVOKE CONNECT ON DATABASE :"prod_db" FROM PUBLIC;
REVOKE ALL ON DATABASE :"prod_db" FROM quanttrade_research_rw, quanttrade_research_ro;

-- 4. Inside the research database: the read-write role creates and owns the research tables
--    (python -m data.research_db create runs as it); the read-only role reads them.
\connect quanttrade_research
REVOKE ALL ON SCHEMA public FROM PUBLIC;
GRANT USAGE, CREATE ON SCHEMA public TO quanttrade_research_rw;
GRANT USAGE ON SCHEMA public TO quanttrade_research_ro;
-- The RDS master user is not a superuser: ALTER DEFAULT PRIVILEGES FOR ROLE x needs membership in x
-- (without it: "permission denied to change default privileges"). Take membership for these two
-- statements only, then give it back. PostgreSQL 16+ syntax.
GRANT quanttrade_research_rw TO CURRENT_USER WITH INHERIT TRUE, SET TRUE;
ALTER DEFAULT PRIVILEGES FOR ROLE quanttrade_research_rw IN SCHEMA public
    GRANT SELECT ON TABLES TO quanttrade_research_ro;
ALTER DEFAULT PRIVILEGES FOR ROLE quanttrade_research_rw IN SCHEMA public
    GRANT USAGE, SELECT ON SEQUENCES TO quanttrade_research_ro;
REVOKE quanttrade_research_rw FROM CURRENT_USER;

-- 5. Check (read the output): the research roles cannot connect to production, the application role
--    cannot connect to research.
SELECT rolname,
       has_database_privilege(rolname, 'quanttrade_research', 'CONNECT') AS research_connect,
       has_database_privilege(rolname, :'prod_db', 'CONNECT')            AS production_connect
FROM pg_roles
WHERE rolname IN ('quanttrade_research_rw', 'quanttrade_research_ro', :'prod_app_role')
ORDER BY 1;

-- Rollback (owner, as master; drops the research data):
--   DROP DATABASE quanttrade_research;
--   GRANT CONNECT ON DATABASE <prod_db> TO PUBLIC;      -- only if PUBLIC had it before step 3
--   DROP ROLE quanttrade_research_rw; DROP ROLE quanttrade_research_ro;
