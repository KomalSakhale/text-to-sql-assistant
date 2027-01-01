import os
import secrets

import psycopg
import pytest

# The tests create accounts and data, so they use their own database ("db-test" in
# docker-compose.yml). This has to happen before anything reads the settings.
os.environ["DATABASE_URL"] = os.environ.get(
    "TEST_DATABASE_URL", "postgresql://assistant_ro:assistant_ro_dev@127.0.0.1:5434/shop"
)
os.environ["IMPORT_DATABASE_URL"] = os.environ.get(
    "TEST_IMPORT_DATABASE_URL",
    "postgresql://assistant_import:assistant_import_dev@127.0.0.1:5434/shop",
)
# The fake LLM gives its replies in order, so calls must not overlap. test_speed.py turns it on.
os.environ["WRITE_SQL_AHEAD"] = "false"

from app.config import get_settings
from app.database import Database

PASSWORD = "correct horse battery"


def sign_up(client) -> str:
    """Create a new account and sign in with it. Returns the user name."""
    name = f"user_{secrets.token_hex(5)}"
    response = client.post("/users", json={"username": name, "password": PASSWORD})
    assert response.status_code == 201
    return name


@pytest.fixture(scope="session")
def database_url() -> str:
    return get_settings().database_url.get_secret_value()


@pytest.fixture
def raw_connection(database_url):
    """The app's own role with no validator and no app code in the way."""
    with psycopg.connect(database_url, connect_timeout=5, autocommit=True) as connection:
        yield connection


@pytest.fixture(scope="session")
def database(database_url):
    with Database(database_url) as db:
        yield db
