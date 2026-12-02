from __future__ import annotations

import json

from src.feedback import load_deferred_job_keys, write_run_packet
from src.models import Job, ScoredJob


def make_scored(external_id: str, score: int = 7) -> ScoredJob:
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
    return ScoredJob(
        job=job, score=score, headline="Climate lead", reason="Strong fit.",
        summary="Lead a European climate strategy team.",
    )


def test_write_run_packet_records_posted_and_final_scored(tmp_path):
    posted = make_scored("posted", 8)
    not_posted = make_scored("not-posted", 6)
    near_miss = make_scored("near-miss", 5)
    low_screen = make_scored("low-screen", 2)
    path = write_run_packet(
        path=tmp_path,
        scorer="codex",
        screen_model="gpt-6-luna",
        final_model="gpt-6.2-sol",
        threshold=6,
        screened=[posted, not_posted, near_miss, low_screen],
        final_scored=[not_posted, posted],
        posted=[posted],
        source_errors=["exa: boom"],
    )

    data = json.loads(path.read_text(encoding="utf-8"))
    assert (tmp_path / ".job-digest-runtime-data").exists()
    assert data["scorer"] == "codex"
    assert data["counts"] == {
        "screened": 4,
        "final_scored": 2,
        "posted": 1,
        "source_errors": 1,
    }
    assert data["posted"][0]["job"]["external_id"] == "posted"
    assert data["posted"][0]["summary"] == "Lead a European climate strategy team."
    by_id = {item["job"]["external_id"]: item for item in data["final_scored"]}
    assert by_id["posted"]["posted"] is True
    assert by_id["not-posted"]["posted"] is False
    assert [item["job"]["external_id"] for item in data["screen_near_misses"]] == [
        "near-miss", "low-screen",
    ]


def test_deferred_jobs_use_latest_valid_score_and_delivery_state(tmp_path):
    def item(job_id, score, posted=False, reason="fit"):
        return {
            "job": {"source": "test", "external_id": job_id},
            "score": score, "posted": posted, "reason": reason,
        }

    (tmp_path / "run-1.json").write_text(json.dumps({
        "final_scored": [
            item("pending", 8), item("delivered", 8), item("downgraded", 8),
            item("temporary-error", 8), item("below-threshold", 6),
        ],
    }))
    (tmp_path / "run-2.json").write_text(json.dumps({
        "final_scored": [
            item("delivered", 8, posted=True), item("downgraded", 5),
            item("temporary-error", 0, reason="(scorer error: timeout)"),
        ],
    }))
    (tmp_path / "run-3.json").write_text("invalid JSON")
    (tmp_path / "run-4.json").write_text('{"final_scored": null}')

    assert load_deferred_job_keys(tmp_path, threshold=7) == {
        ("test", "pending"), ("test", "temporary-error"),
    }


def test_failed_hydration_survives_packet_limit_and_age_cutoff(tmp_path):
    from dataclasses import replace
    from datetime import datetime, timezone
    from src.main import apply_prefilter

    candidates = [make_scored(str(i), 5) for i in range(120)]
    oldest = candidates[-1]
    oldest.job = replace(oldest.job, posted_at=datetime(2020, 1, 1, tzinfo=timezone.utc))
    key = (oldest.job.source, oldest.job.external_id)
    write_run_packet(
        path=tmp_path, scorer='codex', screen_model='screen', final_model='final',
        threshold=7, screened=candidates, final_scored=[], posted=[],
        source_errors=['linkedin blocked'], deferred_keys={key},
    )
    deferred = load_deferred_job_keys(tmp_path, threshold=7)
    assert key in deferred
    survivors, _ = apply_prefilter([oldest.job], {'max_age_days': 30}, deferred=deferred)
    assert survivors == [oldest.job]


def test_new_final_decision_overrides_older_hydration_deferral(tmp_path):
    (tmp_path / 'run-1.json').write_text(json.dumps({
        'final_scored': [], 'deferred_keys': [['test', 'resolved']],
    }))
    (tmp_path / 'run-2.json').write_text(json.dumps({
        'final_scored': [{'job': {'source': 'test', 'external_id': 'resolved'},
                          'score': 3, 'reason': 'not suitable'}],
    }))
    assert load_deferred_job_keys(tmp_path, threshold=7) == set()
