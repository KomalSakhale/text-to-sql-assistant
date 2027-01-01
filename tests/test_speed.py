"""What makes answers fast: calls that overlap, rows that come first, and remembered replies."""

import json
import threading
from datetime import date

import pytest
from fastapi.testclient import TestClient

from app.config import get_settings
from app.llm import LLMError
from app.main import NOT_DESCRIBED, create_app
from app.pipeline import Memory, Pipeline
from app.schemas import Analysis, AnswerText, SQLDraft
from tests.conftest import sign_up
from tests.fakes import FakeLLM, ambiguous, answer, clear, draft, outage, unanswerable

TABLES = ["products"]
COUNT = "SELECT COUNT(*) AS n FROM products"
STREAM = {"Accept": "application/x-ndjson"}


class MeetingLLM:
    """The first two calls wait for each other, so they only end if they overlap."""

    def __init__(self, analysis):
        self.replies = {Analysis: analysis, SQLDraft: draft(COUNT), AnswerText: answer()}
        self.calls = []
        self.meeting = threading.Barrier(2, timeout=5)

    def generate(self, system, prompt, output):
        self.calls.append(output)
        if output is not AnswerText:
            self.meeting.wait()
        return self.replies[output]


def test_the_sql_is_written_while_the_question_is_checked(database):
    llm = MeetingLLM(clear())
    reply = Pipeline(llm, database, TABLES, write_ahead=True).ask("How many products?", [])
    assert reply.status == "answered"
    assert sorted(call.__name__ for call in llm.calls) == ["Analysis", "AnswerText", "SQLDraft"]


def test_sql_written_ahead_is_not_run_for_an_unclear_question(database, monkeypatch):
    monkeypatch.setattr(database, "run_query", lambda *_: pytest.fail("it ran"))
    pipeline = Pipeline(MeetingLLM(ambiguous()), database, TABLES, write_ahead=True)
    assert pipeline.ask("Best product?", []).status == "needs_clarification"


def test_asking_again_needs_no_llm_but_still_reads_the_database(database, monkeypatch):
    llm = FakeLLM(clear(), draft(COUNT), answer("There are 12."))
    pipeline = Pipeline(llm, database, TABLES, memory=Memory())
    first = pipeline.ask("How many products?", [])
    ran = []
    run_query = database.run_query
    monkeypatch.setattr(database, "run_query", lambda *a: ran.append(a) or run_query(*a))
    assert pipeline.ask("How many products?", []) == first
    assert (len(llm.calls), len(ran)) == (3, 1)


def test_another_day_or_other_rules_are_asked_anew(database):
    replies = [clear(), draft(COUNT), answer()]
    days = [date(2026, 1, 1)]
    # The answer only depends on the rows, so it is not written again.
    llm = FakeLLM(*replies, *replies[:2])
    pipeline = Pipeline(llm, database, TABLES, lambda: days[-1], memory=Memory())
    pipeline.ask("How many products?", [])
    days.append(date(2026, 1, 2))
    pipeline.ask("How many products?", [])
    assert llm.replies == []


def test_what_did_not_work_is_not_remembered(database):
    bad = draft("SELECT nope FROM products")
    llm = FakeLLM(clear(), bad, bad, draft(COUNT), answer(), unanswerable(), clear())
    pipeline = Pipeline(llm, database, TABLES, memory=Memory())
    assert pipeline.ask("How many products?", []).status == "failed"
    assert pipeline.ask("How many products?", []).status == "answered"
    assert pipeline.analyse("The weather?", []).status == "unanswerable"
    assert pipeline.analyse("The weather?", []).status == "clear"


def test_memory_forgets_the_oldest():
    memory = Memory(size=2)
    for prompt in ("a", "b", "c"):
        memory.keep("s", prompt, answer(prompt))
    assert memory.find("s", "a", AnswerText) is None
    assert memory.find("s", "c", AnswerText) == answer("c")
    assert memory.find("s", "c", Analysis) is None


@pytest.fixture
def stream():
    def start(*replies):
        app = create_app(get_settings(), FakeLLM(*replies))
        with TestClient(app, raise_server_exceptions=False) as client:
            sign_up(client)
            return client.post("/ask", json={"question": "How many products?"}, headers=STREAM)

    return start


def test_the_page_gets_the_rows_before_the_sentence(stream):
    response = stream(clear(), draft(COUNT), answer("Twelve."))
    assert response.headers["content-type"].startswith("application/x-ndjson")
    rows, answered = map(json.loads, response.text.splitlines())
    assert rows["status"] == "rows"
    assert answered == rows | {"status": "answered", "answer": "Twelve."}


def test_rows_are_kept_when_they_cannot_be_described(stream):
    answered = json.loads(stream(clear(), draft(COUNT), outage()).text.splitlines()[-1])
    assert (answered["status"], answered["answer"]) == ("answered", NOT_DESCRIBED)


def test_an_outage_before_the_rows_still_has_its_own_status(stream):
    assert stream(LLMError("x")).status_code == 502
    [only] = stream(ambiguous()).text.splitlines()
    assert json.loads(only)["status"] == "needs_clarification"
