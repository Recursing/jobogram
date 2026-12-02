from __future__ import annotations

from pathlib import Path

from dataclasses import replace
from datetime import datetime, timezone

from src.main import (
    _is_ea_aligned,
    _posting_sort_key,
    apply_prefilter,
    current_week_start_ts,
    eligible_for_posting,
    resolve_config_path,
    select_keepers_for_run,
    try_acquire_run_lock,
)
from src.models import Job, ScoredJob


def test_current_week_start_ts_uses_monday_utc():
    now = datetime(2026, 6, 27, 15, 30, tzinfo=timezone.utc)
    start = datetime.fromtimestamp(current_week_start_ts(now), tz=timezone.utc)

    assert start == datetime(2026, 6, 22, 0, 0, tzinfo=timezone.utc)


def make_scored(
    external_id: str, *, score: int = 8, location: str = "Zurich",
    employer: str = "Climate Co", summary: str = "Lead sustainability strategy.",
    source: str = "test", posted_at: datetime | None = None,
) -> ScoredJob:
    job = Job(
        source=source,
        external_id=external_id,
        title="Head of Sustainability",
        employer=employer,
        location=location,
        is_remote=False,
        url=f"https://example.com/{external_id}",
        board_url=None,
        posted_at=posted_at,
        summary=summary,
    )
    return ScoredJob(job=job, score=score, headline=job.title, reason="fit")


def test_select_keepers_respects_per_run_job_cap():
    keepers = [make_scored(str(i)) for i in range(10)]

    out = select_keepers_for_run(
        keepers,
        job_cap=3,
        top_n=None,
    )

    assert len(out) == 3


def test_select_keepers_top_n_still_respects_job_cap():
    keepers = [make_scored(str(i)) for i in range(10)]

    out = select_keepers_for_run(
        keepers,
        job_cap=4,
        top_n=8,
    )

    assert len(out) == 4


def test_equal_score_geographies_are_ordered_only_by_recency():
    keepers = [
        make_scored(
            "ch", location="Zurich",
            posted_at=datetime(2026, 6, 1, tzinfo=timezone.utc),
        ),
        make_scored(
            "nl", location="Amsterdam, Netherlands",
            posted_at=datetime(2026, 6, 2, tzinfo=timezone.utc),
        ),
        make_scored(
            "it", location="Milan",
            posted_at=datetime(2026, 6, 3, tzinfo=timezone.utc),
        ),
    ]

    assert [s.job.external_id for s in sorted(keepers, key=_posting_sort_key)] == [
        "it", "nl", "ch",
    ]


def test_freshness_prioritizes_equal_fits_without_promoting_weaker_jobs():
    jobs = [
        make_scored("old-excellent", score=9, posted_at=datetime(2026, 9, 10, tzinfo=timezone.utc)),
        make_scored("recent-good", score=8, posted_at=datetime(2026, 10, 1, tzinfo=timezone.utc)),
        make_scored("old-good", score=8, posted_at=datetime(2026, 9, 20, tzinfo=timezone.utc)),
    ]

    assert [s.job.external_id for s in sorted(jobs, key=_posting_sort_key)] == [
        "old-excellent", "recent-good", "old-good",
    ]


def test_deferred_jobs_bypass_age_only():
    old = make_scored("old", posted_at=datetime(2020, 1, 1, tzinfo=timezone.utc)).job
    blocked = make_scored("blocked", posted_at=old.posted_at).job
    blocked = replace(blocked, title="Software Engineer")
    new_discovery = make_scored("new-discovery", posted_at=old.posted_at).job

    kept, rejected = apply_prefilter(
        [old, blocked, new_discovery],
        {"max_age_days": 30, "reject_wrong_function": True},
        deferred={(old.source, old.external_id), (blocked.source, blocked.external_id)},
    )

    assert kept == [old]
    assert [(job.external_id, reason) for job, reason in rejected] == [
        ("blocked", "tech-ic-title"), ("new-discovery", "age>30d"),
    ]


def test_select_keepers_reserves_one_slot_for_qualifying_ea_role():
    keepers = [
        make_scored("ordinary-1", score=9),
        make_scored("ordinary-2", score=8),
        make_scored(
            "ea", score=7, employer="Effective Altruism Switzerland",
            summary="Lead the EA ecosystem and high-impact grantmaking strategy.",
        ),
    ]

    out = select_keepers_for_run(keepers, job_cap=2, top_n=None)

    assert [s.job.external_id for s in out] == ["ordinary-1", "ea"]


def test_ea_slot_does_not_promote_below_quality_floor():
    keepers = [
        make_scored("ordinary", score=8),
        make_scored("ea", score=6, employer="Open Philanthropy"),
    ]

    assert select_keepers_for_run(keepers, job_cap=1, top_n=None)[0].job.external_id == "ordinary"


def test_single_slot_run_keeps_absolute_top_job():
    keepers = [
        make_scored("ordinary", score=9),
        make_scored("ea", score=7, employer="Open Philanthropy"),
    ]

    assert select_keepers_for_run(keepers, job_cap=1, top_n=None)[0].job.external_id == "ordinary"


def test_ea_detection_does_not_treat_generic_impact_as_ea():
    assert not _is_ea_aligned(make_scored("impact").job)
    assert _is_ea_aligned(
        make_scored("givewell", employer="GiveWell", summary="Foundation strategy.").job
    )


def test_curated_impact_sources_are_recognized_for_reserved_slot():
    for source in ("80k", "pg", "ea-opps"):
        assert _is_ea_aligned(
            make_scored(source, source=source, employer="Impact Org").job
        )


def test_resolve_config_path_anchors_relative_paths_to_project_root():
    path = resolve_config_path("feedback/runs")

    assert path.is_absolute()
    assert path == Path(__file__).resolve().parents[1] / "feedback" / "runs"


def test_posting_candidates_include_only_a_small_exploration_sample():
    jobs = [
        make_scored("great", score=8, employer="Great Co"),
        make_scored("good", score=7, employer="Good Co"),
        make_scored("maybe-1", score=6, employer="Maybe One"),
        make_scored("maybe-2", score=6, employer="Maybe Two"),
        make_scored("maybe-3", score=6, employer="Maybe Three"),
        make_scored("weak", score=5, employer="Weak Co"),
    ]

    out = eligible_for_posting(
        jobs, threshold=7, exploration_floor=6, exploration_cap=2,
    )

    assert [job.job.external_id for job in out] == [
        "great", "good", "maybe-1", "maybe-2",
    ]


def test_manual_top_n_does_not_include_exploration_jobs():
    out = eligible_for_posting(
        [make_scored("maybe", score=6)],
        threshold=7, exploration_floor=6, exploration_cap=2,
        allow_exploration=False,
    )

    assert out == []


def test_job_run_lock_prevents_overlapping_runs(tmp_path):
    path = tmp_path / ".job-digest-run.lock"
    first = try_acquire_run_lock(path)
    second = try_acquire_run_lock(path)

    assert first is not None
    assert second is None

    first.close()
    assert try_acquire_run_lock(path) is not None


def test_job_run_lock_can_wait_for_a_short_refresh(tmp_path, monkeypatch):
    path = tmp_path / ".job-digest-run.lock"
    first = try_acquire_run_lock(path)
    assert first is not None
    monkeypatch.setattr("src.main.time.sleep", lambda _seconds: first.close())

    second = try_acquire_run_lock(path, wait_sec=1)

    assert second is not None
    second.close()
