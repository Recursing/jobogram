from __future__ import annotations

import re
import json
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from src.sources.base import deadline_has_passed
from src.sources.ea_opportunities import (
    EAOpportunitiesSource, _geo_matches, _opportunities_from_html,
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


def flight_html(opportunities):
    record = '5b:' + json.dumps([
        '$', '$L5a', None, {'opportunities': opportunities},
    ]) + '\n'
    # Split inside a JSON string, as Next's streaming transport may do.
    middle = record.index('opportunities') + 5
    return '<html>' + ''.join(
        '<script>self.__next_f.push(' + json.dumps([1, chunk]) + ')</script>'
        for chunk in ['2:I[12,[],"default"]\n' + record[:middle], record[middle:]]
    ) + '</html>'


def test_streamed_props_preserve_escaped_text_and_split_chunks():
    opportunities = [{
        'id': 'rec-test', 'title': 'Operations "lead"',
        'description': 'Responsibilities\nQualifications: English. Zürich.',
    }]
    assert _opportunities_from_html(flight_html(opportunities)) == opportunities


def test_legacy_json_accepts_attribute_order_and_empty_board():
    html = '<script type="application/json" nonce="x" id="__NEXT_DATA__">'
    html += json.dumps({'props': {'pageProps': {'opportunities': []}}})
    assert _opportunities_from_html(html + '</script>') == []


@pytest.mark.parametrize('html', [
    '<html>Site challenge</html>',
    '<script id="__NEXT_DATA__">{"props":{"pageProps":{}}}</script>',
    flight_html({'changed': 'schema'}),
    flight_html([None]),
])
def test_missing_or_changed_payload_is_a_failure(html):
    with pytest.raises(RuntimeError):
        _opportunities_from_html(html)


def test_streamed_fetch_applies_deadline_type_geography_and_identity(monkeypatch):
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
    monkeypatch.setattr('src.sources.ea_opportunities.requests.get',
                        lambda *a, **kw: SimpleNamespace(
                            text=flight_html(ops), raise_for_status=lambda: None))
    jobs = EAOpportunitiesSource({
        'include_continents': list(ALLOWED),
        'search_scope': {'countries': ['Italy'], 'aliases': ['Remote', 'Europe']},
    }).fetch()
    assert len(jobs) == 1
    assert jobs[0].external_id == 'rec-good'
    assert jobs[0].employer == 'Impact Org'
    assert jobs[0].url == base['applicationLink']
    assert jobs[0].posted_at.year == 2026
