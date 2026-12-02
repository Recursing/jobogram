from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from src import main
from src.feedback import write_run_packet
from src.main import post_all
from src.models import Job, ScoredJob
from src.store import Store


class FakeStore:
    marked: list[tuple[Job, int | None]] = []

    def mark_posted(self, job: Job, score: int | None, **kwargs):
        self.marked.append((job, score))


def make_scored(reason: str = "(scorer error)", external_id: str = "1") -> ScoredJob:
    job = Job(
        source="test",
        external_id=external_id,
        title="Head of Sustainability",
        employer="Climate Co",
        location="Zurich",
        is_remote=False,
        url=f"https://example.com/{external_id}",
        board_url=None,
        posted_at=None,
        summary="Lead sustainability strategy.",
    )
    return ScoredJob(job=job, score=0, headline=job.title, reason=reason)


def test_post_all_returns_actual_successes(monkeypatch):
    monkeypatch.setattr("src.main.time.sleep", lambda _seconds: None)
    first = make_scored(reason="ok", external_id="1")
    second = make_scored(reason="ok", external_id="2")

    class PartiallyFailingTelegram:
        calls = 0

        def send_message(self, text: str, **kwargs):
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("telegram down")
            return {"message_id": 2}

    store = FakeStore()
    store.marked = []

    posted = post_all([first, second], telegram=PartiallyFailingTelegram(), store=store)

    assert posted == [second]
    assert [job.external_id for job, _score in store.marked] == ["2"]


@pytest.mark.parametrize(
    ("scenario", "expected_text", "expected_error"),
    [
        ("weekly_cap", "weekly target of 10 jobs", None),
        ("exceptional", "Job Digest this week", None),
        ("exceptional_explicit_cap", "job limit for this run is zero", None),
        ("carryover", "Job Digest this week", None),
        ("no_matches", "No new jobs met the posting criteria", None),
        ("no_candidates", "No new jobs met the posting criteria", None),
        ("run_cap", "job limit for this run is zero", None),
        ("posted", "Job Digest this week", None),
        ("source_failure", None, "test: source unavailable"),
        ("scoring_failure", None, "codex scoring errors"),
        ("job_delivery_failure", None, "telegram job delivery failed: 1"),
        ("digest_failure", None, "telegram digest delivery failed"),
    ],
)
def test_cli_reports_empty_success_and_records_delivery_failures(
    tmp_path, monkeypatch, scenario, expected_text, expected_error,
):
    config_path = tmp_path / "config.toml"
    config_path.write_text(
        '[run]\nthreshold = 7\njob_cap = 10\nexploration_cap = 0\n'
        '[scoring]\nscreen_model = "screen"\nfinal_model = "final"\n'
        '[prefilter]\nmax_age_days = 30\n'
        f'[feedback]\ndir = {json.dumps(str(tmp_path / "packets"))}\n',
        encoding="utf-8",
    )
    db_path = tmp_path / "state.db"
    store = Store(db_path)
    candidate = make_scored(reason="fit")
    if scenario == "carryover":
        candidate.job = replace(
            candidate.job, posted_at=datetime.now(timezone.utc) - timedelta(days=35),
        )
    if scenario in {"weekly_cap", "exceptional"}:
        # Reproduce Friday after an earlier run used all ten weekly slots.
        for i in range(10):
            store.mark_posted(
                make_scored(external_id=f"earlier-{i}").job,
                score=8, tg_message_id=100 + i,
            )
    score = 4 if scenario == "no_matches" else 8
    if scenario.startswith("exceptional"):
        score = 9
    reason = "(scorer error: unavailable)" if scenario == "scoring_failure" else "fit"
    scored = ScoredJob(
        job=candidate.job, score=score, headline=candidate.job.title, reason=reason,
    )
    if scenario == "carryover":
        write_run_packet(
            path=tmp_path / "packets", scorer="codex", screen_model="screen",
            final_model="final", threshold=7, screened=[scored],
            final_scored=[scored], posted=[], source_errors=[],
        )
    source_errors = ["test: source unavailable"] if scenario == "source_failure" else []
    jobs = [] if scenario == "no_candidates" else [candidate.job]
    monkeypatch.setattr(main, "build_sources", lambda _cfg: [])
    monkeypatch.setattr(main, "fetch_all", lambda _sources: (jobs, source_errors))
    monkeypatch.setattr(main, "cascaded_score", lambda jobs, **kwargs: (
        [scored] if jobs else [], [scored] if jobs else [],
    ))
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "test-chat")
    messages = []

    class FakeTelegram:
        chat_id = "test-chat"

        def __init__(self, _token, _chat_id):
            pass

        def send_message(self, text, **kwargs):
            if scenario == "job_delivery_failure":
                raise RuntimeError("Telegram unavailable")
            if scenario == "digest_failure" and not kwargs.get("reply_markup"):
                raise RuntimeError("Digest unavailable")
            messages.append(text)
            return {"message_id": 200 + len(messages)}

    monkeypatch.setattr(main, "TelegramClient", FakeTelegram)
    args = ["--config", str(config_path), "--db", str(db_path), "--no-feedback-packet"]
    if scenario in {"run_cap", "exceptional_explicit_cap"}:
        args.extend(["--cap", "0"])
    rc = main.cli(args)

    with store._conn() as conn:
        ended_at, errors = conn.execute(
            "SELECT ended_at, errors FROM runs ORDER BY run_id DESC LIMIT 1"
        ).fetchone()
    assert ended_at is not None
    assert rc == (1 if expected_error else 0)
    if expected_error:
        assert expected_error in errors
        assert not any("Search completed" in message for message in messages)
    else:
        assert errors is None
        assert expected_text in messages[-1]
        assert len(messages) == (
            2 if scenario in {"posted", "exceptional", "carryover"} else 1
        )
    if scenario == "weekly_cap":
        assert store.count_posted_since(main.current_week_start_ts()) == 10
        assert not store.is_seen(candidate.job)
    if scenario == "exceptional":
        assert store.count_posted_since(main.current_week_start_ts()) == 11
        assert store.was_delivered(candidate.job)
    if scenario == "carryover":
        assert store.was_delivered(candidate.job)
