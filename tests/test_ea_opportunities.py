from __future__ import annotations

import re
from datetime import datetime, timezone
from unittest.mock import Mock

import pytest

from src.sources.base import deadline_has_passed
from src.sources.ea_opportunities import (
    API_URL, EAOpportunitiesSource, _geo_matches,
)


CITY_RE = re.compile(r"\b(Switzerland|Italy|Zurich|Milan|Berlin)\b", re.I)
ALLOWED = {"Remote", "Europe (excluding UK)"}


def matches(tags, location=""):
    return _geo_matches(
        tags, location, include_continents=ALLOWED, city_re=CITY_RE
    )


def test_bare_and_global_remote_are_eligible():
    assert matches(["Remote"], "Remote")
    assert matches(["Remote", "Global"], "Remote, Global")


def test_region_restricted_remote_is_not_treated_as_global():
    assert not matches(["Remote", "USA"], "Remote (US)")
    assert not matches(["Remote", "Asia", "India"], "Bhopal, India")
    assert not matches(["Remote", "South America"], "Brazil / Remote")


def test_allowed_europe_or_target_city_still_matches():
    assert matches(["Remote", "Europe (excluding UK)"], "Remote")
    assert matches(["Germany"], "Berlin, Germany")


def test_expired_deadline_is_rejected_but_future_and_missing_are_kept():
    now = datetime(2026, 9, 14, 12, tzinfo=timezone.utc)

    assert deadline_has_passed("2026-09-11", now=now)
    assert not deadline_has_passed("2026-09-14", now=now)
    assert not deadline_has_passed("2026-09-25", now=now)
    assert not deadline_has_passed(None, now=now)


@pytest.mark.parametrize('payload', [{'changed': 'schema'}, [None]])
def test_invalid_opportunities_payload_is_a_source_failure(monkeypatch, payload):
    response = Mock(json=Mock(return_value=payload))
    monkeypatch.setattr('src.sources.ea_opportunities.requests.get', Mock(return_value=response))
    with pytest.raises(RuntimeError, match='invalid opportunities payload'):
        EAOpportunitiesSource({}).fetch()


def test_api_fetch_applies_deadline_type_geography_and_identity(monkeypatch):
    base = {
        'id': 'rec-good', 'title': 'Operations Manager',
        'opportunityTypes': ['Full-time'], 'locationFilter': ['Remote'],
        'location': 'Remote', 'organizations': [{'name': 'Impact Org'}],
        'description': 'Lead programmes and develop the team.',
        'applicationLink': 'https://example.com/jobs/ops',
        'createdAt': '2026-11-01T12:00:00.000Z',
        'applicationDeadline': '2099-01-01',
    }
    ops = [base, {**base, 'id': 'expired', 'applicationDeadline': '2000-01-01'},
           {**base, 'id': 'volunteer', 'opportunityTypes': ['Volunteer']},
           {**base, 'id': 'us-only', 'locationFilter': ['Remote', 'USA'],
            'location': 'Remote (US)'}]
    response = Mock(json=Mock(return_value=ops))
    get = Mock(return_value=response)
    monkeypatch.setattr('src.sources.ea_opportunities.requests.get', get)
    jobs = EAOpportunitiesSource({
        'include_continents': list(ALLOWED),
        'search_scope': {'countries': ['Italy'], 'aliases': ['Remote', 'Europe']},
    }).fetch()
    assert get.call_args.args == (API_URL,)
    assert get.call_args.kwargs['headers']['Accept'] == 'application/json'
    response.raise_for_status.assert_called_once()
    assert len(jobs) == 1
    assert jobs[0].external_id == 'rec-good'
    assert jobs[0].employer == 'Impact Org'
    assert jobs[0].url == base['applicationLink']
    assert jobs[0].posted_at.year == 2026
