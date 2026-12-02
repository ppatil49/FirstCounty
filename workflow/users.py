"""Who may use the app, and as which roles. Sign-in itself (Google) happens in the UI layer;
this module decides what a verified email is allowed to do, and audits every change."""
from __future__ import annotations

import re
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from workflow import audit
from workflow.models import AppUser, utcnow
from workflow.service import COMPLIANCE, MARKETING, PermissionDenied, ValidationFailed

ADMIN = "admin"
ROLES = [MARKETING, COMPLIANCE, ADMIN]
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


@dataclass(frozen=True)
class Account:
    email: str
    name: str
    roles: tuple[str, ...]
    active: bool


def normalize_email(email: str | None) -> str:
    email = (email or "").strip().lower()
    if not _EMAIL.match(email):
        raise ValidationFailed(f"'{email}' is not a valid email address.")
    return email


def _clean_roles(roles) -> list[str]:
    roles = [r for r in ROLES if r in set(roles or [])]  # known roles only, stable order
    if not roles:
        raise ValidationFailed("Choose at least one role.")
    return roles


def _account(u: AppUser) -> Account:
    return Account(u.email, u.name, tuple(u.roles or []), u.active)


class AccessDenied(PermissionDenied):
    pass


class UserDirectory:
    def __init__(self, session_factory: sessionmaker, bootstrap_admins: list[str] | None = None):
        self._sessions = session_factory
        self._bootstrap = [normalize_email(e) for e in (bootstrap_admins or []) if e.strip()]

    # ------------------------------------------------------------------ sign-in
    def sign_in(self, email: str | None, name: str | None, email_verified: bool) -> Account:
        """Called after Google sign-in. Lets in only verified, invited, active users. The first
        sign-in of a bootstrap admin (ADMIN_EMAILS) creates their account. Every attempt is audited."""
        if not email_verified:
            raise AccessDenied("Your Google email address is not verified.")
        email = normalize_email(email)
        denied = None
        with self._sessions.begin() as s:
            u = s.get(AppUser, email)
            if u is None and email in self._bootstrap:
                u = AppUser(email=email, name=name or "", roles=[ADMIN], active=True, created_by="bootstrap")
                s.add(u)
                audit.record(s, actor=email, role=ADMIN, action="user_bootstrapped",
                             details={"email": email, "roles": [ADMIN]})
            if u is None or not u.active:
                denied = "not invited" if u is None else "deactivated"
                # Commit the denial to the audit trail; raising inside the transaction would roll it back.
                audit.record(s, actor=email, role="none", action="login_denied", details={"reason": denied})
            else:
                if name and not u.name:
                    u.name = name
                u.last_login_at = utcnow()
                audit.record(s, actor=email, role=",".join(u.roles), action="login")
                account = _account(u)
        if denied:
            raise AccessDenied(f"Access not granted for {email} ({denied}). Ask an admin to invite you.")
        return account

    def ensure(self, email: str, name: str, roles) -> Account:
        """Create the account if missing (demo mode seeds its sample users this way)."""
        email, roles = normalize_email(email), _clean_roles(roles)
        with self._sessions.begin() as s:
            u = s.get(AppUser, email)
            if u is None:
                u = AppUser(email=email, name=name, roles=roles, active=True, created_by="demo-seed")
                s.add(u)
                audit.record(s, actor="demo-seed", role="system", action="user_seeded",
                             details={"email": email, "roles": roles})
            return _account(u)

    # ------------------------------------------------------------------ admin
    def _require_admin(self, s, actor_email: str) -> None:
        u = s.get(AppUser, actor_email)
        if u is None or not u.active or ADMIN not in (u.roles or []):
            raise PermissionDenied(f"{actor_email} is not an admin.")

    def invite(self, actor_email: str, email: str, name: str, roles) -> Account:
        email, roles = normalize_email(email), _clean_roles(roles)
        with self._sessions.begin() as s:
            self._require_admin(s, actor_email)
            if s.get(AppUser, email) is not None:
                raise ValidationFailed(f"{email} is already a user.")
            u = AppUser(email=email, name=(name or "").strip(), roles=roles, active=True, created_by=actor_email)
            s.add(u)
            audit.record(s, actor=actor_email, role=ADMIN, action="user_invited",
                         details={"email": email, "roles": roles})
            return _account(u)

    def update(self, actor_email: str, email: str, roles, active: bool) -> Account:
        email, roles = normalize_email(email), _clean_roles(roles)
        with self._sessions.begin() as s:
            self._require_admin(s, actor_email)
            u = s.get(AppUser, email)
            if u is None:
                raise ValidationFailed(f"{email} is not a user.")
            if email == actor_email and (ADMIN not in roles or not active):
                raise ValidationFailed("You can't remove your own admin access. Ask another admin.")
            before = {"roles": list(u.roles or []), "active": u.active}
            u.roles, u.active = roles, active
            audit.record(s, actor=actor_email, role=ADMIN, action="user_updated",
                         details={"email": email, "before": before, "after": {"roles": roles, "active": active}})
            return _account(u)

    # ------------------------------------------------------------------ queries
    def get(self, email: str) -> Account | None:
        with self._sessions() as s:
            u = s.get(AppUser, (email or "").strip().lower())
            return _account(u) if u else None

    def list(self) -> list[AppUser]:
        with self._sessions() as s:
            return list(s.scalars(select(AppUser).order_by(AppUser.email)))
