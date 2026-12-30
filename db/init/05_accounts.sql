-- Accounts, sign-ins, and who may see which dataset. Safe to run again on a database that
-- already exists (see README). The role that runs the LLM's SQL cannot read any of this.

CREATE TABLE IF NOT EXISTS assistant_data.users (
    id            text PRIMARY KEY,
    username      text NOT NULL UNIQUE,
    password_hash text NOT NULL,
    created_at    timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE assistant_data.users OWNER TO assistant_import;
-- A guest tries the demo without an account. The row goes when the visit has ended.
ALTER TABLE assistant_data.users ADD COLUMN IF NOT EXISTS guest boolean NOT NULL DEFAULT false;

-- Lets a forgotten password be replaced. Only a hash of the code is kept.
ALTER TABLE assistant_data.users ADD COLUMN IF NOT EXISTS recovery_hash text;

-- Only a hash of each token is kept, so a copy of this table cannot be used to sign in.
CREATE TABLE IF NOT EXISTS assistant_data.sessions (
    token_hash text PRIMARY KEY,
    user_id    text NOT NULL REFERENCES assistant_data.users ON DELETE CASCADE,
    expires_at timestamptz NOT NULL
);
ALTER TABLE assistant_data.sessions OWNER TO assistant_import;

-- A dataset without an owner was imported before accounts existed. Nobody sees it until the
-- first account is created, which becomes its owner.
ALTER TABLE assistant_data.datasets
    ADD COLUMN IF NOT EXISTS owner_id text REFERENCES assistant_data.users,
    ADD COLUMN IF NOT EXISTS shared boolean NOT NULL DEFAULT false,
    ADD COLUMN IF NOT EXISTS private_columns jsonb NOT NULL DEFAULT '{}';

-- Tables imported before each one was tied to its dataset (see app/datasets.py).
DO $$
DECLARE
    found record;
BEGIN
    FOR found IN
        SELECT t.schemaname, t.tablename
        FROM assistant_data.datasets d JOIN pg_tables t ON t.schemaname = d.id
        WHERE NOT t.rowsecurity
    LOOP
        EXECUTE format('ALTER TABLE %I.%I ENABLE ROW LEVEL SECURITY',
                       found.schemaname, found.tablename);
        EXECUTE format('CREATE POLICY one_dataset ON %I.%I FOR SELECT TO assistant_ro'
                       ' USING (current_setting(''app.dataset'', true) = %L)',
                       found.schemaname, found.tablename, found.schemaname);
    END LOOP;
END
$$;
