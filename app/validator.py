"""SQL validation. All LLM output is untrusted, so everything not listed here is rejected.

The check works on the parsed tree, never on text:
1. exactly one statement, and it must be a query;
2. every node in the tree must be of a listed type, which covers functions, operators
   and clauses alike, so new or unusual syntax is refused by default;
3. every table must be a permitted table or a CTE that is really in scope.

The SQL that runs is rebuilt from the checked tree. This is one layer only. The database
role in db/init/03_read_only_role.sql must hold even if this file has a bug.
"""

import logging
from collections.abc import Collection

import sqlglot
from sqlglot import exp
from sqlglot.errors import ErrorLevel, SqlglotError

MAX_SQL_LENGTH = 10_000

# sqlglot logs a warning, including the SQL, for syntax it only partly supports.
# Those statements are rejected below anyway.
logging.getLogger("sqlglot").setLevel(logging.ERROR)


class SQLRejected(Exception):
    """The SQL is not permitted. The message is safe to show to the user."""


QUERY_NODES = (exp.Select, exp.SetOperation)

STRUCTURE_NODES = {
    # Clauses
    exp.Select, exp.Union, exp.Intersect, exp.Except, exp.Subquery, exp.With, exp.CTE,
    exp.From, exp.Join, exp.Lateral, exp.Where, exp.Group, exp.Rollup, exp.Cube,
    exp.GroupingSets, exp.Having, exp.Order, exp.Ordered, exp.Limit, exp.Offset, exp.Fetch,
    exp.LimitOptions, exp.Distinct, exp.Values, exp.Window, exp.WindowSpec, exp.Filter,
    exp.WithinGroup,
    # Names and values
    exp.Table, exp.TableAlias, exp.Alias, exp.Column, exp.Identifier, exp.Star, exp.Dot,
    exp.Literal, exp.Boolean, exp.Null, exp.Var, exp.Interval, exp.DataType,
    exp.DataTypeParam, exp.Tuple, exp.Paren,
    # Operators
    exp.Add, exp.Sub, exp.Mul, exp.Div, exp.IntDiv, exp.Mod, exp.Neg, exp.DPipe,
    exp.And, exp.Or, exp.Not, exp.EQ, exp.NEQ, exp.GT, exp.GTE, exp.LT, exp.LTE, exp.Is,
    exp.NullSafeEQ, exp.NullSafeNEQ, exp.Between, exp.In, exp.Like, exp.ILike,
    exp.SimilarTo, exp.Escape, exp.Any, exp.All, exp.AtTimeZone,
}  # fmt: skip

# Named by the class sqlglot really uses, with the PostgreSQL name where it differs.
FUNCTION_NODES = {
    # Aggregates
    exp.Count, exp.Sum, exp.Avg, exp.Min, exp.Max, exp.ArrayAgg,
    exp.GroupConcat,  # string_agg
    exp.LogicalAnd,  # bool_and, every
    exp.LogicalOr,  # bool_or
    exp.Stddev, exp.StddevPop, exp.StddevSamp, exp.Variance, exp.VariancePop, exp.Corr,
    exp.PercentileCont, exp.PercentileDisc, exp.Median, exp.Mode, exp.Grouping,
    # Window functions
    exp.RowNumber, exp.Rank, exp.DenseRank, exp.PercentRank, exp.CumeDist, exp.Ntile,
    exp.Lag, exp.Lead, exp.FirstValue, exp.LastValue, exp.NthValue,
    # Numbers
    exp.Round, exp.Abs, exp.Ceil, exp.Floor, exp.Trunc, exp.Sign, exp.Sqrt, exp.Ln,
    exp.Log, exp.Exp, exp.Greatest, exp.Least,
    exp.Pow,  # power, ^
    # Conditions and conversion
    exp.Case, exp.If, exp.Coalesce, exp.Nullif, exp.Exists, exp.Cast, exp.Array,
    # Dates
    exp.CurrentDate, exp.Extract, exp.Date,
    exp.CurrentTimestamp,  # now()
    exp.TimestampTrunc,  # date_trunc
    exp.TimeToStr,  # to_char
    exp.StrToDate,  # to_date
    exp.DateFromParts,  # make_date
    exp.ExplodingGenerateSeries,  # generate_series
    # Text
    exp.Lower, exp.Upper, exp.Initcap, exp.Length, exp.Substring, exp.Left, exp.Right,
    exp.Replace, exp.Concat, exp.ConcatWs, exp.SplitPart, exp.RegexpLike, exp.RegexpILike,
    exp.Trim,  # trim, btrim, ltrim, rtrim
    exp.StrPosition,  # position, strpos
}  # fmt: skip

ALLOWED_NODES = STRUCTURE_NODES | FUNCTION_NODES

# Functions sqlglot has no class for. It parses these as exp.Anonymous.
ALLOWED_UNKNOWN_FUNCTIONS = {"age"}

ALLOWED_TYPES = {
    exp.DType.SMALLINT, exp.DType.INT, exp.DType.BIGINT, exp.DType.DECIMAL,
    exp.DType.FLOAT, exp.DType.DOUBLE, exp.DType.TEXT, exp.DType.VARCHAR, exp.DType.CHAR,
    exp.DType.BOOLEAN, exp.DType.DATE, exp.DType.TIME, exp.DType.TIMESTAMP,
    exp.DType.TIMESTAMPTZ, exp.DType.INTERVAL, exp.DType.ARRAY,
}  # fmt: skip

# sqlglot parses these as plain columns, but PostgreSQL runs them as functions.
FUNCTIONS_THAT_LOOK_LIKE_COLUMNS = {"user", "current_role", "current_schema", "system_user"}
SYSTEM_COLUMNS = {"ctid", "xmin", "xmax", "cmin", "cmax", "tableoid"}


def validate(sql: str, allowed_tables: Collection[str], schema: str = "public") -> str:
    """Return SQL rebuilt from the checked tree, or raise SQLRejected."""
    if len(sql) > MAX_SQL_LENGTH:
        raise SQLRejected("The query is too long.")
    try:
        statements = sqlglot.parse(sql, dialect="postgres")
        if len(statements) != 1 or statements[0] is None:
            raise SQLRejected("Exactly one SQL statement is allowed.")
        tree = statements[0]
        if not isinstance(tree, QUERY_NODES):
            raise SQLRejected("Only SELECT queries are allowed.")
        for node in tree.walk():
            _check_node(node)
        _check_tables(tree, frozenset(), frozenset(allowed_tables), schema)
        # RAISE: refuse to run SQL that cannot be written back faithfully.
        return tree.sql(dialect="postgres", comments=False, unsupported_level=ErrorLevel.RAISE)
    except (SqlglotError, RecursionError) as error:
        raise SQLRejected("The SQL could not be understood.") from error


def _check_node(node: exp.Expression) -> None:
    if isinstance(node, exp.Anonymous):
        name = str(node.this)
        if name.lower() not in ALLOWED_UNKNOWN_FUNCTIONS:
            raise SQLRejected(f"The function {name} is not allowed.")
    elif type(node) not in ALLOWED_NODES:
        kind = "function" if isinstance(node, exp.Func) else "SQL feature"
        raise SQLRejected(f"The {kind} {type(node).__name__} is not allowed.")

    if isinstance(node, exp.Dot) and isinstance(node.expression, exp.Func):
        raise SQLRejected("Functions with a schema name are not allowed.")
    if isinstance(node, exp.DataType) and node.this not in ALLOWED_TYPES:
        raise SQLRejected("That data type is not allowed.")
    if isinstance(node, exp.Column) and isinstance(node.this, exp.Identifier):
        looks_like_function = not node.table and not node.this.quoted
        if node.name.lower() in SYSTEM_COLUMNS or (
            looks_like_function and node.name.lower() in FUNCTIONS_THAT_LOOK_LIKE_COLUMNS
        ):
            raise SQLRejected(f"The column {node.name} is not allowed.")


def _folded(identifier: exp.Expression) -> str:
    """The name PostgreSQL would look up: unquoted names fold to lower case."""
    quoted = isinstance(identifier, exp.Identifier) and identifier.quoted
    return identifier.name if quoted else identifier.name.lower()


def _check_tables(
    node: exp.Expression, ctes: frozenset[str], allowed: frozenset[str], schema: str
) -> None:
    """Walk down the tree, tracking which CTE names are visible at each point.

    A CTE is not visible inside its own definition unless the WITH is recursive. So in
    `WITH app_users AS (SELECT * FROM app_users) ...` the inner name is the real table.
    """
    with_ = node.args.get("with_")
    if with_:
        names = [_folded(cte.args["alias"].this) for cte in with_.expressions]
        if with_.recursive:
            ctes = ctes | set(names)
        for name, cte in zip(names, with_.expressions, strict=True):
            _check_tables(cte.this, ctes, allowed, schema)
            ctes = ctes | {name}

    if isinstance(node, exp.Table) and isinstance(node.this, exp.Identifier):
        _check_table(node, ctes, allowed, schema)

    for child in node.iter_expressions():
        if child is not with_:
            _check_tables(child, ctes, allowed, schema)


def _check_table(
    table: exp.Table, ctes: frozenset[str], allowed: frozenset[str], schema: str
) -> None:
    name = _folded(table.this)
    if not table.args.get("db") and name in ctes:
        return
    written = _folded(table.args["db"]) if table.args.get("db") else schema
    if table.args.get("catalog") or written != schema or name not in allowed:
        raise SQLRejected(f"The table {table.name} is not available.")
    # Pin the schema, so that the table that was checked is the table that is read.
    table.set("db", exp.to_identifier(schema))
