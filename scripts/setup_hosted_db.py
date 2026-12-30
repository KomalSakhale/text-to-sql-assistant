"""Prepare a hosted PostgreSQL, such as Neon, for the public demo.

    uv run python scripts/setup_hosted_db.py

Put the administrator's connection string in .env first, as HOSTED_ADMIN_URL. The script runs
db/init/ there and writes the values for the web host to .env.hosted. Git ignores both files.
The app itself never gets the administrator's password.

It is safe to run again, for example after an update: accounts and data stay, and the two
passwords in .env.hosted are used again.
"""

import os
import re
import secrets
import subprocess
import sys
from pathlib import Path

import psycopg
from dotenv import dotenv_values
from psycopg import conninfo

ROOT = Path(__file__).parent.parent
OUTPUT = ROOT / ".env.hosted"
DATABASE = "shop"  # the name that the scripts in db/init/ expect
FIRST_TIME_ONLY = ("01_schema.sql", "02_data.sql", "03_read_only_role.sql")
EVERY_TIME = ("04_import_role.sql", "05_accounts.sql")


def run_with_psql(admin: dict[str, str], files: list[str], passwords: dict[str, str]) -> None:
    """Uses psql from the local "db" container, because the scripts need psql's commands."""
    variables = passwords | {
        "PGHOST": admin["host"],
        "PGPORT": str(admin.get("port", 5432)),
        "PGUSER": admin["user"],
        "PGPASSWORD": admin["password"],
        "PGDATABASE": DATABASE,
        "PGSSLMODE": admin.get("sslmode", "require"),
    }
    # Only the names are on the command line. The values travel in the environment.
    names = [part for name in variables for part in ("-e", name)]
    scripts = [part for name in files for part in ("-f", f"/docker-entrypoint-initdb.d/{name}")]
    command = ["docker", "compose", "exec", "-T", *names, "db"]
    command += ["psql", "-q", "-v", "ON_ERROR_STOP=1", "--single-transaction", *scripts]
    subprocess.run(command, cwd=ROOT, env=os.environ | variables, check=True)  # noqa: S603


def main() -> int:
    settings = dotenv_values(ROOT / ".env")
    url = settings.get("HOSTED_ADMIN_URL") or ""
    if not url:
        print("Add HOSTED_ADMIN_URL=... to .env first. See docs/guide.md, Put it online.")
        return 1
    admin = conninfo.conninfo_to_dict(url)
    # A connection pooler would not keep the settings that the scripts make.
    admin["host"] = admin["host"].replace("-pooler.", ".")

    with psycopg.connect(**admin, autocommit=True) as connection:
        found = connection.execute("SELECT 1 FROM pg_database WHERE datname = %s", [DATABASE])
        if not found.fetchone():
            connection.execute(f"CREATE DATABASE {DATABASE}")
    with psycopg.connect(**admin | {"dbname": DATABASE}) as connection:
        is_new = connection.execute("SELECT to_regclass('public.orders')").fetchone() == (None,)

    before = dotenv_values(OUTPUT) if OUTPUT.exists() else {}
    if not is_new and not before:
        print("The database is already set up, but .env.hosted is missing. Restore that file.")
        return 1

    def password(name: str) -> str:
        old = conninfo.conninfo_to_dict(before[name] or "")["password"] if before else None
        return str(old or secrets.token_urlsafe(32))

    passwords = {
        "APP_DB_PASSWORD": password("DATABASE_URL"),
        "IMPORT_DB_PASSWORD": password("IMPORT_DATABASE_URL"),
    }
    # Written first, so that the passwords are not lost if the next step fails half-way.
    place = f"{admin['host']}:{admin.get('port', 5432)}/{DATABASE}"
    mode = f"sslmode={admin.get('sslmode', 'require')}"
    values = {
        "GEMINI_API_KEY": settings.get("GEMINI_API_KEY") or "",
        "DATABASE_URL": f"postgresql://assistant_ro:{passwords['APP_DB_PASSWORD']}@{place}?{mode}",
        "IMPORT_DATABASE_URL": "postgresql://assistant_import:"
        f"{passwords['IMPORT_DB_PASSWORD']}@{place}?{mode}",
    }
    OUTPUT.write_text("".join(f"{k}={v}\n" for k, v in values.items()), encoding="utf-8")

    files = [*(FIRST_TIME_ONLY if is_new else ()), *EVERY_TIME]
    try:
        run_with_psql(admin, files, passwords)
    except subprocess.CalledProcessError:
        if is_new:
            OUTPUT.unlink()  # nothing was saved, because the scripts run in one transaction
        print("Setting up the database failed. The message above says why.")
        return 1

    with psycopg.connect(values["DATABASE_URL"]) as connection:
        [orders] = connection.execute("SELECT COUNT(*) FROM orders").fetchone() or [0]
        for hidden in ("app_users", "assistant_data.users"):
            try:
                with connection.transaction():
                    connection.execute(f"SELECT 1 FROM {hidden}")  # noqa: S608
                print(f"STOP: the assistant's role can read {hidden}. Do not deploy.")
                return 1
            except psycopg.errors.InsufficientPrivilege:
                pass
    psycopg.connect(values["IMPORT_DATABASE_URL"]).close()
    host = re.sub(r"^[^.]+", "...", admin["host"])
    print(f"Ready: {orders} demo orders on {host}. The values to copy are in {OUTPUT.name}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
