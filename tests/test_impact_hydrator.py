from __future__ import annotations

from dataclasses import replace

from src.impact_hydrator import (
    INCOMPLETE_EVIDENCE_TAG, ImpactFinalistPreparer, cap_incomplete_impact_scores,
)
from src.models import Job, ScoredJob


class Response:
    status_code = 200
    text = (
        "<main><h1>Operations Lead</h1><p>Responsibilities: lead delivery. "
        + ("Full requirements and experience. " * 80) + "</p></main>"
    )


class Session:
    def __init__(self, response=None):
        self.response = response or Response()
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return self.response


def scored(source="80k", external_id="1", url="https://org.test/job"):
    job = Job(
        source=source, external_id=external_id, title="Operations Lead",
        employer="Impact Org", location="Remote", is_remote=True, url=url,
        board_url=None, posted_at=None, summary="Short board teaser.",
    )
    return ScoredJob(job, 7, job.title, "fit")


def test_appends_full_public_page_without_mutating_original():
    item = scored()
    session = Session()
    prepare = ImpactFinalistPreparer(
        config={"delay_sec": 0}, session=session,
    )

    [job] = prepare([item])

    assert job is not item.job
    assert job.summary.startswith("Short board teaser.\n\nFull posting:")
    assert "Full requirements and experience" in job.summary
    assert item.job.summary == "Short board teaser."
    assert prepare.stats.hydrated == 1


def test_long_page_keeps_both_responsibilities_and_requirements():
    class LongResponse:
        status_code = 200
        text = (
            "<main><h1>Operations Lead</h1><p>RESPONSIBILITIES " + ("delivery " * 900) +
            "REQUIREMENTS at least five years in programme management</p></main>"
        )

    [job] = ImpactFinalistPreparer(
        config={"delay_sec": 0}, session=Session(LongResponse()),
    )([scored()])

    assert "RESPONSIBILITIES" in job.summary
    assert "REQUIREMENTS at least five years" in job.summary
    assert len(job.summary) <= 6000


def test_failure_keeps_board_summary_and_nonimpact_jobs_unchanged():
    class Failed:
        status_code = 403
        text = ""

    impact = scored()
    ordinary = scored(source="jobspy-indeed", external_id="2")
    prepare = ImpactFinalistPreparer(
        config={"delay_sec": 0}, session=Session(Failed()),
    )

    jobs = prepare([impact, ordinary])

    assert ordinary.job in jobs
    retained = next(job for job in jobs if job.source == "80k")
    assert retained.summary == impact.job.summary
    assert INCOMPLETE_EVIDENCE_TAG in retained.tags
    assert prepare.stats.unavailable == 1


def test_cap_retains_unhydrated_candidates():
    session = Session()
    items = [scored(external_id=str(i), url=f"https://org.test/{i}") for i in range(3)]
    prepare = ImpactFinalistPreparer(
        config={"max_jobs": 1, "delay_sec": 0}, session=session,
    )

    jobs = prepare(items)

    assert len(jobs) == 3
    assert len(session.calls) == 1
    assert sum("Full posting:" in job.summary for job in jobs) == 1
    assert sum(INCOMPLETE_EVIDENCE_TAG in job.tags for job in jobs) == 2


def test_malformed_url_is_retained_without_requesting_it():
    session = Session()
    item = scored(url="https://[invalid/job")
    prepare = ImpactFinalistPreparer(
        config={"delay_sec": 0}, session=session,
    )

    [retained] = prepare([item])
    assert retained.summary == item.job.summary
    assert INCOMPLETE_EVIDENCE_TAG in retained.tags
    assert session.calls == []
    assert prepare.stats.unavailable == 1


def test_teaser_only_impact_role_cannot_be_an_apply_today_recommendation():
    item = scored()
    prepared = ImpactFinalistPreparer(
        config={"enabled": False}, session=Session(),
    )([item])[0]
    final = ScoredJob(prepared, 9, prepared.title, "Strong mission and title.")

    [capped] = cap_incomplete_impact_scores([final])

    assert capped.score == 6
    assert "remains exploratory" in capped.reason


def test_substantive_board_description_can_still_reach_apply_today():
    summary = (
        "About the role and responsibilities: own the programme and lead the team. "
        + ("Detailed delivery scope. " * 55)
        + " Qualifications and requirements: eight years of programme leadership."
    )
    item = scored()
    item = ScoredJob(
        job=replace(item.job, summary=summary),
        score=item.score, headline=item.headline, reason=item.reason,
    )
    [prepared] = ImpactFinalistPreparer(
        config={"enabled": False}, session=Session(),
    )([item])
    final = ScoredJob(prepared, 8, prepared.title, "Strong fit.")

    assert cap_incomplete_impact_scores([final])[0].score == 8


def test_long_but_irrelevant_detail_page_remains_exploratory():
    class IrrelevantResponse:
        status_code = 200
        text = "<main>" + ("Organization news and navigation. " * 80) + "</main>"

    [prepared] = ImpactFinalistPreparer(
        config={"delay_sec": 0}, session=Session(IrrelevantResponse()),
    )([scored()])
    final = ScoredJob(prepared, 8, prepared.title, "Strong title.")

    assert INCOMPLETE_EVIDENCE_TAG in prepared.tags
    assert cap_incomplete_impact_scores([final])[0].score == 6


def test_generic_careers_page_is_not_accepted_as_the_vacancy():
    class CareersResponse:
        status_code = 200
        text = (
            "<main><h1>Careers</h1><p>Responsibilities and qualifications. "
            + ("Build your career with our talented teams. " * 80) + "</p></main>"
        )

    prepare = ImpactFinalistPreparer(
        config={"delay_sec": 0}, session=Session(CareersResponse()),
    )
    [prepared] = prepare([scored()])

    assert INCOMPLETE_EVIDENCE_TAG in prepared.tags
    assert prepare.stats.hydrated == 0
    assert prepare.stats.unavailable == 1
