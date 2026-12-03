"""Hosted account authentication. Local Termux mode intentionally remains unauthenticated."""
from __future__ import annotations
import hashlib
import hmac
import secrets
import time
from datetime import datetime, timedelta, timezone
from .database import connect

COOKIE_NAME = "uad_session"
SESSION_HOURS = 12
PBKDF2_ROUNDS = 600_000
RATE_WINDOW_SECONDS = 15 * 60
RATE_LIMIT = 12
_DUMMY_HASH = f"pbkdf2_sha256${PBKDF2_ROUNDS}${'00' * 16}${'00' * 32}"


def _now():
    return datetime.now(timezone.utc)


def _utc(value):
    return value.isoformat(timespec="seconds")


def _digest(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _password_hash(password, salt=None):
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ROUNDS)
    return f"pbkdf2_sha256${PBKDF2_ROUNDS}${salt.hex()}${digest.hex()}"


def _verify(password, encoded):
    try:
        algorithm, rounds, salt, expected = encoded.split("$", 3)
        if algorithm != "pbkdf2_sha256" or int(rounds) != PBKDF2_ROUNDS:
            return False
        actual = _password_hash(password, bytes.fromhex(salt)).split("$")[-1]
        return hmac.compare_digest(actual, expected)
    except (ValueError, TypeError):
        return False


def _limit(address_key):
    now = time.time()
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("DELETE FROM auth_attempts WHERE attempted_at < ?", (now - RATE_WINDOW_SECONDS,))
        count = db.execute("SELECT COUNT(*) FROM auth_attempts WHERE address_key=? AND attempted_at>=?", (address_key, now - RATE_WINDOW_SECONDS)).fetchone()[0]
        if count >= RATE_LIMIT:
            return False
        db.execute("INSERT INTO auth_attempts(address_key, attempted_at) VALUES(?,?)", (address_key, now))
    return True


def _issue(user_id):
    token, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    now = _now()
    expires = now + timedelta(hours=SESSION_HOURS)
    with connect() as db:
        db.execute("DELETE FROM sessions WHERE expires_at <= ?", (_utc(now),))
        db.execute("INSERT INTO sessions(token_hash,user_id,csrf_hash,csrf_token,created_at,expires_at) VALUES(?,?,?,?,?,?)",
                   (_digest(token), user_id, _digest(csrf), csrf, _utc(now), _utc(expires)))
    return token, csrf, expires


def provision_owner(username, password):
    """Create the one hosted owner account. This is an offline operator action."""
    normalized = username.strip().lower()
    if not 3 <= len(normalized) <= 40 or not all(c.isalnum() or c in "._-" for c in normalized):
        raise AuthInputError("Username must be 3–40 letters, numbers, dots, dashes, or underscores.")
    if len(password) < 12 or len(password) > 256:
        raise AuthInputError("Password must be between 12 and 256 characters.")
    now = _utc(_now())
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        count = db.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        if count:
            raise AuthInputError("Owner provisioning is closed because an account already exists. Resolve accounts offline.")
        cursor = db.execute("INSERT INTO users(username,password_hash,created_at) VALUES(?,?,?)", (normalized, _password_hash(password), now))
        return cursor.lastrowid, normalized


def login(username, password, address_key):
    if not _limit(address_key):
        raise AuthRateLimited()
    normalized = username.strip().lower()
    with connect() as db:
        count = db.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        row = db.execute("SELECT id, username, password_hash FROM users WHERE username=?", (normalized,)).fetchone() if count == 1 else None
    encoded = row["password_hash"] if row else _DUMMY_HASH
    valid = _verify(password, encoded)
    if not row or not valid:
        raise AuthInvalid()
    return row["id"], row["username"], _issue(row["id"])


def identify(token):
    if not token:
        return None
    now = _utc(_now())
    with connect() as db:
        row = db.execute("SELECT s.user_id,s.csrf_hash,s.csrf_token,s.expires_at,u.username FROM sessions s JOIN users u ON u.id=s.user_id WHERE s.token_hash=?", (_digest(token),)).fetchone()
        if row is None:
            return None
        if row["expires_at"] <= now:
            db.execute("DELETE FROM sessions WHERE token_hash=?", (_digest(token),))
            return None
        return {"id": row["user_id"], "username": row["username"], "csrf_hash": row["csrf_hash"], "csrf_token": row["csrf_token"], "expires_at": row["expires_at"]}


def csrf_valid(user, supplied):
    return bool(user and supplied and hmac.compare_digest(user["csrf_hash"], _digest(supplied)))


def revoke(token):
    if token:
        with connect() as db:
            db.execute("DELETE FROM sessions WHERE token_hash=?", (_digest(token),))


class AuthInputError(ValueError): pass
class AuthInvalid(ValueError): pass
class AuthRateLimited(ValueError): pass
