import psycopg
import pytest

from app.config import get_settings
from app.database import Database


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
