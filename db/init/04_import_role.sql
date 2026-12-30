-- The role that saves imported data. It can create its own schemas and nothing else: it
-- cannot read or change the demo tables or app_users. The assistant never runs SQL as this
-- role. Safe to run again on a database that already exists (see README).

\set import_password assistant_import_dev
\getenv import_password IMPORT_DB_PASSWORD

-- Hosted databases have no superuser. This lets the administrator there create things that
-- belong to the new role.
SET createrole_self_grant = 'set, inherit';

SELECT 'CREATE ROLE assistant_import NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS'
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'assistant_import') \gexec

ALTER ROLE assistant_import LOGIN PASSWORD :'import_password'
    CONNECTION LIMIT 10;

GRANT CONNECT, CREATE ON DATABASE shop TO assistant_import;

-- What was imported. Each dataset's tables live in a schema named after its id.
CREATE SCHEMA IF NOT EXISTS assistant_data AUTHORIZATION assistant_import;
CREATE TABLE IF NOT EXISTS assistant_data.datasets (
    id         text PRIMARY KEY,
    name       text NOT NULL,
    source     text NOT NULL,
    tables     jsonb NOT NULL,
    examples   jsonb NOT NULL,
    notes      jsonb NOT NULL,
    rules      text NOT NULL DEFAULT '',
    created_at timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE assistant_data.datasets OWNER TO assistant_import;
