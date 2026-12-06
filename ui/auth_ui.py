"""Sign-in, first-run setup, password change and session handling for the dashboard."""

from __future__ import annotations

import base64
import json
import time
from typing import Optional

import streamlit as st

import config
from common import audit, auth
from ui import theme
from ui.theme import esc

SESSION_KEY = "auth"

_HIDE_SIDEBAR = """
<style>
[data-testid="stSidebar"], [data-testid="stSidebarCollapsedControl"], header[data-testid="stHeader"] { display: none !important; }
.block-container { padding-top: max(4vh, 1.5rem) !important; max-width: 1180px !important; }
</style>
"""

_LOGO = """<svg width="40" height="40" viewBox="0 0 48 48" aria-hidden="true"><defs><linearGradient id="hg" x1="0" y1="0" x2="1" y2="1">
<stop offset="0" stop-color="#5b9bff"/><stop offset="1" stop-color="#2a5fc0"/></linearGradient></defs>
<rect x="4" y="4" width="40" height="40" rx="10" fill="url(#hg)"/>
<path d="M12 30 L18 18 L24 27 L29 13 L36 30" fill="none" stroke="#fff" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round"/>
<circle cx="29" cy="13" r="3.2" fill="#fab219"/></svg>"""


def _img(svg: str, alt: str, cls: str = "") -> str:
    """SVG as an <img> data URI: the HTML sanitiser drops inline <svg>, an image keeps it (and its CSS animation)."""
    data = base64.b64encode(svg.encode("utf-8")).decode("ascii")
    return f'<img class="{cls}" src="data:image/svg+xml;base64,{data}" alt="{esc(alt)}"/>'


def _hero() -> str:
    return f"""
<div class="auth-hero">
  <div class="auth-logo">{_img(_LOGO.replace('aria-hidden="true"', 'xmlns="http://www.w3.org/2000/svg"'), "", "logo")}<div><div class="auth-brand">StormLens NOC</div>
    <div class="auth-tag">Alarm storm root-cause correlator</div></div></div>
  <h1 class="auth-h1">Hundreds of alarms.<br/>One incident to decide.</h1>
  <p class="auth-lead">StormLens reads the network topology to find the device behind an alarm storm, estimates
  how many subscribers are affected, and holds every dispatch until a NOC lead approves it.</p>
  <figure class="auth-fig">{_img(theme.storm_svg(), "A fibre span feeding four access nodes and twenty cells: every device raises an alarm, then the alarms collapse into one incident on the span.")}
    <figcaption>A fibre cut on <code>SPAN-2-1</code> silences 4 access nodes and 20 cells. Their alarms collapse
    into one incident on the span.</figcaption></figure>
</div>
"""


AUTH_CSS = f"""
<style>
.auth-hero {{ padding: 6px 8px 0 4px; }}
.auth-logo {{ display:flex; gap:12px; align-items:center; margin-bottom: 30px; }}
.auth-brand {{ font-weight: 650; font-size: 1.08rem; color: {theme.TEXT}; }}
.auth-tag {{ color: {theme.MUTED}; font-size: .82rem; }}
h1.auth-h1 {{ font-size: 2.5rem; line-height: 1.12; margin: 0 0 16px 0; padding: 0; color: {theme.TEXT};
  letter-spacing: -0.025em; font-weight: 650; }}
.auth-lead {{ color: {theme.TEXT_2}; font-size: 1.02rem; line-height: 1.6; max-width: 52ch; margin: 0; }}
.auth-fig {{ margin: 22px 0 0 0; max-width: 540px; }}
.auth-fig img {{ width: 100%; height: auto; display:block; }}
.auth-logo img.logo {{ width: 40px; height: 40px; }}
.auth-fig figcaption {{ color: {theme.MUTED}; font-size: .82rem; line-height: 1.5; margin-top: 2px; max-width: 60ch; }}
.auth-fig code {{ color: {theme.TEXT_2}; background: {theme.SURFACE_2}; padding: 0 5px; border-radius: 4px; font-size: .8rem; }}
.st-key-auth-card {{ background: {theme.SURFACE}; border: 1px solid {theme.BORDER}; border-radius: 14px;
  padding: 30px 30px 20px 30px; box-shadow: 0 24px 60px rgba(3,8,18,.55); }}
.auth-card-title {{ font-size: 1.35rem; font-weight: 650; color: {theme.TEXT}; margin-bottom: 4px; }}
.auth-card-sub {{ color: {theme.TEXT_2}; font-size: .9rem; margin-bottom: 16px; line-height: 1.5; }}
.auth-foot {{ color: {theme.MUTED}; font-size: .78rem; margin-top: 14px; line-height: 1.5; border-top: 1px solid {theme.BORDER};
  padding-top: 12px; }}
.pw-rules {{ color: {theme.MUTED}; font-size: .78rem; margin: -4px 0 8px 0; }}
.user-card {{ display:flex; gap:10px; align-items:center; padding: 8px 10px; border-radius: 10px;
  background: {theme.SURFACE}; border: 1px solid {theme.BORDER}; margin-bottom: 8px; }}
.avatar {{ width: 34px; height: 34px; border-radius: 50%; display:grid; place-items:center; font-weight: 650;
  font-size: .82rem; color: #fff; background: linear-gradient(135deg, #5b9bff, #2a5fc0); flex: none; }}
.user-name {{ color: {theme.TEXT}; font-weight: 600; font-size: .9rem; line-height: 1.15; }}
.user-role {{ color: {theme.MUTED}; font-size: .75rem; }}
@media (max-width: 760px) {{ h1.auth-h1 {{ font-size: 1.9rem; }} .auth-fig {{ display:none; }} }}
</style>
"""


# ---------------------------------------------------------------------------- session
def _cookie_token() -> Optional[str]:
    try:
        value = st.context.cookies.get(config.SESSION_COOKIE)
    except Exception:  # no browser context (e.g. bare mode, tests)
        return None
    return value if isinstance(value, str) and 20 <= len(value) <= 200 else None


def cookie_ops() -> None:
    """Write or clear the sign-in cookie in the browser (queued by sign_in / sign_out).

    Runs a zero-height script in a same-origin component frame. The cookie holds only a random
    token; the server keeps its hash (common/auth.py). SameSite=Strict, Secure on HTTPS."""
    token = st.session_state.pop("_set_cookie", None)
    clear = st.session_state.pop("_clear_cookie", False)
    if not token and not clear:
        return
    name = json.dumps(config.SESSION_COOKIE)
    value = json.dumps(token or "")
    max_age = 0 if clear and not token else config.SESSION_MAX_HOURS * 3600
    # st.iframe runs this (our own, generated) script in a same-origin frame. The only dynamic value
    # is the URL-safe random token, JSON-escaped, so no untrusted input reaches the page.
    _run_script(f"""<script>
(function() {{
  var doc, proto;
  try {{ doc = window.parent.document; proto = window.parent.location.protocol; }}
  catch (e) {{ doc = document; proto = location.protocol; }}
  var c = {name} + "=" + encodeURIComponent({value}) + "; path=/; max-age={max_age}; SameSite=Strict";
  if (proto === "https:") c += "; Secure";
  doc.cookie = c;
}})();
</script>""")


def _run_script(html: str) -> None:
    """Run a tiny same-origin script. ``st.iframe`` on current Streamlit; older versions fall back to
    ``components.v1.html`` (deprecated there, but the only option)."""
    if hasattr(st, "iframe"):
        st.iframe(html, height=1)
    else:  # pragma: no cover - older Streamlit
        import streamlit.components.v1 as components

        components.html(html, height=1)


def current_user() -> Optional[dict]:
    """Signed-in user, re-read from the users file every run so that disabling an account or
    changing a role takes effect immediately. Restores a remembered sign-in after a browser
    refresh or in a new tab, and enforces the idle timeout."""
    now = time.time()
    sess = st.session_state.get(SESSION_KEY)
    if not sess:
        token = _cookie_token()
        username = auth.resolve_session(token) if token else None
        if not username:
            if token:
                st.session_state["_clear_cookie"] = True  # stale or revoked token
            return None
        sess = {"username": username, "login_at": now, "last_seen": now, "token": token}
        st.session_state[SESSION_KEY] = sess
    if now - sess.get("last_seen", now) > config.SESSION_IDLE_MINUTES * 60 or (
            sess.get("token") and auth.resolve_session(sess["token"]) is None):
        audit.log_event(sess.get("username"), "session_expired")
        auth.revoke_session(sess.get("token"))
        st.session_state.pop(SESSION_KEY, None)
        st.session_state["_clear_cookie"] = True
        st.session_state["_auth_notice"] = (f"Your session expired after {config.SESSION_IDLE_MINUTES} minutes of "
                                            "inactivity. Please sign in again.")
        return None
    user = auth.get_user(sess["username"])
    if user is None or not user["active"]:
        auth.revoke_session(sess.get("token"))
        st.session_state.pop(SESSION_KEY, None)
        st.session_state["_clear_cookie"] = True
        st.session_state["_auth_notice"] = "Your account is no longer active."
        return None
    sess["last_seen"] = now
    return user


def sign_in(user: dict) -> None:
    token = auth.create_session(user["username"])
    st.session_state[SESSION_KEY] = {"username": user["username"], "login_at": time.time(),
                                     "last_seen": time.time(), "token": token}
    st.session_state["_set_cookie"] = token


def sign_out(reason: str = "logout") -> None:
    sess = st.session_state.pop(SESSION_KEY, None)
    if sess:
        auth.revoke_session(sess.get("token"))
        audit.log_event(sess["username"], reason)
    for k in list(st.session_state.keys()):
        if not k.startswith("_"):
            del st.session_state[k]
    st.session_state["_clear_cookie"] = True


def can(user: Optional[dict], permission: str) -> bool:
    return bool(user) and auth.has_permission(user["role"], permission)


def actor(user: dict) -> str:
    """How a person is recorded on tickets: display name + username (unique)."""
    return f"{user['display_name']} ({user['username']})" if user["display_name"] != user["username"] \
        else user["username"]


def initials(user: dict) -> str:
    parts = [p for p in user["display_name"].replace(".", " ").split() if p]
    return ("".join(p[0] for p in parts[:2]) or user["username"][:2]).upper()


# ---------------------------------------------------------------------------- pages
def _frame() -> tuple:
    st.markdown(_HIDE_SIDEBAR + AUTH_CSS, unsafe_allow_html=True)
    left, right = st.columns([1.2, 1], gap="large", vertical_alignment="center")
    with left:
        st.markdown(_hero(), unsafe_allow_html=True)
    return left, right


def login_page() -> None:
    _, right = _frame()
    with right, st.container(key="auth-card"):
        st.markdown('<div class="auth-card-title">Sign in to StormLens</div>'
                    '<div class="auth-card-sub">Use the account your NOC administrator gave you.</div>',
                    unsafe_allow_html=True)
        notice = st.session_state.pop("_auth_notice", None)
        if notice:
            st.info(notice, icon=":material/info:")
        with st.form("login", border=False):
            username = st.text_input("Username", autocomplete="username", placeholder="e.g. alice")
            password = st.text_input("Password", type="password", autocomplete="current-password",
                                     placeholder="Your password")
            submitted = st.form_submit_button("Sign in", type="primary", width="stretch",
                                              icon=":material/login:")
        if submitted:
            if not username or not password:
                st.error("Enter both your username and your password.")
                return
            user, reason = auth.authenticate(username, password)
            if user is None:
                audit.log_event(auth.normalise_username(username), "login_failed", outcome=reason)
                if reason == "locked":
                    mins = auth.lock_remaining_minutes(username)
                    st.error(f"Too many failed attempts. This account is locked for about {mins} minute(s).")
                else:
                    st.error("Invalid username or password.")
                return
            sign_in(user)
            audit.log_event(user["username"], "login", details={"role": user["role"]})
            st.rerun()
        st.markdown('<div class="auth-foot">Forgot your password? Ask an administrator to reset it.<br/>'
                    f'After {config.LOGIN_MAX_ATTEMPTS} wrong passwords the account is locked for '
                    f'{config.LOGIN_LOCK_MINUTES} minutes.</div>', unsafe_allow_html=True)


def _password_rules() -> None:
    st.markdown(f'<div class="pw-rules">At least {config.PASSWORD_MIN_LENGTH} characters, with a letter and a digit; '
                'must not contain the username.</div>', unsafe_allow_html=True)


def setup_page() -> None:
    """First run: there are no accounts yet, so the first visitor creates the administrator."""
    _, right = _frame()
    with right, st.container(key="auth-card"):
        st.markdown('<div class="auth-card-title">Create the administrator</div>'
                    '<div class="auth-card-sub">No accounts exist yet. The first account runs StormLens: it adds '
                    'NOC leads and operators, and can reset the demo data.</div>', unsafe_allow_html=True)
        with st.form("setup", border=False):
            name = st.text_input("Full name", placeholder="e.g. Priya Raman")
            username = st.text_input("Username", placeholder="e.g. priya")
            pw1 = st.text_input("Password", type="password", autocomplete="new-password")
            _password_rules()
            pw2 = st.text_input("Repeat password", type="password", autocomplete="new-password")
            ok = st.form_submit_button("Create administrator & sign in", type="primary", width="stretch")
        if ok:
            if pw1 != pw2:
                st.error("Passwords do not match.")
                return
            if auth.has_users():  # someone else finished setup meanwhile
                st.warning("An administrator already exists. Please sign in.")
                st.rerun()
            try:
                user = auth.create_user(username, pw1, "admin", name or username)
            except auth.AuthError as exc:
                st.error(str(exc))
                return
            audit.log_event(user["username"], "setup_admin")
            sign_in(user)
            audit.log_event(user["username"], "login", details={"role": "admin"})
            st.rerun()


def force_password_change(user: dict) -> None:
    _, right = _frame()
    with right, st.container(key="auth-card"):
        st.markdown(f'<div class="auth-card-title">Choose a new password</div><div class="auth-card-sub">'
                    f'Welcome, {esc(user["display_name"])}. Your password was set by an administrator; '
                    'pick your own before continuing.</div>', unsafe_allow_html=True)
        with st.form("force_pw", border=False):
            current = st.text_input("Temporary password", type="password")
            pw1 = st.text_input("New password", type="password", autocomplete="new-password")
            _password_rules()
            pw2 = st.text_input("Repeat new password", type="password", autocomplete="new-password")
            ok = st.form_submit_button("Save and continue", type="primary", width="stretch")
        if ok:
            if pw1 != pw2:
                st.error("Passwords do not match.")
                return
            try:
                auth.change_password(user["username"], current, pw1)
            except auth.AuthError as exc:
                st.error(str(exc))
                return
            audit.log_event(user["username"], "password_change")
            st.rerun()
        if st.button("Sign out", type="tertiary"):
            sign_out()
            st.rerun()


def account_panel(user: dict) -> None:
    """Sidebar: who is signed in, change password, sign out."""
    st.markdown(
        f'<div class="user-card"><div class="avatar">{esc(initials(user))}</div><div>'
        f'<div class="user-name">{esc(user["display_name"])}</div>'
        f'<div class="user-role">{esc(auth.ROLE_LABELS[user["role"]])} · @{esc(user["username"])}</div></div></div>',
        unsafe_allow_html=True)
    c1, c2 = st.columns(2)
    with c1.popover("Account", width="stretch", icon=":material/person:"):
        with st.form("change_pw", border=False):
            st.markdown("**Change password**")
            cur = st.text_input("Current password", type="password")
            pw1 = st.text_input("New password", type="password")
            pw2 = st.text_input("Repeat new password", type="password")
            if st.form_submit_button("Update password", type="primary", width="stretch"):
                if pw1 != pw2:
                    st.error("Passwords do not match.")
                else:
                    try:
                        auth.change_password(user["username"], cur, pw1)
                        audit.log_event(user["username"], "password_change")
                        st.success("Password updated.")
                    except auth.AuthError as exc:
                        st.error(str(exc))
    if c2.button("Sign out", width="stretch", icon=":material/logout:"):
        sign_out()
        st.rerun()
