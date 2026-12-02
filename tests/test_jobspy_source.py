import math
import sys
from types import SimpleNamespace

from src.sources.jobspy_source import JobSpySource, _english_indeed_url, _row_to_job


def test_indeed_country_link_uses_global_host():
    url = "https://nl.indeed.com/viewjob?jk=abc123&from=search"

    assert _english_indeed_url(url) == (
        "https://indeed.com/viewjob?jk=abc123&from=search"
    )


def test_jobspy_normalizes_only_indeed_links():
    indeed = _row_to_job({
        "id": "in-1", "site": "indeed", "title": "Role", "company": "Co",
        "job_url": "https://it.indeed.com/viewjob?jk=1",
    })
    linkedin = _row_to_job({
        "id": "li-1", "site": "linkedin", "title": "Role", "company": "Co",
        "job_url": "https://nl.linkedin.com/jobs/view/1",
    })

    assert indeed is not None
    assert indeed.url == "https://indeed.com/viewjob?jk=1"
    assert indeed.board_url == indeed.url
    assert linkedin is not None
    assert linkedin.url == "https://nl.linkedin.com/jobs/view/1"


def test_non_indeed_domain_is_unchanged():
    assert _english_indeed_url("https://example.com/indeed/job") == (
        "https://example.com/indeed/job"
    )


def test_nan_salary_does_not_abort_or_render_fake_zero_range():
    job = _row_to_job({
        "id": "in-2", "site": "indeed", "title": "Role", "company": "Co",
        "job_url": "https://indeed.com/viewjob?jk=2",
        "min_amount": math.nan, "max_amount": 60000, "currency": "EUR",
    })

    assert job is not None
    assert job.salary == "EUR 60000"


def test_failed_query_is_reported_as_partial_source_error(monkeypatch):
    monkeypatch.setitem(
        sys.modules, "jobspy",
        SimpleNamespace(scrape_jobs=lambda **_kwargs: (_ for _ in ()).throw(
            TimeoutError("blocked")
        )),
    )
    source = JobSpySource({
        "searches": [{"search_term": "operations", "location": "Europe"}],
        "delay_sec": 0,
    })

    assert source.fetch() == []
    assert source.errors == [
        "query 'operations'/'Europe' failed: blocked"
    ]


def test_empty_and_failed_queries_are_paced(monkeypatch):
    sleeps = []
    outcomes = iter([None, TimeoutError('blocked'), None])

    def scrape(**kwargs):
        result = next(outcomes)
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setitem(sys.modules, 'jobspy', SimpleNamespace(scrape_jobs=scrape))
    monkeypatch.setattr('src.sources.jobspy_source.time.sleep', sleeps.append)
    source = JobSpySource({'searches': [{'query': 'ops'}] * 3, 'delay_sec': 10})
    assert source.fetch() == []
    assert sleeps == [10, 10]
    assert len(source.errors) == 1
