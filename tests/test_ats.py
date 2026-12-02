from __future__ import annotations

from src.models import Job
from src.sources.ats import ATSSource, _FETCHERS, _ashby, _greenhouse
from src.sources.base import location_pattern


CONFIG = {
    "search_scope": {
        "countries": ["Germany", "Ireland", "France"],
        "cities": ["Munich", "Dublin", "Paris"],
        "aliases": ["Remote", "Europe", "EU", "EMEA"],
    }
}


class Response:
    def __init__(self, data):
        self._data = data

    def raise_for_status(self):
        return None

    def json(self):
        return self._data


def test_source_fetches_with_full_config_and_applies_display_name(monkeypatch):
    calls = []

    def fake_fetcher(slug, location_re, timeout, config):
        calls.append((slug, timeout, config, bool(location_re.search("Dublin"))))
        return [Job(
            source="ats-ashby", external_id="org/1", title="Strategy Lead",
            employer="Unreadableorgslug", location="Dublin", is_remote=False,
            url="https://example.com/1", board_url="https://example.com/1",
            posted_at=None, summary="Lead strategy.",
        )]

    monkeypatch.setitem(_FETCHERS, "ashby", fake_fetcher)
    config = {
        **CONFIG,
        "timeout_sec": 17,
        "boards": [{"ats": "ashby", "slug": "org", "name": "Readable Org"}],
    }

    [job] = ATSSource(config).fetch()

    assert job.employer == "Readable Org"
    assert calls == [("org", 17, config, True)]


def test_source_retries_one_transient_company_failure(monkeypatch):
    calls = []

    def flaky_fetcher(slug, location_re, timeout, config):
        calls.append(slug)
        if len(calls) == 1:
            raise TimeoutError("temporary timeout")
        return []

    monkeypatch.setitem(_FETCHERS, "greenhouse", flaky_fetcher)
    source = ATSSource({
        **CONFIG,
        "boards": [{"ats": "greenhouse", "slug": "givedirectly"}],
    })

    assert source.fetch() == []
    assert calls == ["givedirectly", "givedirectly"]


def test_source_records_a_company_failure_after_retry(monkeypatch):
    monkeypatch.setitem(
        _FETCHERS, "greenhouse",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(TimeoutError("offline")),
    )
    source = ATSSource({
        **CONFIG,
        "boards": [{"ats": "greenhouse", "slug": "important-org"}],
    })

    assert source.fetch() == []
    assert source.errors == [
        "greenhouse/important-org failed after retry: offline"
    ]


def test_ashby_rejects_us_remote_secondary(monkeypatch):
    jobs = [{
        "id": "us-only",
        "title": "Operations Lead",
        "location": "San Francisco",
        "address": {"postalAddress": {"addressCountry": "United States"}},
        "secondaryLocations": [{
            "location": "US - Remote",
            "address": {"postalAddress": {"addressCountry": "United States"}},
        }],
    }]
    monkeypatch.setattr("src.sources.ats.requests.get", lambda *a, **k: Response({"jobs": jobs}))

    assert _ashby("openai", location_pattern(CONFIG), 20, CONFIG) == []


def test_ashby_accepts_allowed_and_global_locations(monkeypatch):
    jobs = [
        {"id": "eu", "title": "Strategy", "location": "Munich, Germany"},
        {"id": "global", "title": "Operations", "location": "Remote - Global"},
    ]
    monkeypatch.setattr("src.sources.ats.requests.get", lambda *a, **k: Response({"jobs": jobs}))

    assert [job.external_id for job in _ashby("org", location_pattern(CONFIG), 20, CONFIG)] == [
        "org/eu", "org/global",
    ]


def test_ashby_displays_matching_secondary_location(monkeypatch):
    jobs = [{
        "id": "multi-location",
        "title": "Strategy",
        "location": "San Francisco",
        "address": {"postalAddress": {"addressCountry": "United States"}},
        "secondaryLocations": [{
            "location": "Dublin, Ireland",
            "address": {"postalAddress": {"addressCountry": "Ireland"}},
        }],
    }]
    monkeypatch.setattr("src.sources.ats.requests.get", lambda *a, **k: Response({"jobs": jobs}))

    [job] = _ashby("openai", location_pattern(CONFIG), 20, CONFIG)
    assert job.location == "Dublin, Ireland"


def test_greenhouse_rejects_remote_friendly_us_location(monkeypatch):
    jobs = [
        {"id": 1, "title": "US role", "location": {"name": "Remote-Friendly | San Francisco"}},
        {"id": 2, "title": "EU role", "location": {"name": "Remote-Friendly | Dublin"}},
        {"id": 3, "title": "Global role", "location": {"name": "Remote"}},
    ]
    monkeypatch.setattr("src.sources.ats.requests.get", lambda *a, **k: Response({"jobs": jobs}))

    assert [job.external_id for job in _greenhouse("anthropic", location_pattern(CONFIG), 20, CONFIG)] == [
        "anthropic/2", "anthropic/3",
    ]
