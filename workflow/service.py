"""Workflow state machine. Every public method checks the actor's role and the
current status, applies the change, and writes an audit event in the same transaction."""
from __future__ import annotations

import difflib
from dataclasses import dataclass
from typing import Callable

from datetime import timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload, sessionmaker

from engine.reviewer import Reviewer
from workflow import audit
from workflow.models import (
    AuditEvent, Decision, Finding, FindingFeedback, FindingResponse, Submission, Version, utcnow,
)

# Statuses
SUBMITTED = "SUBMITTED"
AI_REVIEWED = "AI_REVIEWED"
PENDING_COMPLIANCE = "PENDING_COMPLIANCE"
APPROVED = "APPROVED"
RETURNED = "RETURNED"
REJECTED = "REJECTED"
FINAL_STATUSES = {APPROVED, REJECTED}

# Roles
MARKETING = "marketing"
COMPLIANCE = "compliance"
SYSTEM = "system"
AI_ACTOR = "ai-engine"

CHANNELS = ["email", "social", "web", "print", "radio", "mailer"]
PRODUCT_TYPES = ["deposit", "loan", "mortgage", "credit_card", "investment", "general"]
DECISIONS = {APPROVED, RETURNED, REJECTED}
# Audit actions that start an AI review (each one costs an LLM call), for the per-user daily limit.
AI_REVIEW_ACTIONS = {"submitted", "resubmitted", "ai_review_retry_requested"}


@dataclass(frozen=True)
class User:
    name: str
    role: str


class WorkflowError(Exception):
    pass


class PermissionDenied(WorkflowError):
    pass


class InvalidTransition(WorkflowError):
    pass


class ValidationFailed(WorkflowError):
    pass


class LimitReached(WorkflowError):
    pass


class GateBlocked(WorkflowError):
    def __init__(self, blockers: list[str]):
        super().__init__("Cannot send to Compliance: " + "; ".join(blockers))
        self.blockers = blockers


def _require_role(actor: User, role: str, action: str) -> None:
    if actor.role != role:
        raise PermissionDenied(f"{actor.name} ({actor.role}) is not allowed to {action}.")


def _require_status(sub: Submission, allowed: set[str], action: str) -> None:
    if sub.status not in allowed:
        raise InvalidTransition(f"Cannot {action} while {sub.id} is {sub.status}.")


def _require_owner(sub: Submission, actor: User, action: str) -> None:
    if sub.created_by != actor.name:
        raise PermissionDenied(f"Only the submitter ({sub.created_by}) can {action} on {sub.id}.")


def _require_independent(sub: Submission, actor: User, action: str) -> None:
    """Separation of duties: nobody reviews their own work, even if they hold both roles."""
    authors = {sub.created_by} | {v.created_by for v in sub.versions}
    if actor.name in authors:
        raise PermissionDenied(f"You can't {action} on {sub.id} because you submitted it.")


def _require_text(value: str | None, what: str) -> str:
    if value is None or not value.strip():
        raise ValidationFailed(f"{what} is required.")
    return value.strip()


class WorkflowService:
    def __init__(self, session_factory: sessionmaker, reviewer_factory: Callable[[], Reviewer],
                 daily_ai_limit: int | None = None, max_content_chars: int | None = None):
        self._sessions = session_factory
        self._reviewer_factory = reviewer_factory
        self._reviewer: Reviewer | None = None
        self.daily_ai_limit = daily_ai_limit
        self.max_content_chars = max_content_chars

    def _get_reviewer(self) -> Reviewer:
        if self._reviewer is None:
            self._reviewer = self._reviewer_factory()
        return self._reviewer

    # ------------------------------------------------------------------ helpers
    @staticmethod
    def _load(session: Session, submission_id: str) -> Submission:
        sub = session.get(Submission, submission_id)
        if sub is None:
            raise WorkflowError(f"Submission {submission_id} not found.")
        return sub

    @staticmethod
    def _current_version(sub: Submission) -> Version:
        return sub.versions[-1]

    def _check_content(self, content: str | None) -> str:
        content = _require_text(content, "Content")
        if self.max_content_chars and len(content) > self.max_content_chars:
            raise ValidationFailed(f"Content is {len(content):,} characters; the limit is {self.max_content_chars:,}.")
        return content

    def ai_reviews_today(self, actor: User) -> int:
        """AI reviews this user started in the last 24 hours."""
        with self._sessions() as s:
            return self._count_ai_reviews(s, actor)

    @staticmethod
    def _count_ai_reviews(s: Session, actor: User) -> int:
        since = utcnow().replace(microsecond=0) - timedelta(days=1)
        return s.scalar(select(func.count()).select_from(AuditEvent).where(
            AuditEvent.actor == actor.name, AuditEvent.action.in_(AI_REVIEW_ACTIONS), AuditEvent.at >= since)) or 0

    def _check_ai_quota(self, s: Session, actor: User) -> None:
        if self.daily_ai_limit is not None and self._count_ai_reviews(s, actor) >= self.daily_ai_limit:
            raise LimitReached(f"Daily limit reached: {self.daily_ai_limit} AI reviews per user per 24 hours. "
                               "Try again later or ask an admin.")

    def _set_status(self, session: Session, sub: Submission, new: str, actor: User, action: str,
                    details: dict | None = None, **ai) -> None:
        old = sub.status
        sub.status = new
        audit.record(session, actor=actor.name, role=actor.role, action=action, submission_id=sub.id,
                     version_number=self._current_version(sub).number if sub.versions else None,
                     from_status=old, to_status=new, details=details, **ai)

    # ------------------------------------------------------------------ step 1
    def submit(self, actor: User, title: str, channel: str, product_type: str, content: str) -> str:
        _require_role(actor, MARKETING, "submit a marketing piece")
        title = _require_text(title, "Title")
        content = self._check_content(content)
        if channel not in CHANNELS:
            raise ValidationFailed(f"Channel must be one of {CHANNELS}.")
        if product_type not in PRODUCT_TYPES:
            raise ValidationFailed(f"Product type must be one of {PRODUCT_TYPES}.")

        return self._create(actor, title, channel, product_type, content)

    def _create(self, actor: User, title: str, channel: str, product_type: str, content: str,
                parent_id: str | None = None) -> str:
        with self._sessions.begin() as s:
            self._check_ai_quota(s, actor)
            n = s.scalar(select(func.count()).select_from(Submission)) or 0
            sub = Submission(id=f"SUB-{n + 1:04d}", title=title, channel=channel, product_type=product_type,
                             status=SUBMITTED, created_by=actor.name, parent_id=parent_id)
            s.add(sub)
            s.add(Version(submission=sub, number=1, content=content, created_by=actor.name))
            s.flush()
            details = {"title": title, "channel": channel, "product_type": product_type}
            if parent_id:
                details["started_from"] = parent_id
            audit.record(s, actor=actor.name, role=actor.role, action="submitted", submission_id=sub.id,
                         version_number=1, from_status=None, to_status=SUBMITTED, details=details)
            sub_id = sub.id
        self._run_ai_review(sub_id)
        return sub_id

    def start_from_rejected(self, actor: User, rejected_id: str, content: str) -> str:
        """A rejection is final, so a reworked ad becomes a new submission linked to the rejected one."""
        _require_role(actor, MARKETING, "start a new submission from a rejected piece")
        content = self._check_content(content)
        with self._sessions() as s:
            old = self._load(s, rejected_id)
            _require_owner(old, actor, "start a new submission")
            _require_status(old, {REJECTED}, "start a new submission from it")
            title, channel, product = old.title, old.channel, old.product_type
        return self._create(actor, title, channel, product, content, parent_id=rejected_id)

    # ------------------------------------------------------------------ AI review
    def _run_ai_review(self, submission_id: str) -> None:
        system_user = User(AI_ACTOR, SYSTEM)
        with self._sessions.begin() as s:
            sub = self._load(s, submission_id)
            version = self._current_version(sub)
            try:
                result = self._get_reviewer().review(version.content, sub.channel, sub.product_type)
            except Exception as exc:  # LLM down, bad key, unparseable output: stay in SUBMITTED
                version.ai_error = str(exc)
                audit.record(s, actor=AI_ACTOR, role=SYSTEM, action="ai_review_failed",
                             submission_id=sub.id, version_number=version.number,
                             details={"error": str(exc)})
                return
            version.ai_error = None
            version.reviewed_at = utcnow()
            version.ai_provider = result.provider
            version.ai_model = result.model
            version.prompt_version = result.prompt_version
            version.taxonomy_version = result.taxonomy_version
            for f in result.findings:
                s.add(Finding(version=version, **f.model_dump()))
            self._set_status(
                s, sub, AI_REVIEWED, system_user, "ai_review_completed",
                details={
                    "findings": [f.issue_code for f in result.findings],
                    "high": sum(f.severity == "high" for f in result.findings),
                    "needs_human_review": sum(f.needs_human_review for f in result.findings),
                    "dropped_by_validation": len(result.dropped),
                    "classification": result.classification,
                    "latency_ms": result.latency_ms,
                    "provider": result.provider,
                },
                ai_model=result.model, prompt_version=result.prompt_version,
            )

    def retry_ai_review(self, actor: User, submission_id: str) -> None:
        _require_role(actor, MARKETING, "retry the AI review")
        with self._sessions.begin() as s:
            sub = self._load(s, submission_id)
            _require_owner(sub, actor, "retry the AI review")
            _require_status(sub, {SUBMITTED}, "retry the AI review")
            self._check_ai_quota(s, actor)
            audit.record(s, actor=actor.name, role=actor.role, action="ai_review_retry_requested",
                         submission_id=sub.id, version_number=self._current_version(sub).number)
        self._run_ai_review(submission_id)

    # ------------------------------------------------------------------ step 2
    def respond(self, actor: User, finding_id: int, action: str, reason: str | None = None) -> None:
        _require_role(actor, MARKETING, "respond to findings")
        if action not in {"accept", "dispute"}:
            raise ValidationFailed("Response must be 'accept' or 'dispute'.")
        if action == "dispute":
            reason = _require_text(reason, "A reason for the dispute")
        with self._sessions.begin() as s:
            finding = s.get(Finding, finding_id)
            if finding is None:
                raise WorkflowError(f"Finding {finding_id} not found.")
            sub = finding.version.submission
            _require_owner(sub, actor, "respond to findings")
            _require_status(sub, {AI_REVIEWED}, "respond to findings")
            if finding.version.id != self._current_version(sub).id:
                raise InvalidTransition("Only findings on the current version can be answered.")
            s.add(FindingResponse(finding_id=finding.id, action=action,
                                  reason=(reason or "").strip() or None, actor=actor.name))
            audit.record(s, actor=actor.name, role=actor.role,
                         action={"accept": "finding_accepted", "dispute": "finding_disputed"}[action],
                         submission_id=sub.id, version_number=finding.version.number,
                         details={"finding_id": finding.id, "issue_code": finding.issue_code,
                                  "severity": finding.severity, "reason": reason})

    def resubmit(self, actor: User, submission_id: str, content: str) -> int:
        _require_role(actor, MARKETING, "resubmit a revised version")
        content = self._check_content(content)
        with self._sessions.begin() as s:
            sub = self._load(s, submission_id)
            _require_owner(sub, actor, "resubmit")
            _require_status(sub, {AI_REVIEWED, RETURNED}, "resubmit")
            self._check_ai_quota(s, actor)
            current = self._current_version(sub)
            if content.strip() == current.content.strip():
                raise ValidationFailed("The revised version is identical to the current one.")
            new = Version(submission=sub, number=current.number + 1, content=content, created_by=actor.name)
            s.add(new)
            s.flush()
            self._set_status(s, sub, SUBMITTED, actor, "resubmitted",
                             details={"from_version": current.number, "to_version": new.number})
            number = new.number
        self._run_ai_review(submission_id)
        return number

    def gate_blockers(self, submission_id: str) -> list[str]:
        """Why the piece can't go to Compliance yet. Empty list = allowed.
        A high finding passes the gate only if it is disputed with a reason; an accepted
        high finding means 'I will fix it', so the marketer must revise and resubmit."""
        with self._sessions() as s:
            sub = self._load(s, submission_id)
            if sub.status != AI_REVIEWED:
                return [f"status is {sub.status}, not {AI_REVIEWED}"]
            blockers = []
            for f in self._current_version(sub).findings:
                if f.severity != "high":
                    continue
                r = f.latest_response
                if r is None:
                    blockers.append(f"{f.issue_code}: high finding has no response")
                elif r.action == "accept":
                    blockers.append(f"{f.issue_code}: accepted but not yet fixed; revise and resubmit")
            return blockers

    def send_to_compliance(self, actor: User, submission_id: str) -> None:
        _require_role(actor, MARKETING, "send to Compliance")
        with self._sessions() as s:
            _require_owner(self._load(s, submission_id), actor, "send to Compliance")
        blockers = self.gate_blockers(submission_id)
        if blockers:
            raise GateBlocked(blockers)
        with self._sessions.begin() as s:
            sub = self._load(s, submission_id)
            findings = self._current_version(sub).findings
            self._set_status(s, sub, PENDING_COMPLIANCE, actor, "sent_to_compliance", details={
                "disputed": [f.issue_code for f in findings if f.latest_response and f.latest_response.action == "dispute"],
                "accepted": [f.issue_code for f in findings if f.latest_response and f.latest_response.action == "accept"],
                "unanswered": [f.issue_code for f in findings if f.latest_response is None],
            })

    # ------------------------------------------------------------------ step 3
    def decide(self, actor: User, submission_id: str, decision: str, comment: str | None = None) -> None:
        _require_role(actor, COMPLIANCE, "make a compliance decision")
        if decision not in DECISIONS:
            raise ValidationFailed(f"Decision must be one of {sorted(DECISIONS)}.")
        if decision in {RETURNED, REJECTED}:
            comment = _require_text(comment, f"A comment for {decision.lower()}")
        with self._sessions.begin() as s:
            sub = self._load(s, submission_id)
            _require_status(sub, {PENDING_COMPLIANCE}, "decide")
            _require_independent(sub, actor, "make the decision")
            version = self._current_version(sub)
            s.add(Decision(submission_id=sub.id, version_number=version.number, decision=decision,
                           comment=(comment or "").strip() or None, actor=actor.name))
            self._set_status(s, sub, decision, actor, f"decision_{decision.lower()}",
                             details={"comment": comment}, ai_model=version.ai_model,
                             prompt_version=version.prompt_version)

    def give_feedback(self, actor: User, finding_id: int, verdict: str, note: str | None = None) -> None:
        _require_role(actor, COMPLIANCE, "rate AI findings")
        if verdict not in {"correct", "incorrect"}:
            raise ValidationFailed("Verdict must be 'correct' or 'incorrect'.")
        with self._sessions.begin() as s:
            finding = s.get(Finding, finding_id)
            if finding is None:
                raise WorkflowError(f"Finding {finding_id} not found.")
            sub = finding.version.submission
            _require_status(sub, {PENDING_COMPLIANCE, APPROVED, RETURNED, REJECTED}, "rate findings")
            _require_independent(sub, actor, "rate the AI findings")
            s.add(FindingFeedback(finding_id=finding.id, verdict=verdict,
                                  note=(note or "").strip() or None, actor=actor.name))
            audit.record(s, actor=actor.name, role=actor.role, action="finding_feedback",
                         submission_id=sub.id, version_number=finding.version.number,
                         details={"finding_id": finding.id, "issue_code": finding.issue_code,
                                  "verdict": verdict, "note": note},
                         ai_model=finding.version.ai_model, prompt_version=finding.version.prompt_version)

    # ------------------------------------------------------------------ queries
    def get(self, submission_id: str) -> Submission:
        with self._sessions() as s:
            sub = s.scalars(
                select(Submission).where(Submission.id == submission_id).options(
                    selectinload(Submission.versions).selectinload(Version.findings)
                    .selectinload(Finding.responses),
                    selectinload(Submission.versions).selectinload(Version.findings)
                    .selectinload(Finding.feedback),
                    selectinload(Submission.decisions),
                )
            ).first()
            if sub is None:
                raise WorkflowError(f"Submission {submission_id} not found.")
            return sub

    def list_submissions(self, statuses: set[str] | None = None, created_by: str | None = None) -> list[Submission]:
        with self._sessions() as s:
            q = select(Submission).order_by(Submission.created_at.desc())
            if statuses:
                q = q.where(Submission.status.in_(statuses))
            if created_by:
                q = q.where(Submission.created_by == created_by)
            return list(s.scalars(q))

    def continued_as(self, submission_id: str) -> list[str]:
        """New submissions started from this (rejected) one."""
        with self._sessions() as s:
            return list(s.scalars(select(Submission.id).where(Submission.parent_id == submission_id)
                                  .order_by(Submission.id)))

    def audit_log(self, submission_id: str):
        with self._sessions() as s:
            return audit.events_for(s, submission_id)

    def verify_audit_chain(self) -> tuple[bool, int | None]:
        with self._sessions() as s:
            return audit.verify_chain(s)

    def diff(self, submission_id: str, from_version: int, to_version: int) -> str:
        sub = self.get(submission_id)
        by_num = {v.number: v for v in sub.versions}
        a, b = by_num[from_version].content, by_num[to_version].content
        return "\n".join(difflib.unified_diff(
            a.splitlines(), b.splitlines(), f"v{from_version}", f"v{to_version}", lineterm=""))
