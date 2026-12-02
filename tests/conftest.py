import pytest


@pytest.fixture(autouse=True)
def configure_test_environment(monkeypatch):
    monkeypatch.setenv("TELEGRAM_CANDIDATE_ID", "100001")
    monkeypatch.setenv("TELEGRAM_MAINTAINER_ID", "100002")
    monkeypatch.setenv("EIGHTY_THOUSAND_HOURS_ALGOLIA_KEY", "fixture-key")
    monkeypatch.setenv("PROBABLY_GOOD_ALGOLIA_KEY", "fixture-key")
    monkeypatch.setenv("WTTJ_ALGOLIA_KEY", "fixture-key")
    monkeypatch.delenv("JOB_DIGEST_PROFILE", raising=False)
