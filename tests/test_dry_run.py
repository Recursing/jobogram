from __future__ import annotations

from datetime import datetime, timezone

from src import main
from src.models import Job, ScoredJob


def make_job(**overrides) -> Job:
    base = dict(
        source="test",
        external_id="good",
        title="Head of Innovation",
        employer="Climate Co",
        location="Athens, Greece",
        is_remote=False,
        url="https://example.com/good",
        board_url=None,
        posted_at=datetime.now(timezone.utc),
        summary="Lead strategic innovation in English.",
    )
    base.update(overrides)
    return Job(**base)


def write_config(path):
    path.write_text(
        """
[run]
threshold = 6
job_cap = 16

[scoring]
screen_model = "gpt-6-luna"
final_model = "gpt-6.2-sol"
screen_threshold = 5

[prefilter]
max_age_days = 14
reject_wrong_function = true
reject_junior = true
reject_blocker_languages = true
reject_big_consulting = true
""".lstrip(),
        encoding="utf-8",
    )


def test_dry_run_does_not_create_or_write_state_db(tmp_path, monkeypatch, capsys):
    config_path = tmp_path / "config.toml"
    db_path = tmp_path / "state.db"
    write_config(config_path)

    good = make_job()
    rejected = make_job(
        external_id="old",
        title="Head of Sustainability",
        url="https://example.com/old",
        posted_at=datetime(2020, 1, 1, tzinfo=timezone.utc),
    )

    monkeypatch.setattr(main, "build_sources", lambda cfg: [])
    monkeypatch.setattr(main, "fetch_all", lambda sources: ([good, rejected], []))

    def fake_score(jobs, **kwargs):
        return (
            [ScoredJob(job=j, score=7, headline=j.title, reason="fit") for j in jobs],
            [ScoredJob(job=j, score=7, headline=j.title, reason="fit") for j in jobs],
        )

    monkeypatch.setattr(main, "cascaded_score", fake_score)
    rc = main.cli([
        "--config", str(config_path),
        "--db", str(db_path),
        "--dry-run",
    ])

    assert rc == 0
    assert "DRY RUN" in capsys.readouterr().out
    assert not db_path.exists()


def test_fetch_all_preserves_partial_source_failures_in_run_errors():
    class PartialSource:
        name = "multi"
        errors = ["one query timed out"]

        def fetch(self):
            return [make_job()]

    jobs, errors = main.fetch_all([PartialSource()])

    assert len(jobs) == 1
    assert errors == ["multi: one query timed out"]


def test_fetch_all_retries_a_whole_source_failure_once():
    class FlakySource:
        name = "critical"
        errors = []
        calls = 0

        def fetch(self):
            self.calls += 1
            if self.calls == 1:
                raise TimeoutError("temporary outage")
            return [make_job()]

    source = FlakySource()
    jobs, errors = main.fetch_all([source])

    assert len(jobs) == 1
    assert source.calls == 2
    assert errors == []


def test_dry_run_reports_partial_failure_without_writing_state(tmp_path, monkeypatch):
    config_path = tmp_path / 'config.toml'
    db_path = tmp_path / 'state.db'
    write_config(config_path)
    monkeypatch.setattr(main, 'build_sources', lambda cfg: [])
    monkeypatch.setattr(main, 'fetch_all', lambda sources: ([], ['ea-opps: bad payload']))
    assert main.cli(['--config', str(config_path), '--db', str(db_path), '--dry-run']) == 1
    assert not db_path.exists()
