"""Within-batch dedup tests for the orchestrator."""

from __future__ import annotations

from src.main import dedup_scored_for_posting, dedup_within_batch
from src.models import Job, ScoredJob


def make(source="x", external_id="1", title="Country Manager", employer="Acme",
         url="https://acme.example/jobs/1") -> Job:
    return Job(
        source=source, external_id=external_id, title=title, employer=employer,
        location=None, is_remote=False, url=url, board_url=None,
        posted_at=None, summary="",
    )


def test_dedups_by_source_id():
    jobs = [make(external_id="1"), make(external_id="1")]
    assert len(dedup_within_batch(jobs)) == 1


def test_dedups_by_canonical_url():
    a = make(external_id="1", url="https://acme.example/jobs/1?utm=a")
    b = make(external_id="2", url="https://acme.example/jobs/1?utm=b")
    assert len(dedup_within_batch([a, b])) == 1


def test_prescore_keeps_multicity_same_role_for_evidence_comparison():
    rome = make(source="jobspy-linkedin", external_id="1",
                title="Country Manager in Italy", employer="Orifarm",
                url="https://www.linkedin.com/jobs/view/4410477640")
    milan = make(source="jobspy-linkedin", external_id="2",
                 title="Country Manager in Italy", employer="Orifarm",
                 url="https://www.linkedin.com/jobs/view/4410473726")
    out = dedup_within_batch([rome, milan])
    assert len(out) == 2


def test_keeps_different_titles_at_same_employer():
    a = make(external_id="1", title="Country Manager Italy", employer="Acme")
    b = make(external_id="2", title="Country Manager Spain", employer="Acme",
             url="https://acme.example/jobs/2")
    assert len(dedup_within_batch([a, b])) == 2


def test_keeps_same_title_at_different_employers():
    a = make(external_id="1", title="Country Manager", employer="Acme",
             url="https://acme.example/jobs/1")
    b = make(external_id="2", title="Country Manager", employer="Beta",
             url="https://beta.example/jobs/2")
    assert len(dedup_within_batch([a, b])) == 2


def test_prescore_keeps_whitespace_and_case_variations():
    a = make(external_id="1", title="Country Manager  in Italy",
             employer="ORIFARM", url="https://x/1")
    b = make(external_id="2", title="country manager in italy",
             employer="Orifarm", url="https://x/2")
    assert len(dedup_within_batch([a, b])) == 2


def test_prescore_keeps_cross_board_employer_variants():
    jobs_ch = make(
        source="jobs-ch", external_id="1", title="Head of Commercial Strategy",
        employer="On AG · New", url="https://jobs.ch/1",
    )
    indeed = make(
        source="jobspy-indeed", external_id="2", title="Head of Commercial Strategy",
        employer="On", url="https://indeed.com/2",
    )

    assert dedup_within_batch([jobs_ch, indeed]) == [jobs_ch, indeed]


def test_does_not_collapse_unknown_employer():
    """Empty / unknown employer shouldn't collapse unrelated jobs."""
    a = make(external_id="1", title="Software Engineer", employer="(unknown)",
             url="https://x/1")
    b = make(external_id="2", title="Software Engineer", employer="(unknown)",
             url="https://y/2")
    out = dedup_within_batch([a, b])
    assert len(out) == 2


def scored(job: Job, score: int = 7) -> ScoredJob:
    return ScoredJob(job=job, score=score, headline=job.title, reason="fit")


def test_posting_dedupe_collapses_cross_source_title_location_variants():
    linkedin = scored(make(
        source="jobspy-linkedin",
        external_id="li-1",
        title="DOO MU CH, Benelux, Nordics, Italy & CDM (Hybrid; m/f/x/d)",
        employer="Swiss Re",
        url="https://www.linkedin.com/jobs/view/1",
    ))
    indeed = scored(make(
        source="jobspy-indeed",
        external_id="in-1",
        title="DOO MU CH, Benelux, Nordics, Italy & CDM (Hybrid; m/f/x/d), Milano (IT)",
        employer="Swiss Re",
        url="https://it.indeed.com/viewjob?jk=1",
    ))
    indeed.job = Job(**{**indeed.job.__dict__, "location": "Milano, LOM, IT"})

    out = dedup_scored_for_posting([linkedin, indeed])

    assert out == [linkedin]


def test_posting_dedupe_keeps_same_title_when_employers_differ():
    eth = scored(make(
        source="jobs-ch",
        external_id="eth-1",
        title="Head of HSG ETH Student Project House",
        employer="ETH Zürich",
        url="https://eth.example/jobs/1",
    ))
    linkedin = scored(make(
        source="jobspy-linkedin",
        external_id="li-2",
        title="Head of HSG ETH Student Project House",
        employer="ETH Student Project House",
        url="https://www.linkedin.com/jobs/view/2",
    ))

    out = dedup_scored_for_posting([eth, linkedin])

    assert out == [eth, linkedin]


def test_posting_dedupe_keeps_generic_same_title_at_different_employers():
    acme = scored(make(
        external_id="1",
        title="Chief of Staff",
        employer="Acme",
        url="https://acme.example/jobs/1",
    ))
    beta = scored(make(
        external_id="2",
        title="Chief of Staff",
        employer="Beta",
        url="https://beta.example/jobs/2",
    ))

    out = dedup_scored_for_posting([acme, beta])

    assert out == [acme, beta]


def test_posting_dedupe_keeps_meaningful_parenthetical_role_variants():
    ai = scored(make(
        external_id="ai", title="Program Manager (AI Safety)", employer="Impact Org",
        url="https://example.com/ai",
    ))
    bio = scored(make(
        external_id="bio", title="Program Manager (Biosecurity)", employer="Impact Org",
        url="https://example.com/bio",
    ))

    assert dedup_scored_for_posting([ai, bio]) == [ai, bio]
