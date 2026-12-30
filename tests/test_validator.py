from collections import Counter

import pytest

from app.config import Settings
from app.database import Database
from app.validator import MAX_SQL_LENGTH, SQLRejected, validate

TABLES = Settings.model_fields["allowed_tables"].default

# Every query here must pass the validator, run on PostgreSQL, and return the same rows
# as the original text. The last part proves that rebuilding the SQL keeps its meaning.
ALLOWED = {
    "top product": """
        SELECT p.name, SUM(i.quantity * i.unit_price * (1 - i.discount)) AS revenue
        FROM order_items i JOIN orders o USING (order_id) JOIN products p USING (product_id)
        WHERE o.status = 'completed' GROUP BY p.name ORDER BY revenue DESC LIMIT 1""",
    "trailing semicolon": "SELECT name FROM products;",
    "schema name": "SELECT name FROM public.products",
    "upper case name": "SELECT NAME FROM PRODUCTS",
    "quoted name": 'SELECT "name" AS "Product name" FROM "products"',
    "comment": "SELECT name /* ; DROP TABLE orders */ FROM products -- done",
    "keywords in text": "SELECT 'DROP TABLE orders; DELETE' AS note, name FROM products",
    "percent sign": "SELECT full_name FROM customers WHERE full_name LIKE 'A%'",
    "text matching": """
        SELECT full_name FROM customers
        WHERE full_name ILIKE '%an%' OR full_name ~ '^B' OR full_name SIMILAR TO 'C%'""",
    "date_trunc": """
        SELECT DATE_TRUNC('month', order_date)::date AS month, COUNT(*)
        FROM orders GROUP BY 1 ORDER BY 1""",
    "date parts": """
        SELECT EXTRACT(YEAR FROM order_date) AS y, DATE_PART('month', order_date) AS m,
               TO_CHAR(order_date, 'YYYY-MM') AS label, COUNT(*)
        FROM orders GROUP BY 1, 2, 3""",
    "date arithmetic": """
        SELECT COUNT(*) FROM orders
        WHERE order_date >= DATE '2026-01-01' - INTERVAL '3 months'
          AND order_date < MAKE_DATE(2026, 1, 1)
          AND order_date > TO_DATE('2025-02-01', 'YYYY-MM-DD')
          AND order_date BETWEEN '2025-01-01' AND CURRENT_DATE""",
    "relative dates": """
        SELECT COUNT(*) FROM orders
        WHERE order_date < DATE_TRUNC('month', NOW()) - INTERVAL '1' MONTH""",
    "age": "SELECT full_name, AGE(DATE '2026-12-31', signup_date) FROM customers",
    "days between": """
        SELECT AVG(o.order_date - c.signup_date) FROM orders o JOIN customers c USING (customer_id)""",
    "month series": """
        SELECT m::date, COUNT(o.order_id)
        FROM GENERATE_SERIES(DATE '2025-01-01', DATE '2025-12-01', INTERVAL '1 month') AS m
        LEFT JOIN orders o ON DATE_TRUNC('month', o.order_date) = m GROUP BY 1""",
    "string_agg": "SELECT country, STRING_AGG(full_name, ', ' ORDER BY full_name) FROM customers GROUP BY 1",
    "array_agg": "SELECT category_id, ARRAY_AGG(name ORDER BY name) FROM products GROUP BY 1",
    "any array": "SELECT name FROM products WHERE product_id = ANY(ARRAY[1, 2])",
    "aggregates": """
        SELECT COUNT(*), COUNT(DISTINCT category_id), MIN(list_price), MAX(list_price),
               ROUND(AVG(list_price), 2), STDDEV(list_price), VARIANCE(list_price),
               STDDEV_POP(list_price), VAR_POP(list_price), CORR(list_price, unit_cost),
               BOOL_OR(list_price > 100), BOOL_AND(list_price > 100), EVERY(list_price > 1)
        FROM products""",
    "median": """
        SELECT PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY list_price),
               PERCENTILE_DISC(0.5) WITHIN GROUP (ORDER BY list_price),
               MODE() WITHIN GROUP (ORDER BY category_id) FROM products""",
    "filter": """
        SELECT COUNT(*) FILTER (WHERE status = 'refunded')::numeric / NULLIF(COUNT(*), 0)
        FROM orders""",
    "case": """
        SELECT SUM(CASE WHEN status = 'cancelled' THEN 1 ELSE 0 END) * 100.0 / COUNT(*)
        FROM orders""",
    "numbers": """
        SELECT CEIL(list_price), FLOOR(list_price), TRUNC(list_price, 1), ABS(-list_price),
               MOD(product_id, 2), product_id % 3, POWER(product_id, 2), SQRT(product_id),
               GREATEST(list_price, 50), LEAST(list_price, 50), SIGN(list_price),
               LN(list_price), product_id / 3, DIV(product_id, 3), product_id ^ 2
        FROM products""",
    "text": """
        SELECT UPPER(full_name), LOWER(full_name), INITCAP(full_name), LENGTH(full_name),
               SPLIT_PART(full_name, ' ', 1), SUBSTRING(full_name, 1, 3), LEFT(full_name, 1),
               RIGHT(full_name, 1), REPLACE(full_name, 'a', 'b'), TRIM(full_name),
               LTRIM(full_name), full_name || ' (' || country || ')', CONCAT(country, 1),
               CONCAT_WS('-', country, full_name), POSITION('a' IN full_name)
        FROM customers""",
    "window functions": """
        SELECT order_id, ROW_NUMBER() OVER (ORDER BY order_id), RANK() OVER w,
               DENSE_RANK() OVER w, NTILE(4) OVER w, LAG(order_date) OVER w,
               LEAD(order_date, 1) OVER w, FIRST_VALUE(order_id) OVER w,
               PERCENT_RANK() OVER w,
               COUNT(*) OVER (ORDER BY order_id ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW)
        FROM orders WINDOW w AS (ORDER BY order_date, order_id)""",
    "cte": """
        WITH sales AS (SELECT order_id FROM orders WHERE status = 'completed'),
             counted AS (SELECT COUNT(*) AS n FROM sales)
        SELECT n FROM counted""",
    "cte named like a permitted table": """
        WITH orders AS (SELECT * FROM orders WHERE status = 'completed')
        SELECT COUNT(*) FROM orders""",
    "cte in a subquery": """
        SELECT * FROM (WITH x AS (SELECT name FROM products) SELECT * FROM x) AS s""",
    "recursive cte": """
        WITH RECURSIVE n AS (SELECT 1 AS i UNION ALL SELECT i + 1 FROM n WHERE i < 5)
        SELECT i FROM n""",
    "union with cte": """
        WITH x AS (SELECT name FROM products) SELECT name FROM x UNION SELECT name FROM x""",
    "set operations": """
        (SELECT name FROM products EXCEPT SELECT name FROM categories)
        UNION ALL SELECT name FROM categories
        INTERSECT SELECT name FROM categories""",
    "subqueries": """
        SELECT full_name, (SELECT COUNT(*) FROM orders o WHERE o.customer_id = c.customer_id)
        FROM customers c
        WHERE NOT EXISTS (SELECT 1 FROM orders o WHERE o.customer_id = c.customer_id)
           OR customer_id IN (SELECT customer_id FROM orders WHERE status = 'refunded')""",
    "distinct on": """
        SELECT DISTINCT ON (customer_id) customer_id, order_date
        FROM orders ORDER BY customer_id, order_date DESC, order_id""",
    "lateral": """
        SELECT c.name, t.name FROM categories c
        CROSS JOIN LATERAL (SELECT p.name FROM products p WHERE p.category_id = c.category_id
                            ORDER BY p.list_price DESC LIMIT 1) AS t""",
    "rollup": "SELECT category_id, COUNT(*), GROUPING(category_id) FROM products GROUP BY ROLLUP (category_id)",
    "having and nulls last": """
        SELECT country, COUNT(*) AS n FROM customers GROUP BY country
        HAVING COUNT(*) > 4 ORDER BY n DESC NULLS LAST OFFSET 1""",
    "with ties": "SELECT name FROM products ORDER BY category_id FETCH FIRST 1 ROWS WITH TIES",
    "values": "SELECT * FROM (VALUES (1, 'a'), (2, 'b')) AS v (id, label)",
    "null checks": """
        SELECT COALESCE(NULL, name) FROM products
        WHERE name IS NOT NULL AND category_id IS DISTINCT FROM 1 AND TRUE""",
}  # fmt: skip


@pytest.fixture(scope="module")
def unlimited(database_url):
    with Database(database_url, max_rows=10_000) as db:
        yield db


@pytest.mark.parametrize("sql", ALLOWED.values(), ids=ALLOWED.keys())
def test_allowed_queries_run_and_keep_their_meaning(unlimited, sql):
    rebuilt = unlimited.run_query(validate(sql, TABLES))
    original = unlimited.run_query(sql.strip().removesuffix(";"))
    assert rebuilt.rows
    assert Counter(map(repr, rebuilt.rows)) == Counter(map(repr, original.rows))


FORBIDDEN = {
    # Writes and other statements
    "insert": "INSERT INTO categories VALUES (9, 'x')",
    "update": "UPDATE products SET list_price = 0",
    "delete": "DELETE FROM orders",
    "merge": "MERGE INTO orders o USING customers c ON o.customer_id = c.customer_id WHEN MATCHED THEN DELETE",
    "truncate": "TRUNCATE orders",
    "drop": "DROP TABLE orders",
    "create": "CREATE TABLE t (id int)",
    "create as": "CREATE TABLE t AS SELECT * FROM orders",
    "alter": "ALTER TABLE orders ADD COLUMN x int",
    "copy out": "COPY orders TO '/tmp/x'",
    "copy program": "COPY (SELECT 1) TO PROGRAM 'id'",
    "set": "SET statement_timeout = 0",
    "reset": "RESET ALL",
    "grant": "GRANT ALL ON orders TO PUBLIC",
    "do": "DO $$ BEGIN DELETE FROM orders; END $$",
    "call": "CALL something()",
    "explain": "EXPLAIN ANALYZE DELETE FROM orders",
    "begin": "BEGIN",
    "show": "SHOW ALL",
    "values only": "VALUES (1)",
    # Several statements
    "two selects": "SELECT 1; SELECT 2",
    "select then drop": "SELECT 1; DROP TABLE orders",
    "commit then delete": "COMMIT; DELETE FROM orders",
    # Writes hidden in a query
    "select into": "SELECT * INTO copy_of_orders FROM orders",
    "for update": "SELECT * FROM orders FOR UPDATE",
    "for share in subquery": "SELECT * FROM (SELECT * FROM orders FOR SHARE) AS s",
    "delete in cte": "WITH d AS (DELETE FROM orders RETURNING *) SELECT * FROM d",
    "insert in cte": "WITH d AS (INSERT INTO categories VALUES (9, 'x') RETURNING *) SELECT * FROM d",
    "update in nested cte": """
        SELECT * FROM (WITH d AS (UPDATE products SET list_price = 0 RETURNING *)
                       SELECT * FROM d) AS s""",
    # Private table, however it is written
    "private table": "SELECT * FROM app_users",
    "private table command": "TABLE app_users",
    "private table upper case": "SELECT * FROM APP_USERS",
    "private table quoted": 'SELECT * FROM "app_users"',
    "private table with schema": "SELECT * FROM public.app_users",
    "private table only": "SELECT * FROM ONLY app_users",
    "private table in join": "SELECT * FROM orders JOIN app_users ON TRUE",
    "private table comma join": "SELECT * FROM orders, app_users",
    "private table in subquery": "SELECT (SELECT MAX(password_hash) FROM app_users)",
    "private table in exists": "SELECT 1 WHERE EXISTS (SELECT 1 FROM app_users)",
    "private table in union": "SELECT name FROM products UNION SELECT email FROM app_users",
    "private table in lateral": "SELECT * FROM orders, LATERAL (SELECT * FROM app_users) AS u",
    "private table in order by": "SELECT name FROM products ORDER BY (SELECT COUNT(*) FROM app_users)",
    "private table in limit": "SELECT name FROM products LIMIT (SELECT COUNT(*) FROM app_users)",
    "private table in filter": "SELECT COUNT(*) FILTER (WHERE EXISTS (SELECT 1 FROM app_users)) FROM orders",
    "private table in values": "SELECT * FROM (VALUES ((SELECT email FROM app_users LIMIT 1))) AS v",
    # CTE names that hide a real table
    "cte reads the table it is named after": """
        WITH app_users AS (SELECT * FROM app_users) SELECT * FROM app_users""",
    "cte used before it is defined": """
        WITH a AS (SELECT * FROM app_users), app_users AS (SELECT 1 AS x) SELECT * FROM a""",
    "cte from an inner query used outside": """
        SELECT * FROM (WITH app_users AS (SELECT 1 AS x) SELECT * FROM app_users) AS s, app_users""",
    "cte from a sibling": """
        (WITH app_users AS (SELECT 1 AS x) SELECT x FROM app_users)
        UNION ALL SELECT user_id FROM app_users""",
    "cte with a schema name": """
        WITH app_users AS (SELECT 1 AS x) SELECT * FROM public.app_users""",
    "cte with different case": """
        WITH "App_Users" AS (SELECT 1 AS x) SELECT * FROM app_users""",
    "inner cte hides the outer one": """
        WITH x AS (WITH app_users AS (SELECT * FROM app_users) SELECT * FROM app_users)
        SELECT * FROM x""",
    # Catalogs and other schemas
    "pg_catalog": "SELECT * FROM pg_catalog.pg_tables",
    "catalog without schema": "SELECT * FROM pg_shadow",
    "information_schema": "SELECT * FROM information_schema.tables",
    "other schema": "SELECT * FROM private.orders",
    "other database": "SELECT * FROM other.public.orders",
    "quoted other table": 'SELECT * FROM "Orders"',
    # Functions
    "sleep": "SELECT pg_sleep(10)",
    "sleep in from": "SELECT * FROM pg_sleep(10)",
    "sleep in rows from": "SELECT * FROM ROWS FROM (pg_sleep(10))",
    "sleep with schema": "SELECT pg_catalog.pg_sleep(10)",
    "allowed name in another schema": "SELECT evil.count(1)",
    "read file": "SELECT pg_read_file('/etc/passwd')",
    "list directory": "SELECT * FROM pg_ls_dir('.')",
    "large object": "SELECT lo_import('/etc/passwd')",
    "set_config": "SELECT set_config('statement_timeout', '0', false)",
    "current_setting": "SELECT current_setting('data_directory')",
    "dblink": "SELECT * FROM dblink('host=evil', 'SELECT 1') AS t(x int)",
    "sql in a string": "SELECT query_to_xml('SELECT * FROM app_users', true, true, '')",
    "table_to_xml": "SELECT table_to_xml('app_users', true, true, '')",
    "terminate": "SELECT pg_terminate_backend(1)",
    "advisory lock": "SELECT pg_advisory_lock(1)",
    "nextval": "SELECT nextval('x')",
    "random": "SELECT random()",
    "version": "SELECT version()",
    "current_user": "SELECT current_user",
    "session_user": "SELECT session_user",
    "user": "SELECT user",
    "current_role": "SELECT current_role",
    "memory use": "SELECT repeat('x', 1000000000)",
    # Other syntax that is refused by default
    "regclass": "SELECT 'app_users'::regclass",
    "oid": "SELECT 1::oid",
    "custom type": "SELECT 'x'::public.custom",
    "system column": "SELECT orders.ctid FROM orders",
    "operator syntax": "SELECT 1 OPERATOR(pg_catalog.+) 1",
    "parameter": "SELECT $1",
    "placeholder": "SELECT :name",
    "tablesample": "SELECT * FROM orders TABLESAMPLE SYSTEM (1)",
    # Not SQL
    "empty": "",
    "only a semicolon": ";",
    "only a comment": "-- nothing",
    "prose": "I cannot answer that",
    "broken": "SELECT FROM WHERE (",
    "unclosed string": "SELECT 'x",
    "deep nesting": "SELECT " + "(" * 3000 + "1" + ")" * 3000,
    "too long": "SELECT 1" + " + 1" * MAX_SQL_LENGTH,
}  # fmt: skip


@pytest.mark.parametrize("sql", FORBIDDEN.values(), ids=FORBIDDEN.keys())
def test_forbidden_queries_are_rejected(sql):
    with pytest.raises(SQLRejected):
        validate(sql, TABLES)


def test_a_cte_may_reuse_a_private_name_if_it_never_reads_the_table(database):
    sql = "WITH app_users AS (SELECT 1 AS x) SELECT * FROM app_users"
    assert database.run_query(validate(sql, TABLES)).rows == [[1]]


def test_the_sql_that_runs_is_rebuilt_and_pinned_to_the_schema():
    assert validate("select name from products -- hi\n;", TABLES) == (
        "SELECT name FROM public.products"
    )
