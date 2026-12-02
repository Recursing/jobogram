from __future__ import annotations

from src.sources.eighty_thousand_hours import EightyThousandHoursSource


class FakeResponse:
    def raise_for_status(self):
        return None

    def json(self):
        return [{
            "title": "Research Operations Lead",
            "url_external": "https://example.com/apply",
            "posted_at": "2026-09-01T00:00:00Z",
            "description_short": "Lead the research hub.",
            "salary_min": 58111.48153222551,
            "salary_max": 69733.7778386706,
            "tags_country": [{"name": "Netherlands"}],
            "tags_city": [{"name": "Amsterdam"}],
            "tags_role_type": [{"name": "Full-time"}],
            "tags_location_type": [],
            "tags_area": [],
            "tags_skill": [],
            "tags_exp_required": [{"name": "Junior (1-4 years experience)"}],
            "post": {
                "id_external_80_000_hours": "rec1",
                "company": {"name": "Safe AI Netherlands"},
            },
        }]


def test_uses_original_salary_and_experience_tags_not_normalized_numbers(monkeypatch):
    monkeypatch.setattr(
        "src.sources.eighty_thousand_hours.requests.get",
        lambda *args, **kwargs: FakeResponse(),
    )
    monkeypatch.setattr(
        "src.sources.eighty_thousand_hours._fetch_original_salaries",
        lambda: {"rec1": "€50,000 - €60,000"},
    )
    source = EightyThousandHoursSource({
        "search_scope": {"countries": ["Netherlands"], "cities": []},
    })

    jobs = source.fetch()

    assert len(jobs) == 1
    assert jobs[0].salary == "€50,000 - €60,000"
    assert "Junior (1-4 years experience)" in jobs[0].tags


def test_skips_roles_after_their_deadline(monkeypatch):
    response = FakeResponse()
    original_json = response.json
    response.json = lambda: [dict(original_json()[0], closes_at="2020-01-01")]
    monkeypatch.setattr(
        "src.sources.eighty_thousand_hours.requests.get",
        lambda *args, **kwargs: response,
    )
    monkeypatch.setattr(
        "src.sources.eighty_thousand_hours._fetch_original_salaries", lambda: {},
    )

    jobs = EightyThousandHoursSource({
        "search_scope": {"countries": ["Netherlands"], "cities": []},
    }).fetch()

    assert jobs == []
