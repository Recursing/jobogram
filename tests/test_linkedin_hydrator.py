from __future__ import annotations

import os
from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace

from src.linkedin_hydrator import LinkedInFinalistPreparer, LinkedInHydrator
from src.main import build_finalist_preparer
from src.models import Job, ScoredJob


def job(job_id: str, *, source: str = "jobspy-linkedin") -> Job:
    return Job(
        source=source, external_id=f"li-{job_id}", title="Head of Innovation",
        employer="Example", location="Berlin", is_remote=False,
        url=f"https://www.linkedin.com/jobs/view/example-{job_id}",
        board_url=None, posted_at=datetime(2026, 7, 1, tzinfo=timezone.utc),
        summary="preview",
    )


def response(status: int, body: str = "", url: str = "https://www.linkedin.com/"):
    return SimpleNamespace(status_code=status, text=body, url=url)


def markup(text: str) -> str:
    return f'<div class="show-more-less-html__markup"><p>{text}</p></div>'


class Session:
    def __init__(self, outcomes):
        self.outcomes = iter(outcomes)
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        outcome = next(self.outcomes)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def test_success_returns_copy_with_complete_description():
    original = job("123456789")
    hydrator = LinkedInHydrator(
        session=Session([response(200, markup("Complete qualifications"))]),
        delay_sec=0,
    )
    hydrated = hydrator.hydrate(original)
    assert hydrated is not original
    assert hydrated.summary == "Complete qualifications"
    assert original.summary == "preview"
    assert hydrator.stats.hydrated == 1


def test_requirements_after_long_responsibilities_are_not_truncated():
    full = 'Lead complex digital programmes. ' * 240
    full += '\nLanguage Requirements\nEnglish\nFluent\nRequired\nFrench\nFluent\nRequired\nSpanish\nBasic\nDesirable'
    assert len(full) > 6000
    hydrator = LinkedInHydrator(session=Session([response(200, markup(full))]), delay_sec=0)
    assert 'French' in hydrator.hydrate(job('123456789')).summary
    preparer = LinkedInFinalistPreparer(
        prefilter_config={'reject_blocker_languages': True},
        hydrator=LinkedInHydrator(session=Session([response(200, markup(full))]), delay_sec=0),
    )
    assert preparer([ScoredJob(job('123456789'), 8, '', '')]) == []


def test_oversize_description_is_not_silently_scored_with_missing_requirements():
    from src.linkedin_hydrator import MAX_DESCRIPTION_CHARS
    deferred = set()
    preparer = LinkedInFinalistPreparer(
        prefilter_config={}, deferred=deferred,
        hydrator=LinkedInHydrator(
            session=Session([response(200, markup('x' * (MAX_DESCRIPTION_CHARS + 1)))]),
            delay_sec=0,
        ),
    )
    assert preparer([ScoredJob(job('123456789'), 8, '', '')]) == []
    assert ('jobspy-linkedin', 'li-123456789') in deferred


def test_pipeline_hydration_keeps_old_deferred_jobs_but_rechecks_requirements(monkeypatch):
    original = job("123456789")
    monkeypatch.setattr(
        LinkedInHydrator, "hydrate", lambda self, value: replace(value, summary="Full role"),
    )
    prepare = build_finalist_preparer({"prefilter": {"max_age_days": 30}})
    assert [value.external_id for value in prepare([
        ScoredJob(original, 8, "", ""),
    ])] == [original.external_id]

    monkeypatch.setattr(
        LinkedInHydrator, "hydrate",
        lambda self, value: replace(value, summary="Native German required"),
    )
    assert prepare([ScoredJob(original, 8, "", "")]) == []


def test_empty_markup_is_parse_failure():
    hydrator = LinkedInHydrator(
        session=Session([response(200, '<div class="show-more-less-html__markup"></div>')]),
        delay_sec=0,
    )
    assert hydrator.hydrate(job("123456789")) is None
    assert hydrator.stats.parse_failures == 1


def test_transient_failure_retries_once_and_paces_retry():
    sleeps = []
    session = Session([TimeoutError("slow"), response(200, markup("Full role"))])
    hydrator = LinkedInHydrator(
        session=session, delay_sec=3, sleep=sleeps.append,
        uniform=lambda low, high: 1.0,
    )
    assert hydrator.hydrate(job("123456789")).summary == "Full role"
    assert len(session.calls) == 2
    assert sleeps == [3]


def test_404_continues_to_next_finalist():
    session = Session([response(404), response(200, markup("Full second role"))])
    errors = []
    deferred = set()
    preparer = LinkedInFinalistPreparer(
        prefilter_config={"max_age_days": 999},
        hydrator=LinkedInHydrator(session=session, delay_sec=0),
        errors=errors, deferred=deferred,
    )
    final = preparer([
        ScoredJob(job("123456789"), 8, "one", "one"),
        ScoredJob(job("223456789"), 7, "two", "two"),
    ])
    assert [j.external_id for j in final] == ["li-223456789"]
    assert preparer.hydrator.stats.unavailable == 1
    assert preparer.hydrator.stats.closed == 1
    assert errors == []
    assert deferred == set()


def test_auth_statuses_open_circuit_without_retry():
    for status in (401, 403, 999):
        session = Session([response(status), response(200, markup("must not fetch"))])
        deferred = set()
        preparer = LinkedInFinalistPreparer(
            prefilter_config={},
            hydrator=LinkedInHydrator(session=session, delay_sec=0),
            deferred=deferred,
        )
        assert preparer([
            ScoredJob(job("123456789"), 8, "", ""),
            ScoredJob(job("223456789"), 7, "", ""),
        ]) == []
        assert len(session.calls) == 1
        assert preparer.hydrator.stats.circuit_break_reason == f"http-{status}"
        assert deferred == {
            ("jobspy-linkedin", "li-123456789"),
            ("jobspy-linkedin", "li-223456789"),
        }


def test_429_honors_retry_after_and_recovers_once():
    limited = response(429)
    limited.headers = {'Retry-After': '180'}
    sleeps = []
    session = Session([limited, response(200, markup('Full role')), response(429)])
    hydrator = LinkedInHydrator(session=session, delay_sec=0, sleep=sleeps.append)
    assert hydrator.hydrate(job('123456789')).summary == 'Full role'
    assert sleeps == [180]
    assert hydrator.stats.circuit_break_reason is None
    assert hydrator.hydrate(job('223456789')) is None
    assert len(session.calls) == 3
    assert hydrator.stats.circuit_break_reason == 'http-429'


def test_persistent_429_defers_blocked_and_remaining_finalists():
    sleeps = []
    session = Session([response(429), response(429)])
    deferred = set()
    errors = []
    preparer = LinkedInFinalistPreparer(
        prefilter_config={}, deferred=deferred, errors=errors,
        hydrator=LinkedInHydrator(session=session, delay_sec=0, sleep=sleeps.append),
    )
    assert preparer([ScoredJob(job('123456789'), 8, '', ''),
                     ScoredJob(job('223456789'), 7, '', '')]) == []
    assert sleeps == [120]
    assert len(session.calls) == 2
    assert len(deferred) == 2
    assert errors == ['linkedin hydration circuit breaker: http-429']


def test_long_retry_after_opens_circuit_without_early_retry():
    limited = response(429)
    limited.headers = {'Retry-After': '3600'}
    sleeps = []
    session = Session([limited])
    hydrator = LinkedInHydrator(session=session, delay_sec=0, sleep=sleeps.append)
    assert hydrator.hydrate(job('123456789')) is None
    assert sleeps == []
    assert len(session.calls) == 1
    assert hydrator.stats.circuit_break_reason == 'http-429'


def test_failed_description_is_retryable_and_not_marked_evaluated(tmp_path):
    from src.main import mark_scored_seen
    from src.store import Store

    deferred = set()
    errors = []
    candidate = ScoredJob(job('123456789'), 8, '', '')
    preparer = LinkedInFinalistPreparer(
        prefilter_config={}, deferred=deferred, errors=errors,
        hydrator=LinkedInHydrator(session=Session([response(200, '<html/>')]), delay_sec=0),
    )
    assert preparer([candidate]) == []
    store = Store(tmp_path / 'state.db')
    mark_scored_seen(store=store, screened=[candidate], final_scored=[], retryable=deferred)
    assert not store.is_seen(candidate.job)
    assert errors == ['linkedin hydration incomplete: unavailable=0, parse_failures=1']


def test_authwall_content_and_signup_redirect_open_circuit():
    outcomes = [
        response(200, "<html>Join LinkedIn to continue</html>"),
        response(200, markup("hidden"), "https://www.linkedin.com/signup"),
    ]
    for outcome in outcomes:
        hydrator = LinkedInHydrator(session=Session([outcome]), delay_sec=0)
        assert hydrator.hydrate(job("123456789")) is None
        assert hydrator.stats.circuit_break_reason == "authwall"


def test_cap_score_recency_non_linkedin_and_dedup():
    session = Session([response(200, markup("newer")), response(200, markup("older"))])
    hydrator = LinkedInHydrator(session=session, delay_sec=0, max_jobs=2)
    deferred = set()
    preparer = LinkedInFinalistPreparer(
        prefilter_config={"max_age_days": 999}, hydrator=hydrator,
        deferred=deferred,
    )
    older = job("123456789")
    newer = replace(job("223456789"), posted_at=datetime(2026, 7, 2, tzinfo=timezone.utc))
    duplicate = replace(newer, external_id="linkedin-223456789")
    capped = job("323456789")
    indeed = job("423456789", source="jobspy-indeed")
    final = preparer([
        ScoredJob(older, 8, "", ""), ScoredJob(newer, 8, "", ""),
        ScoredJob(duplicate, 8, "", ""), ScoredJob(capped, 7, "", ""),
        ScoredJob(indeed, 9, "", ""),
    ])
    assert final[0] is indeed
    assert [j.external_id for j in final[1:]] == ["li-223456789", "li-123456789"]
    assert len(session.calls) == 2
    assert hydrator.stats.capped == 1
    assert deferred == {(capped.source, capped.external_id)}


def test_default_hydration_ceiling_has_headroom_for_large_screened_batches():
    assert LinkedInHydrator(delay_sec=0).max_jobs == 200


def test_hydrated_language_requirement_is_filtered_closed():
    preparer = LinkedInFinalistPreparer(
        prefilter_config={"reject_blocker_languages": True},
        hydrator=LinkedInHydrator(
            session=Session([response(200, markup("Deutsch und Englisch fließend."))]),
            delay_sec=0,
        ),
    )
    assert preparer([ScoredJob(job("123456789"), 8, "", "")]) == []


def test_live_guest_description_when_opted_in():
    """Set LINKEDIN_LIVE_JOB_ID to perform the intentionally opt-in live check."""
    import pytest

    job_id = os.environ.get("LINKEDIN_LIVE_JOB_ID")
    if not job_id:
        pytest.skip("set LINKEDIN_LIVE_JOB_ID for the live LinkedIn check")
    hydrated = LinkedInHydrator(delay_sec=0).hydrate(job(job_id))
    assert hydrated is not None
    assert hydrated.summary.strip()
