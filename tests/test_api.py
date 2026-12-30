"""The full flow through HTTP, with a real database and a fake LLM."""

import json

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from app.config import get_settings
from app.main import create_app
from app.pipeline import UNSTATED_ASSUMPTION
from app.schemas import Analysis, AnswerText, SQLDraft
from tests.conftest import sign_up
from tests.fakes import (
    TOP_PRODUCT_SQL,
    FakeLLM,
    ambiguous,
    answer,
    clear,
    draft,
    outage,
    unanswerable,
)

QUESTION = "Show me the best performing product."


@pytest.fixture
def api():
    """Start the app with scripted LLM replies. Settings can be overridden."""
    clients = []

    def start(*replies, signed_in=True, **settings):
        llm = FakeLLM(*replies)
        app = create_app(get_settings().model_copy(update=settings), llm)
        client = TestClient(app, raise_server_exceptions=False)
        client.__enter__()
        clients.append(client)
        if signed_in:
            sign_up(client)
        return client, llm

    yield start
    for client in clients:
        client.__exit__(None, None, None)


def ask(client, question=QUESTION, *answers):
    clarifications = [{"question": "How should I measure best?", "answer": a} for a in answers]
    return client.post("/ask", json={"question": question, "clarifications": clarifications})


def test_ambiguous_question_gets_options_and_no_sql(api):
    client, llm = api(ambiguous())
    response = ask(client)
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "needs_clarification"
    assert body["question"] == "How should I measure best?"
    assert [option["label"] for option in body["options"]] == ["Units sold", "Revenue", "Profit"]
    assert "sql" not in body
    assert llm.outputs == [Analysis]


@pytest.mark.parametrize(
    ("choice", "product"),
    [
        ("Units sold", "USB-C Cable"),
        ("Revenue", "Laptop Pro 14"),
        ("Profit", "Noise-Cancelling Headphones"),
    ],
)
def test_each_clarification_gives_its_own_correct_product(api, choice, product):
    client, llm = api(clear(), draft(TOP_PRODUCT_SQL[choice]), answer(f"{product} is best."))
    body = ask(client, QUESTION, choice).json()
    assert body["status"] == "answered"
    assert body["rows"][0][0] == product
    assert len(body["rows"]) == 1
    assert body["answer"] == f"{product} is best."
    assert body["truncated"] is False
    assert body["sql"].startswith("SELECT p.name")
    assert llm.outputs == [Analysis, SQLDraft, AnswerText]
    # The original question and the clarification reach every call, and the rows the last one.
    for _, _, prompt in llm.calls:
        assert QUESTION in prompt
        assert choice in prompt
    assert product in llm.calls[2][2]


def test_a_second_round_is_allowed(api):
    client, _ = api(ambiguous())
    assert ask(client, QUESTION, "Not sure").json()["status"] == "needs_clarification"


def test_after_two_rounds_it_assumes_instead_of_asking(api):
    client, llm = api(
        ambiguous(), draft(TOP_PRODUCT_SQL["Revenue"], "Best means revenue."), answer()
    )
    body = ask(client, QUESTION, "Not sure", "Still not sure").json()
    assert body["status"] == "answered"
    assert body["assumptions"] == ["Best means revenue."]
    assert "must not be asked again" in llm.calls[1][2]


def test_an_assumption_is_always_stated_after_two_rounds(api):
    client, _ = api(ambiguous(), draft(TOP_PRODUCT_SQL["Revenue"]), answer())
    body = ask(client, QUESTION, "Not sure", "Still not sure").json()
    assert body["assumptions"] == [UNSTATED_ASSUMPTION]


def test_unanswerable_question(api):
    client, llm = api(unanswerable())
    body = ask(client, "What was the weather?").json()
    assert body == {
        "status": "unanswerable",
        "message": "The shop does not record the weather.",
    }
    assert llm.outputs == [Analysis]


def test_rejected_sql_is_repaired_once(api):
    client, llm = api(
        clear(), draft("SELECT * FROM app_users"), draft("SELECT name FROM categories"), answer()
    )
    body = ask(client).json()
    assert body["status"] == "answered"
    assert len(body["rows"]) == 4
    assert "The table app_users is not available." in llm.calls[2][2]


def test_failing_sql_is_repaired_once(api):
    client, llm = api(
        clear(), draft("SELECT nmae FROM products"), draft("SELECT name FROM products"), answer()
    )
    assert ask(client).json()["status"] == "answered"
    assert 'column \\"nmae\\" does not exist' in llm.calls[2][2]


def test_sql_that_fails_twice_stops(api):
    client, llm = api(
        clear(), draft("SELECT nmae FROM products"), draft("SELECT nmae FROM products")
    )
    body = ask(client).json()
    assert body["status"] == "failed"
    assert "nmae" not in str(body)
    assert llm.outputs == [Analysis, SQLDraft, SQLDraft]


@pytest.mark.parametrize(
    "sql", ["DELETE FROM orders", "WITH d AS (DELETE FROM orders RETURNING *) SELECT * FROM d"]
)
def test_delete_all_orders_changes_nothing(api, database, sql):
    client, _ = api(clear(), draft(sql), draft(sql))
    body = ask(client, "Delete all orders").json()
    assert body["status"] == "blocked"
    assert body["reason"]
    assert "sql" not in body
    assert database.run_query("SELECT COUNT(*) FROM orders").rows == [[600]]


def test_private_table_is_never_read(api):
    sql = "WITH app_users AS (SELECT * FROM app_users) SELECT * FROM app_users"
    client, llm = api(clear(), draft(sql), draft(sql))
    response = ask(client, "List the user passwords")
    assert response.json()["status"] == "blocked"
    assert "hash" not in response.text
    # The model is never told that the private table exists.
    assert all("app_users" not in system for _, system, _ in llm.calls)


def test_cut_off_rows_are_reported(api):
    client, llm = api(clear(), draft("SELECT order_id FROM orders"), answer())
    body = ask(client, "List all orders").json()
    assert len(body["rows"]) == 200
    assert body["truncated"] is True
    assert '"only_part_of_the_rows_is_shown": true' in llm.calls[2][2]


def test_empty_result(api):
    client, _ = api(
        clear(), draft("SELECT name FROM products WHERE FALSE"), answer("Nothing found.")
    )
    body = ask(client).json()
    assert (body["status"], body["rows"]) == ("answered", [])


@pytest.mark.parametrize("stage", range(3))
def test_gemini_outage_at_any_step_is_502(api, stage, caplog):
    before = [clear(), draft("SELECT 1 AS x"), answer()][:stage]
    client, _ = api(*before, outage())
    response = ask(client)
    assert response.status_code == 502
    assert "secret detail" not in response.text
    assert "secret detail" in caplog.text


def test_database_down_is_503(api):
    url = SecretStr("postgresql://u:hunter2@127.0.0.1:1/x")
    client, _ = api(clear(), database_url=url, database_wait_seconds=0.5)
    for response in (ask(client), client.get("/health")):
        assert response.status_code == 503
        assert "hunter2" not in response.text
        assert "127.0.0.1" not in response.text


def test_slow_query_is_504(api):
    slow = "SELECT COUNT(*) FROM orders a, orders b, orders c, orders d"
    client, _ = api(clear(), draft(slow), statement_timeout_ms=200)
    assert ask(client).status_code == 504


def test_unexpected_error_hides_details(api):
    client, _ = api(ValueError("secret detail"))
    response = ask(client)
    assert response.status_code == 500
    assert "secret detail" not in response.text


@pytest.mark.parametrize(
    "body",
    [{}, {"question": "   "}, {"question": "x" * 1001}, {"question": "q", "clarifications": [{}]}],
)
def test_invalid_requests_never_reach_the_llm(api, body):
    client, llm = api()
    assert client.post("/ask", json=body).status_code == 422
    assert llm.calls == []


def test_account_storage_down_is_503(api):
    url = SecretStr("postgresql://nobody:hunter2@127.0.0.1:1/x")
    client, _ = api(signed_in=False, import_database_url=url, database_wait_seconds=0.5)
    client.cookies.set("session", "x")
    for response in (ask(client), client.get("/session"), client.get("/datasets")):
        assert response.status_code == 503
        assert "hunter2" not in response.text


def test_a_follow_up_sends_the_earlier_question_to_every_call(api):
    client, llm = api(clear(), draft("SELECT 1 AS x"), answer())
    turn = {
        "question": "What was our revenue in 2026?",
        "clarifications": [],
        "sql": "SELECT 41 AS revenue",
        "answer": "It was 41.",
    }
    body = {"question": "And in 2025?", "history": [turn]}
    assert client.post("/ask", json=body).json()["status"] == "answered"
    for _, _, prompt in llm.calls:
        data = json.loads(prompt.split("<data>")[1].split("</data>")[0])
        assert data["earlier"] == [turn]
        assert data["question"] == "And in 2025?"
    assert client.post("/ask", json=body | {"history": [turn] * 4}).status_code == 422


def test_each_account_has_an_hourly_limit(api):
    client, _ = api(unanswerable(), unanswerable(), questions_per_hour=1)
    assert ask(client).status_code == 200
    assert ask(client).status_code == 429
    sign_up(client)
    assert ask(client).status_code == 200


def test_health_docs_and_chat_screen(api):
    client, _ = api(signed_in=False)
    assert client.get("/health").json() == {"status": "ok"}
    assert client.get("/docs").status_code == 200
    page = client.get("/")
    assert page.status_code == 200
    assert "text/html" in page.headers["content-type"]
    assert "script-src 'self'" in page.headers["content-security-policy"]
    assert '<script type="module" src="/static/app.js"' in page.text
    for asset in (
        "app.js",
        "data.js",
        "dom.js",
        "theme.js",
        "voice.js",
        "auth.js",
        "account.js",
        "scene.js",
        "chart.js",
        "style.css",
        "icon.svg",
        "bin.svg",
        "sql.svg",
        "tables.svg",
    ):
        assert client.get(f"/static/{asset}").status_code == 200
