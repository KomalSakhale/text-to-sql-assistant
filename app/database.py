"""Connection pool, schema description and query execution."""

import logging
import math
from collections.abc import Collection, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Decimal
from typing import Any

import psycopg
from psycopg import errors, sql
from psycopg_pool import ConnectionPool, PoolClosed, PoolTimeout

logger = logging.getLogger(__name__)


class DatabaseUnavailable(Exception):
    """The database cannot be reached."""


class QueryTimeout(Exception):
    """The query ran longer than the statement timeout."""


class QueryFailed(Exception):
    """PostgreSQL refused the query. The message goes to the LLM for a repair, not to users."""


@dataclass(frozen=True)
class QueryResult:
    columns: list[str]
    rows: list[list[Any]]
    truncated: bool


SCHEMA_QUERY = """
    SELECT c.relname, obj_description(c.oid, 'pg_class'),
           a.attname, format_type(a.atttypid, a.atttypmod), col_description(c.oid, a.attnum),
           (SELECT string_agg(pg_get_constraintdef(k.oid), '; ' ORDER BY k.contype DESC, k.conname)
            FROM pg_constraint AS k
            WHERE k.conrelid = c.oid AND k.contype IN ('p', 'f'))
    FROM pg_class AS c
    JOIN pg_namespace AS n ON n.oid = c.relnamespace AND n.nspname = %s
    JOIN pg_attribute AS a ON a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped
    WHERE c.relkind IN ('r', 'p', 'v', 'm')
      AND c.relname = ANY(%s)
      -- Leaves out private columns, together with their comments.
      AND has_column_privilege(c.oid, a.attnum, 'SELECT')
    ORDER BY array_position(%s, c.relname::text), a.attnum
"""

# PostgreSQL only names the table, which does not tell the LLM what to change.
NO_ACCESS = (
    "Permission denied. The query may only use the columns listed in the schema. Name each one, "
    "and do not use * or a whole row."
)

# SQLSTATE classes that mean "the server is unusable", not "the query is wrong".
OUTAGE_CODES = ("08", "28", "3D", "57P", "53300")


class Database:
    def __init__(
        self,
        url: str,
        *,
        wait_seconds: float = 5,
        statement_timeout_ms: int = 15_000,
        max_rows: int = 200,
    ) -> None:
        self._statement_timeout_ms = statement_timeout_ms
        self._max_rows = max_rows
        self._pool = ConnectionPool(
            url,
            min_size=1,
            max_size=10,
            timeout=wait_seconds,
            open=False,
            kwargs={"connect_timeout": 5},
            # Replace connections that died, for example after a database restart.
            check=ConnectionPool.check_connection,
        )

    def open(self) -> None:
        # Does not wait, so the app starts and reports a clear error if the database is down.
        self._pool.open(wait=False)

    def close(self) -> None:
        self._pool.close()

    def __enter__(self) -> "Database":
        self.open()
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    @contextmanager
    def _read_only(self, dataset: str = "") -> Iterator[psycopg.Connection]:
        """A read-only transaction with a statement timeout, always rolled back.

        PostgreSQL shows the rows of an imported table only while its dataset is the one named here.
        """
        try:
            with self._pool.connection() as connection:
                connection.execute("SET TRANSACTION READ ONLY")
                # UTC, so that dates and months do not depend on where the server runs.
                connection.execute(
                    "SELECT set_config('statement_timeout', %s, true),"
                    " set_config('timezone', 'UTC', true), set_config('app.dataset', %s, true),"
                    # A cursor is planned for its first rows, which makes totals slow.
                    " set_config('cursor_tuple_fraction', '1', true)",
                    [str(self._statement_timeout_ms), dataset],
                )
                yield connection
                connection.rollback()
        except (PoolTimeout, PoolClosed) as error:
            raise DatabaseUnavailable from error
        except errors.QueryCanceled as error:
            raise QueryTimeout from error
        except errors.InsufficientPrivilege as error:
            raise QueryFailed(NO_ACCESS) from error
        except psycopg.OperationalError as error:
            if error.sqlstate is None or error.sqlstate.startswith(OUTAGE_CODES):
                raise DatabaseUnavailable from error
            raise QueryFailed(_message(error)) from error
        except psycopg.Error as error:
            raise QueryFailed(_message(error)) from error

    def ping(self) -> None:
        with self._read_only() as connection:
            connection.execute("SELECT 1")

    def describe_schema(self, tables: Collection[str], schema: str = "public") -> str:
        """Describe the permitted tables, with comments and keys, as text for the LLM."""
        names = list(tables)
        with self._read_only() as connection:
            rows = connection.execute(SCHEMA_QUERY, [schema, names, names]).fetchall()

        lines: list[str] = []
        found: list[str] = []
        for table, table_comment, column, data_type, comment, keys in rows:
            if table not in found:
                found.append(table)
                lines.append(f"\nTABLE {table}" + (f" -- {table_comment}" if table_comment else ""))
                if keys:
                    lines.append(f"  keys: {keys}")
            lines.append(f"  {column} {data_type}" + (f" -- {comment}" if comment else ""))

        missing = set(names) - set(found)
        if missing:
            logger.warning("Tables missing or not readable by the app role: %s", sorted(missing))
        return "\n".join(lines).strip()

    def list_tables(
        self, tables: Collection[str], schema: str = "public"
    ) -> list[tuple[str, int, list[tuple[str, str]]]]:
        """Each table's name, number of rows, and columns with their types."""
        names = list(tables)
        columns: dict[str, list[tuple[str, str]]] = {}
        with self._read_only() as connection:
            for row in connection.execute(SCHEMA_QUERY, [schema, names, names]):
                columns.setdefault(row[0], []).append((row[2], row[3]))
            counts = {
                name: connection.execute(
                    sql.SQL("SELECT COUNT(*) FROM {}").format(sql.Identifier(schema, name))
                ).fetchone()
                for name in columns
            }
        return [(name, (counts[name] or (0,))[0], found) for name, found in columns.items()]

    def first_rows(
        self, schema: str, table: str, columns: Collection[str], count: int
    ) -> QueryResult:
        query = sql.SQL("SELECT {} FROM {} LIMIT {}").format(
            sql.SQL(", ").join(map(sql.Identifier, columns)), sql.Identifier(schema, table), count
        )
        return self.run_query(query.as_string(), schema)

    def run_query(self, query: str, dataset: str = "") -> QueryResult:
        """Run one query and return at most max_rows rows.

        A server-side cursor stops reading at the limit without changing the SQL. It also
        makes PostgreSQL refuse anything that is not a plain query.
        """
        with self._read_only(dataset) as connection, connection.cursor(name="assistant") as cursor:
            cursor.execute(query)
            rows = cursor.fetchmany(self._max_rows + 1)
            columns = [column.name for column in cursor.description or []]
        return QueryResult(
            columns=columns,
            rows=[[_json_safe(value) for value in row] for row in rows[: self._max_rows]],
            truncated=len(rows) > self._max_rows,
        )


def _message(error: psycopg.Error) -> str:
    return error.diag.message_primary or type(error).__name__


def _json_safe(value: Any) -> Any:
    if isinstance(value, Decimal):
        value = int(value) if value.is_finite() and value == int(value) else float(value)
    if isinstance(value, float):
        return value if math.isfinite(value) else str(value)
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, (date, datetime, time)):
        return value.isoformat()
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    return str(value)
