"""Reading files and working out column types. No database needed."""

import io
import json
import sqlite3
import tracemalloc
from datetime import date, datetime
from decimal import Decimal

import openpyxl
import pytest

from app.importers import Guess, ImportProblem, _as_text, prepare, read_file

RESERVED = {"order", "user", "select"}


@pytest.fixture
def load(tmp_path):
    def load(filename: str, content: str | bytes, max_rows: int = 1000):
        path = tmp_path / "upload"
        path.write_bytes(content.encode() if isinstance(content, str) else content)
        return prepare(read_file(filename, path), RESERVED, max_rows)

    return load


PARSERS = {
    "bigint": int,
    "numeric": Decimal,
    "boolean": {"t": True, "f": False}.get,
    "date": date.fromisoformat,
    "timestamp": datetime.fromisoformat,
    "text": str,
}


def columns(table) -> dict[str, tuple[str, list]]:
    """Each column's type and its values, read back from what PostgreSQL would be sent."""
    lines = b"".join(table.data).decode().splitlines()
    found = zip(*(line.split("\t") for line in lines), strict=True)
    return {
        column.name: (
            column.type,
            [None if value == "\\N" else PARSERS[column.type](value) for value in values],
        )
        for column, values in zip(table.columns, found, strict=True)
    }


def infer(values, batch=1):
    guess = Guess()
    for start in range(0, len(values), batch):
        guess.add(values[start : start + batch])
    type_, convert, remark = guess.finish()
    texts = map(_as_text, values)
    return type_, [None if text is None else convert(text) for text in texts], remark


@pytest.mark.parametrize(
    ("values", "type_", "converted"),
    [
        (["1", "2", ""], "bigint", [1, 2, None]),
        (["1.50", "-2"], "numeric", [Decimal("1.50"), Decimal(-2)]),
        (["1,234,567.89", "₹12,34,567"], "numeric", [Decimal("1234567.89"), Decimal(1234567)]),
        (["$5", "-$1.25"], "numeric", [Decimal(5), Decimal("-1.25")]),
        (["N/A", "3", "null"], "bigint", [None, 3, None]),
        (["yes", "No"], "boolean", [True, False]),
        ([1.0, 2.0, None], "bigint", [1, 2, None]),
        ([0.1, 2], "numeric", [Decimal("0.1"), Decimal(2)]),
        (["99999999999999999999"], "numeric", [Decimal("99999999999999999999")]),
        (["2026-01-31", "2026-02-01"], "date", [date(2026, 1, 31), date(2026, 2, 1)]),
        (["31/01/2026"], "date", [date(2026, 1, 31)]),
        (["01/31/2026", "02/01/2026"], "date", [date(2026, 1, 31), date(2026, 2, 1)]),
        (["5 Jan 2026"], "date", [date(2026, 1, 5)]),
        (["01/31/2026 3:30 PM"], "timestamp", [datetime(2026, 1, 31, 15, 30)]),
        ([datetime(2026, 1, 1)], "date", [date(2026, 1, 1)]),
        # These must stay text, because converting them would lose or invent something.
        (["007", "12"], "text", ["007", "12"]),
        (["+919876543210"], "text", ["+919876543210"]),
        (["$5", "€3"], "text", ["$5", "€3"]),
        (["5%", "3"], "text", ["5%", "3"]),
        (["1", "two"], "text", ["1", "two"]),
        (["2026-13-45"], "text", ["2026-13-45"]),
        (["31/01/2026", "01/31/2026"], "text", ["31/01/2026", "01/31/2026"]),
        (["", None], "text", [None, None]),
    ],
)
def test_types_are_worked_out_from_every_value(values, type_, converted):
    for batch in (1, 100):
        assert infer(values, batch)[:2] == (type_, converted)


def test_unclear_values_are_explained():
    assert infer(["01/02/2026"])[2] == "Dates were read as day/month/year."
    assert infer(["31/01/2026"])[2] == ""
    assert "₹" in infer(["₹5"])[2]
    assert "percent" in infer(["5%"])[2]


@pytest.mark.parametrize("delimiter", [",", ";", "\t", "|"])
def test_csv_with_any_common_separator(load, delimiter):
    lines = [["City", "Sales Total"], ["Pune", "10"], ["Köln", "20"], ["Lima", "30"]]
    [table] = load("My Report.csv", "\n".join(delimiter.join(line) for line in lines))
    assert table.name == "my_report"
    assert columns(table) == {
        "city": ("text", ["Pune", "Köln", "Lima"]),
        "sales_total": ("bigint", [10, 20, 30]),
    }


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig", "utf-16", "cp1252"])
def test_text_encodings(load, encoding):
    [table] = load("a.csv", "name,n\nJosé,1\nZoë,2\n".encode(encoding))
    assert columns(table)["name"] == ("text", ["José", "Zoë"])


def test_messy_csv(load):
    text = 'Sales report 2026,,\n\nItem,Price,Item\n"Cable, long",5,x\n\nLamp,7\nTotal,12,,extra\n'
    [table] = load("messy.csv", text)
    assert columns(table) == {
        "item": ("text", ["Cable, long", "Lamp", "Total"]),
        "price": ("bigint", [5, 7, 12]),
        "item_2": ("text", ["x", None, None]),
        "column_4": ("text", [None, None, "extra"]),
    }
    assert any("total" in note for note in table.notes)


def test_csv_without_a_header(load):
    [table] = load("numbers.csv", "1,2\n3,4\n")
    assert columns(table) == {"column_1": ("bigint", [1, 3]), "column_2": ("bigint", [2, 4])}


def test_names_are_always_safe_in_sql(load):
    header = 'Order,User,"x""; DROP TABLE orders; --",नाम,2026,ctid'
    [table] = load("select.csv", f"{header}\na,b,c,d,1,f\n")
    assert table.name == "select_value"
    names = [column.name for column in table.columns]
    assert names == [
        "order_value",
        "user_value",
        "x_drop_table_orders",
        "column_4",
        "n_2026",
        "ctid",
    ]
    assert 'Original name: "नाम"' in table.columns[3].comment


def test_few_different_values_are_listed_for_the_llm(load):
    [table] = load("a.csv", "status,ref\nopen,a1\nclosed,a2\nopen,a3\n")
    status, ref = table.columns
    assert status.comment == "Values: closed, open."
    assert ref.comment == ""


def excel(**sheets) -> bytes:
    book = openpyxl.Workbook()
    book.remove(book.active)
    for name, rows in sheets.items():
        sheet = book.create_sheet(name)
        for row in rows:
            sheet.append(row)
    buffer = io.BytesIO()
    book.save(buffer)
    return buffer.getvalue()


def test_excel_with_several_sheets(load):
    content = excel(
        People=[["Name", "Joined"], ["Asha", datetime(2026, 1, 5)]],
        Sales=[["Title"], [], ["Name", "Amount"], ["Asha", 10.5], ["Ben", 3]],
        Empty=[],
    )
    people, sales = load("book.xlsx", content)
    assert (people.name, sales.name) == ("people", "sales")
    assert columns(people)["joined"] == ("date", [date(2026, 1, 5)])
    assert columns(sales)["amount"] == ("numeric", [Decimal("10.5"), Decimal(3)])


def test_excel_with_one_sheet_is_named_after_the_file(load):
    [table] = load("Stock 2026.xlsx", excel(Sheet1=[["Item", "Left"], ["Pen", 4]]))
    assert table.name == "stock_2026"


def test_json_records_nested_values_and_lines(load):
    records = [{"id": 1, "place": {"city": "Pune"}, "tags": ["a", "b"]}, {"id": 2, "extra": True}]
    expected = {
        "id": ("bigint", [1, 2]),
        "place_city": ("text", ["Pune", None]),
        "tags": ("text", ['["a", "b"]', None]),
        "extra": ("boolean", [None, True]),
    }
    lines = "\n".join(json.dumps(record) for record in records)
    for name, content in (("a.json", json.dumps(records)), ("a.jsonl", lines)):
        [table] = load(name, content)
        assert columns(table) == expected
    both = load("shop.json", json.dumps({"users": records, "items": [{"n": 1}], "version": 3}))
    assert [table.name for table in both] == ["users", "items"]


def test_sqlite_with_links(load, tmp_path):
    path = tmp_path / "shop.db"
    with sqlite3.connect(path) as connection:
        connection.executescript("""
            CREATE TABLE "Team Members" (id INTEGER PRIMARY KEY, name TEXT, photo BLOB);
            CREATE TABLE tasks (title TEXT, owner INTEGER REFERENCES "Team Members"(id));
            INSERT INTO "Team Members" VALUES (1, 'Asha', x'00ff');
            INSERT INTO tasks VALUES ('Plan', 1);""")
    connection.close()
    team, tasks = load("shop.db", path.read_bytes())
    assert columns(team)["photo"] == ("text", [None])
    assert "Links to team_members.id." in tasks.columns[1].comment


@pytest.mark.parametrize(
    ("filename", "content", "message"),
    [
        ("a.csv", b"", "empty"),
        ("a.csv", b"\n\n", "no rows"),
        ("only-header.csv", b"a,b\n", "no rows"),
        ("a.pdf", b"%PDF", "cannot read"),
        ("a.xlsx", b"not excel", "could not open"),
        ("a.json", b"{broken", "not valid JSON"),
        ("a.json", b"[1, 2]", "list of records"),
        ("a.db", b"not a database, just some text " * 40, "SQLite"),
        ("long.csv", b"a,b\n" + b"1,2\n" * 1001, "more than 1,000 rows"),
        ("wide.csv", (",".join(f"c{i}" for i in range(200)) + "\n" + ",".join(["x"] * 200)).encode(), "150 columns"),
    ],
)  # fmt: skip
def test_files_that_cannot_be_used_get_a_clear_message(load, filename, content, message):
    with pytest.raises(ImportProblem, match=message):
        load(filename, content)


def test_text_that_postgres_would_misread_is_escaped(load):
    content = json.dumps([{"a": "tab\tline\nback\\slash", "b": "\\N"}, {"a": "\ud800", "b": "x"}])
    [table] = load("a.json", content)
    assert b"".join(table.data) == b"tab\\tline\\nback\\\\slash\t\\\\N\n?\tx\n"


def test_a_type_that_only_the_last_row_rules_out(load):
    """The rows are read in batches, so a late surprise must still count."""
    rows = 5000
    lines = "".join(f"{n},2026-01-01,5\n" for n in range(rows))
    [table] = load("a.csv", f"n,day,late\n{lines}x,2026-01-02,5,more\n", max_rows=0)
    assert [column.type for column in table.columns] == ["text", "date", "bigint", "text"]
    assert table.row_count == rows + 1
    assert columns(table)["column_4"][1] == [None] * rows + ["more"]


@pytest.mark.parametrize("blank", ["", " \n"])
def test_long_json_lists_are_read_piece_by_piece(load, monkeypatch, blank):
    records = [{"n": n, "text": "[{,}] " * 50} for n in range(10_000)]  # several pieces long
    separator = f",{blank}"
    content = f"{blank}[{separator.join(map(json.dumps, records))}{blank}]{blank}"
    monkeypatch.setattr("app.importers.json.load", lambda _: pytest.fail("it read everything"))
    [table] = load("a.json", content, max_rows=0)
    assert columns(table)["n"] == ("bigint", list(range(10_000)))


@pytest.mark.parametrize(
    "content", ['[{"a": 1}', '[{"a": 1} {"a": 2}]', '[{"a": 1}] x', '[{"a" 1}]']
)
def test_broken_json_lists(load, content):
    with pytest.raises(ImportProblem, match="not valid JSON"):
        load("a.json", content)


def test_memory_does_not_grow_with_the_file(load):
    def peak(rows: int) -> int:
        tracemalloc.start()
        [table] = load("a.csv", "n,text\n" + "".join(f"{n},word {n}\n" for n in range(rows)), 0)
        tracemalloc.reset_peak()
        for _ in table.data:
            pass
        _, most = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        return most

    assert peak(60_000) < peak(6_000) * 1.5
