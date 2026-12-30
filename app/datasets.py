"""Saves imported tables, each dataset in its own PostgreSQL schema.

This is the only module that writes. It uses its own role, which cannot touch the demo
tables or app_users. The role that runs the LLM's SQL gets SELECT on the new tables only.
"""

import logging
import secrets
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import psycopg
from psycopg import sql
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool, PoolClosed, PoolTimeout

from app.database import DatabaseUnavailable
from app.importers import ImportProblem, PreparedTable, RawTable, prepare
from app.schemas import Dataset, DatasetColumn, DatasetTable
from app.validator import FUNCTIONS_THAT_LOOK_LIKE_COLUMNS, SYSTEM_COLUMNS

logger = logging.getLogger(__name__)

COLUMNS = "id, name, source, tables, examples, notes, rules"


class DatasetStore:
    def __init__(self, url: str, *, max_rows: int, wait_seconds: float = 5) -> None:
        self._max_rows = max_rows
        self._pool = ConnectionPool(
            url,
            min_size=0,
            max_size=4,
            timeout=wait_seconds,
            open=False,
            kwargs={"connect_timeout": 5, "row_factory": dict_row},
            check=ConnectionPool.check_connection,
        )

    def __enter__(self) -> "DatasetStore":
        self._pool.open(wait=False)
        return self

    def __exit__(self, *_: object) -> None:
        self._pool.close()

    @contextmanager
    def _transaction(self) -> Iterator[psycopg.Connection[dict[str, Any]]]:
        """All or nothing: a failed import leaves no trace."""
        try:
            with self._pool.connection() as connection:
                yield connection
        except (PoolTimeout, PoolClosed, psycopg.OperationalError) as error:
            raise DatabaseUnavailable from error
        except psycopg.Error as error:
            logger.exception("Saving or reading a dataset failed")
            raise ImportProblem("The data could not be saved in the database.") from error

    def list_all(self) -> list[Dataset]:
        with self._transaction() as connection:
            rows = connection.execute(
                f"SELECT {COLUMNS} FROM assistant_data.datasets ORDER BY created_at DESC"  # noqa: S608
            ).fetchall()
        return [Dataset(**row) for row in rows]

    def get(self, dataset_id: str) -> Dataset | None:
        with self._transaction() as connection:
            row = connection.execute(
                f"SELECT {COLUMNS} FROM assistant_data.datasets WHERE id = %s",  # noqa: S608
                [dataset_id],
            ).fetchone()
        return Dataset(**row) if row else None

    def add(self, name: str, source: str, raw: list[RawTable]) -> Dataset:
        dataset_id = f"ds_{secrets.token_hex(6)}"
        with self._transaction() as connection:
            words = connection.execute("SELECT word FROM pg_get_keywords() WHERE catcode <> 'U'")
            reserved = {row["word"] for row in words}
            reserved |= FUNCTIONS_THAT_LOOK_LIKE_COLUMNS | SYSTEM_COLUMNS
            tables = prepare(raw, reserved, self._max_rows)

            schema = sql.Identifier(dataset_id)
            connection.execute(sql.SQL("CREATE SCHEMA {}").format(schema))
            for table in tables:
                self._save_table(connection, dataset_id, table)
            connection.execute(sql.SQL("GRANT USAGE ON SCHEMA {} TO assistant_ro").format(schema))
            connection.execute(
                sql.SQL("GRANT SELECT ON ALL TABLES IN SCHEMA {} TO assistant_ro").format(schema)
            )

            dataset = Dataset(
                id=dataset_id,
                name=name,
                source=source,
                tables=[
                    DatasetTable(
                        name=table.name,
                        rows=table.row_count,
                        columns=[DatasetColumn(name=c.name, type=c.type) for c in table.columns],
                    )
                    for table in tables
                ],
                examples=suggest_questions(tables),
                notes=[note for table in tables for note in table.notes],
            )
            connection.execute(
                "INSERT INTO assistant_data.datasets (id, name, source, tables, examples, notes)"
                " VALUES (%s, %s, %s, %s, %s, %s)",
                [
                    dataset_id,
                    name,
                    source,
                    Jsonb([table.model_dump() for table in dataset.tables]),
                    Jsonb(dataset.examples),
                    Jsonb(dataset.notes),
                ],
            )
        return dataset

    @staticmethod
    def _save_table(connection: psycopg.Connection, schema: str, table: PreparedTable) -> None:
        name = sql.Identifier(schema, table.name)
        columns = sql.SQL(", ").join(
            sql.SQL("{} {}").format(sql.Identifier(c.name), sql.SQL(c.type)) for c in table.columns
        )
        connection.execute(sql.SQL("CREATE TABLE {} ({})").format(name, columns))
        with connection.cursor().copy(sql.SQL("COPY {} FROM STDIN").format(name)) as copy:
            copy.set_types([column.type for column in table.columns])
            for row in zip(*(column.values for column in table.columns), strict=True):
                copy.write_row(row)
        for column in table.columns:
            if column.comment:
                connection.execute(
                    sql.SQL("COMMENT ON COLUMN {} IS {}").format(
                        sql.Identifier(schema, table.name, column.name), sql.Literal(column.comment)
                    )
                )
        connection.execute(sql.SQL("ANALYZE {}").format(name))

    def set_rules(self, dataset_id: str, rules: str) -> bool:
        with self._transaction() as connection:
            done = connection.execute(
                "UPDATE assistant_data.datasets SET rules = %s WHERE id = %s", [rules, dataset_id]
            )
        return done.rowcount == 1

    def delete(self, dataset_id: str) -> bool:
        with self._transaction() as connection:
            done = connection.execute(
                "DELETE FROM assistant_data.datasets WHERE id = %s", [dataset_id]
            )
            # Only an id found in our own list is ever dropped.
            if done.rowcount == 1:
                connection.execute(
                    sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(dataset_id))
                )
        return done.rowcount == 1


def suggest_questions(tables: list[PreparedTable]) -> list[str]:
    """Example questions built from the columns, without calling the LLM."""
    # The table with the most kinds of column gives the most interesting questions.
    table = max(
        tables,
        key=lambda t: (
            any(c.choices for c in t.columns),
            len({c.type for c in t.columns}),
            t.row_count,
        ),
    )

    def words(name: str) -> str:
        return name.replace("_", " ")

    def is_measure(name: str) -> bool:
        return not any(
            part in {"id", "year", "code", "no", "number", "n"} for part in name.split("_")
        )

    categories = [c.name for c in table.columns if c.choices]
    dates = [c.name for c in table.columns if c.type in {"date", "timestamp", "timestamptz"}]
    measures = [
        c.name for c in table.columns if c.type in {"bigint", "numeric"} and is_measure(c.name)
    ]
    questions = [f"How many rows are in {words(table.name)}?"]
    if categories and measures:
        questions.append(
            f"What is the average {words(measures[-1])} for each {words(categories[0])}?"
        )
    if categories:
        questions.append(f"Which {words(categories[-1])} appears most often?")
    if dates:
        questions.append(f"How many rows are there for each month of {words(dates[0])}?")
    elif measures:
        questions.append(f"What are the highest and lowest {words(measures[0])}?")
    return questions
