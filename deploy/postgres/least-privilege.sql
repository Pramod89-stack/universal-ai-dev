-- Least-privilege PostgreSQL role for Universal AI Dev.
--
-- Run as a cluster administrator with psql variables, for example:
--
--   psql "$ADMIN_DATABASE_URL" \
--     -v app_user=uad_app \
--     -v app_db=universal_ai_dev \
--     -v app_schema=public \
--     -f deploy/postgres/least-privilege.sql
--
-- This file contains no passwords. Set the login password out-of-band through
-- your secret manager and never commit it:
--
--   ALTER ROLE uad_app PASSWORD '<generated-secret>';
--
-- The application currently initializes and migrates its own schema, so the
-- role needs CREATE on its dedicated schema. It must not own the database,
-- other schemas, or any cluster-level privilege.

\set ON_ERROR_STOP on

-- Create the login role when absent.
SELECT format(
  'CREATE ROLE %I LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS',
  :'app_user'
)
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :'app_user')
\gexec

-- Harden the role if it already exists with broader attributes.
SELECT format(
  'ALTER ROLE %I NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS',
  :'app_user'
)
\gexec

-- Keep PUBLIC out of the application database.
REVOKE ALL ON DATABASE :"app_db" FROM PUBLIC;
GRANT CONNECT ON DATABASE :"app_db" TO :"app_user";

-- Scope DDL to the application schema only. Do not grant CREATE on the
-- database or on other schemas.
REVOKE CREATE ON SCHEMA :"app_schema" FROM PUBLIC;
GRANT USAGE, CREATE ON SCHEMA :"app_schema" TO :"app_user";

-- Runtime data access on existing objects.
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA :"app_schema" TO :"app_user";
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA :"app_schema" TO :"app_user";

-- Runtime data access on objects the role creates later.
ALTER DEFAULT PRIVILEGES FOR ROLE :"app_user" IN SCHEMA :"app_schema"
  GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO :"app_user";
ALTER DEFAULT PRIVILEGES FOR ROLE :"app_user" IN SCHEMA :"app_schema"
  GRANT USAGE, SELECT ON SEQUENCES TO :"app_user";

-- Avoid resolving unqualified objects in other schemas.
ALTER ROLE :"app_user" SET search_path = :"app_schema";

-- Verify the resulting attributes. Expected: f, f, f, f, f (all false).
SELECT rolname, rolsuper, rolcreatedb, rolcreaterole, rolreplication, rolbypassrls
FROM pg_roles
WHERE rolname = :'app_user';
