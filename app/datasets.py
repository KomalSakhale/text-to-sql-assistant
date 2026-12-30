"""Saves imported tables, each dataset in its own PostgreSQL schema.

The role that runs the LLM's SQL gets SELECT on the new tables only, and only on the columns
that are not private. So PostgreSQL itself keeps private columns away from the LLM.

A dataset belongs to the user who imported it. Others can use it if it is shared, but only the
owner can change or delete it.
"""

import secrets

import psycopg
from psycopg import sql
from psycopg.types.json import Jsonb

from app.accounts import User
from app.importers import ImportProblem, PreparedTable, RawTable, prepare
from app.schemas import Dataset, DatasetColumn, DatasetTable
from app.storage import Storage
from app.validator import FUNCTIONS_THAT_LOOK_LIKE_COLUMNS, SYSTEM_COLUMNS

# Column names that almost always hold personal data. They start as private.
PERSONAL = {
    "email", "e_mail", "mail_id", "phone", "mobile", "telephone", "password", "passwd", "pin",
    "ssn", "aadhaar", "aadhar", "pan_no", "pan_number", "passport", "dob", "date_of_birth",
    "birth_date", "birthdate", "iban", "account_number", "account_no", "card_number", "cvv",
}  # fmt: skip

FIND = """
    SELECT d.id, d.name, d.source, d.tables, d.examples, d.notes, d.rules, d.shared,
           d.private_columns, u.username AS owner, d.owner_id = %(user)s AS mine
    FROM assistant_data.datasets d
    JOIN assistant_data.users u ON u.id = d.owner_id
    WHERE (d.owner_id = %(user)s OR d.shared)
"""


def looks_personal(column: str) -> bool:
    name = f"_{column}_"
    return any(f"_{word}_" in name for word in PERSONAL)


def _for_reader(row: dict) -> Dataset:
    """Hide what this user may not see, and questions that private columns make impossible."""
    dataset = Dataset(**row)
    private = {
        name.replace("_", " ") for names in dataset.private_columns.values() for name in names
    }
    dataset.examples = [
        text for text in dataset.examples if not any(name in text for name in private)
    ]
    if not dataset.mine:
        for table in dataset.tables:
            hidden = dataset.private_columns.get(table.name, [])
            table.columns = [column for column in table.columns if column.name not in hidden]
        dataset.private_columns = {}
        dataset.notes = []
    return dataset


class DatasetStore:
    def __init__(
        self, storage: Storage, *, max_rows: int, max_datasets: int, max_database_mb: int
    ) -> None:
        self._transaction = storage.transaction
        self._max_rows = max_rows
        self._max_datasets = max_datasets
        self._max_database_mb = max_database_mb

    def list_all(self, user: User) -> list[Dataset]:
        with self._transaction() as connection:
            rows = connection.execute(
                f"{FIND} ORDER BY mine DESC, d.created_at DESC", {"user": user.id}
            ).fetchall()
        return [_for_reader(row) for row in rows]

    def get(self, user: User, dataset_id: str) -> Dataset | None:
        with self._transaction() as connection:
            row = connection.execute(
                f"{FIND} AND d.id = %(id)s", {"user": user.id, "id": dataset_id}
            ).fetchone()
        return _for_reader(row) if row else None

    def add(self, user: User, name: str, source: str, raw: list[RawTable]) -> Dataset:
        dataset_id = f"ds_{secrets.token_hex(6)}"
        with self._transaction() as connection:
            # One import at a time for each account, so that two at once cannot pass the limit.
            connection.execute(
                "SELECT 1 FROM assistant_data.users WHERE id = %s FOR NO KEY UPDATE", [user.id]
            )
            [count] = connection.execute(
                "SELECT COUNT(*) AS n FROM assistant_data.datasets WHERE owner_id = %s", [user.id]
            )
            if count["n"] >= self._max_datasets:
                raise ImportProblem(
                    f"You can keep up to {self._max_datasets} datasets. Delete one first."
                )
            words = connection.execute("SELECT word FROM pg_get_keywords() WHERE catcode <> 'U'")
            reserved = {row["word"] for row in words}
            reserved |= FUNCTIONS_THAT_LOOK_LIKE_COLUMNS | SYSTEM_COLUMNS
            tables = prepare(raw, reserved, self._max_rows)

            schema = sql.Identifier(dataset_id)
            connection.execute(sql.SQL("CREATE SCHEMA {}").format(schema))
            for table in tables:
                self._save_table(connection, dataset_id, table)
            connection.execute(sql.SQL("GRANT USAGE ON SCHEMA {} TO assistant_ro").format(schema))
            private: dict[str, list[str]] = {}
            for table in tables:
                names = [column.name for column in table.columns]
                hidden = [name for name in names if looks_personal(name)]
                if hidden and len(hidden) < len(names):
                    private[table.name] = hidden
                self._grant(connection, dataset_id, table.name, names, private.get(table.name, []))
            notes = [note for table in tables for note in table.notes]
            if private:
                listed = ", ".join(sorted({name for names in private.values() for name in names}))
                notes.append(
                    f"These columns look personal, so the AI cannot see them: {listed}. "
                    "You can change that under Private columns."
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
                notes=notes,
                owner=user.username,
                mine=True,
                private_columns=private,
            )
            connection.execute(
                "INSERT INTO assistant_data.datasets "
                " (id, name, source, tables, examples, notes, owner_id, private_columns)"
                " VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                [
                    dataset_id,
                    name,
                    source,
                    Jsonb([table.model_dump() for table in dataset.tables]),
                    Jsonb(dataset.examples),
                    Jsonb(dataset.notes),
                    user.id,
                    Jsonb(private),
                ],
            )
            # Checked last, when the new tables count too. Raising undoes the import.
            [size] = connection.execute("SELECT pg_database_size(current_database()) AS bytes")
            if size["bytes"] > self._max_database_mb * 1024 * 1024:
                raise ImportProblem("This site has no space left for more data.")
        return _for_reader(dataset.model_dump())

    @staticmethod
    def _grant(
        connection: psycopg.Connection,
        schema: str,
        table: str,
        columns: list[str],
        private: list[str],
    ) -> None:
        """Let the LLM's role read every column that is not private."""
        name = sql.Identifier(schema, table)
        # This also takes back what was granted on single columns.
        connection.execute(sql.SQL("REVOKE ALL ON {} FROM assistant_ro").format(name))
        visible = sql.SQL(", ").join(sql.Identifier(c) for c in columns if c not in private)
        connection.execute(sql.SQL("GRANT SELECT ({}) ON {} TO assistant_ro").format(visible, name))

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
        # A second wall between accounts, should the validator ever let a query through that names
        # another dataset. app/database.py says which dataset a query is for.
        connection.execute(sql.SQL("ALTER TABLE {} ENABLE ROW LEVEL SECURITY").format(name))
        connection.execute(
            sql.SQL(
                "CREATE POLICY one_dataset ON {} FOR SELECT TO assistant_ro"
                " USING (current_setting('app.dataset', true) = {})"
            ).format(name, sql.Literal(schema))
        )

    def set_rules(self, user: User, dataset_id: str, rules: str) -> bool:
        with self._transaction() as connection:
            done = connection.execute(
                "UPDATE assistant_data.datasets SET rules = %s WHERE id = %s AND owner_id = %s",
                [rules, dataset_id, user.id],
            )
        return done.rowcount == 1

    def set_shared(self, user: User, dataset_id: str, shared: bool) -> bool:
        with self._transaction() as connection:
            done = connection.execute(
                "UPDATE assistant_data.datasets SET shared = %s WHERE id = %s AND owner_id = %s",
                [shared, dataset_id, user.id],
            )
        return done.rowcount == 1

    def set_private_columns(
        self, user: User, dataset_id: str, private: dict[str, list[str]]
    ) -> bool:
        with self._transaction() as connection:
            row = connection.execute(
                "SELECT tables FROM assistant_data.datasets WHERE id = %s AND owner_id = %s"
                " FOR UPDATE",
                [dataset_id, user.id],
            ).fetchone()
            if row is None:
                return False
            tables = {t["name"]: [c["name"] for c in t["columns"]] for t in row["tables"]}
            for table, hidden in private.items():
                if table not in tables or not set(hidden) <= set(tables[table]):
                    raise ImportProblem("That column does not exist.")
                if set(hidden) == set(tables[table]):
                    raise ImportProblem("Leave at least one column of each table visible.")
            for table, columns in tables.items():
                self._grant(connection, dataset_id, table, columns, private.get(table, []))
            connection.execute(
                "UPDATE assistant_data.datasets SET private_columns = %s WHERE id = %s",
                [Jsonb({table: names for table, names in private.items() if names}), dataset_id],
            )
        return True

    def delete(self, user: User, dataset_id: str) -> bool:
        with self._transaction() as connection:
            done = connection.execute(
                "DELETE FROM assistant_data.datasets WHERE id = %s AND owner_id = %s",
                [dataset_id, user.id],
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
