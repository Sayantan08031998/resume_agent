"""Dashboard login: user accounts, password hashing and sessions.

Accounts live in users.json next to config.yaml (never commit it). Passwords
are stored only as PBKDF2-SHA256 hashes. Manage accounts from the command line:

    python agent.py user add priya@company.com
    python agent.py user list
    python agent.py user remove priya@company.com

Sessions are random tokens kept in server memory, so restarting the server
signs everyone out.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import threading
import time
from pathlib import Path
from typing import Optional

BASE_DIR = Path(__file__).resolve().parent.parent
USERS_PATH = BASE_DIR / "users.json"

PBKDF2_ROUNDS = 310_000
MIN_PASSWORD_LEN = 10
SESSION_HOURS = 12
MAX_FAILURES = 5            # failed logins from one address before a lockout
LOCKOUT_SECONDS = 300
COOKIE_NAME = "ra_session"

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


# ------------------------------------------------------------------ passwords
def hash_password(password: str, salt: Optional[bytes] = None) -> str:
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, PBKDF2_ROUNDS)
    return f"pbkdf2_sha256${PBKDF2_ROUNDS}${salt.hex()}${digest.hex()}"


def check_password(password: str, stored: str) -> bool:
    try:
        algo, rounds, salt_hex, digest_hex = stored.split("$")
        if algo != "pbkdf2_sha256":
            return False
        digest = hashlib.pbkdf2_hmac("sha256", password.encode(),
                                     bytes.fromhex(salt_hex), int(rounds))
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(digest.hex(), digest_hex)


def password_problem(password: str) -> Optional[str]:
    if len(password) < MIN_PASSWORD_LEN:
        return f"the password must be at least {MIN_PASSWORD_LEN} characters"
    if password.isdigit() or password.isalpha():
        return "the password must mix letters with numbers or symbols"
    return None


# ---------------------------------------------------------------------- users
class Users:
    """users.json: {email: {"name", "password", "created"}}."""

    def __init__(self, path: Path = USERS_PATH) -> None:
        self.path = Path(path)

    def _load(self) -> dict:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}

    def _save(self, data: dict) -> None:
        self.path.write_text(json.dumps(data, indent=1), encoding="utf-8")
        try:
            self.path.chmod(0o600)
        except OSError:
            pass

    def list(self) -> list[dict]:
        return [{"email": e, "name": u.get("name", ""), "created": u.get("created", "")}
                for e, u in sorted(self._load().items())]

    def exists(self) -> bool:
        return bool(self._load())

    def add(self, email: str, password: str, name: str = "") -> None:
        email = email.strip().lower()
        if not _EMAIL_RE.match(email):
            raise ValueError(f"'{email}' is not an email address")
        problem = password_problem(password)
        if problem:
            raise ValueError(problem)
        data = self._load()
        data[email] = {"name": name.strip(), "password": hash_password(password),
                       "created": data.get(email, {}).get("created")
                       or time.strftime("%Y-%m-%d %H:%M:%S")}
        self._save(data)

    def remove(self, email: str) -> bool:
        data = self._load()
        if data.pop(email.strip().lower(), None) is None:
            return False
        self._save(data)
        return True

    def verify(self, email: str, password: str) -> Optional[dict]:
        user = self._load().get((email or "").strip().lower())
        if not user:
            check_password(password or "", hash_password("timing-equaliser"))
            return None
        if not check_password(password or "", user.get("password", "")):
            return None
        return {"email": email.strip().lower(), "name": user.get("name", "")}


# ------------------------------------------------------------------- sessions
class Sessions:
    """In-memory login sessions plus a per-address failed-login counter."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._sessions: dict[str, dict] = {}
        self._failures: dict[str, list[float]] = {}

    def create(self, user: dict) -> str:
        token = secrets.token_urlsafe(32)
        with self._lock:
            self._sessions[token] = {**user, "expires": time.time() + SESSION_HOURS * 3600}
        return token

    def get(self, token: Optional[str]) -> Optional[dict]:
        if not token:
            return None
        with self._lock:
            s = self._sessions.get(token)
            if s and s["expires"] < time.time():
                del self._sessions[token]
                s = None
        return s

    def drop(self, token: Optional[str]) -> None:
        with self._lock:
            self._sessions.pop(token or "", None)

    def drop_user(self, email: str) -> None:
        with self._lock:
            for t in [t for t, s in self._sessions.items() if s["email"] == email]:
                del self._sessions[t]

    def locked_out(self, addr: str) -> int:
        """Seconds left in this address's lockout, or 0."""
        with self._lock:
            recent = [t for t in self._failures.get(addr, []) if t > time.time() - LOCKOUT_SECONDS]
            self._failures[addr] = recent
            if len(recent) >= MAX_FAILURES:
                return int(recent[0] + LOCKOUT_SECONDS - time.time()) + 1
        return 0

    def failed(self, addr: str) -> None:
        with self._lock:
            self._failures.setdefault(addr, []).append(time.time())

    def succeeded(self, addr: str) -> None:
        with self._lock:
            self._failures.pop(addr, None)
