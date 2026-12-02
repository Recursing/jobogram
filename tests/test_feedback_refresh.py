from __future__ import annotations

import json

from src.feedback_refresh import _load_recent, refresh_recent_candidates
from src.models import Job, ScoredJob
from src.store import Store


def test_load_recent_candidates_deduplicates_run_packets(tmp_path):
    runs = tmp_path / "feedback" / "runs"
    runs.mkdir(parents=True)
    job = {
        "source": "wttj", "external_id": "1", "title": "Impact Director",
        "employer": "Good Co", "location": "Milan", "is_remote": False,
        "url": "https://example.test/1", "board_url": None,
        "posted_at": None, "summary": "Lead impact.", "salary": None, "tags": [],
    }
    payload = {"final_scored": [{"job": job}], "screen_near_misses": [{"job": job}]}
    (runs / "run-1.json").write_text(json.dumps(payload))

    loaded = _load_recent(runs, 40)
    assert len(loaded) == 1
    assert loaded[0].source == "wttj"


def test_load_recent_reserves_space_for_screened_out_jobs(tmp_path):
    runs = tmp_path / "feedback" / "runs"
    runs.mkdir(parents=True)

    def raw(external_id):
        return {
            "source": "80k", "external_id": external_id,
            "title": external_id, "employer": "Good Co", "location": "Remote",
            "is_remote": True, "url": f"https://example.test/{external_id}",
            "board_url": None, "posted_at": None, "summary": "Impact operations.",
            "salary": None, "tags": [],
        }

    (runs / "run-1.json").write_text(json.dumps({
        "screen_near_misses": [{"job": raw(f"screen-{i}")} for i in range(4)],
        "final_scored": [{"job": raw(f"final-{i}")} for i in range(8)],
    }))

    loaded = _load_recent(runs, 6)

    assert [job.external_id for job in loaded] == [
        "screen-0", "screen-1", "screen-2", "final-0", "final-1", "final-2",
    ]


def test_load_recent_candidates_skips_old_packet_when_job_date_is_unknown(tmp_path):
    runs = tmp_path / "feedback" / "runs"
    runs.mkdir(parents=True)
    job = {
        "source": "wttj", "external_id": "old", "title": "Old role",
        "employer": "Old Co", "location": "Milan", "is_remote": False,
        "url": "https://example.test/old", "board_url": None,
        "posted_at": None, "summary": "No date.", "salary": None, "tags": [],
    }
    (runs / "run-old.json").write_text(json.dumps({
        "created_at": "2025-01-01T00:00:00+00:00",
        "final_scored": [{"job": job}],
    }))

    assert _load_recent(runs, 40) == []


def test_load_recent_accepts_naive_recent_posting_dates(tmp_path):
    runs = tmp_path / "feedback" / "runs"
    runs.mkdir(parents=True)
    from datetime import datetime, timezone

    recent = datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
    job = {
        "source": "wttj", "external_id": "recent", "title": "Recent role",
        "employer": "Good Co", "location": "Milan", "is_remote": False,
        "url": "https://example.test/recent", "board_url": None,
        "posted_at": recent, "summary": "Recent.", "salary": None, "tags": [],
    }
    (runs / "run-1.json").write_text(json.dumps({
        "created_at": recent, "final_scored": [{"job": job}],
    }))

    assert _load_recent(runs, 40)[0].external_id == "recent"


def test_load_recent_can_retain_impact_jobs_for_configured_28_day_window(tmp_path):
    runs = tmp_path / "feedback" / "runs"
    runs.mkdir(parents=True)
    from datetime import datetime, timedelta, timezone

    posted_at = (datetime.now(timezone.utc) - timedelta(days=20)).isoformat()
    job = {
        "source": "80k", "external_id": "impact-20d", "title": "Operations Lead",
        "employer": "Good Co", "location": "Remote", "is_remote": True,
        "url": "https://example.test/impact-20d", "board_url": None,
        "posted_at": posted_at, "summary": "Impact operations.",
        "salary": None, "tags": [],
    }
    (runs / "run-1.json").write_text(json.dumps({
        "created_at": datetime.now(timezone.utc).isoformat(),
        "final_scored": [{"job": job}],
    }))

    assert _load_recent(runs, 40) == []
    assert _load_recent(runs, 40, max_age_days=28)[0].external_id == "impact-20d"


def test_refresh_cooldown_avoids_work_and_network(tmp_path, monkeypatch):
    store = Store(tmp_path / "state.db")
    store.set_kv_int("feedback_refresh_last_attempt", 2_000_000_000)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "x")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "-1")

    assert refresh_recent_candidates(store, root=tmp_path) == 0


def test_refresh_uses_shared_finalist_hydration_gate(tmp_path, monkeypatch):
    runs = tmp_path / "feedback" / "runs"
    runs.mkdir(parents=True)
    job = {
        "source": "jobspy-linkedin", "external_id": "123456789",
        "title": "Impact Director", "employer": "Good Co",
        "location": "Milan", "is_remote": False,
        "url": "https://linkedin.com/jobs/view/123456789", "board_url": None,
        "posted_at": None, "summary": "", "salary": None, "tags": [],
    }
    (runs / "run-1.json").write_text(json.dumps({
        "screen_near_misses": [{"job": job}],
    }))
    (tmp_path / "config.toml").write_text(
        "[run]\njob_cap=10\n[prefilter]\nmax_age_days=14\n"
        "[scoring]\nscreen_model='screen'\nfinal_model='final'\n"
        "screen_threshold=5\nbatch_size=10\n"
        "[sources.wttj]\nhydrate_max_jobs=0\n"
        "[linkedin_hydration]\nmax_jobs=0\n"
    )
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "x")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "-1")
    captured = {}

    def fake_score(_jobs, **kwargs):
        captured.update(kwargs)
        kwargs["prepare_final_jobs"]([
            ScoredJob(_jobs[0], 8, _jobs[0].title, "fit")
        ])
        return [], []

    monkeypatch.setattr("src.feedback_refresh.cascaded_score", fake_score)

    assert refresh_recent_candidates(store=Store(tmp_path / "state.db"), root=tmp_path) == 0
    assert callable(captured["prepare_final_jobs"])
    with Store(tmp_path / "state.db")._conn() as conn:
        error = conn.execute("SELECT errors FROM runs ORDER BY run_id DESC LIMIT 1").fetchone()
    assert error == ("linkedin hydration capped: 1 finalists",)


def test_refresh_uses_durable_posts_for_total_twenty_job_allowance(tmp_path, monkeypatch):
    runs = tmp_path / "feedback" / "runs"
    runs.mkdir(parents=True)
    raw_job = {
        "source": "wttj", "external_id": "extra-1", "title": "Impact Lead",
        "employer": "Good Co", "location": "Milan", "is_remote": False,
        "url": "https://example.test/extra-1", "board_url": None,
        "posted_at": None, "summary": "Lead impact.", "salary": None, "tags": [],
    }
    second_job = {
        **raw_job, "external_id": "extra-2", "url": "https://example.test/extra-2",
    }
    (runs / "run-1.json").write_text(json.dumps({
        "screen_near_misses": [{"job": raw_job}, {"job": second_job}],
    }))
    (tmp_path / "config.toml").write_text(
        "[run]\njob_cap=10\n[feedback]\nrescore_weekly_cap=10\n"
        "[prefilter]\nmax_age_days=14\n[scoring]\n"
        "screen_model='screen'\nfinal_model='final'\n"
        "screen_threshold=5\nbatch_size=10\n"
    )
    store = Store(tmp_path / "state.db")
    for index in range(19):
        store.mark_posted(
            Job(**{
                **raw_job,
                "external_id": f"regular-{index}",
                "url": f"https://example.test/regular-{index}",
            }),
            score=8, tg_message_id=100 + index,
        )
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "x")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "-1")

    def fake_score(jobs, **_kwargs):
        return [], [
            ScoredJob(job, 9, job.title, "Excellent fit") for job in jobs
        ]

    monkeypatch.setattr("src.feedback_refresh.cascaded_score", fake_score)
    monkeypatch.setattr(
        "src.feedback_refresh.post_all", lambda keepers, **_kwargs: keepers,
    )

    assert refresh_recent_candidates(store, root=tmp_path, cooldown_sec=0) == 1
    with store._conn() as conn:
        rows = conn.execute(
            "SELECT key,value FROM kv WHERE key LIKE 'feedback_refresh_posted:%'"
        ).fetchall()
    assert rows == []
