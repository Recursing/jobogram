from __future__ import annotations

import os

import feedparser
import pytest
import requests

from src.sources.base import USER_AGENT, location_pattern
from src.sources.global_jobs import (
    FEED_URL, GlobalJobsSource, _detail, _location_matches, _title_and_location,
)


FEED = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel>
  <item>
    <title>Programme Strategy Manager job in Brussels, Belgium</title>
    <link>https://www.globaljobs.org/jobs/123-brussels-impact-org-programme-strategy-manager</link>
    <pubDate>Fri, 28 Aug 2026 00:00:00 +0000</pubDate>
    <description><![CDATA[Short excerpt]]></description>
  </item>
  <item>
    <title>Programme Strategy Manager job in Washington, D.C.</title>
    <link>https://www.globaljobs.org/jobs/456-washington-impact-org-programme-strategy-manager</link>
    <pubDate>Fri, 28 Aug 2026 00:00:00 +0000</pubDate>
    <description><![CDATA[<img alt="US Org" src="logo.png">Short excerpt]]></description>
  </item>
  <item>
    <title>Programme Strategy Manager job in Remote, New York</title>
    <link>https://www.globaljobs.org/jobs/789-new-york-impact-org-programme-strategy-manager</link>
    <pubDate>Fri, 28 Aug 2026 00:00:00 +0000</pubDate>
    <description><![CDATA[<img alt="US Org" src="logo.png">Short excerpt]]></description>
  </item>
</channel></rss>"""

DETAIL = """
<html><body>
  <div class="atlas-job-show-org">Impact Org</div>
  <a class="atlas-btn-gold" href="/apply/123">Apply Now</a>
  <div class="prose-job-description">
    <h2>Position description</h2>
    <p>Lead evidence-based programmes and manage strategic partnerships.</p>
    <p>Professional English is required.</p>
  </div>
</body></html>
"""


class Response:
    def __init__(self, *, content: bytes = b"", text: str = ""):
        self.content = content
        self.text = text

    def raise_for_status(self):
        return None


def test_fetch_filters_geography_before_hydrating_and_parses_full_detail(monkeypatch):
    calls = []
    sleeps = []

    def fake_get(url, **kwargs):
        calls.append((url, kwargs))
        if url == FEED_URL:
            return Response(content=FEED)
        return Response(text=DETAIL)

    monkeypatch.setattr("src.sources.global_jobs.requests.get", fake_get)
    monkeypatch.setattr("src.sources.global_jobs.time.sleep", sleeps.append)
    source = GlobalJobsSource({
        "search_scope": {
            "countries": ["Belgium"], "cities": [], "aliases": ["Remote"],
        },
        "detail_delay_sec": 0.25,
    })

    jobs = source.fetch()

    assert len(jobs) == 1
    assert len(calls) == 2
    assert sleeps == [0.25]
    assert jobs[0].external_id == "123"
    assert jobs[0].title == "Programme Strategy Manager"
    assert jobs[0].employer == "Impact Org"
    assert jobs[0].location == "Brussels, Belgium"
    assert jobs[0].posted_at.isoformat() == "2026-08-28T00:00:00+00:00"
    assert "Lead evidence-based programmes" in jobs[0].summary
    assert "Short excerpt" not in jobs[0].summary
    assert jobs[0].url == "https://www.globaljobs.org/apply/123"
    assert jobs[0].board_url.endswith("programme-strategy-manager")


def test_metadata_prefilter_avoids_detail_requests_without_a_title_allowlist(monkeypatch):
    feed = b"""<?xml version="1.0"?><rss version="2.0"><channel>
      <item>
        <title>Communications Assistant Traineeship job in Brussels, Belgium</title>
        <link>https://www.globaljobs.org/jobs/900-traineeship</link>
        <pubDate>Fri, 28 Aug 2026 00:00:00 +0000</pubDate>
      </item>
      <item>
        <title>Unusually Named Ecosystem Builder job in Brussels, Belgium</title>
        <link>https://www.globaljobs.org/jobs/901-ecosystem-builder</link>
        <pubDate>Fri, 28 Aug 2026 00:00:00 +0000</pubDate>
      </item>
    </channel></rss>"""
    calls = []

    def fake_get(url, **_kwargs):
        calls.append(url)
        if url == FEED_URL:
            return Response(content=feed)
        return Response(text=DETAIL)

    monkeypatch.setattr("src.sources.global_jobs.requests.get", fake_get)
    source = GlobalJobsSource({
        "search_scope": {"countries": ["Belgium"], "cities": [], "aliases": []},
        "prefilter": {
            "max_age_days": 0,
            "reject_junior": True,
            "reject_wrong_function": True,
        },
        "detail_delay_sec": 0,
    })

    jobs = source.fetch()

    assert [job.title for job in jobs] == ["Unusually Named Ecosystem Builder"]
    assert calls == [FEED_URL, "https://www.globaljobs.org/jobs/901-ecosystem-builder"]


@pytest.mark.parametrize(("location", "expected"), [
    ("Brussels, Belgium", True),
    ("Remote", True),
    ("Remote, Global", True),
    ("Remote, Spain", True),
    ("Remote, UK or Brussels, Belgium", True),
    ("Remote, New York", False),
    ("Remote, United Kingdom", False),
    ("Washington, D.C.", False),
])
def test_restricted_remote_must_include_an_allowed_region(location, expected):
    config = {
        "search_scope": {
            "countries": ["Belgium", "Spain"],
            "cities": ["Brussels"],
            "aliases": ["Remote", "Europe", "EU"],
        }
    }

    assert _location_matches(location, config, location_pattern(config)) is expected


def test_bad_or_empty_detail_fails_closed_without_losing_other_entries(monkeypatch):
    detail_calls = 0

    def fake_get(url, **_kwargs):
        nonlocal detail_calls
        if url == FEED_URL:
            return Response(content=FEED)
        detail_calls += 1
        return Response(text="<html><body>No job description</body></html>")

    monkeypatch.setattr("src.sources.global_jobs.requests.get", fake_get)
    source = GlobalJobsSource({
        "search_scope": {
            "countries": ["Belgium"], "cities": [], "aliases": ["Remote"],
        },
        "detail_delay_sec": 0,
    })

    assert source.fetch() == []
    assert detail_calls == 1


def test_detail_network_failure_fails_closed(monkeypatch):
    def fake_get(url, **_kwargs):
        if url == FEED_URL:
            return Response(content=FEED)
        raise requests.Timeout("detail timed out")

    monkeypatch.setattr("src.sources.global_jobs.requests.get", fake_get)
    source = GlobalJobsSource({
        "search_scope": {
            "countries": ["Belgium"], "cities": [], "aliases": ["Remote"],
        },
        "detail_delay_sec": 0,
    })

    assert source.fetch() == []


def test_title_parser_does_not_guess_location_without_feed_delimiter():
    assert _title_and_location("Head of Strategy job in Milan, Italy") == (
        "Head of Strategy", "Milan, Italy",
    )
    assert _title_and_location("Malformed listing") == ("Malformed listing", "")


@pytest.mark.skipif(
    os.environ.get("RUN_LIVE_GLOBAL_JOBS") != "1",
    reason="set RUN_LIVE_GLOBAL_JOBS=1 for the public-feed smoke test",
)
def test_live_feed_has_a_parseable_full_detail():
    headers = {"User-Agent": USER_AGENT, "Accept": "application/rss+xml,text/html"}
    response = requests.get(FEED_URL, headers=headers, timeout=30)
    response.raise_for_status()
    feed = feedparser.parse(response.content)
    entry = next(e for e in feed.entries if e.get("link"))

    title, location = _title_and_location(entry.get("title") or "")
    description, employer, _apply_url = _detail(
        entry["link"], headers=headers, timeout=30
    )

    assert len(feed.entries) > 20
    assert title and location
    assert len(description) > 200
    assert employer
