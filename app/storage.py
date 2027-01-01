"""The connection that writes: accounts and imported data.

It uses its own role, which cannot touch the demo tables or app_users. SQL written by the LLM
never runs here.
"""

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import psycopg
from psycopg import errors
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool, PoolClosed, PoolTimeout

from app.database import DatabaseUnavailable
from app.importers import ImportProblem

logger = logging.getLogger(__name__)


class Storage:
    def __init__(self, url: str, *, wait_seconds: float = 5) -> None:
        self._pool = ConnectionPool(
            url,
            min_size=0,
            max_size=8,  # a large import keeps one for minutes
            timeout=wait_seconds,
            open=False,
            kwargs={"connect_timeout": 5, "row_factory": dict_row},
            check=ConnectionPool.check_connection,
        )

    def __enter__(self) -> "Storage":
        self._pool.open(wait=False)
        return self

    def __exit__(self, *_: object) -> None:
        self._pool.close()

    @contextmanager
    def transaction(self) -> Iterator[psycopg.Connection[dict[str, Any]]]:
        """All or nothing: a failed import leaves no trace."""
        try:
            with self._pool.connection() as connection:
                yield connection
        except errors.DiskFull as error:
            logger.error("The disk of the database is full")
            raise ImportProblem("The database has no space left for that much data.") from error
        except (PoolTimeout, PoolClosed, psycopg.OperationalError) as error:
            raise DatabaseUnavailable from error
        except (errors.UndefinedTable, errors.UndefinedColumn, errors.InvalidSchemaName) as error:
            logger.error("The database is from an older version. See the README about upgrading.")
            raise DatabaseUnavailable from error
        except psycopg.Error as error:
            logger.exception("Saving or reading failed")
            raise ImportProblem("The data could not be saved in the database.") from error
