import json
from itertools import combinations, groupby

import pytest

from app.config import get_settings
from app.pipeline import Pipeline
from app.schemas import Analysis, SQLDraft
from app.validator import validate
from evals import run_eval
from evals.compare import same_answer
from evals.run_eval import Case, evaluate, format_summary, load_cases, summarise
from tests.fakes import TOP_PRODUCT_SQL, FakeLLM, ambiguous, clear, draft, outage, unanswerable

TABLES = get_settings().allowed_tables
CASES = load_cases()


# --- Scoring ---


@pytest.mark.parametrize(
    ("reference", "actual"),
    [
        ([["a", 1]], [[1, "a"]]),  # column order
        ([["a", 1]], [["x", "a", 1, None]]),  # extra columns
        ([[1.005]], [[1.01]]),  # rounded on one side only
        ([[2]], [[2.0]]),
        ([["a"], ["b"]], [["b"], ["a"]]),  # row order
        ([["2026-01-01"]], [["2026-01-01T00:00:00+00:00"]]),
        ([[1, 1]], [[1, 1]]),
        ([], []),
        ([[1, 2], [2, 1]], [[2, 1], [1, 2]]),
    ],
)
def test_same_answer(reference, actual):
    assert same_answer(reference, actual, ordered=False)


@pytest.mark.parametrize(
    ("reference", "actual"),
    [
        ([["a", 1]], [["a", 2]]),
        ([["a", 1]], [["b", 1]]),
        ([["a", 1]], [["a"]]),  # missing column
        ([["a"]], [["a"], ["b"]]),  # extra row
        ([["a"], ["b"]], [["a"]]),  # missing row
        ([["a"], ["a"]], [["a"], ["b"]]),
        ([["a"]], [["a"], ["a"]]),  # duplicate row
        ([[1, 1]], [[1, 2]]),  # one column may not stand in for two
        ([["a", 1], ["b", 2]], [["a", 2], ["b", 1]]),  # right values, wrong pairs
        ([[None]], [[0]]),
        ([["a"]], []),
        ([], [["a"]]),
    ],
)
def test_different_answer(reference, actual):
    assert not same_answer(reference, actual, ordered=False)


def test_row_order_counts_only_when_the_question_asks_for_it():
    rows, swapped = [["a", 2], ["b", 1]], [["b", 1], ["a", 2]]
    assert same_answer(rows, rows, ordered=True)
    assert not same_answer(rows, swapped, ordered=True)
    assert same_answer(rows, swapped, ordered=False)


# --- Dataset ---


def test_dataset_covers_what_the_report_needs():
    questions = {c.question for c in CASES if c.group == "ambiguous"}
    assert len(questions) >= 4
    assert all(c.intent for c in CASES if c.group == "ambiguous")
    assert sum(c.group == "clear" for c in CASES) >= 8
    assert len({c.id for c in CASES}) == len(CASES)


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.id)
def test_reference_sql_is_permitted_and_returns_rows(database, case):
    result = database.run_query(validate(case.reference_sql, TABLES))
    assert result.rows
    assert not result.truncated
    assert all(value is not None for row in result.rows for value in row)


def test_different_intents_have_different_answers(database):
    def question(case):
        return case.question

    asked = sorted((c for c in CASES if c.group == "ambiguous"), key=question)
    for text, group in groupby(asked, key=question):
        # Compare the names alone, so that two intents never share the same winner.
        names = [database.run_query(c.reference_sql).rows[0][0] for c in group]
        assert 2 <= len(names) <= 3, text
        assert all(a != b for a, b in combinations(names, 2)), f"{text}: {names}"


def test_a_small_limit_covers_every_group():
    assert {case.group for case in load_cases(3)} == {"ambiguous", "clear", "follow_up"}


def test_follow_ups_have_an_earlier_question_with_working_sql(database):
    follow_ups = [case for case in CASES if case.group == "follow_up"]
    assert len(follow_ups) >= 5
    for case in follow_ups:
        assert case.history
        for turn in case.history:
            assert database.run_query(validate(turn.sql, TABLES)).rows
    assert all(not case.history for case in CASES if case.group != "follow_up")


# --- Both runs ---

BY_ID = {case.id: case for case in CASES}
PROFIT = BY_ID["best-product/profit"]
CLEAR = BY_ID["refunded-orders"]
REFUNDED = "SELECT COUNT(*) AS n FROM orders WHERE status = 'refunded'"


def evaluate_with(database, cases: list[Case], *replies, repeats: int = 1):
    llm = FakeLLM(*replies)
    results = evaluate(Pipeline(llm, database, TABLES), database, cases, repeats)
    assert llm.replies == []
    return results, llm


def test_clarification_passes_the_intent_and_fixes_the_answer(database):
    [result], llm = evaluate_with(
        database,
        [PROFIT],
        draft(TOP_PRODUCT_SQL["Revenue"]),  # without: a wrong guess
        ambiguous(),
        clear(),
        draft(TOP_PRODUCT_SQL["Profit"]),
    )
    assert (result.without.correct, result.with_.correct, result.asked) == (False, True, True)
    assert llm.outputs == [SQLDraft, Analysis, Analysis, SQLDraft]
    without, with_ = llm.calls[0], llm.calls[3]
    assert without[1] == with_[1], "both runs must use the same SQL instructions"
    assert PROFIT.intent not in without[2]
    assert PROFIT.intent in with_[2]


def test_the_simulated_user_is_asked_at_most_twice(database):
    [result], llm = evaluate_with(
        database,
        [PROFIT],
        draft(TOP_PRODUCT_SQL["Revenue"]),
        *[ambiguous()] * 3,
        draft(TOP_PRODUCT_SQL["Profit"]),
    )
    assert len(result.dialogue) == 2
    assert "must not be asked again" in llm.calls[-1][2]


def test_wrong_blocked_and_unanswerable_all_count_as_incorrect(database):
    results, _ = evaluate_with(
        database,
        [CLEAR, CLEAR],
        *[draft("DELETE FROM orders"), draft("DELETE FROM orders")],
        *[clear(), draft("SELECT COUNT(*) FROM orders")],
        draft(REFUNDED),
        unanswerable(),
    )
    assert [(r.without.correct, r.with_.correct) for r in results] == [
        (False, False),
        (True, False),
    ]
    assert "blocked" in results[0].without.problem
    assert results[0].without.sql == "DELETE FROM orders"


def test_summary_counts(database):
    results, _ = evaluate_with(
        database,
        [PROFIT, CLEAR],
        *[
            draft(TOP_PRODUCT_SQL["Revenue"]),
            ambiguous(),
            clear(),
            draft(TOP_PRODUCT_SQL["Profit"]),
        ],
        *[draft(REFUNDED), ambiguous(), clear(), draft("SELECT 0 AS n")],
        *[draft(TOP_PRODUCT_SQL["Profit"]), clear(), draft(TOP_PRODUCT_SQL["Profit"])],
        *[draft(REFUNDED), clear(), draft(REFUNDED)],
        repeats=2,
    )
    summary = summarise(results)
    keys = ("answers", "correct_without", "correct_with", "asked", "fixed", "broken")
    assert {group: tuple(s[key] for key in keys) for group, s in summary.items()} == {
        "ambiguous": (2, 1, 2, 1, 1, 0),
        "clear": (2, 2, 1, 1, 0, 1),
        "follow_up": (0, 0, 0, 0, 0, 0),
        "all": (4, 3, 3, 2, 1, 1),
    }
    assert "2/2 (100%)" in format_summary(summary)
    assert "none" in format_summary(summarise([]))


# --- Command line ---


def test_report_file_has_both_queries(monkeypatch, tmp_path, capsys):
    llm = FakeLLM(
        *[
            draft(TOP_PRODUCT_SQL["Revenue"]),
            ambiguous(),
            clear(),
            draft(TOP_PRODUCT_SQL["Units sold"]),
        ]
    )
    monkeypatch.setattr(run_eval, "create_llm", lambda settings: llm)
    monkeypatch.setattr(run_eval, "RESULTS", tmp_path)
    assert run_eval.main(["--limit", "1"]) == 0
    [path] = tmp_path.iterdir()
    [case] = json.loads(path.read_text(encoding="utf-8"))["cases"]
    assert case["id"] == "best-product/units"
    assert "unit_price" in case["without_clarification"]["sql"]
    assert "unit_price" not in case["with_clarification"]["sql"]
    assert "Fixed" in capsys.readouterr().out


def test_a_case_is_tried_again_after_an_outage(database, monkeypatch):
    monkeypatch.setattr(run_eval, "RETRY_WAIT_SECONDS", 0)
    replies = [draft(REFUNDED), clear(), draft(REFUNDED)]
    llm = FakeLLM(replies[0], outage(), *replies)
    pipeline = Pipeline(llm, database, TABLES)
    [result] = evaluate(pipeline, database, [CLEAR], retries=1)
    assert result.with_.correct
    assert llm.replies == []


def test_an_outage_stops_the_run_without_a_score(monkeypatch, tmp_path, capsys):
    llm = FakeLLM(draft(TOP_PRODUCT_SQL["Revenue"]), outage())
    monkeypatch.setattr(run_eval, "create_llm", lambda settings: llm)
    monkeypatch.setattr(run_eval, "RESULTS", tmp_path)
    assert run_eval.main(["--limit", "3"]) == 1
    assert list(tmp_path.iterdir()) == []
    assert "Nothing was scored" in capsys.readouterr().out
