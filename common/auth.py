"""User accounts, password hashing and role-based permissions (CLAUDE.md section 15).

Accounts live in a JSON file (``config.USERS_FILE``), not in a database. Passwords are never
stored: only a salted scrypt hash (stdlib ``hashlib.scrypt``). The file is written atomically
(temp file + ``os.replace``) and restricted to the owner on POSIX systems.

Roles
-----
* ``admin``    - everything, including user management and data reset
* ``lead``     - NOC lead: approve / reject / edit incidents, bulk-approve tickets, run evaluation
* ``operator`` - view everything, generate storms, process the queue; cannot approve
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import tempfile
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Literal, Optional

from pydantic import BaseModel, Field

import config

Role = Literal["admin", "lead", "operator"]
ROLES: tuple[str, ...] = ("admin", "lead", "operator")
ROLE_LABELS: dict[str, str] = {"admin": "Administrator", "lead": "NOC lead", "operator": "Operator"}

PERMISSIONS: dict[str, frozenset[str]] = {
    "view": frozenset(ROLES),
    "generate": frozenset(ROLES),          # storm simulator, process queue
    "approve": frozenset({"admin", "lead"}),  # approve / reject / edit incidents, bulk-approve
    "resolve_tickets": frozenset({"admin", "lead"}),
    "run_eval": frozenset({"admin", "lead"}),
    "view_audit": frozenset({"admin", "lead"}),
    "live_mode": frozenset({"admin", "lead"}),
    "view_system": frozenset({"admin", "lead"}),  # System status page, LLM test, exports
    "reset_data": frozenset({"admin"}),
    "manage_users": frozenset({"admin"}),
}

_SCRYPT_N, _SCRYPT_R, _SCRYPT_P, _DKLEN = 2**14, 8, 1, 32
_USERNAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{2,31}$")
_lock = threading.RLock()


class AuthError(ValueError):
    """A user-facing validation problem (bad username, weak password, ...)."""


class User(BaseModel):
    username: str
    display_name: str
    role: Role
    password_hash: str
    active: bool = True
    must_change_password: bool = False
    created_at: str
    last_login: Optional[str] = None
    failed_attempts: int = 0
    locked_until: Optional[str] = None
    password_changed_at: Optional[str] = None

    def public(self) -> dict:
        """Safe view for sessions and the UI (never includes the hash)."""
        return self.model_dump(exclude={"password_hash"})


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


# ------------------------------------------------------------------ hashing
def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=_SCRYPT_N, r=_SCRYPT_R, p=_SCRYPT_P,
                            dklen=_DKLEN)
    b64 = lambda b: base64.b64encode(b).decode("ascii")  # noqa: E731
    return f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}${b64(salt)}${b64(digest)}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, n, r, p, salt_b64, hash_b64 = stored.split("$")
        if algo != "scrypt":
            return False
        expected = base64.b64decode(hash_b64)
        digest = hashlib.scrypt(password.encode("utf-8"), salt=base64.b64decode(salt_b64), n=int(n), r=int(r),
                                p=int(p), dklen=len(expected))
        return hmac.compare_digest(digest, expected)
    except (ValueError, TypeError):
        return False


_DUMMY_HASH: Optional[str] = None


def _burn_time(password: str) -> None:
    """Spend the same time on unknown users, so response time does not reveal valid usernames."""
    global _DUMMY_HASH
    if _DUMMY_HASH is None:
        _DUMMY_HASH = hash_password("timing-equaliser")
    verify_password(password, _DUMMY_HASH)


# ------------------------------------------------------------------ validation
def normalise_username(username: str) -> str:
    return (username or "").strip().lower()


def validate_username(username: str) -> str:
    u = normalise_username(username)
    if not _USERNAME_RE.match(u):
        raise AuthError("Username must be 3-32 characters: letters, digits, '.', '_' or '-'.")
    return u


def password_problems(password: str, username: str = "") -> list[str]:
    problems = []
    if len(password or "") < config.PASSWORD_MIN_LENGTH:
        problems.append(f"at least {config.PASSWORD_MIN_LENGTH} characters")
    if not re.search(r"[A-Za-z]", password or ""):
        problems.append("a letter")
    if not re.search(r"\d", password or ""):
        problems.append("a digit")
    if username and normalise_username(username) in (password or "").lower():
        problems.append("must not contain the username")
    return problems


def validate_password(password: str, username: str = "") -> None:
    problems = password_problems(password, username)
    if problems:
        raise AuthError("Password needs " + ", ".join(problems) + ".")


def has_permission(role: Optional[str], permission: str) -> bool:
    return bool(role) and role in PERMISSIONS.get(permission, frozenset())


# ------------------------------------------------------------------ store
def _path(path: Optional[Path]) -> Path:
    return Path(path) if path is not None else config.USERS_FILE


def _load(path: Optional[Path] = None) -> dict[str, User]:
    p = _path(path)
    if not p.exists():
        return {}
    raw = json.loads(p.read_text(encoding="utf-8") or "{}")
    return {u["username"]: User.model_validate(u) for u in raw.get("users", [])}


def _save(users: dict[str, User], path: Optional[Path] = None) -> None:
    p = _path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    data = {"version": 1, "users": [u.model_dump() for u in sorted(users.values(), key=lambda x: x.username)]}
    fd, tmp = tempfile.mkstemp(prefix=".users-", dir=str(p.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=1)
        if os.name == "posix":
            os.chmod(tmp, 0o600)
        os.replace(tmp, p)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def has_users(path: Optional[Path] = None) -> bool:
    with _lock:
        return bool(_load(path))


def list_users(path: Optional[Path] = None) -> list[dict]:
    with _lock:
        return [u.public() for u in sorted(_load(path).values(), key=lambda x: x.username)]


def get_user(username: str, path: Optional[Path] = None) -> Optional[dict]:
    with _lock:
        u = _load(path).get(normalise_username(username))
        return u.public() if u else None


def create_user(username: str, password: str, role: str, display_name: Optional[str] = None,
                must_change_password: bool = False, path: Optional[Path] = None) -> dict:
    u = validate_username(username)
    if role not in ROLES:
        raise AuthError(f"Unknown role {role!r}.")
    validate_password(password, u)
    with _lock:
        users = _load(path)
        if u in users:
            raise AuthError(f"User '{u}' already exists.")
        now = _iso(_now())
        users[u] = User(username=u, display_name=(display_name or u).strip()[:60] or u, role=role,  # type: ignore[arg-type]
                        password_hash=hash_password(password), must_change_password=must_change_password,
                        created_at=now, password_changed_at=now)
        _save(users, path)
        return users[u].public()


def authenticate(username: str, password: str, path: Optional[Path] = None) -> tuple[Optional[dict], str]:
    """Check credentials. Returns ``(user, "ok")`` or ``(None, reason)``.

    The reason shown to people is deliberately generic; the specific one is for the audit log.
    Reasons: ``ok``, ``bad_credentials``, ``locked``, ``disabled``.
    """
    u = normalise_username(username)
    with _lock:
        users = _load(path)
        user = users.get(u)
        if user is None:
            _burn_time(password)
            return None, "bad_credentials"
        now = _now()
        if user.locked_until and datetime.fromisoformat(user.locked_until) > now:
            return None, "locked"
        if not user.active:
            _burn_time(password)
            return None, "disabled"
        if not verify_password(password, user.password_hash):
            user.failed_attempts += 1
            if user.failed_attempts >= config.LOGIN_MAX_ATTEMPTS:
                user.locked_until = _iso(now + timedelta(minutes=config.LOGIN_LOCK_MINUTES))
                user.failed_attempts = 0
            _save(users, path)
            return None, "locked" if user.locked_until and datetime.fromisoformat(user.locked_until) > now \
                else "bad_credentials"
        user.failed_attempts = 0
        user.locked_until = None
        user.last_login = _iso(now)
        _save(users, path)
        return user.public(), "ok"


def lock_remaining_minutes(username: str, path: Optional[Path] = None) -> int:
    user = get_user(username, path)
    if not user or not user.get("locked_until"):
        return 0
    delta = datetime.fromisoformat(user["locked_until"]) - _now()
    return max(0, int(delta.total_seconds() // 60) + 1)


def change_password(username: str, old_password: Optional[str], new_password: str,
                    path: Optional[Path] = None) -> None:
    """Change a password. ``old_password=None`` is an admin reset (sets must_change_password)."""
    u = normalise_username(username)
    validate_password(new_password, u)
    with _lock:
        users = _load(path)
        user = users.get(u)
        if user is None:
            raise AuthError("Unknown user.")
        if old_password is not None and not verify_password(old_password, user.password_hash):
            raise AuthError("Current password is incorrect.")
        if verify_password(new_password, user.password_hash):
            raise AuthError("New password must differ from the current one.")
        user.password_hash = hash_password(new_password)
        user.password_changed_at = _iso(_now())
        user.must_change_password = old_password is None
        user.failed_attempts, user.locked_until = 0, None
        _save(users, path)
    if old_password is None:  # admin reset: sign the user out everywhere
        revoke_user_sessions(u)


def _active_admins(users: dict[str, User]) -> list[str]:
    return [u.username for u in users.values() if u.role == "admin" and u.active]


def update_user(username: str, *, role: Optional[str] = None, active: Optional[bool] = None,
                display_name: Optional[str] = None, unlock: bool = False, path: Optional[Path] = None) -> dict:
    u = normalise_username(username)
    with _lock:
        users = _load(path)
        user = users.get(u)
        if user is None:
            raise AuthError("Unknown user.")
        if role is not None:
            if role not in ROLES:
                raise AuthError(f"Unknown role {role!r}.")
            if user.role == "admin" and role != "admin" and _active_admins(users) == [u]:
                raise AuthError("Cannot remove the last active administrator.")
            user.role = role  # type: ignore[assignment]
        if active is not None:
            if not active and user.role == "admin" and _active_admins(users) == [u]:
                raise AuthError("Cannot disable the last active administrator.")
            user.active = active
        if display_name is not None:
            user.display_name = display_name.strip()[:60] or user.username
        if unlock:
            user.failed_attempts, user.locked_until = 0, None
        _save(users, path)
        result = user.public()
    if active is False:
        revoke_user_sessions(u)
    return result


def delete_user(username: str, path: Optional[Path] = None) -> None:
    u = normalise_username(username)
    with _lock:
        users = _load(path)
        if u not in users:
            raise AuthError("Unknown user.")
        if users[u].role == "admin" and _active_admins(users) == [u]:
            raise AuthError("Cannot delete the last active administrator.")
        del users[u]
        _save(users, path)
    revoke_user_sessions(u)


def generate_temp_password() -> str:
    """Readable temporary password that satisfies the policy."""
    alphabet = "abcdefghjkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ"
    return "".join(secrets.choice(alphabet) for _ in range(8)) + "".join(secrets.choice("23456789") for _ in range(3))


# ------------------------------------------------------------------ remembered sessions
# The browser keeps a random token in a cookie; the server stores only its SHA-256 hash with the
# username and timestamps. A refresh or a new tab resolves the cookie back to the user.
def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _load_sessions() -> dict[str, dict]:
    p = config.SESSIONS_FILE
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8") or "{}").get("sessions", {})
    except json.JSONDecodeError:
        return {}


def _save_sessions(sessions: dict[str, dict]) -> None:
    p = config.SESSIONS_FILE
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".sessions-", dir=str(p.parent))
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump({"version": 1, "sessions": sessions}, fh)
    if os.name == "posix":
        os.chmod(tmp, 0o600)
    os.replace(tmp, p)


def _session_valid(rec: dict, now: datetime) -> bool:
    created = datetime.fromisoformat(rec["created"])
    seen = datetime.fromisoformat(rec["last_seen"])
    return (now - created) < timedelta(hours=config.SESSION_MAX_HOURS) and \
        (now - seen) < timedelta(minutes=config.SESSION_IDLE_MINUTES)


def create_session(username: str) -> str:
    token = secrets.token_urlsafe(32)
    now = _iso(_now())
    with _lock:
        sessions = {k: v for k, v in _load_sessions().items() if _session_valid(v, _now())}  # prune
        sessions[_token_hash(token)] = {"username": normalise_username(username), "created": now, "last_seen": now}
        _save_sessions(sessions)
    return token


def resolve_session(token: Optional[str], touch: bool = True) -> Optional[str]:
    """Username for a valid token (refreshing its idle timer), else None. Expired tokens are removed."""
    if not isinstance(token, str) or not token:
        return None
    key, now = _token_hash(token), _now()
    with _lock:
        sessions = _load_sessions()
        rec = sessions.get(key)
        if rec is None:
            return None
        if not _session_valid(rec, now):
            del sessions[key]
            _save_sessions(sessions)
            return None
        if touch and (now - datetime.fromisoformat(rec["last_seen"])) > timedelta(seconds=60):
            rec["last_seen"] = _iso(now)  # throttled write
            _save_sessions(sessions)
        return rec["username"]


def revoke_session(token: Optional[str]) -> None:
    if not token:
        return
    with _lock:
        sessions = _load_sessions()
        if sessions.pop(_token_hash(token), None) is not None:
            _save_sessions(sessions)


def revoke_user_sessions(username: str) -> int:
    u = normalise_username(username)
    with _lock:
        sessions = _load_sessions()
        keep = {k: v for k, v in sessions.items() if v["username"] != u}
        if len(keep) != len(sessions):
            _save_sessions(keep)
        return len(sessions) - len(keep)
