from __future__ import annotations

from src.main import mark_scored_seen, scoring_error_summary
from src.models import Job, ScoredJob
from src.store import Store


def make_job(external_id: str) -> Job:
    return Job(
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


def test_scorer_error_jobs_can_be_left_unseen(tmp_path):
    store = Store(tmp_path / "state.db")
    ok = ScoredJob(job=make_job("ok"), score=4, headline="ok", reason="weak")
    failed = ScoredJob(
        job=make_job("failed"),
        score=0,
        headline="failed",
        reason="(scorer error)",
    )

    mark_scored_seen(store=store, screened=[ok, failed], final_scored=[])

    assert store.is_seen(ok.job)
    assert not store.is_seen(failed.job)


def test_qualifying_unposted_jobs_can_be_left_unseen(tmp_path):
    store = Store(tmp_path / "state.db")
    high = ScoredJob(job=make_job("high"), score=8, headline="high", reason="fit")

    mark_scored_seen(
        store=store, screened=[high], final_scored=[high],
        retryable={("test", "high")},
    )

    assert not store.is_seen(high.job)


def test_scorer_errors_have_one_compact_durable_summary():
    failed = ScoredJob(
        job=make_job("failed"), score=0, headline="failed",
        reason="(scorer error: model unavailable)",
    )
    ok = ScoredJob(job=make_job("ok"), score=6, headline="ok", reason="fit")

    assert scoring_error_summary([failed, ok], [failed]) == (
        "codex scoring errors: screen=1, final=1"
    )
    assert scoring_error_summary([ok], [ok]) is None
