"""Accounts and sign-ins."""

import base64
import hashlib
import hmac
import secrets
from dataclasses import dataclass
from threading import BoundedSemaphore
from typing import Any

from app.limits import TooMany
from app.storage import Storage

SESSION_DAYS = 7
GUEST_SESSION_DAYS = 1
# scrypt needs this much work for every guess, so a stolen hash is slow to crack.
SCRYPT = {"n": 2**14, "r": 8, "p": 5, "maxmem": 64 * 1024 * 1024}


@dataclass(frozen=True)
class User:
    id: str
    username: str
    guest: bool = False
    has_recovery_code: bool = False


# Each hash needs 16 MB, so many sign-ins at once could otherwise use up the server's memory.
hashing = BoundedSemaphore(2)


def _scrypt(password: str, salt: bytes) -> bytes:
    if not hashing.acquire(timeout=10):
        raise TooMany("Many people are signing in right now. Please try again in a moment.")
    try:
        return hashlib.scrypt(password.encode(), salt=salt, **SCRYPT)
    finally:
        hashing.release()


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = _scrypt(password, salt)
    return f"{base64.b64encode(salt).decode()}:{base64.b64encode(digest).decode()}"


def password_matches(password: str, stored: str) -> bool:
    salt, digest = (base64.b64decode(part) for part in stored.split(":"))
    return hmac.compare_digest(_scrypt(password, salt), digest)


# Checked when the name is unknown, so that the time taken does not reveal which names exist.
# Random bytes stand in for the salt and the digest, so starting the app needs no slow hash.
NOBODY = ":".join(base64.b64encode(secrets.token_bytes(size)).decode() for size in (16, 64))


ANY_ACCOUNT = "SELECT 1 FROM assistant_data.users WHERE NOT guest LIMIT 1"


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


# Without I, L, O and U, which are easy to misread.
CODE_LETTERS = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"


def new_code() -> str:
    """A recovery code with 100 random bits, such as 7K3QF-X2M9A-0RTWC-H5BD8."""
    letters = "".join(secrets.choice(CODE_LETTERS) for _ in range(20))
    return "-".join(letters[i : i + 5] for i in range(0, 20, 5))


def _code_hash(code: str) -> str:
    """Codes are random, unlike passwords, so a fast hash is enough."""
    typed = code.upper().translate(str.maketrans("OIL", "011"))
    return _token_hash("".join(letter for letter in typed if letter in CODE_LETTERS))


class Accounts:
    def __init__(self, storage: Storage, *, allow_sign_up: bool = True) -> None:
        self._storage = storage
        self._allow_sign_up = allow_sign_up

    def can_sign_up(self) -> bool:
        """The first account can always be created. After that, the setting decides."""
        if self._allow_sign_up:
            return True
        with self._storage.transaction() as connection:
            return connection.execute(ANY_ACCOUNT).fetchone() is None

    def create(self, username: str, password: str) -> tuple[User, str] | None:
        """Return the new user and the recovery code, or None if the name is taken."""
        user = User(f"u_{secrets.token_hex(6)}", username, has_recovery_code=True)
        code = new_code()
        password_hash = hash_password(password)
        with self._storage.transaction() as connection:
            # One at a time, so that only one account can be the first.
            connection.execute("LOCK TABLE assistant_data.users IN SHARE ROW EXCLUSIVE MODE")
            first = connection.execute(ANY_ACCOUNT).fetchone() is None
            created = connection.execute(
                "INSERT INTO assistant_data.users (id, username, password_hash, recovery_hash)"
                " VALUES (%s, %s, %s, %s) ON CONFLICT (username) DO NOTHING",
                [user.id, username, password_hash, _code_hash(code)],
            )
            if created.rowcount == 0:
                return None
            if first:
                connection.execute(
                    "UPDATE assistant_data.datasets SET owner_id = %s WHERE owner_id IS NULL",
                    [user.id],
                )
        return user, code

    def create_guest(self) -> User:
        number = secrets.token_hex(6)
        # A user name cannot hold a space, so nobody can take this name or sign in with it.
        user = User(f"u_{number}", f"guest {number}", guest=True)
        with self._storage.transaction() as connection:
            # Visits that have ended. The hour spares a visitor who is just arriving.
            connection.execute(
                "DELETE FROM assistant_data.users u WHERE guest"
                " AND created_at < now() - interval '1 hour' AND NOT EXISTS (SELECT 1"
                " FROM assistant_data.sessions s WHERE s.user_id = u.id AND s.expires_at > now())"
            )
            connection.execute(
                "INSERT INTO assistant_data.users (id, username, password_hash, guest)"
                " VALUES (%s, %s, '', true)",
                [user.id, user.username],
            )
        return user

    def check_password(self, username: str, password: str) -> User | None:
        with self._storage.transaction() as connection:
            row = connection.execute(
                "SELECT id, username, password_hash, recovery_hash FROM assistant_data.users"
                " WHERE username = %s AND NOT guest",
                [username],
            ).fetchone()
        matches = password_matches(password, row["password_hash"] if row else NOBODY)
        if row is None or not matches:
            return None
        return User(row["id"], row["username"], has_recovery_code=row["recovery_hash"] is not None)

    def reset_password(self, username: str, code: str, password: str) -> tuple[User, str] | None:
        """Replace a forgotten password. The code works once, so a new one is returned."""
        # Before the check, so that the time taken does not reveal which names exist.
        password_hash = hash_password(password)
        next_code = new_code()
        with self._storage.transaction() as connection:
            row = connection.execute(
                "UPDATE assistant_data.users SET password_hash = %s, recovery_hash = %s"
                " WHERE username = %s AND recovery_hash = %s AND NOT guest RETURNING id",
                [password_hash, _code_hash(next_code), username, _code_hash(code)],
            ).fetchone()
            if row is None:
                return None
            self._end_sessions(connection, row["id"])
        return User(row["id"], username, has_recovery_code=True), next_code

    def change_password(self, user: User, password: str, keep_token: str) -> None:
        """Also signs out every other browser, in case someone else knew the old password."""
        password_hash = hash_password(password)
        with self._storage.transaction() as connection:
            connection.execute(
                "UPDATE assistant_data.users SET password_hash = %s WHERE id = %s",
                [password_hash, user.id],
            )
            self._end_sessions(connection, user.id, keep_token)

    def replace_recovery_code(self, username: str) -> str | None:
        """The old code stops working. Returns None if there is no such account."""
        code = new_code()
        with self._storage.transaction() as connection:
            done = connection.execute(
                "UPDATE assistant_data.users SET recovery_hash = %s"
                " WHERE username = %s AND NOT guest",
                [_code_hash(code), username],
            )
        return code if done.rowcount == 1 else None

    @staticmethod
    def _end_sessions(connection: Any, user_id: str, keep_token: str = "") -> None:
        connection.execute(
            "DELETE FROM assistant_data.sessions WHERE user_id = %s AND token_hash <> %s",
            [user_id, _token_hash(keep_token)],
        )

    def start_session(self, user: User) -> str:
        token = secrets.token_urlsafe(32)
        with self._storage.transaction() as connection:
            connection.execute("DELETE FROM assistant_data.sessions WHERE expires_at < now()")
            connection.execute(
                "INSERT INTO assistant_data.sessions (token_hash, user_id, expires_at)"
                " VALUES (%s, %s, now() + make_interval(days => %s))",
                [_token_hash(token), user.id, GUEST_SESSION_DAYS if user.guest else SESSION_DAYS],
            )
        return token

    def find_session(self, token: str) -> User | None:
        with self._storage.transaction() as connection:
            row = connection.execute(
                "SELECT u.id, u.username, u.guest, u.recovery_hash IS NOT NULL AS has_recovery_code"
                " FROM assistant_data.sessions s"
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
