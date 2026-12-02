from bs4 import BeautifulSoup

from src.models import Job
from src.sources.jobs_ch import JobsChSource, _extract_card_fields


def test_jobs_ch_new_badge_is_not_part_of_employer():
    card = BeautifulSoup(
        """
        <div><span>1 day ago</span><span>Head of Commercial Strategy</span>
        <span>Place of work</span><span>:</span><span>Zurich</span>
        <span>On AG</span><span>New</span></div>
        """,
        "lxml",
    ).div

    fields, employer, age = _extract_card_fields(card, "Head of Commercial Strategy")

    assert fields["Place of work"] == "Zurich"
    assert employer == "On AG"
    assert age == "1 day ago"


def test_jobs_without_a_full_description_are_excluded_and_reported(monkeypatch):
    job = Job(
        source="jobs-ch", external_id="abc12345", title="Operations Lead",
        employer="Org", location="Zurich", is_remote=False,
        url="https://jobs.ch/en/vacancies/detail/abc12345/", board_url=None,
        posted_at=None, summary="",
    )
    source = JobsChSource({
        "queries": ["operations"], "max_pages_per_query": 1,
        "detail_delay_sec": 0,
    })
    monkeypatch.setattr(source, "_fetch_page", lambda *_args: [job])
    monkeypatch.setattr("src.sources.jobs_ch.time.sleep", lambda _seconds: None)
    monkeypatch.setattr(
        "src.sources.jobs_ch._fetch_detail_description",
        lambda _url: (_ for _ in ()).throw(TimeoutError("blocked")),
    )

    assert source.fetch() == []
    assert source.errors == [
        "1 detail page(s) unavailable; excluded before scoring"
    ]
