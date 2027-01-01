"""Accounts, sign-ins and limits, through HTTP and a real database."""

import secrets
from contextlib import contextmanager

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.rows import dict_row

from app.accounts import Accounts
from app.config import get_settings
from app.limits import Limiter, TooMany
from app.main import create_app
from tests.conftest import PASSWORD, sign_up
from tests.fakes import FakeLLM


@pytest.fixture
def start():
    clients = []

    def start(**settings):
        app = create_app(get_settings().model_copy(update=settings), FakeLLM())
        client = TestClient(app, raise_server_exceptions=False)
        client.__enter__()
        clients.append(client)
        return client

    yield start
    for client in clients:
        client.__exit__(None, None, None)


@pytest.fixture
def store():
    url = get_settings().import_database_url.get_secret_value()
    with psycopg.connect(url, autocommit=True) as connection:
        yield connection


CHANGE = {"current_password": PASSWORD, "new_password": "a brand new one"}


def sign_in(client, name, password=PASSWORD):
    return client.post("/session", json={"username": name, "password": password})


def test_sign_up_sign_out_and_sign_in(start):
    client = start()
    assert client.get("/session").json() == {
        "username": None,
        "guest": False,
        "can_sign_up": True,
        "can_be_guest": False,
        "can_share": True,
        "max_import_mb": 20_000,
        "has_recovery_code": False,
        "recovery_code": None,
    }
    name = sign_up(client)
    assert client.get("/session").json()["username"] == name

    assert client.delete("/session").status_code == 204
    assert client.get("/datasets").status_code == 401

    assert sign_in(client, name, "not the password").status_code == 401
    assert client.get("/session").json()["username"] is None
    assert sign_in(client, f"  {name.upper()} ").status_code == 200
    assert client.get("/datasets").status_code == 200


def test_everything_but_the_page_needs_a_sign_in(start):
    client = start()
    file = {"files": ("a.csv", "a\n1\n")}
    details = {"host": "h", "database": "d", "user": "u"}
    for method, path, body in [
        ("GET", "/datasets", {}),
        ("POST", "/ask", {"json": {"question": "q"}}),
        ("POST", "/datasets/files", {"files": file}),
        ("POST", "/datasets/postgres", {"json": details}),
        ("GET", "/datasets/demo/tables/orders", {}),
        ("PUT", "/datasets/x/rules", {"json": {"rules": ""}}),
        ("PUT", "/datasets/x/sharing", {"json": {"shared": True}}),
        ("PUT", "/datasets/x/private-columns", {"json": {"private_columns": {}}}),
        ("DELETE", "/datasets/x", {}),
        ("PUT", "/account/password", {"json": CHANGE}),
        ("POST", "/account/recovery-code", {"json": {"current_password": "x"}}),
    ]:
        assert client.request(method, path, **body).status_code == 401, path
    # Fails when a route is added without being listed above.
    routes = {p for p in client.get("/openapi.json").json()["paths"]}
    assert len(routes - {"/session", "/users", "/guest", "/health", "/password-reset"}) == 11


def test_a_signed_out_token_no_longer_works(start):
    client = start()
    sign_up(client)
    token = client.cookies["session"]
    client.delete("/session")
    client.cookies.set("session", token)
    assert client.get("/datasets").status_code == 401


def test_an_expired_session_no_longer_works(start, store):
    client = start()
    name = sign_up(client)
    store.execute(
        "UPDATE assistant_data.sessions SET expires_at = now() WHERE user_id ="
        " (SELECT id FROM assistant_data.users WHERE username = %s)",
        [name],
    )
    assert client.get("/datasets").status_code == 401


def test_the_cookie_is_protected(start):
    for secure in (False, True):
        client = start(secure_cookie=secure)
        response = client.post("/users", json={"username": f"c{id(client)}", "password": PASSWORD})
        cookie = response.headers["set-cookie"].lower()
        assert "httponly" in cookie
        assert "samesite=strict" in cookie
        assert ("secure" in cookie) is secure


def test_neither_passwords_nor_tokens_are_stored(start, store):
    client = start()
    name = sign_up(client)
    [user] = store.execute("SELECT * FROM assistant_data.users WHERE username = %s", [name])
    sessions = store.execute("SELECT * FROM assistant_data.sessions").fetchall()
    assert PASSWORD not in str(user)
    assert client.cookies["session"] not in str(sessions)


def test_the_role_that_runs_llm_sql_cannot_read_accounts(raw_connection):
    for table in ("users", "sessions"):
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            raw_connection.execute(f"SELECT * FROM assistant_data.{table}")


@pytest.mark.parametrize(
    ("username", "password"), [("ab", PASSWORD), ("a b c", PASSWORD), ("someone", "short")]
)
def test_unusable_names_and_passwords(start, username, password):
    response = start().post("/users", json={"username": username, "password": password})
    assert response.status_code == 422


def test_a_name_can_be_used_once(start):
    client = start()
    name = sign_up(client)
    body = {"username": name.upper(), "password": "another password"}
    assert client.post("/users", json=body).status_code == 409


def test_sign_up_can_be_switched_off(start):
    sign_up(start())
    closed = start(allow_sign_up=False)
    assert closed.get("/session").json()["can_sign_up"] is False
    body = {"username": "late_guest", "password": PASSWORD}
    assert closed.post("/users", json=body).status_code == 403


def test_guessing_a_password_is_limited(start):
    client = start()
    name = sign_up(client)
    codes = [sign_in(client, name, f"wrong guess {n}").status_code for n in range(11)]
    assert codes == [401] * 10 + [429]
    # Even the right password has to wait, or the limit would confirm it.
    assert sign_in(client, name).status_code == 429


def test_one_address_cannot_try_a_password_on_many_names(start):
    client = start()
    codes = [sign_in(client, f"nobody{n}", "wrong password").status_code for n in range(61)]
    assert codes == [401] * 60 + [429]


# --- Forgotten and changed passwords ---


def new_account(client):
    name = f"user_{secrets.token_hex(5)}"
    reply = client.post("/users", json={"username": name, "password": PASSWORD}).json()
    return name, reply["recovery_code"]


def reset(client, name, code):
    body = {"username": name, "recovery_code": code, "password": "a brand new one"}
    return client.post("/password-reset", json=body)


def test_a_recovery_code_replaces_a_forgotten_password_once(start, store):
    thief, client = start(), start()
    name, code = new_account(thief)
    assert code not in str(store.execute("SELECT * FROM assistant_data.users").fetchall())

    typed = f" {code.lower().replace('-', ' ')} "
    reply = reset(client, name, typed)
    assert reply.status_code == 200
    assert client.get("/session").json()["username"] == name
    assert thief.get("/session").json()["username"] is None  # signed out everywhere else
    assert sign_in(thief, name).status_code == 401
    assert sign_in(thief, name, "a brand new one").status_code == 200

    assert reset(client, name, code).status_code == 401
    assert reset(client, name, reply.json()["recovery_code"]).status_code == 200


def test_guessing_a_recovery_code_is_limited_and_reveals_no_names(start):
    client = start()
    name, code = new_account(client)
    wrong = reset(client, name, "AAAAA-AAAAA-AAAAA-AAAAA")
    unknown = reset(client, "nobody_here", "AAAAA-AAAAA-AAAAA-AAAAA")
    assert (wrong.status_code, wrong.json()) == (unknown.status_code, unknown.json())
    assert wrong.status_code == 401
    for _ in range(9):
        assert reset(client, name, "wrong").status_code == 401
    assert reset(client, name, code).status_code == 429


def test_an_account_without_a_code_cannot_be_reset(start, store):
    client = start()
    name, _ = new_account(client)
    store.execute(
        "UPDATE assistant_data.users SET recovery_hash = NULL WHERE username = %s", [name]
    )
    assert client.get("/session").json()["has_recovery_code"] is False
    for code in ("null", "-", "None"):
        assert reset(client, name, code).status_code == 401


def test_changing_the_password_needs_the_old_one_and_signs_out_others(start):
    client, other = start(), start()
    name, _ = new_account(client)
    sign_in(other, name)
    wrong = CHANGE | {"current_password": "not it"}
    assert client.put("/account/password", json=wrong).status_code == 403
    assert client.put("/account/password", json=CHANGE).status_code == 204
    assert client.get("/session").json()["username"] == name
    assert other.get("/session").json()["username"] is None
    assert sign_in(other, name).status_code == 401
    assert sign_in(other, name, CHANGE["new_password"]).status_code == 200


def test_a_new_recovery_code_replaces_the_old_one(start):
    client = start()
    name, old = new_account(client)
    url = "/account/recovery-code"
    assert client.post(url, json={"current_password": "not it"}).status_code == 403
    code = client.post(url, json={"current_password": PASSWORD}).json()["recovery_code"]
    assert reset(client, name, old).status_code == 401
    assert reset(client, name, code).status_code == 200


# --- Every request ---


def test_a_refused_password_is_not_sent_back(start):
    response = start().post("/users", json={"username": "someone", "password": "hunter2"})
    assert (response.status_code, "hunter2" in response.text) == (422, False)


def test_an_endless_request_is_cut_off(start):
    sent = 0

    def body():
        nonlocal sent
        for _ in range(100):
            sent += 100_000
            yield b" " * 100_000

    headers = {"content-type": "application/json"}  # and no content-length
    assert start().post("/session", content=body(), headers=headers).status_code == 413


def test_security_headers(start):
    client = start(secure_cookie=True, api_docs=False)
    page, data = client.get("/"), client.get("/session")
    for response in (page, data, client.get("/static/app.js")):
        assert response.headers["x-content-type-options"] == "nosniff"
        assert "max-age" in response.headers["strict-transport-security"]
    assert data.headers["cache-control"] == "no-store"
    assert "frame-ancestors 'none'" in page.headers["content-security-policy"]
    assert client.get("/docs").status_code == client.get("/redoc").status_code == 404


def test_the_address_comes_only_from_the_header_of_the_proxy(start):
    client = start(client_address_header="cf-connecting-ip")
    name = sign_up(client)

    def codes(tries, **headers):
        body = {"username": name, "password": "wrong password"}
        return [client.post("/session", json=body, headers=headers).status_code for _ in tries]

    assert codes(range(11), **{"cf-connecting-ip": "203.0.113.5"})[-1] == 429
    # A name that someone else locked still works from another address.
    assert codes(range(1), **{"cf-connecting-ip": "203.0.113.6"}) == [401]
    assert codes(range(1), **{"cf-connecting-ip": "203.0.113.5", "x-forwarded-for": "8.8.8.8"}) == [
        429
    ]
    # Neighbours in one IPv6 network count as one.
    assert codes(range(10), **{"cf-connecting-ip": "2001:db8::1"})[-1] == 401
    assert codes(range(1), **{"cf-connecting-ip": "2001:db8::2"}) == [429]


def test_questions_are_limited_for_each_address(start):
    client = start(questions_per_hour_per_address=1)
    codes = []
    for _ in range(2):
        sign_up(client)
        codes.append(client.post("/ask", json={"question": "q"}).status_code)
    assert codes == [500, 429]  # 500 is the fake LLM, which has no reply here


# --- Guests ---


def test_guests_are_off_by_default(start):
    assert start().post("/guest").status_code == 403


def test_a_guest_can_look_at_the_demo_and_store_nothing(start):
    client = start(allow_guests=True, allow_sign_up=False)
    assert client.get("/session").json()["can_be_guest"] is True
    assert client.post("/guest").json()["guest"] is True
    assert client.get("/session").json()["guest"] is True
    assert client.get("/datasets").json()["datasets"][0]["id"] == "demo"
    assert client.get("/datasets/demo/tables/orders").status_code == 200
    details = {"host": "h", "database": "d", "user": "u"}
    for method, path, body in [
        ("POST", "/datasets/files", {"files": {"files": ("a.csv", "a\n1\n")}}),
        ("POST", "/datasets/postgres", {"json": details}),
        ("PUT", "/datasets/x/rules", {"json": {"rules": ""}}),
        ("PUT", "/datasets/x/sharing", {"json": {"shared": True}}),
        ("PUT", "/datasets/x/private-columns", {"json": {"private_columns": {}}}),
        ("DELETE", "/datasets/x", {}),
        ("PUT", "/account/password", {"json": CHANGE}),
        ("POST", "/account/recovery-code", {"json": {"current_password": "x"}}),
    ]:
        assert client.request(method, path, **body).status_code == 403, path


def test_guests_have_their_own_limits(start):
    def ask(client):
        # 500 is the fake LLM, which has no reply here. It means that the limit let it through.
        return client.post("/ask", json={"question": "q"}).status_code

    def new_visit(client):
        assert client.post("/guest").status_code == 201

    client = start(allow_guests=True, guest_questions_per_hour=2)
    new_visit(client)
    assert [ask(client) for _ in range(3)] == [500, 500, 429]
    new_visit(client)
    assert ask(client) == 500

    client = start(allow_guests=True, all_guests_questions_per_day=2)
    codes = []
    for _ in range(3):
        new_visit(client)
        codes.append(ask(client))
    assert codes == [500, 500, 429]
    sign_up(client)
    assert ask(client) == 500  # guests cannot use up the questions of an account


def test_all_accounts_share_a_daily_limit(start):
    client = start(allow_guests=True, all_accounts_questions_per_day=2)
    codes = []
    for _ in range(3):
        sign_up(client)
        codes.append(client.post("/ask", json={"question": "q"}).status_code)
    assert codes == [500, 500, 429]  # 500 is the fake LLM, as above
    client.post("/guest")
    assert client.post("/ask", json={"question": "q"}).status_code == 500


def test_old_guests_are_removed_and_nobody_can_sign_in_as_one(start, store):
    client = start(allow_guests=True)
    name = client.post("/guest").json()["username"]
    assert sign_in(client, name).status_code == 422
    client.delete("/session")
    store.execute(
        "UPDATE assistant_data.users SET created_at = now() - interval '2 hours'"
        " WHERE username = %s",
        [name],
    )
    client.post("/guest")
    found = store.execute("SELECT 1 FROM assistant_data.users WHERE username = %s", [name])
    assert found.fetchone() is None


class OneTransaction:
    """Storage whose changes are all undone at the end."""

    def __init__(self, connection):
        self.connection = connection

    @contextmanager
    def transaction(self):
        yield self.connection


def test_the_first_account_takes_over_data_from_before_accounts():
    url = get_settings().import_database_url.get_secret_value()
    with psycopg.connect(url, row_factory=dict_row) as connection:
        connection.execute("LOCK TABLE assistant_data.users IN ACCESS EXCLUSIVE MODE")
        connection.execute("DELETE FROM assistant_data.datasets")
        connection.execute("DELETE FROM assistant_data.users")
        connection.execute(
            "INSERT INTO assistant_data.datasets (id, name, source, tables, examples, notes)"
            " VALUES ('ds_old', 'Old', 'old.csv', '[]', '[]', '[]')"
        )
        accounts = Accounts(OneTransaction(connection), allow_sign_up=False)
        accounts.create_guest()  # a visitor does not count as the first account
        assert accounts.can_sign_up()
        first, _ = accounts.create("first", PASSWORD)
        assert not accounts.can_sign_up()
        accounts.create("second", PASSWORD)
        row = connection.execute("SELECT owner_id FROM assistant_data.datasets").fetchone()
        assert row == {"owner_id": first.id}
        connection.rollback()


def test_limiter_counts_each_key_and_forgets_after_the_window():
    now = [0.0]
    limiter = Limiter(2, 60, "Wait.", clock=lambda: now[0])
    limiter.count("a")
    limiter.count("a")
    limiter.count("b")
    with pytest.raises(TooMany, match="Wait"):
        limiter.count("a")
    now[0] = 61
    limiter.count("a")
