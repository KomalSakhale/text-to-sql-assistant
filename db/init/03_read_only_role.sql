-- The role the app connects as. It can SELECT from the permitted tables and nothing else.
-- This is the security boundary: it must hold even if the SQL validator is bypassed.

\set app_password assistant_ro_dev
\getenv app_password APP_DB_PASSWORD

CREATE ROLE assistant_ro LOGIN PASSWORD :'app_password'
    NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS
    CONNECTION LIMIT 20;

-- By default every role may create temporary tables and connect. Take both away.
REVOKE ALL ON DATABASE shop FROM PUBLIC;
REVOKE ALL ON SCHEMA public FROM PUBLIC;
GRANT CONNECT ON DATABASE shop TO assistant_ro;
GRANT USAGE ON SCHEMA public TO assistant_ro;

-- Keep this list the same as ALLOWED_TABLES in .env.
GRANT SELECT ON categories, products, customers, orders, order_items TO assistant_ro;

-- Defaults for every session. The app also sets them for each query.
ALTER ROLE assistant_ro SET default_transaction_read_only = on;
ALTER ROLE assistant_ro SET statement_timeout = '5s';
-- Limits disk use by large sorts. Only a superuser can change this one.
SELECT 'ALTER ROLE assistant_ro SET temp_file_limit = ''256MB'''
WHERE (SELECT rolsuper FROM pg_roles WHERE rolname = current_user) \gexec
