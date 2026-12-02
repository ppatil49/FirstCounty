"""Security rules added with real sign-in: owner-only actions, separation of duties,
AI usage limits, content size limit, and restarting a rejected piece."""
import pytest

from engine.reviewer import Reviewer
from tests.helpers import BAD_AD, CHRIS, FIXED_AD, MARIA, finding_ids, to_pending
from workflow.service import (
    AI_REVIEWED, COMPLIANCE, MARKETING, REJECTED, RETURNED, InvalidTransition, LimitReached,
    PermissionDenied, User, ValidationFailed, WorkflowService,
)

OTHER_MARKETER = User("sam@fcb.test", MARKETING)


def limited(session_factory, fake_llm, **kw) -> WorkflowService:
    return WorkflowService(session_factory, lambda: Reviewer(fake_llm, 0.6), **kw)


def test_other_marketers_cannot_act_on_someone_elses_piece(service, reviewed):
    with pytest.raises(PermissionDenied):
        service.respond(OTHER_MARKETER, finding_ids(service, reviewed)[0], "accept")
    with pytest.raises(PermissionDenied):
        service.resubmit(OTHER_MARKETER, reviewed, FIXED_AD)
    with pytest.raises(PermissionDenied):
        service.send_to_compliance(OTHER_MARKETER, reviewed)


def test_marketers_list_only_their_own_pieces(service, reviewed):
    service.submit(OTHER_MARKETER, "Sam's ad", "web", "deposit", FIXED_AD)
    assert [s.id for s in service.list_submissions(created_by=MARIA.name)] == [reviewed]
    assert len(service.list_submissions()) == 2


def test_nobody_decides_on_their_own_piece_even_with_both_roles(service):
    both = "pat@fcb.test"  # same person holding marketing and compliance roles
    sid = service.submit(User(both, MARKETING), "Own ad", "web", "deposit", FIXED_AD)
    service.send_to_compliance(User(both, MARKETING), sid)
    with pytest.raises(PermissionDenied, match="you submitted it"):
        service.decide(User(both, COMPLIANCE), sid, "APPROVED")
    service.decide(CHRIS, sid, "APPROVED")  # an independent reviewer can


def test_nobody_rates_findings_on_their_own_piece(service, reviewed):
    to_pending(service, reviewed)
    with pytest.raises(PermissionDenied):
        service.give_feedback(User(MARIA.name, COMPLIANCE), finding_ids(service, reviewed)[0], "correct")


def test_daily_ai_limit_counts_submits_and_resubmits(session_factory, fake_llm):
    svc = limited(session_factory, fake_llm, daily_ai_limit=2)
    sid = svc.submit(MARIA, "a", "web", "deposit", BAD_AD)
    svc.resubmit(MARIA, sid, FIXED_AD)
    assert svc.ai_reviews_today(MARIA) == 2
    with pytest.raises(LimitReached):
        svc.submit(MARIA, "b", "web", "deposit", BAD_AD)
    with pytest.raises(LimitReached):
        svc.resubmit(MARIA, sid, BAD_AD)
    svc.submit(OTHER_MARKETER, "c", "web", "deposit", BAD_AD)  # limits are per user


def test_limit_hit_creates_nothing(session_factory, fake_llm):
    svc = limited(session_factory, fake_llm, daily_ai_limit=0)
    with pytest.raises(LimitReached):
        svc.submit(MARIA, "a", "web", "deposit", BAD_AD)
    assert svc.list_submissions() == []


def test_content_size_limit(session_factory, fake_llm):
    svc = limited(session_factory, fake_llm, max_content_chars=20)
    with pytest.raises(ValidationFailed, match="limit is 20"):
        svc.submit(MARIA, "a", "web", "deposit", "x" * 21)


def rejected(service, sid):
    to_pending(service, sid)
    service.decide(CHRIS, sid, REJECTED, "Misleading rate claim")


def test_rejected_piece_can_be_restarted_as_a_linked_new_submission(service, reviewed):
    rejected(service, reviewed)
    with pytest.raises(InvalidTransition):
        service.resubmit(MARIA, reviewed, FIXED_AD)  # rejection stays final
    new_id = service.start_from_rejected(MARIA, reviewed, FIXED_AD)
    new = service.get(new_id)
    assert new_id != reviewed and new.parent_id == reviewed and new.status == AI_REVIEWED
    assert (new.title, new.channel, new.product_type) == ("CD postcard", "mailer", "deposit")
    assert service.get(reviewed).status == REJECTED
    assert service.continued_as(reviewed) == [new_id]
    first = service.audit_log(new_id)[0]
    assert first.action == "submitted" and first.details["started_from"] == reviewed


def test_only_rejected_pieces_by_their_owner_can_be_restarted(service, reviewed):
    with pytest.raises(InvalidTransition):
        service.start_from_rejected(MARIA, reviewed, FIXED_AD)  # not rejected yet
    to_pending(service, reviewed)
    service.decide(CHRIS, reviewed, RETURNED, "Fix the APY")
    with pytest.raises(InvalidTransition):
        service.start_from_rejected(MARIA, reviewed, FIXED_AD)  # returned: use resubmit instead
    sid = service.submit(MARIA, "x", "web", "deposit", BAD_AD)
    rejected(service, sid)
    with pytest.raises(PermissionDenied):
        service.start_from_rejected(OTHER_MARKETER, sid, FIXED_AD)
    with pytest.raises(PermissionDenied):
        service.start_from_rejected(CHRIS, sid, FIXED_AD)
