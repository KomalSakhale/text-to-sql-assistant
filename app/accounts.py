"""Accounts and sign-ins."""

import base64
import hashlib
import hmac
import secrets
from dataclasses import dataclass

from app.storage import Storage

SESSION_DAYS = 7
# scrypt needs this much work for every guess, so a stolen hash is slow to crack.
SCRYPT = {"n": 2**14, "r": 8, "p": 5, "maxmem": 64 * 1024 * 1024}


@dataclass(frozen=True)
class User:
    id: str
    username: str


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, **SCRYPT)
    return f"{base64.b64encode(salt).decode()}:{base64.b64encode(digest).decode()}"


def password_matches(password: str, stored: str) -> bool:
    salt, digest = (base64.b64decode(part) for part in stored.split(":"))
    return hmac.compare_digest(hashlib.scrypt(password.encode(), salt=salt, **SCRYPT), digest)


# Checked when the name is unknown, so that the time taken does not reveal which names exist.
NOBODY = hash_password(secrets.token_hex(16))


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class Accounts:
    def __init__(self, storage: Storage, *, allow_sign_up: bool = True) -> None:
        self._storage = storage
        self._allow_sign_up = allow_sign_up

    def can_sign_up(self) -> bool:
        """The first account can always be created. After that, the setting decides."""
        if self._allow_sign_up:
            return True
        with self._storage.transaction() as connection:
            return (
                connection.execute("SELECT 1 FROM assistant_data.users LIMIT 1").fetchone() is None
            )

    def create(self, username: str, password: str) -> User | None:
        """Return the new user, or None if the name is taken."""
        user = User(f"u_{secrets.token_hex(6)}", username)
        password_hash = hash_password(password)
        with self._storage.transaction() as connection:
            # One at a time, so that only one account can be the first.
            connection.execute("LOCK TABLE assistant_data.users IN SHARE ROW EXCLUSIVE MODE")
            first = not connection.execute("SELECT 1 FROM assistant_data.users LIMIT 1").fetchone()
            created = connection.execute(
                "INSERT INTO assistant_data.users (id, username, password_hash)"
                " VALUES (%s, %s, %s) ON CONFLICT (username) DO NOTHING",
                [user.id, username, password_hash],
            )
            if created.rowcount == 0:
                return None
            if first:
                connection.execute(
                    "UPDATE assistant_data.datasets SET owner_id = %s WHERE owner_id IS NULL",
                    [user.id],
                )
        return user

    def check_password(self, username: str, password: str) -> User | None:
        with self._storage.transaction() as connection:
            row = connection.execute(
                "SELECT id, username, password_hash FROM assistant_data.users WHERE username = %s",
                [username],
            ).fetchone()
        matches = password_matches(password, row["password_hash"] if row else NOBODY)
        return User(row["id"], row["username"]) if row and matches else None

    def start_session(self, user: User) -> str:
        token = secrets.token_urlsafe(32)
        with self._storage.transaction() as connection:
            connection.execute("DELETE FROM assistant_data.sessions WHERE expires_at < now()")
            connection.execute(
                "INSERT INTO assistant_data.sessions (token_hash, user_id, expires_at)"
                " VALUES (%s, %s, now() + make_interval(days => %s))",
                [_token_hash(token), user.id, SESSION_DAYS],
            )
        return token

    def find_session(self, token: str) -> User | None:
        with self._storage.transaction() as connection:
            row = connection.execute(
                "SELECT u.id, u.username FROM assistant_data.sessions s"
                " JOIN assistant_data.users u ON u.id = s.user_id"
                " WHERE s.token_hash = %s AND s.expires_at > now()",
                [_token_hash(token)],
            ).fetchone()
        return User(**row) if row else None

    def end_session(self, token: str) -> None:
        with self._storage.transaction() as connection:
            connection.execute(
                "DELETE FROM assistant_data.sessions WHERE token_hash = %s", [_token_hash(token)]
            )
