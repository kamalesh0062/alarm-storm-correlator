"""Dashboard tests with Streamlit's AppTest (in-process, MCP over memory transport)."""

from __future__ import annotations

import time
from pathlib import Path

from streamlit.testing.v1 import AppTest

import config
from common import audit, auth
from scripts import run_worker
from scripts.generate_data import generate_dataset

APP = str(Path(__file__).resolve().parents[1] / "ui" / "app.py")


def _app() -> AppTest:
    return AppTest.from_file(APP, default_timeout=120)


def _texts(at: AppTest) -> str:
    return " ".join(m.value for m in at.markdown)


def _signed_in(username: str) -> AppTest:
    at = _app()
    at.session_state["auth"] = {"username": username, "login_at": time.time(), "last_seen": time.time()}
    return at


def test_first_run_shows_admin_setup_and_creates_admin():
    at = _app().run()
    assert not at.exception
    assert "Create the administrator" in _texts(at)
    at.text_input[0].input("Priya Raman")
    at.text_input[1].input("priya")
    at.text_input[2].input("Adm1n-pass")
    at.text_input[3].input("Adm1n-pass")
    at.button[0].click().run()
    assert not at.exception
    assert auth.get_user("priya")["role"] == "admin"
    assert at.session_state["auth"]["username"] == "priya"
    assert [e["action"] for e in audit.read_events()][:2] == ["login", "setup_admin"]


def test_login_rejects_bad_password_then_accepts_good_one():
    auth.create_user("alice", "Str0ngPass1", "lead", "Alice Lead")
    at = _app().run()
    assert "Sign in" in _texts(at)
    at.text_input[0].input("alice")
    at.text_input[1].input("wrong-password1")
    at.button[0].click().run()
    assert any("Invalid username or password" in e.value for e in at.error)
    assert "auth" not in at.session_state
    at.text_input[1].input("Str0ngPass1")
    at.button[0].click().run()
    assert not at.exception
    assert at.session_state["auth"]["username"] == "alice"
    assert audit.read_events()[0]["action"] == "login"
    assert any(e["action"] == "login_failed" for e in audit.read_events())


def test_lockout_message_after_repeated_failures():
    auth.create_user("bob", "Str0ngPass1", "operator")
    at = _app().run()
    for _ in range(config.LOGIN_MAX_ATTEMPTS):
        at.text_input[0].input("bob")
        at.text_input[1].input("nope-nope1")
        at.button[0].click().run()
    assert any("locked" in e.value for e in at.error)


def test_signed_in_overview_renders_with_data_and_generate_works():
    auth.create_user("alice", "Str0ngPass1", "admin", "Alice Admin")
    generate_dataset(seed=42, n_scenarios=5)
    run_worker.process_new()
    at = _signed_in("alice").run()
    assert not at.exception
    assert "Network Operations Overview" in _texts(at)
    assert "Alice Admin" in _texts(at)  # account card
    gen = next(b for b in at.sidebar.button if b.label == "Generate new storm")
    at = gen.click().run()
    assert not at.exception
    assert any(e["action"] == "generate_storm" and e["actor"] == "alice" for e in audit.read_events())


def test_session_idle_timeout_logs_out():
    auth.create_user("alice", "Str0ngPass1", "admin")
    at = _app()
    old = time.time() - (config.SESSION_IDLE_MINUTES + 1) * 60
    at.session_state["auth"] = {"username": "alice", "login_at": old, "last_seen": old}
    at.run()
    assert "Sign in" in _texts(at)
    assert any("expired" in i.value for i in at.info)
    assert audit.read_events()[0]["action"] == "session_expired"


def test_disabled_account_is_signed_out_immediately():
    auth.create_user("alice", "Str0ngPass1", "admin")
    auth.create_user("bob", "Str0ngPass1", "operator")
    auth.update_user("bob", active=False)
    at = _signed_in("bob").run()
    assert "Sign in" in _texts(at)


def test_must_change_password_gate():
    auth.create_user("alice", "Str0ngPass1", "admin")
    auth.create_user("carol", "Temp0rary-pw", "lead", must_change_password=True)
    at = _signed_in("carol").run()
    assert "Choose a new password" in _texts(at)
    at.text_input[0].input("Temp0rary-pw")
    at.text_input[1].input("Car0l-own-pw")
    at.text_input[2].input("Car0l-own-pw")
    at.button[0].click().run()
    assert not at.exception
    assert auth.get_user("carol")["must_change_password"] is False
    assert auth.authenticate("carol", "Car0l-own-pw")[1] == "ok"
