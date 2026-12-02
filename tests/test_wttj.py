from __future__ import annotations

from src.models import ScoredJob
from src.sources.wttj import WttjFinalistPreparer, WttjSource, _hit_to_job


def hit(**overrides):
    value = {
        "objectID": "ephemeral-1",
        "slug": "head-of-sustainability_zurich",
        "name": "Head of Sustainability",
        "language": "en",
        "published_at": "2026-07-27T10:00:00.000+02:00",
        "contract_type": "FULL_TIME",
        "remote": "partial",
        "profile": "<p>Fluent English required. German is a plus.</p>",
        "organization": {"name": "Climate Co", "slug": "climate-co"},
        "office": {"city": "Zurich", "country": "Switzerland"},
        "sectors_name": ["Energy", "Climate"],
        "salary_currency": "CHF",
        "salary_minimum": 120000,
        "salary_maximum": 150000,
        "salary_period": "yearly",
    }
    value.update(overrides)
    return value


def test_hit_mapping_keeps_profile_location_salary_and_stable_id():
    job = _hit_to_job(hit())
    assert job is not None
    assert job.external_id == "wttj-climate-co-head-of-sustainability_zurich"
    assert job.location == "Zurich, Switzerland"
    assert job.is_remote is True
    assert job.summary == "Fluent English required. German is a plus."
    assert job.salary == "CHF 120000–150000 yearly"
    assert job.tags == ("full_time", "Energy", "Climate")
    assert "/en/companies/climate-co/jobs/head-of-sustainability_zurich" in job.url


def test_invalid_hit_is_ignored():
    assert _hit_to_job(hit(slug="")) is None
    assert _hit_to_job(hit(organization={})) is None


class FakeResponse:
    def __init__(self, hits=None, *, text="", status_code=200):
        self.hits = hits
        self.text = text
        self.status_code = status_code

    def raise_for_status(self):
        return None

    def json(self):
        return {"hits": self.hits}


class FakeSession:
    def __init__(self, pages):
        self.headers = {}
        self.pages = iter(pages)
        self.calls = []

    def post(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return FakeResponse(next(self.pages))


def test_fetch_filters_geography_and_deduplicates_replicated_urls():
    zurich = hit()
    duplicate = hit(objectID="ephemeral-2")
    paris = hit(
        objectID="3",
        slug="impact-manager_paris",
        name="Impact Manager",
        office={"city": "Paris", "country": "France"},
    )
    session = FakeSession([[zurich, duplicate, paris]])
    source = WttjSource(
        {
            "queries": ["impact"],
            "search_scope": {
                "countries": ["Switzerland"],
                "cities": ["Zurich"],
            },
            "results_per_query": 20,
        },
        session=session,
    )
    jobs = source.fetch()
    assert [job.external_id for job in jobs] == [
        "wttj-climate-co-head-of-sustainability_zurich"
    ]
    assert session.calls[0][1]["json"]["params"].startswith("query=impact")


def test_build_sources_enables_wttj():
    from src.main import build_sources

    sources = build_sources({"sources": {"wttj": {"enabled": True}}})
    assert len(sources) == 1
    assert sources[0].name == "wttj"


class DetailSession:
    def __init__(self, html):
        self.html = html
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return FakeResponse(text=self.html)


def test_finalist_hydration_stops_after_site_challenge():
    jobs = [_hit_to_job(hit(slug=f"role-{i}")) for i in range(3)]

    class ChallengedSession:
        calls = 0

        def get(self, _url, **_kwargs):
            self.calls += 1
            return FakeResponse(
                text="<script>window.awsWafCookieDomainList = [];</script>",
                status_code=202,
            )

    session = ChallengedSession()
    errors = []
    deferred = set()
    preparer = WttjFinalistPreparer(
        prefilter_config={"max_age_days": 999},
        config={"hydrate_delay_sec": 0},
        errors=errors,
        deferred=deferred,
        session=session,
    )
    assert preparer([ScoredJob(job, 8, "fit", "fit") for job in jobs]) == []
    assert session.calls == 1
    assert errors == ["wttj hydration blocked by site challenge"]
    assert deferred == {(job.source, job.external_id) for job in jobs}


def test_finalist_hydration_parses_full_page_and_prefilters_language():
    base = _hit_to_job(hit(profile=""))
    html = """
    <div data-testid="job-section-description">
      <h4>Job description</h4>
      <p>Lead the sustainability strategy. Fluent French is mandatory.</p>
    </div>
    """
    preparer = WttjFinalistPreparer(
        prefilter_config={"max_age_days": 999, "reject_blocker_languages": True},
        config={"hydrate_delay_sec": 0},
        session=DetailSession(html),
    )
    assert preparer([ScoredJob(base, 8, "fit", "fit")]) == []


def test_finalist_hydration_returns_copied_job_with_complete_description():
    base = _hit_to_job(hit(profile="short profile"))
    html = """
    <div data-testid="job-section-description">
      <p>Own the Italian market, revenue, team, partnerships and P&amp;L.</p>
    </div>
    """
    session = DetailSession(html)
    preparer = WttjFinalistPreparer(
        prefilter_config={"max_age_days": 999},
        config={"hydrate_delay_sec": 0},
        session=session,
    )
    final = preparer([ScoredJob(base, 8, "fit", "fit")])
    assert len(final) == 1
    assert final[0] is not base
    assert "Italian market" in final[0].summary
    assert base.summary == "short profile"
