"""Turn files and databases into clean tables, whatever they contain.

Every source becomes RawTable objects. prepare() then picks safe names, works out the type
of each column from all of its values, and converts them. A column gets a type only if every
value fits, so nothing is lost: when in doubt it stays text.
"""

import csv
import io
import ipaddress
import json
import re
import socket
import sqlite3
import tempfile
import unicodedata
from collections.abc import Callable, Collection, Iterable
from contextlib import closing
from dataclasses import dataclass, field
from datetime import date, datetime, time
from decimal import Decimal
from pathlib import Path, PurePath
from typing import Any

import psycopg
from psycopg import sql
from python_calamine import CalamineError, CalamineWorkbook

MAX_TABLES = 40
MAX_COLUMNS = 150
MAX_LISTED_VALUES = 12  # columns with few different values list them for the LLM

TEXT_TYPES = {".csv", ".tsv", ".tab", ".txt"}
EXCEL_TYPES = {".xlsx", ".xlsm", ".xls", ".xlsb", ".ods"}
JSON_TYPES = {".json", ".jsonl", ".ndjson"}
SQLITE_TYPES = {".db", ".sqlite", ".sqlite3"}


class ImportProblem(Exception):
    """The data could not be imported. The message is safe and helpful to show."""


@dataclass
class RawTable:
    name: str
    header: list[Any]
    rows: list[list[Any]]
    links: dict[str, str] = field(default_factory=dict)  # column -> "table.column"


@dataclass
class Column:
    name: str
    type: str
    values: list[Any]
    comment: str = ""
    choices: list[str] = field(default_factory=list)


@dataclass
class PreparedTable:
    name: str
    columns: list[Column]
    row_count: int
    notes: list[str]


# --- Reading files ---


def read_file(filename: str, content: bytes, max_rows: int) -> list[RawTable]:
    path = PurePath(filename.replace("\\", "/"))
    kind, stem = path.suffix.lower(), path.stem or "data"
    if not content:
        raise ImportProblem(f"{path.name} is empty.")
    if kind in TEXT_TYPES:
        tables = [_read_delimited(stem, content, kind)]
    elif kind in EXCEL_TYPES:
        tables = _read_excel(path.name, stem, content)
    elif kind in JSON_TYPES:
        tables = _read_json(path.name, stem, content)
    elif kind in SQLITE_TYPES:
        tables = _read_sqlite(path.name, content, max_rows)
    else:
        raise ImportProblem(
            f"I cannot read {path.name}. Use CSV, TSV, Excel, JSON or SQLite. "
            "Most programs can save or export as CSV."
        )
    tables = [table for table in tables if table.rows and table.header]
    if not tables:
        raise ImportProblem(f"I found no rows of data in {path.name}.")
    return tables


def read_files(files: list[tuple[str, bytes]], max_rows: int) -> list[RawTable]:
    tables = [table for name, content in files for table in read_file(name, content, max_rows)]
    for table in tables:
        check_rows(table, max_rows)
    return tables


def check_rows(table: RawTable, max_rows: int) -> None:
    if len(table.rows) > max_rows:
        raise ImportProblem(
            f"{table.name} has more than {max_rows:,} rows, which is the limit. Split it first."
        )


def _decode(content: bytes) -> str:
    if content.startswith((b"\xff\xfe", b"\xfe\xff")):
        return content.decode("utf-16", errors="replace")
    try:
        return content.decode("utf-8-sig")
    except UnicodeDecodeError:
        return content.decode("cp1252", errors="replace")  # older Windows programs


def _read_delimited(stem: str, content: bytes, kind: str) -> RawTable:
    text = _decode(content)
    if kind in {".tsv", ".tab"}:
        delimiter = "\t"
    else:
        try:
            delimiter = csv.Sniffer().sniff(text[:20_000], delimiters=",;\t|").delimiter
        except csv.Error:
            first_line = text.lstrip().split("\n", 1)[0]
            delimiter = max(",;\t|", key=first_line.count)
    csv.field_size_limit(10_000_000)
    try:
        rows = list(csv.reader(io.StringIO(text, newline=""), delimiter=delimiter))
    except csv.Error as error:
        raise ImportProblem(f"{stem} is not a valid table: {error}.") from error
    return _split_header(stem, rows)


def _read_excel(filename: str, stem: str, content: bytes) -> list[RawTable]:
    try:
        workbook = CalamineWorkbook.from_filelike(io.BytesIO(content))
        sheets = {
            name: workbook.get_sheet_by_name(name, load_merged_cells=False).to_python()
            for name in workbook.sheet_names
        }
    except (CalamineError, OSError, ValueError) as error:
        raise ImportProblem(
            f"I could not open {filename}. It may be damaged or protected by a password."
        ) from error
    filled = {name: rows for name, rows in sheets.items() if rows}
    if len(filled) == 1:  # "Sheet1" says nothing, the file name usually does
        return [_split_header(stem, rows) for rows in filled.values()]
    return [_split_header(name, rows) for name, rows in filled.items()]


def _read_json(filename: str, stem: str, content: bytes) -> list[RawTable]:
    text = _decode(content)
    try:
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            data = [json.loads(line) for line in text.splitlines() if line.strip()]
    except (json.JSONDecodeError, RecursionError) as error:
        raise ImportProblem(f"{filename} is not valid JSON.") from error

    if isinstance(data, dict):
        lists = {k: v for k, v in data.items() if v and isinstance(v, list) and _is_records(v)}
        if lists:
            return [_from_records(name, records) for name, records in lists.items()]
        data = [data]
    if not isinstance(data, list) or not _is_records(data):
        raise ImportProblem(f"{filename} must hold a list of records, such as [{{...}}, {{...}}].")
    return [_from_records(stem, data)]


def _is_records(items: list[Any]) -> bool:
    return all(isinstance(item, dict) for item in items)


def _from_records(name: str, records: list[dict[str, Any]]) -> RawTable:
    flat = [_flatten(record) for record in records]
    header = list(dict.fromkeys(key for record in flat for key in record))
    if len(header) > MAX_COLUMNS:  # checked before a wide table is built from them
        raise ImportProblem(f"{name} has more than {MAX_COLUMNS} columns.")
    return RawTable(name, header, [[record.get(key) for key in header] for record in flat])


def _flatten(record: dict[str, Any], prefix: str = "", depth: int = 0) -> dict[str, Any]:
    flat: dict[str, Any] = {}
    for key, value in record.items():
        if isinstance(value, dict) and depth < 3:
            flat |= _flatten(value, f"{prefix}{key}_", depth + 1)
        else:
            flat[f"{prefix}{key}"] = value
    return flat


def _read_sqlite(filename: str, content: bytes, max_rows: int) -> list[RawTable]:
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "upload.db"
        path.write_bytes(content)
        try:
            with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as connection:
                connection.execute("PRAGMA trusted_schema = OFF")
                # A calculated column could otherwise return a gigabyte for every row.
                connection.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, len(content) + 1_000_000)
                names = [
                    name
                    for (name,) in connection.execute(
                        "SELECT name FROM sqlite_master WHERE type = 'table'"
                        " AND name NOT LIKE 'sqlite\\_%' ESCAPE '\\' ORDER BY name"
                    )
                ]
                tables = []
                for name in names[: MAX_TABLES + 1]:
                    quoted = '"' + name.replace('"', '""') + '"'
                    cursor = connection.execute(
                        f"SELECT * FROM {quoted} LIMIT {int(max_rows) + 1}"  # noqa: S608
                    )
                    header = [column[0] for column in cursor.description]
                    rows = [list(row) for row in cursor]
                    links = {
                        row[3]: f"{row[2]}.{row[4]}"
                        for row in connection.execute(f"PRAGMA foreign_key_list({quoted})")
                        if row[4]
                    }
                    tables.append(RawTable(name, header, rows, links))
                return tables
        except sqlite3.Error as error:
            raise ImportProblem(f"{filename} is not a SQLite database I can read.") from error


def _split_header(name: str, rows: Iterable[Iterable[Any]]) -> RawTable:
    """Find the header, skipping titles and blank lines above it."""
    table = [list(row) for row in rows]
    table = [row for row in table if any(not _is_blank(value) for value in row)]
    if not table:
        return RawTable(name, [], [])

    def filled(row: list[Any]) -> int:
        return sum(not _is_blank(value) for value in row)

    widest = max(filled(row) for row in table[:20])
    start = next(i for i, row in enumerate(table[:20]) if filled(row) > widest * 0.6)
    header, body = table[start], table[start + 1 :]
    if all(_is_blank(v) or _looks_like_data(v) for v in header):
        header, body = [None] * len(header), table[start:]  # there is no header line
    return RawTable(name, header, body)


def _looks_like_data(value: Any) -> bool:
    return not isinstance(value, str) or bool(NUMBER.match(value.strip()))


# --- Reading another PostgreSQL database ---


def public_address(host: str) -> str:
    """Look up a host, and refuse it if it could be this server or its private network."""
    try:
        found = {str(info[4][0]) for info in socket.getaddrinfo(host, None)}
    except (OSError, UnicodeError) as error:
        raise ImportProblem("I could not find that address. Please check it.") from error
    if not all(ipaddress.ip_address(address).is_global for address in found):
        raise ImportProblem("That address is private. This site can only reach public databases.")
    return min(found, key=lambda address: ":" in address)  # IPv4 when there is a choice


def read_postgres(
    host: str,
    port: int,
    database: str,
    user: str,
    password: str,
    schema: str,
    max_rows: int,
    *,
    allow_private: bool = True,
) -> list[RawTable]:
    """Copy the tables of one schema. The connection is read-only and nothing is kept."""
    # Connecting to the checked address itself, so that a second lookup cannot give another one.
    address = None if allow_private else public_address(host)
    try:
        with psycopg.connect(
            host=host, hostaddr=address, port=port, dbname=database, user=user, password=password,
            connect_timeout=8,
            options="-c default_transaction_read_only=on -c statement_timeout=60000",
        ) as connection:  # fmt: skip
            names = [
                row[0]
                for row in connection.execute(
                    "SELECT c.relname FROM pg_class AS c JOIN pg_namespace AS n"
                    " ON n.oid = c.relnamespace WHERE n.nspname = %s"
                    " AND c.relkind IN ('r', 'p', 'v', 'm') AND NOT c.relispartition"
                    " AND has_table_privilege(c.oid, 'SELECT') ORDER BY 1",
                    [schema],
                )
            ]
            if not names:
                raise ImportProblem(f'I found no tables I may read in the schema "{schema}".')
            links = connection.execute(
                "SELECT c.conrelid::regclass::text, a.attname, t.relname || '.' || f.attname"
                " FROM pg_constraint AS c JOIN pg_class AS t ON t.oid = c.confrelid"
                " JOIN pg_attribute AS a ON a.attrelid = c.conrelid AND a.attnum = c.conkey[1]"
                " JOIN pg_attribute AS f ON f.attrelid = c.confrelid AND f.attnum = c.confkey[1]"
                " WHERE c.contype = 'f' AND cardinality(c.conkey) = 1"
            ).fetchall()
            tables = []
            for name in names[: MAX_TABLES + 1]:
                cursor = connection.execute(
                    sql.SQL("SELECT * FROM {} LIMIT {}").format(
                        sql.Identifier(schema, name), max_rows + 1
                    )
                )
                header = [column.name for column in cursor.description or []]
                own = {
                    column: target
                    for table, column, target in links
                    if table.split(".")[-1].strip('"') == name
                }
                tables.append(RawTable(name, header, [list(row) for row in cursor], own))
    except psycopg.OperationalError as error:
        raise ImportProblem(
            "I could not connect to that database. Check the address, port, database name, "
            "user name and password."
        ) from error
    except psycopg.Error as error:
        raise ImportProblem("That database refused to let me read its tables.") from error
    tables = [table for table in tables if table.rows]
    if not tables:
        raise ImportProblem("All the tables in that database are empty.")
    return tables


# --- Cleaning ---


def prepare(
    tables: list[RawTable], reserved: Collection[str], max_rows: int
) -> list[PreparedTable]:
    """Give every table and column a safe name, a type and converted values."""
    if len(tables) > MAX_TABLES:
        raise ImportProblem(f"That is more than {MAX_TABLES} tables. Import fewer at a time.")
    used: set[str] = set()
    names = {id(table): _safe_name(table.name, "table", reserved, used) for table in tables}
    renamed = {table.name: names[id(table)] for table in tables}
    prepared = []
    for table in tables:
        check_rows(table, max_rows)
        prepared.append(_prepare_table(table, names[id(table)], renamed, reserved))
    return prepared


def _prepare_table(
    table: RawTable, name: str, renamed: dict[str, str], reserved: Collection[str]
) -> PreparedTable:
    width = max(len(table.header), max(len(row) for row in table.rows))
    header = [*table.header, *[None] * (width - len(table.header))]
    padded = [[*row, *[None] * (width - len(row))] for row in table.rows]
    used: set[str] = set()
    columns, notes = [], []
    for position, (title, values) in enumerate(zip(header, zip(*padded, strict=True), strict=True)):
        if _is_blank(title) and all(_is_blank(value) for value in values):
            continue
        title = "" if _is_blank(title) else _tidy(title)
        column_name = _safe_name(title, f"column_{position + 1}", reserved, used)
        type_, converted, remark = _infer(values)
        column = Column(column_name, type_, converted)
        parts = []
        if title and _plain(title) != _plain(column_name):
            parts.append(f'Original name: "{title}".')
        if remark:
            parts.append(remark)
            notes.append(f"{title or column_name}: {remark}")
        target, _, target_column = table.links.get(title, "").partition(".")
        if target in renamed:
            linked = _safe_name(target_column, "id", reserved, set())
            parts.append(f"Links to {renamed[target]}.{linked}.")
        if type_ == "text":
            choices = _choices(converted)
            if choices and len(choices) <= MAX_LISTED_VALUES:
                parts.append("Values: " + ", ".join(choices) + ".")
            column.choices = choices
        column.comment = " ".join(parts)
        columns.append(column)
    if len(columns) > MAX_COLUMNS:
        raise ImportProblem(f"{table.name} has more than {MAX_COLUMNS} columns.")

    last = next((value for value in table.rows[-1] if not _is_blank(value)), "")
    if len(table.rows) > 2 and re.match(r"(grand |sub)?total\b", str(last).strip(), re.I):
        notes.append("The last row looks like a total. Remove it, or sums may count it twice.")
    return PreparedTable(name, columns, len(table.rows), [f"{name}: {note}" for note in notes])


def _tidy(value: Any) -> str:
    """One short line of printable text."""
    text = "".join(c if c.isprintable() else " " for c in str(value))
    return " ".join(text.split())[:80]


def _plain(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", text.lower())


def _safe_name(title: str, fallback: str, reserved: Collection[str], used: set[str]) -> str:
    """A lower case ASCII name that needs no quotes in SQL."""
    text = unicodedata.normalize("NFKD", _tidy(title)).encode("ascii", "ignore").decode().lower()
    name = re.sub(r"[^a-z0-9]+", "_", text).strip("_")[:50].strip("_") or fallback
    if name[0].isdigit():
        name = f"n_{name}"
    if name in reserved:
        name = f"{name}_value"
    base, number = name, 2
    while name in used:
        name, number = f"{base}_{number}", number + 1
    used.add(name)
    return name


def _choices(values: list[Any]) -> list[str]:
    """The different values, if there are few and they repeat, so are categories."""
    seen: set[str] = set()
    for value in values:
        if value is not None:
            seen.add(_tidy(value))
            if len(seen) > 30:
                return []
    filled = sum(value is not None for value in values)
    return sorted(seen) if 1 < len(seen) < filled and all(len(s) <= 40 for s in seen) else []


# --- Working out types ---

EMPTY_WORDS = {"", "na", "n/a", "#n/a", "null", "none", "nan", "-", "#div/0!", "#value!", "#ref!"}
NUMBER = re.compile(r"^-?(?!0\d)(\d+(\.\d*)?|\.\d+)([eE][+-]?\d{1,2})?$")
# 1,234,567.89 and the Indian 12,34,567.89
GROUPED = re.compile(r"^-?[1-9]\d{0,2}(,\d{2,3})*,\d{3}(\.\d+)?$")
CURRENCY = re.compile(r"^(-?)\s*([$€£¥₹]|Rs\.?)\s*(?=[\d.])", re.I)
ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}([T ]\d{2}:\d{2}.*)?$")
DAY_FIRST = ["%d/%m/%Y", "%d-%m-%Y", "%d.%m.%Y", "%d/%m/%y", "%d-%m-%y"]
MONTH_FIRST = ["%m/%d/%Y", "%m-%d-%Y", "%m.%d.%Y", "%m/%d/%y", "%m-%d-%y"]
NAMED = ["%Y/%m/%d", "%d %b %Y", "%d-%b-%Y", "%d-%b-%y", "%b %d, %Y", "%d %B %Y", "%B %d, %Y"]
TIMES = ["", " %H:%M", " %H:%M:%S", " %I:%M %p", " %I:%M:%S %p"]
BIGINT = 2**63

Inferred = tuple[str, list[Any], str]  # PostgreSQL type, converted values, remark


def _is_blank(value: Any) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def _infer(values: Collection[Any]) -> Inferred:
    filled = [value for value in values if not _is_blank(value)]
    if filled and not any(isinstance(value, str) for value in filled):
        native = _infer_native(list(values), filled)
        if native:
            return native
    texts = [None if _is_blank(value) else _as_text(value) for value in values]
    present = [None if t is None or t.lower() in EMPTY_WORDS else t for t in texts]
    if any(text is not None for text in present):
        for attempt in (_as_booleans, _as_numbers, _as_dates):
            result = attempt(present)
            if result:
                return result
    return "text", texts, ""


def _infer_native(values: list[Any], filled: list[Any]) -> Inferred | None:
    """Values that already have a type, from Excel, JSON or a database."""
    kinds = {type(value) for value in filled}
    if kinds == {bool}:
        return "boolean", values, ""
    if kinds <= {int, float, Decimal}:
        return _numbers(
            [None if v is None or v != v else Decimal(str(v)) for v in map(_none, values)]
        )
    if kinds <= {date, datetime}:
        moments = [
            v if v is None or isinstance(v, datetime) else datetime(v.year, v.month, v.day)
            for v in map(_none, values)
        ]
        return _moments(moments, "")
    return None


def _none(value: Any) -> Any:
    return None if _is_blank(value) else value


def _as_text(value: Any) -> str | None:
    if isinstance(value, (bytes, memoryview)):
        return None  # pictures and files cannot be queried
    if isinstance(value, (dict, list)):
        value = json.dumps(value, ensure_ascii=False, default=str)
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if isinstance(value, (date, datetime, time)):
        value = value.isoformat()
    return str(value).replace("\x00", "").strip() or None


def _as_booleans(texts: list[str | None]) -> Inferred | None:
    seen = {text.lower() for text in texts if text is not None}
    for yes, no in (("true", "false"), ("yes", "no")):
        if seen == {yes, no} or (yes == "true" and seen <= {yes, no}):
            return "boolean", [None if t is None else t.lower() == yes for t in texts], ""
    return None


def _as_numbers(texts: list[str | None]) -> Inferred | None:
    symbols: set[str] = set()
    percents = 0
    numbers: list[Decimal | None] = []
    for text in texts:
        if text is None:
            numbers.append(None)
            continue
        if match := CURRENCY.match(text):
            symbols.add(match[2])
            text = match[1] + text[match.end() :]
        if text.endswith("%"):
            percents += 1
            text = text[:-1].rstrip()
        if GROUPED.match(text):
            text = text.replace(",", "")
        if not NUMBER.match(text):
            return None
        numbers.append(Decimal(text))
    filled = sum(number is not None for number in numbers)
    if len(symbols) > 1 or percents not in (0, filled):
        return None  # adding up different units would be wrong
    remark = f"Amounts in {symbols.pop()}." if symbols else ""
    if percents:
        remark = "Percentages. 12 means 12 percent."
    return _numbers(numbers, remark)


def _numbers(numbers: list[Decimal | None], remark: str = "") -> Inferred | None:
    filled = [number for number in numbers if number is not None]
    if any(not number.is_finite() for number in filled):
        return None
    if all(number == number.to_integral_value() and abs(number) < BIGINT for number in filled):
        return "bigint", [None if n is None else int(n) for n in numbers], remark
    return "numeric", numbers, remark


def _as_dates(texts: list[str | None]) -> Inferred | None:
    filled = [text for text in texts if text is not None]
    if all(ISO_DATE.match(text) for text in filled):
        return _parse_dates(texts, datetime.fromisoformat, "")

    def first_match(formats: list[str]) -> Inferred | None:
        for day_format in formats:
            for time_format in TIMES:
                layout = day_format + time_format
                result = _parse_dates(texts, lambda t, f=layout: datetime.strptime(t, f), "")
                if result:
                    return result
        return None

    day_first, month_first = first_match(DAY_FIRST), first_match(MONTH_FIRST)
    if day_first and month_first and day_first[1] != month_first[1]:
        return day_first[0], day_first[1], "Dates were read as day/month/year."
    return day_first or month_first or first_match(NAMED)


def _parse_dates(
    texts: list[str | None], parse: Callable[[str], datetime], remark: str
) -> Inferred | None:
    try:
        return _moments([None if text is None else parse(text) for text in texts], remark)
    except ValueError:
        return None


def _moments(moments: list[datetime | None], remark: str) -> Inferred | None:
    filled = [moment for moment in moments if moment is not None]
    zoned = {moment.tzinfo is not None for moment in filled}
    if len(zoned) != 1:
        return None
    if zoned == {True}:
        return "timestamptz", list(moments), remark
    if all(moment.time() == time() for moment in filled):
        return "date", [None if m is None else m.date() for m in moments], remark
    return "timestamp", list(moments), remark
