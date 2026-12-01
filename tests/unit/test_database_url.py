import os

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DatabaseError

from tests.helpers import BAD_AD, MARIA
from workflow.models import make_session_factory, normalize_database_url


@pytest.mark.parametrize("pasted, expected", [
    ("postgresql://u:p@ep-x.neon.tech/neondb?sslmode=require",
     "postgresql+psycopg://u:p@ep-x.neon.tech/neondb?sslmode=require"),
    ("postgres://u:p@host/db", "postgresql+psycopg://u:p@host/db"),
    ("postgresql+psycopg://u:p@host/db", "postgresql+psycopg://u:p@host/db"),
    ("sqlite:///var/fcb.db", "sqlite:///var/fcb.db"),
])
def test_pasted_provider_urls_get_the_driver_named(pasted, expected):
    assert normalize_database_url(pasted) == expected


# Opt-in check against a real Postgres (e.g. a Neon branch): set TEST_POSTGRES_URL to run it.
# It writes to that database, so never point it at production.
@pytest.mark.skipif(not os.getenv("TEST_POSTGRES_URL"), reason="TEST_POSTGRES_URL not set")
def test_postgres_blocks_raw_sql_tampering(fake_llm):
    from engine.reviewer import Reviewer
    from workflow.service import WorkflowService

    factory = make_session_factory(os.environ["TEST_POSTGRES_URL"])
    WorkflowService(factory, lambda: Reviewer(fake_llm, 0.6)).submit(MARIA, "PG check", "mailer", "deposit", BAD_AD)
    with factory() as s:
        with pytest.raises(DatabaseError):
            s.execute(text("UPDATE audit_events SET action = 'x'"))
        s.rollback()
        with pytest.raises(DatabaseError):
            s.execute(text("DELETE FROM audit_events"))
