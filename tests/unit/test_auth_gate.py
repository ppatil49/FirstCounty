"""With Google sign-in on, a visitor who is not signed in sees only the sign-in page,
and a missing sign-in configuration locks the app instead of opening it."""
import pytest
from streamlit.testing.v1 import AppTest

from config import ROOT

AUTH = {"redirect_uri": "http://localhost:8501/oauth2callback", "cookie_secret": "test-only",
        "client_id": "test-client", "client_secret": "test-secret",
        "server_metadata_url": "https://accounts.google.com/.well-known/openid-configuration"}


@pytest.fixture
def app(monkeypatch, tmp_path) -> AppTest:
    monkeypatch.setenv("AUTH_MODE", "google")
    monkeypatch.setenv("LLM_PROVIDER", "replay")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{(tmp_path / 'gate.db').as_posix()}")
    return AppTest.from_file(str(ROOT / "app" / "streamlit_app.py"), default_timeout=30)


def assert_nothing_exposed(at: AppTest) -> None:
    assert not at.radio and not at.selectbox and not at.text_area and not at.dataframe
    assert not at.sidebar.radio


def test_signed_out_visitor_sees_only_the_sign_in_page(app):
    app.secrets["auth"] = AUTH
    at = app.run()
    assert not at.exception
    assert [b.label for b in at.button] == ["Sign in with Google"]
    assert_nothing_exposed(at)


def test_missing_sign_in_config_locks_the_app(app):
    at = app.run()
    assert not at.exception
    assert "not configured" in at.error[0].value
    assert not at.button
    assert_nothing_exposed(at)
