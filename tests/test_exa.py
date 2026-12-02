from types import SimpleNamespace

from src.sources.exa import _result_to_job


def test_workable_id_url_uses_company_field_and_exact_role_title():
    result = SimpleNamespace(
        url="https://apply.workable.com/j/EA80002A29",
        title="Digital Innovation Programme Lead at John-paul-4",
        text=(
            "# Digital Innovation Programme Lead at John-paul-4\n\n"
            "- **Company:** John-paul-4\n"
            "- **Location:** Dublin, Ireland\n\n"
            "# Description\nLead digital innovation programmes."
        ),
        published_date="2026-09-03",
    )

    job = _result_to_job(result)

    assert job is not None
    assert job.title == "Digital Innovation Programme Lead"
    assert job.employer == "John Paul"


def test_exa_title_fallback_splits_plain_at_separator():
    result = SimpleNamespace(
        url="https://jobs.lever.co/acme/role-1",
        title="Program Director at Acme",
        text="No markdown heading here.",
        published_date="2026-09-03",
    )

    job = _result_to_job(result)

    assert job is not None
    assert job.title == "Program Director"
    assert job.employer == "Acme"
