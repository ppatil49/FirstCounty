"""Who gets in after Google sign-in, and what admins can change."""
import pytest

from workflow.models import make_session_factory
from workflow.service import COMPLIANCE, MARKETING, PermissionDenied, ValidationFailed
from workflow.users import ADMIN, AccessDenied, UserDirectory

BOSS = "boss@fcb.test"


@pytest.fixture
def users(session_factory) -> UserDirectory:
    return UserDirectory(session_factory, bootstrap_admins=[" Boss@FCB.test "])


@pytest.fixture
def admin(users) -> str:
    users.sign_in(BOSS, "Boss", email_verified=True)
    return BOSS


def actions(session_factory):
    from sqlalchemy import select
    from workflow.models import AuditEvent
    with session_factory() as s:
        return [(e.actor, e.action) for e in s.scalars(select(AuditEvent).order_by(AuditEvent.id))]


def test_first_sign_in_of_bootstrap_admin_creates_admin(users, session_factory):
    acct = users.sign_in("BOSS@fcb.test", "Boss", email_verified=True)
    assert acct.roles == (ADMIN,) and acct.email == BOSS
    assert actions(session_factory) == [(BOSS, "user_bootstrapped"), (BOSS, "login")]


def test_uninvited_email_is_denied_and_audited(users, session_factory):
    with pytest.raises(AccessDenied, match="not invited"):
        users.sign_in("stranger@gmail.com", "S", email_verified=True)
    assert actions(session_factory) == [("stranger@gmail.com", "login_denied")]


def test_unverified_email_is_denied(users):
    with pytest.raises(AccessDenied, match="not verified"):
        users.sign_in(BOSS, "Boss", email_verified=False)


def test_invited_user_signs_in_with_their_roles(users, admin):
    users.invite(admin, "Maria@FCB.test", "Maria", [COMPLIANCE, MARKETING, "superuser"])
    acct = users.sign_in("maria@fcb.test", "Maria", email_verified=True)
    assert acct.roles == (MARKETING, COMPLIANCE)  # unknown roles dropped, stable order


def test_deactivated_user_is_denied(users, admin):
    users.invite(admin, "maria@fcb.test", "Maria", [MARKETING])
    users.update(admin, "maria@fcb.test", [MARKETING], active=False)
    with pytest.raises(AccessDenied, match="deactivated"):
        users.sign_in("maria@fcb.test", "Maria", email_verified=True)


def test_only_admins_manage_users(users, admin):
    users.invite(admin, "maria@fcb.test", "Maria", [MARKETING, COMPLIANCE])
    with pytest.raises(PermissionDenied):
        users.invite("maria@fcb.test", "x@fcb.test", "X", [ADMIN])
    with pytest.raises(PermissionDenied):
        users.update("maria@fcb.test", "maria@fcb.test", [ADMIN], active=True)


def test_admin_cannot_lock_themselves_out(users, admin):
    with pytest.raises(ValidationFailed):
        users.update(admin, admin, [MARKETING], active=True)
    with pytest.raises(ValidationFailed):
        users.update(admin, admin, [ADMIN], active=False)


def test_invite_validation(users, admin):
    with pytest.raises(ValidationFailed):
        users.invite(admin, "not-an-email", "X", [MARKETING])
    with pytest.raises(ValidationFailed):
        users.invite(admin, "x@fcb.test", "X", [])
    users.invite(admin, "x@fcb.test", "X", [MARKETING])
    with pytest.raises(ValidationFailed, match="already"):
        users.invite(admin, "X@fcb.test", "X", [MARKETING])


def test_role_changes_are_audited(users, admin, session_factory):
    users.invite(admin, "maria@fcb.test", "Maria", [MARKETING])
    users.update(admin, "maria@fcb.test", [MARKETING, COMPLIANCE], active=True)
    assert actions(session_factory)[-2:] == [(BOSS, "user_invited"), (BOSS, "user_updated")]


def test_audit_chain_stays_intact_with_user_events(users, admin, service):
    users.invite(admin, "maria@fcb.test", "Maria", [MARKETING])
    assert service.verify_audit_chain() == (True, None)


def test_old_database_is_upgraded_in_place(tmp_path):
    """A database created before sign-in existed gains the new column and table on start-up."""
    import sqlite3
    db = tmp_path / "old.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE submissions (id VARCHAR(20) PRIMARY KEY, title VARCHAR(200), channel VARCHAR(20), "
                "product_type VARCHAR(20), status VARCHAR(30), created_by VARCHAR(50), created_at DATETIME)")
    con.commit()
    con.close()
    make_session_factory(f"sqlite:///{db.as_posix()}")
    con = sqlite3.connect(db)
    cols = [r[1] for r in con.execute("PRAGMA table_info(submissions)")]
    tables = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")]
    assert "parent_id" in cols and "app_users" in tables
