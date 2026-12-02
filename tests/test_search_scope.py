from __future__ import annotations

from src.main import build_sources
from src.sources.base import location_pattern, probably_good_locations


def test_shared_scope_builds_location_matcher():
    config = {
        "search_scope": {
            "countries": ["Switzerland"],
            "cities": ["Milan"],
            "aliases": ["Remote"],
        }
    }

    matcher = location_pattern(config)

    assert matcher.search("Zurich, Switzerland")
    assert matcher.search("Milan, Italy")
    assert matcher.search("Remote Europe")
    assert not matcher.search("London, UK")


def test_shared_scope_translates_to_probably_good_facets():
    locations = probably_good_locations({
        "search_scope": {"countries": ["Switzerland", "Italy"]},
    })

    assert locations == [
        "[country] Switzerland", "[country] Italy",
        "[remote] Remote, Global", "[remote] Remote, Europe",
        "[remote] Remote, Switzerland", "[remote] Remote, Italy",
    ]


def test_build_sources_injects_one_scope_into_source_adapters():
    scope = {"countries": ["Italy"], "cities": ["Milan"], "aliases": ["Remote"]}
    sources = build_sources({
        "search_scope": scope,
        "sources": {
            "eighty_thousand_hours": {"enabled": True},
            "ea_opportunities": {"enabled": True},
            "wttj": {"enabled": True},
            "probably_good": {"enabled": True},
            "ats": {"enabled": True},
            "arbeitnow": {"enabled": True},
        },
    })

    assert len(sources) == 6
    assert all(source.config["search_scope"] == scope for source in sources)


def test_build_sources_gives_global_jobs_the_shared_prefilter():
    prefilter = {"max_age_days": 14, "reject_wrong_function": True}

    [source] = build_sources({
        "search_scope": {},
        "prefilter": prefilter,
        "sources": {"global_jobs": {"enabled": True}},
    })

    assert source.config["prefilter"] == prefilter
