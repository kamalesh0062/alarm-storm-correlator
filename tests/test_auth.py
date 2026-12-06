from __future__ import annotations

import json

import pytest

import config
from common import audit, auth


def _admin():
    return auth.create_user("alice", "Str0ngPass1", "admin", "Alice Admin")


def test_password_hash_roundtrip_and_salting():
    h1, h2 = auth.hash_password("Secr3t-pass"), auth.hash_password("Secr3t-pass")
    assert h1 != h2 and h1.startswith("scrypt$")
    assert auth.verify_password("Secr3t-pass", h1) and not auth.verify_password("wrong", h1)
    assert not auth.verify_password("x", "garbage")


def test_users_file_never_contains_plain_passwords():
    _admin()
    text = config.USERS_FILE.read_text()
    assert "Str0ngPass1" not in text
    assert "password_hash" in text
    assert "password_hash" not in auth.list_users()[0]


def test_authenticate_success_and_generic_failures():
    _admin()
    user, reason = auth.authenticate("ALICE ", "Str0ngPass1")  # normalised username
    assert reason == "ok" and user["role"] == "admin" and user["last_login"]
    assert auth.authenticate("alice", "nope")[1] == "bad_credentials"
    assert auth.authenticate("nobody", "whatever")[1] == "bad_credentials"


def test_lockout_after_repeated_failures(monkeypatch):
    _admin()
    for _ in range(config.LOGIN_MAX_ATTEMPTS - 1):
        assert auth.authenticate("alice", "bad")[1] == "bad_credentials"
    assert auth.authenticate("alice", "bad")[1] == "locked"
    assert auth.authenticate("alice", "Str0ngPass1")[1] == "locked"  # even the right password
    assert auth.lock_remaining_minutes("alice") >= 1
    auth.update_user("alice", unlock=True)
    assert auth.authenticate("alice", "Str0ngPass1")[1] == "ok"


def test_password_policy():
    assert auth.password_problems("short1")
    assert auth.password_problems("noDigitsHere")
    assert auth.password_problems("12345678")
    assert auth.password_problems("bob12345", "bob")
    assert auth.password_problems("Good-pass9") == []
    with pytest.raises(auth.AuthError):
        auth.create_user("bob", "weak", "operator")
    with pytest.raises(auth.AuthError):
        auth.create_user("x", "Str0ngPass1", "operator")  # username too short


def test_roles_and_permissions():
    assert auth.has_permission("lead", "approve") and auth.has_permission("admin", "approve")
    assert not auth.has_permission("operator", "approve")
    assert auth.has_permission("operator", "generate")
    assert not auth.has_permission("lead", "manage_users") and auth.has_permission("admin", "manage_users")
    assert not auth.has_permission(None, "view")


def test_disabled_user_cannot_login_and_last_admin_is_protected():
    _admin()
    auth.create_user("op1", "Operat0r-pw", "operator")
    auth.update_user("op1", active=False)
    assert auth.authenticate("op1", "Operat0r-pw")[1] == "disabled"
    with pytest.raises(auth.AuthError):
        auth.update_user("alice", role="lead")
    with pytest.raises(auth.AuthError):
        auth.update_user("alice", active=False)
    with pytest.raises(auth.AuthError):
        auth.delete_user("alice")
    with pytest.raises(auth.AuthError):
        auth.create_user("alice", "Str0ngPass1", "admin")  # duplicate


def test_change_and_reset_password():
    _admin()
    with pytest.raises(auth.AuthError):
        auth.change_password("alice", "wrong-old", "N3w-password")
    auth.change_password("alice", "Str0ngPass1", "N3w-password")
    assert auth.authenticate("alice", "N3w-password")[1] == "ok"
    temp = auth.generate_temp_password()
    assert auth.password_problems(temp) == []
    auth.change_password("alice", None, temp)  # admin reset
    assert auth.get_user("alice")["must_change_password"] is True


def test_audit_log_appends_and_skips_corrupt_lines():
    audit.log_event("alice", "approve", "abc123", {"root": "SPAN-0-0"})
    with open(config.AUDIT_FILE, "a") as fh:
        fh.write("{not json\n")
    audit.log_event("bob", "login")
    events = audit.read_events()
    assert [e["action"] for e in events] == ["login", "approve"]  # newest first, corrupt skipped
    assert audit.events_for_target("abc123")[0]["details"]["root"] == "SPAN-0-0"
    lines = config.AUDIT_FILE.read_text().splitlines()
    assert json.loads(lines[0])["actor"] == "alice"


def test_remembered_sessions_are_hashed_revocable_and_expire(monkeypatch):
    _admin()
    token = auth.create_session("alice")
    assert auth.resolve_session(token) == "alice"
    assert token not in config.SESSIONS_FILE.read_text()  # only the hash is stored
    assert auth.resolve_session("forged-token-value-123456") is None
    assert auth.resolve_session(None) is None and auth.resolve_session(12345) is None  # type: ignore[arg-type]
    auth.revoke_session(token)
    assert auth.resolve_session(token) is None
    t2 = auth.create_session("alice")
    auth.change_password("alice", None, "Res3t-password")  # admin reset signs the user out everywhere
    assert auth.resolve_session(t2) is None
    t3 = auth.create_session("alice")
    monkeypatch.setattr(config, "SESSION_IDLE_MINUTES", 0)
    assert auth.resolve_session(t3) is None  # idle-expired
