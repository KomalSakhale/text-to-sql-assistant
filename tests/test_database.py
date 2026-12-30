"""Database checks that skip the validator, to prove the role is safe without it."""

from decimal import Decimal

import psycopg
import pytest

from app.config import Settings
from app.database import (
    Database,
    DatabaseUnavailable,
    QueryFailed,
    QueryTimeout,
    _json_safe,
)

TABLES = Settings.model_fields["allowed_tables"].default

WRITES = {
    "delete": "DELETE FROM orders",
    "update": "UPDATE products SET list_price = 1",
    "insert": "INSERT INTO categories VALUES (99, 'x')",
    "truncate": "TRUNCATE order_items",
    "drop": "DROP TABLE order_items",
    "alter": "ALTER TABLE orders ADD COLUMN x int",
    "create table": "CREATE TABLE public.t (id int)",
    "create temporary table": "CREATE TEMP TABLE t (id int)",
    "create schema": "CREATE SCHEMA s",
    "lock rows": "SELECT * FROM orders FOR UPDATE",
    "run a program": "COPY (SELECT 1) TO PROGRAM 'id'",
}


@pytest.mark.parametrize("sql", WRITES.values(), ids=WRITES.keys())
def test_role_has_no_write_privileges_even_in_a_writable_transaction(raw_connection, sql):
    raw_connection.execute("SET default_transaction_read_only = off")
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        raw_connection.execute(sql)
    assert raw_connection.execute("SELECT COUNT(*) FROM orders").fetchone() == (600,)


@pytest.mark.parametrize("sql", WRITES.values(), ids=WRITES.keys())
def test_app_refuses_writes_without_the_validator(database, sql):
    with pytest.raises(QueryFailed):
        database.run_query(sql)


def test_a_write_inside_a_cte_is_refused(database):
    with pytest.raises(QueryFailed):
        database.run_query("WITH d AS (DELETE FROM orders RETURNING *) SELECT * FROM d")


def test_several_statements_are_refused(database):
    with pytest.raises(QueryFailed):
        database.run_query("SELECT 1; COMMIT; DELETE FROM orders")


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM app_users",
        "SELECT password_hash FROM public.app_users",
        "SELECT query_to_xml('SELECT * FROM app_users', true, true, '')",
        "SELECT * FROM pg_shadow",
        "SELECT pg_read_file('postgresql.conf')",
    ],
)
def test_role_cannot_read_private_data(raw_connection, database, sql):
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        raw_connection.execute(sql)
    with pytest.raises(QueryFailed):
        database.run_query(sql)


def test_role_has_select_on_the_permitted_tables_and_nothing_else(raw_connection):
    granted = raw_connection.execute("""
        SELECT c.relname, p.privilege
        FROM pg_class c
        CROSS JOIN unnest(ARRAY['SELECT', 'INSERT', 'UPDATE', 'DELETE', 'TRUNCATE',
                                'REFERENCES', 'TRIGGER']) AS p (privilege)
        WHERE c.relnamespace = 'public'::regnamespace AND c.relkind = 'r'
          AND has_table_privilege(c.oid, p.privilege)""").fetchall()
    assert set(granted) == {(table, "SELECT") for table in TABLES}

    role = raw_connection.execute("""
        SELECT rolsuper, rolcreatedb, rolcreaterole, rolreplication, rolbypassrls,
               (SELECT COUNT(*) FROM pg_auth_members WHERE member = r.oid)
        FROM pg_roles r WHERE rolname = current_user""").fetchone()
    assert role == (False, False, False, False, False, 0)


def test_role_defaults(raw_connection):
    settings = {
        name: raw_connection.execute(f"SHOW {name}").fetchone()[0]
        for name in ("default_transaction_read_only", "statement_timeout", "temp_file_limit")
    }
    assert settings == {
        "default_transaction_read_only": "on",
        "statement_timeout": "5s",
        "temp_file_limit": "256MB",
    }


def test_slow_queries_time_out_and_the_pool_recovers(database_url):
    with Database(database_url, statement_timeout_ms=200) as db:
        with pytest.raises(QueryTimeout):
            db.run_query("SELECT pg_sleep(3)")
        assert db.run_query("SELECT 1 AS one").rows == [[1]]


def test_rows_are_capped(database_url):
    with Database(database_url, max_rows=5) as db:
        cut = db.run_query("SELECT order_id FROM orders ORDER BY order_id")
        assert (cut.rows, cut.truncated) == ([[1], [2], [3], [4], [5]], True)
        exact = db.run_query("SELECT order_id FROM orders ORDER BY order_id LIMIT 5")
        assert (len(exact.rows), exact.truncated) == (5, False)


def test_default_cap_is_200_rows(database):
    result = database.run_query("SELECT * FROM orders")
    assert (len(result.rows), result.truncated) == (200, True)


def test_columns_are_reported_for_an_empty_result(database):
    result = database.run_query("SELECT name, list_price FROM products WHERE FALSE")
    assert (result.columns, result.rows) == (["name", "list_price"], [])


def test_dates_do_not_depend_on_the_server_time_zone(database):
    result = database.run_query("SELECT DATE_TRUNC('month', DATE '2026-03-15')")
    assert result.rows == [["2026-03-01T00:00:00+00:00"]]


def test_unreachable_database(database_url):
    url = "postgresql://nobody:wrong@127.0.0.1:1/none"
    with Database(url, wait_seconds=0.5) as db, pytest.raises(DatabaseUnavailable):
        db.ping()


def test_schema_has_comments_and_keys_but_no_private_table(database):
    schema = database.describe_schema([*TABLES, "app_users"])
    assert "TABLE products -- Products the shop sells." in schema
    assert "discount numeric(4,2) -- Fraction from 0 to 1" in schema
    assert "FOREIGN KEY (category_id) REFERENCES categories(category_id)" in schema
    assert "app_users" not in schema
    assert "password" not in schema


def test_values_become_json_safe():
    assert _json_safe(Decimal("2.00")) == 2
    assert _json_safe(Decimal("2.50")) == 2.5
    assert _json_safe(Decimal("NaN")) == "nan"
    assert _json_safe(float("inf")) == "inf"
    assert _json_safe([Decimal("1.5"), None]) == [1.5, None]
