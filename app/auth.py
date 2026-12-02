"""Sign-in for the Streamlit UI.

google: Streamlit's built-in OpenID Connect login (st.login) with the [auth] section of
        .streamlit/secrets.toml (or Streamlit Cloud Secrets). Only invited emails get in.
demo:   the original role switcher with sample users, for local runs and automated tests.
        Never use demo mode on a shared URL: anyone could act as anyone.
"""
from __future__ import annotations

import time

import streamlit as st

from config import Settings
from workflow.service import COMPLIANCE, MARKETING
from workflow.users import ADMIN, Account, AccessDenied, UserDirectory

DEMO_USERS = {
    "Maria (Marketing)": ("maria@demo.test", "Maria", [MARKETING]),
    "Chris (Compliance)": ("chris@demo.test", "Chris", [COMPLIANCE]),
    "Ada (Admin)": ("ada@demo.test", "Ada", [ADMIN]),
}
ROLE_LABELS = {MARKETING: "Marketing (submitter)", COMPLIANCE: "Compliance reviewer", ADMIN: "Admin"}


def _auth_configured() -> bool:
    try:
        return "auth" in st.secrets
    except Exception:  # no secrets file at all
        return False


def auth_mode(settings: Settings) -> str:
    if settings.auth_mode in {"google", "demo"}:
        return settings.auth_mode
    return "google" if _auth_configured() else "demo"  # auto: real sign-in once [auth] is configured


def _login_page() -> None:
    st.title("Marketing Compliance Pre-Review")
    st.caption("AI does the first pass. Compliance makes every final decision.")
    with st.container(border=True):
        st.markdown("#### Sign in")
        st.write("Use your Google account. Only people invited by an admin can get in.")
        st.button("Sign in with Google", type="primary", on_click=st.login)


def _denied(message: str) -> None:
    st.title("Marketing Compliance Pre-Review")
    st.error(message)
    st.button("Sign out", on_click=st.logout)
    st.stop()


def _sign_out() -> None:
    for key in list(st.session_state):
        del st.session_state[key]
    st.logout()


def _google_account(users: UserDirectory, settings: Settings) -> Account:
    if not _auth_configured():  # fail closed: never fall back to the open role switcher
        st.title("Marketing Compliance Pre-Review")
        st.error("Google sign-in is switched on (AUTH_MODE=google) but not configured. "
                 "Add the [auth] section to the app's secrets; see docs/run_instructions.md.")
        st.stop()
    if not st.user.get("is_logged_in", False):
        _login_page()
        st.stop()

    # Idle timeout: sign out after N minutes without any interaction in this browser session.
    now = time.time()
    last = st.session_state.get("last_activity")
    if last and now - last > settings.session_idle_minutes * 60:
        _sign_out()
        st.stop()
    st.session_state["last_activity"] = now

    email = (st.user.get("email") or "").lower()
    if st.session_state.get("signed_in_as") != email:  # once per browser session: check + audit the login
        try:
            users.sign_in(email, st.user.get("name"), bool(st.user.get("email_verified")))
        except AccessDenied as exc:
            _denied(str(exc))
        st.session_state["signed_in_as"] = email
    acct = users.get(email)  # re-read every run so role changes and deactivation apply immediately
    if acct is None or not acct.active:
        st.session_state.pop("signed_in_as", None)
        _denied(f"Access for {email} was removed. Ask an admin.")
    return acct


def _demo_account(users: UserDirectory) -> Account:
    label = st.radio("Signed in as (mock login)", list(DEMO_USERS))
    email, name, roles = DEMO_USERS[label]
    st.warning("Demo mode: no real sign-in. Set up Google sign-in before sharing this app.", icon="⚠️")
    users.ensure(email, name, roles)
    return users.get(email)


def current_account(users: UserDirectory, settings: Settings) -> tuple[Account, str]:
    """Signs the user in (or stops the page) and returns the account and the role they act as."""
    if auth_mode(settings) == "google":
        acct = _google_account(users, settings)  # login / denied pages render in the main area
        with st.sidebar:
            st.markdown(f"Signed in as **{acct.name or acct.email}**  \n`{acct.email}`")
            st.button("Sign out", on_click=_sign_out)
    else:
        with st.sidebar:
            acct = _demo_account(users)
    with st.sidebar:
        if len(acct.roles) > 1:
            role = st.radio("Acting as", acct.roles, format_func=ROLE_LABELS.get)
        else:
            role = acct.roles[0]
            st.caption(f"Role: **{ROLE_LABELS[role]}**")
    return acct, role
