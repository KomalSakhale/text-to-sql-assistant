"""Turn files and databases into clean tables, whatever they contain and however large they are.

Every source becomes RawTable objects, whose rows can be read more than once. prepare() reads them
a first time to work out the type of each column from all of its values, and a second time, later,
to convert them. Only a small batch of rows is in memory, so the size of the data does not matter.
Excel files, and JSON files that hold several lists, are the exception: they are opened whole.

A column gets a type only if every value fits, so nothing is lost: when in doubt it stays text.
"""

import codecs
import csv
import io
import ipaddress
import json
import pickle
import re
import socket
import sqlite3
import tempfile
import unicodedata
from collections.abc import Callable, Collection, Iterable, Iterator
from contextlib import closing
from dataclasses import dataclass, field
from datetime import date, datetime, time
from decimal import Decimal
from functools import lru_cache, partial
from itertools import batched, chain, islice, zip_longest
from pathlib import Path, PurePath
from typing import Any, TextIO

import psycopg
from psycopg import sql
from python_calamine import CalamineError, CalamineWorkbook

MAX_TABLES = 40
MAX_COLUMNS = 150
MAX_CELLS_IN_A_ROW = 20_000  # Excel allows 16,384, most of them blank
MAX_LISTED_VALUES = 12  # columns with few different values list them for the LLM
BATCH_ROWS = 2000
MAX_RECORD = 16_000_000  # letters in one JSON record

TEXT_TYPES = {".csv", ".tsv", ".tab", ".txt"}
EXCEL_TYPES = {".xlsx", ".xlsm", ".xls", ".xlsb", ".ods"}
JSON_TYPES = {".json", ".jsonl", ".ndjson"}
SQLITE_TYPES = {".db", ".sqlite", ".sqlite3"}


class ImportProblem(Exception):
    """The data could not be imported. The message is safe and helpful to show."""


class Rows:
    """Rows that are read again from their source each time, instead of being kept in memory."""

    def __init__(self, read: Callable[[], Iterable[Iterable[Any]]]) -> None:
        self._read = read

    def __iter__(self) -> Iterator[Iterable[Any]]:
        return iter(self._read())

    def __bool__(self) -> bool:
        return next(iter(self), None) is not None


@dataclass
class RawTable:
    name: str
    header: list[Any]
    rows: Rows
    links: dict[str, str] = field(default_factory=dict)  # column -> "table.column"


@dataclass
class Column:
    name: str
    type: str
    comment: str = ""
    choices: list[str] = field(default_factory=list)


@dataclass
class PreparedTable:
    name: str
    columns: list[Column]
    row_count: int
    notes: list[str]
    data: Iterable[bytes]  # the rows in PostgreSQL's COPY format, converted while they are read


# --- Reading files ---


def read_files(files: list[tuple[str, str]]) -> list[RawTable]:
    """Each file is its original name and the path where it is now."""
    return [table for name, path in files for table in read_file(name, Path(path))]


def read_file(filename: str, path: Path) -> list[RawTable]:
    original = PurePath(filename.replace("\\", "/"))
    kind, stem = original.suffix.lower(), original.stem or "data"
    if not path.stat().st_size:
        raise ImportProblem(f"{original.name} is empty.")
    if kind in TEXT_TYPES:
        tables = [_read_delimited(stem, path, kind)]
    elif kind in EXCEL_TYPES:
        tables = _read_excel(original.name, stem, path)
    elif kind in JSON_TYPES:
        tables = _read_json(original.name, stem, path)
    elif kind in SQLITE_TYPES:
        tables = _read_sqlite(original.name, path)
    else:
        raise ImportProblem(
            f"I cannot read {original.name}. Use CSV, TSV, Excel, JSON or SQLite. "
            "Most programs can save or export as CSV."
        )
    tables = [table for table in tables if table.header and table.rows]
    if not tables:
        raise ImportProblem(f"I found no rows of data in {original.name}.")
    return tables


def _encoding(path: Path) -> str:
    with path.open("rb") as file:
        if file.read(2) in (b"\xff\xfe", b"\xfe\xff"):
            return "utf-16"
        file.seek(0)
        decoder = codecs.getincrementaldecoder("utf-8")()
        try:
            while block := file.read(1 << 20):
                decoder.decode(block)
            decoder.decode(b"", final=True)
        except UnicodeDecodeError:
            return "cp1252"  # older Windows programs
    return "utf-8-sig"


def _open_text(path: Path, encoding: str) -> TextIO:
    return path.open(encoding=encoding, errors="replace", newline="")


def _read_delimited(stem: str, path: Path, kind: str) -> RawTable:
    encoding = _encoding(path)
    with _open_text(path, encoding) as file:
        start = file.read(20_000)
    if kind in {".tsv", ".tab"}:
        delimiter = "\t"
    else:
        try:
            delimiter = csv.Sniffer().sniff(start, delimiters=",;\t|").delimiter
        except csv.Error:
            first_line = start.lstrip().split("\n", 1)[0]
            delimiter = max(",;\t|", key=first_line.count)
    csv.field_size_limit(10_000_000)

    def rows() -> Iterator[list[str]]:
        try:
            with _open_text(path, encoding) as file:
                yield from csv.reader(file, delimiter=delimiter)
        except csv.Error as error:
            raise ImportProblem(f"{stem} is not a valid table: {error}.") from error

    return _split_header(stem, rows)


def _read_excel(filename: str, stem: str, path: Path) -> list[RawTable]:
    try:
        # Not by its path: then the name would have to match what is really inside.
        workbook = CalamineWorkbook.from_filelike(io.BytesIO(path.read_bytes()))

        @lru_cache(maxsize=1)  # only one sheet at a time in memory
        def sheet(name: str) -> Any:
            return workbook.get_sheet_by_name(name, load_merged_cells=False)

        def rows(name: str) -> Iterator[list[Any]]:
            yield from sheet(name).iter_rows()

        # "Sheet1" says nothing, the file name usually does.
        filled = [name for name in workbook.sheet_names if Rows(partial(rows, name))]
        return [
            _split_header(stem if len(filled) == 1 else name, partial(rows, name))
            for name in filled
        ]
    except (CalamineError, OSError, ValueError) as error:
        raise ImportProblem(
            f"I could not open {filename}. It may be damaged or protected by a password."
        ) from error


def _read_json(filename: str, stem: str, path: Path) -> list[RawTable]:
    encoding = _encoding(path)
    invalid = ImportProblem(f"{filename} is not valid JSON.")
    no_records = ImportProblem(
        f"{filename} must hold a list of records, such as [{{...}}, {{...}}]."
    )

    def records(read: Callable[[TextIO], Iterator[Any]]) -> Iterator[dict[str, Any]]:
        try:
            with _open_text(path, encoding) as file:
                for record in read(file):
                    if not isinstance(record, dict):
                        raise no_records
                    yield record
        except (ValueError, RecursionError) as error:
            raise invalid from error

    with _open_text(path, encoding) as file:
        lines = (line for line in iter(partial(file.readline, MAX_RECORD), "") if line.strip())
        first, second = next(lines, ""), next(lines, "")
    if first.lstrip().startswith("["):
        return [_from_records(stem, partial(records, _json_list))]
    try:
        json.loads(first)
        one_per_line = bool(second)
    except (ValueError, RecursionError):
        one_per_line = False
    if one_per_line:
        return [_from_records(stem, partial(records, _json_lines))]

    try:
        with _open_text(path, encoding) as file:
            data = json.load(file)
    except (ValueError, RecursionError) as error:
        raise invalid from error
    if not isinstance(data, dict):
        raise no_records
    lists = {k: v for k, v in data.items() if v and isinstance(v, list) and _is_records(v)}
    if lists:
        return [_from_records(name, partial(iter, found)) for name, found in lists.items()]
    return [_from_records(stem, partial(iter, [data]))]


def _json_lines(file: TextIO) -> Iterator[Any]:
    return (json.loads(line) for line in file if line.strip())


def _json_list(file: TextIO) -> Iterator[Any]:
    """The records of a list one by one, without reading the whole list first."""
    decoder = json.JSONDecoder()
    text, position = "", 0

    def skip_blanks() -> str:
        """Move to the next letter that is not blank, and return it."""
        nonlocal text, position
        while True:
            while position < len(text) and text[position] in " \t\r\n":
                position += 1
            if position < len(text):
                return text[position]
            text, position = file.read(1 << 20), 0
            if not text:
                raise ValueError("the list does not end")

    skip_blanks()
    position += 1  # the opening bracket
    if skip_blanks() != "]":
        while True:
            if skip_blanks() != "{":
                yield None  # not a record
            while True:
                try:
                    record, position = decoder.raw_decode(text, position)
                    break
                except json.JSONDecodeError:
                    # Most likely cut off. Twice as much each time, so that it stays fast.
                    more = file.read(max(1 << 20, len(text) - position))
                    if not more or len(text) - position > MAX_RECORD:
                        raise
                    text, position = text[position:] + more, 0
            yield record
            separator = skip_blanks()
            position += 1
            if separator == "]":
                break
            if separator != ",":
                raise ValueError("a comma is missing")
    else:
        position += 1
    if text[position:].strip() or file.read(1 << 20).strip():
        raise ValueError("there is text after the list")


def _is_records(items: list[Any]) -> bool:
    return all(isinstance(item, dict) for item in items)


def _from_records(name: str, records: Callable[[], Iterator[dict[str, Any]]]) -> RawTable:
    header: dict[str, None] = {}
    for record in records():
        header.update(dict.fromkeys(_flatten(record)))
        if len(header) > MAX_COLUMNS:
            raise ImportProblem(f"{name} has more than {MAX_COLUMNS} columns.")
    keys = list(header)
    return RawTable(
        name,
        keys,
        Rows(lambda: ([flat.get(key) for key in keys] for flat in map(_flatten, records()))),
    )


def _flatten(record: dict[str, Any], prefix: str = "", depth: int = 0) -> dict[str, Any]:
    flat: dict[str, Any] = {}
    for key, value in record.items():
        if isinstance(value, dict) and depth < 3:
            flat |= _flatten(value, f"{prefix}{key}_", depth + 1)
        else:
            flat[f"{prefix}{key}"] = value
    return flat


def _read_sqlite(filename: str, path: Path) -> list[RawTable]:
    problem = ImportProblem(f"{filename} is not a SQLite database I can read.")
    longest = min(path.stat().st_size + 1_000_000, 2**31 - 1)

    def run(query: str) -> Iterator[tuple]:
        try:
            with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as connection:
                connection.execute("PRAGMA trusted_schema = OFF")
                # A calculated column could otherwise return a gigabyte for every row.
                connection.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, longest)
                cursor = connection.execute(query)
                yield tuple(column[0] for column in cursor.description or ())
                yield from cursor
        except sqlite3.Error as error:
            raise problem from error

    def rows(query: str) -> Iterator[tuple]:
        return islice(run(query), 1, None)

    tables = []
    names = rows(
        "SELECT name FROM sqlite_master WHERE type = 'table'"
        " AND name NOT LIKE 'sqlite\\_%' ESCAPE '\\' ORDER BY name"
    )
    for (name,) in islice(list(names), MAX_TABLES + 1):
        quoted = '"' + name.replace('"', '""') + '"'
        query = f"SELECT * FROM {quoted}"  # noqa: S608
        with closing(run(query)) as found:
            header = list(next(found))
        links = {
            row[3]: f"{row[2]}.{row[4]}"
            for row in rows(f"PRAGMA foreign_key_list({quoted})")
            if row[4]
        }
        tables.append(RawTable(name, header, Rows(partial(rows, query)), links))
    return tables


def _split_header(name: str, rows: Callable[[], Iterable[Iterable[Any]]]) -> RawTable:
    """Find the header, skipping titles and blank lines above it."""

    def not_blank() -> Iterator[list[Any]]:
        return (row for row in map(list, rows()) if any(not _is_blank(value) for value in row))

    top = list(islice(not_blank(), 20))
    if not top:
        return RawTable(name, [], Rows(list))

    def filled(row: list[Any]) -> int:
        return sum(not _is_blank(value) for value in row)

    widest = max(filled(row) for row in top)
    start = next(i for i, row in enumerate(top) if filled(row) > widest * 0.6)
    header = top[start]
    if all(_is_blank(v) or _looks_like_data(v) for v in header):
        header = [None] * len(header)  # there is no header line
    else:
        start += 1
    return RawTable(name, header, Rows(lambda: islice(not_blank(), start, None)))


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
    *,
    max_bytes: int,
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
                # With a name, the cursor stays on that server and sends a few rows at a time.
                with connection.cursor(name="copy") as cursor:
                    cursor.itersize = BATCH_ROWS
                    cursor.execute(sql.SQL("SELECT * FROM {}").format(sql.Identifier(schema, name)))
                    header = [column.name for column in cursor.description or []]
                    rows, size = _keep_on_disk(cursor, max_bytes)
                max_bytes -= size
                own = {
                    column: target
                    for table, column, target in links
                    if table.split(".")[-1].strip('"') == name
                }
                tables.append(RawTable(name, header, rows, own))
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


def _keep_on_disk(rows: Iterable[Iterable[Any]], max_bytes: int) -> tuple[Rows, int]:
    """Save rows that should be fetched only once. Returns them and their size."""
    file = tempfile.TemporaryFile()
    for batch in batched(rows, BATCH_ROWS):
        pickle.dump([[_as_text(value) for value in row] for row in batch], file)
        if file.tell() > max_bytes:
            raise ImportProblem("That database is larger than this site can import.")
    size = file.tell()

    def read() -> Iterator[list[str | None]]:
        file.seek(0)
        while file.tell() < size:
            yield from pickle.load(file)  # noqa: S301 - written just above

    return Rows(read), size


# --- Cleaning ---


def prepare(
    tables: list[RawTable], reserved: Collection[str], max_rows: int = 0
) -> list[PreparedTable]:
    """Give every table and column a safe name and a type. max_rows is for each table, 0 is any."""
    if len(tables) > MAX_TABLES:
        raise ImportProblem(f"That is more than {MAX_TABLES} tables. Import fewer at a time.")
    used: set[str] = set()
    names = [_safe_name(table.name, "table", reserved, used) for table in tables]
    renamed = {table.name: name for table, name in zip(tables, names, strict=True)}
    return [
        _prepare_table(table, name, renamed, reserved, max_rows)
        for table, name in zip(tables, names, strict=True)
    ]


def _prepare_table(
    table: RawTable,
    name: str,
    renamed: dict[str, str],
    reserved: Collection[str],
    max_rows: int,
) -> PreparedTable:
    # Position -> what its values look like. Columns without a title or any value are left out.
    guesses: dict[int, Guess] = {}

    def guess(position: int) -> Guess:
        if position not in guesses:
            guesses[position] = Guess()
            if len(guesses) > MAX_COLUMNS:
                raise ImportProblem(f"{table.name} has more than {MAX_COLUMNS} columns.")
        return guesses[position]

    for position, title in enumerate(table.header):
        if not _is_blank(title):
            guess(position)
    row_count = 0
    last_row: Iterable[Any] = []
    for batch in batched(table.rows, BATCH_ROWS):
        row_count += len(batch)
        if max_rows and row_count > max_rows:
            raise ImportProblem(
                f"{table.name} has more than {max_rows:,} rows, which is the limit. Split it first."
            )
        for position, values in enumerate(_by_column(batch, table.name)):
            if position in guesses or not all(_is_blank(value) for value in values):
                guess(position).add(values)
        last_row = batch[-1]

    used: set[str] = set()
    columns, notes, converters = [], [], []
    for position, found in sorted(guesses.items()):
        title = table.header[position] if position < len(table.header) else None
        title = "" if _is_blank(title) else _tidy(title)
        column_name = _safe_name(title, f"column_{position + 1}", reserved, used)
        type_, convert, remark = found.finish()
        column = Column(column_name, type_)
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
            column.choices = found.choices()
            if column.choices and len(column.choices) <= MAX_LISTED_VALUES:
                parts.append("Values: " + ", ".join(column.choices) + ".")
        column.comment = " ".join(parts)
        columns.append(column)
        converters.append((position, convert))

    last = next((value for value in last_row if not _is_blank(value)), "")
    if row_count > 2 and re.match(r"(grand |sub)?total\b", str(last).strip(), re.I):
        notes.append("The last row looks like a total. Remove it, or sums may count it twice.")
    return PreparedTable(
        name,
        columns,
        row_count,
        [f"{name}: {note}" for note in notes],
        _copy_data(table, converters),
    )


def _by_column(batch: Collection[Iterable[Any]], name: str) -> Iterator[tuple]:
    """Turn rows into columns. Short rows are filled up with nothing."""
    if max(map(len, batch)) > MAX_CELLS_IN_A_ROW:
        raise ImportProblem(f"{name} has more than {MAX_COLUMNS} columns.")
    return zip_longest(*batch)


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
LAYOUTS = [day + time for day in [*DAY_FIRST, *MONTH_FIRST, *NAMED] for time in TIMES]

Convert = Callable[[str], Any]


def _is_blank(value: Any) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def _as_text(value: Any) -> str | None:
    if value is None or isinstance(value, (bytes, memoryview)):
        return None  # pictures and files cannot be queried
    if isinstance(value, (dict, list)):
        value = json.dumps(value, ensure_ascii=False, default=str)
    elif isinstance(value, float) and value.is_integer():
        value = int(value)
    elif isinstance(value, (float, Decimal)) and re.search(r"[eE]-\d{3}", str(value)):
        value = format(Decimal(str(value)), "f")  # tiny, but still a number
    elif isinstance(value, (date, datetime, time)):
        value = value.isoformat()
    return str(value).replace("\x00", "").strip() or None


def _as_texts(values: Iterable[Any]) -> list[str | None]:
    """The same as _as_text for each value, but fast for plain text, which most values are."""
    return [
        (value.strip() or None) if type(value) is str and "\x00" not in value else _as_text(value)
        for value in values
    ]


def _number(text: str) -> tuple[str, str, bool] | None:
    """The number without decoration, its currency symbol, and whether it is a percentage."""
    symbol = ""
    if match := CURRENCY.match(text):
        symbol = match[2]
        text = match[1] + text[match.end() :]
    percent = text.endswith("%")
    if percent:
        text = text[:-1].rstrip()
    if GROUPED.match(text):
        text = text.replace(",", "")
    return (text, symbol, percent) if NUMBER.match(text) else None


@dataclass
class DateLayout:
    """What the dates read with one layout have been like so far."""

    only_days: bool = True  # no time of day
    unclear: bool = False  # day and month could be swapped and would give another date


class Guess:
    """Works out the type of a column while its values pass by, a batch at a time.

    It starts with every type as possible and drops those that a value does not fit.
    """

    def __init__(self) -> None:
        self._filled = 0
        self._different: set[str] | None = set()  # None: too many to be categories
        self._is_empty = True
        self._words: set[str] | None = set()
        self._is_number = True
        self._is_whole = True
        self._symbols: set[str] = set()
        self._percents: set[bool] = set()
        self._is_iso = True
        self._iso = DateLayout()
        self._zoned: set[bool] = set()
        self._layouts = {layout: DateLayout() for layout in LAYOUTS}

    def add(self, values: Iterable[Any]) -> None:
        texts = _as_texts(values)
        self._filled += len(texts) - texts.count(None)
        # Each different value is looked at once. Most columns repeat a lot.
        different = set(texts) - {None}
        if self._different is not None:
            for text in different:
                self._different.add(_tidy(text))
                if len(self._different) > 30:
                    self._different = None
                    break
        present = [text for text in different if text.lower() not in EMPTY_WORDS]
        if present:
            self._is_empty = False
            self._check_words(present)
            self._check_numbers(present)
            self._check_iso_dates(present)
            self._check_layouts(present)

    def _check_words(self, texts: list[str]) -> None:
        for text in texts:
            if self._words is None:
                return
            self._words.add(text.lower())
            if not (self._words <= {"true", "false"} or self._words <= {"yes", "no"}):
                self._words = None

    def _check_numbers(self, texts: list[str]) -> None:
        for text in texts:
            if not self._is_number:
                return
            if (found := _number(text)) is None:
                self._is_number = False
                return
            number, symbol, percent = found
            self._percents.add(percent)
            if symbol:
                self._symbols.add(symbol)
            # Adding up different units would be wrong.
            self._is_number = len(self._symbols) <= 1 and len(self._percents) == 1
            if self._is_whole and not (len(number) < 19 and number.lstrip("-").isdecimal()):
                value = Decimal(number)
                self._is_whole = value == value.to_integral_value() and abs(value) < BIGINT

    def _check_iso_dates(self, texts: list[str]) -> None:
        for text in texts:
            if not self._is_iso:
                return
            try:
                moment = datetime.fromisoformat(text) if ISO_DATE.match(text) else None
            except ValueError:
                moment = None
            if moment is None:
                self._is_iso = False
                return
            self._zoned.add(moment.tzinfo is not None)
            self._iso.only_days &= moment.time() == time()

    def _check_layouts(self, texts: list[str]) -> None:
        for text in texts:
            if not self._layouts:
                return
            for layout, seen in list(self._layouts.items()):
                try:
                    moment = datetime.strptime(text, layout)
                except ValueError:
                    del self._layouts[layout]
                    continue
                seen.only_days &= moment.time() == time()
                seen.unclear |= moment.day != moment.month

    def choices(self) -> list[str]:
        """The different values, if there are few and they repeat, so are categories."""
        seen = self._different or set()
        few = 1 < len(seen) < self._filled and all(len(text) <= 40 for text in seen)
        return sorted(seen) if few else []

    def finish(self) -> tuple[str, Convert, str]:
        """The PostgreSQL type, how to convert one value to it, and a remark for the user."""
        if self._is_empty:
            return "text", str, ""
        if self._words and (self._words <= {"true", "false"} or self._words == {"yes", "no"}):
            return "boolean", _typed(lambda text: text.lower() in {"true", "yes"}), ""
        if self._is_number:
            remark = f"Amounts in {min(self._symbols)}." if self._symbols else ""
            if self._percents == {True}:
                remark = "Percentages. 12 means 12 percent."
            if self._is_whole:
                return "bigint", _typed(lambda text: int(Decimal(_number(text)[0]))), remark
            return "numeric", _typed(lambda text: Decimal(_number(text)[0])), remark
        if self._is_iso and len(self._zoned) == 1:
            if self._zoned == {True}:
                return "timestamptz", _typed(datetime.fromisoformat), ""
            return _moments(datetime.fromisoformat, self._iso)

        def first(days: list[str]) -> str | None:
            return next((x for x in self._layouts if x.startswith(tuple(days))), None)

        day_first, month_first = first(DAY_FIRST), first(MONTH_FIRST)
        if layout := day_first or month_first or first(NAMED):
            seen = self._layouts[layout]
            type_, convert, _ = _moments(lambda text: datetime.strptime(text, layout), seen)
            swapped = day_first and month_first and seen.unclear
            return type_, convert, "Dates were read as day/month/year." if swapped else ""
        return "text", str, ""


def _typed(convert: Convert) -> Convert:
    return lambda text: None if text.lower() in EMPTY_WORDS else convert(text)


def _moments(parse: Callable[[str], datetime], seen: DateLayout) -> tuple[str, Convert, str]:
    if seen.only_days:
        return "date", _typed(lambda text: parse(text).date()), ""
    return "timestamp", _typed(parse), ""


# --- Converting ---

ESCAPES = str.maketrans({"\\": "\\\\", "\n": "\\n", "\r": "\\r", "\t": "\\t"})


def _copy_data(table: RawTable, columns: list[tuple[int, Convert]]) -> Iterator[bytes]:
    for batch in batched(table.rows, BATCH_ROWS):
        found = list(_by_column(batch, table.name))
        nothing = (None,) * len(batch)
        converted = [
            _copy_column(found[position] if position < len(found) else nothing, convert)
            for position, convert in columns
        ]
        lines = map("\t".join, zip(*converted, strict=True))
        # Half a character, which JSON can hold, is the only text that UTF-8 cannot.
        yield "\n".join(chain(lines, [""])).encode("utf-8", "replace")


def _copy_column(values: Iterable[Any], convert: Convert) -> list[str]:
    texts = _as_texts(values)
    known = {text: _copy_value(None if text is None else convert(text)) for text in set(texts)}
    return [known[text] for text in texts]


def _copy_value(value: Any) -> str:
    if value is None:
        return "\\N"
    if isinstance(value, bool):
        return "t" if value else "f"
    if isinstance(value, str):
        return value.translate(ESCAPES)
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    return str(value)
