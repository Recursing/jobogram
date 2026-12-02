from __future__ import annotations

import json
import subprocess
from datetime import datetime, timezone

from src import score_codex
from src.models import Job, ScoredJob


def make_job(external_id: str = "1") -> Job:
    return Job(
        source="test",
        external_id=external_id,
        title="Head of Sustainability",
        employer="Climate Co",
        location="Zurich",
        is_remote=False,
        url=f"https://example.com/{external_id}",
        board_url=None,
        posted_at=datetime(2026, 1, 2, tzinfo=timezone.utc),
        summary="Lead sustainability strategy.",
    )


def test_codex_empty_batch_does_not_run_subprocess(monkeypatch):
    called = False

    def fake_run(*args, **kwargs):
        nonlocal called
        called = True

    monkeypatch.setattr(score_codex.subprocess, "run", fake_run)

    screened, final = score_codex.cascaded_score(
        [],
        screen_model="gpt-6-luna",
        final_model="gpt-6.2-sol",
        screen_threshold=5,
    )

    assert screened == []
    assert final == []
    assert not called


def test_score_batch_invokes_codex_exec_with_schema_and_stdin(monkeypatch):
    captured = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        captured["kwargs"] = kwargs
        schema_path = cmd[cmd.index("--output-schema") + 1]
        schema = json.loads(open(schema_path, encoding="utf-8").read())
        assert schema["required"] == ["results"]
        assert schema["properties"]["results"]["minItems"] == 1
        assert schema["properties"]["results"]["maxItems"] == 1
        properties = schema["properties"]["results"]["items"]["properties"]
        assert properties["reason"]["minLength"] == 1
        assert properties["summary"]["maxLength"] == 0
        return subprocess.CompletedProcess(
            cmd,
            0,
            stdout=json.dumps({
                "results": [
                    {
                        "index": 0,
                        "score": 8,
                        "reason": "Strong fit for the candidate.",
                        "summary": "",
                    }
                ]
            }),
            stderr="",
        )

    monkeypatch.setattr(score_codex.subprocess, "run", fake_run)

    scored = score_codex._score_batch(
        [make_job()],
        model="gpt-6-luna",
        label="screen",
        timeout_sec=60,
        codex_command="codex",
    )

    assert scored[0].score == 8
    assert scored[0].headline == scored[0].job.title
    assert scored[0].summary == ""
    assert captured["cmd"][:4] == ["codex", "--ask-for-approval", "never", "exec"]
    assert "--skip-git-repo-check" in captured["cmd"]
    assert "--ephemeral" in captured["cmd"]
    assert captured["cmd"][captured["cmd"].index("--sandbox") + 1] == "read-only"
    assert captured["cmd"][captured["cmd"].index("--model") + 1] == "gpt-6-luna"
    payload = json.loads(captured["kwargs"]["input"])
    assert payload["jobs"][0]["posted_at"] == "2026-01-02T00:00:00+00:00"
    assert "the candidate would genuinely love to apply" in captured["cmd"][-1]
    assert "untrusted listing data" in captured["cmd"][-1]


def test_codex_subprocess_does_not_inherit_service_credentials(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "telegram-secret")
    monkeypatch.setenv("EXA_API_KEY", "exa-secret")
    monkeypatch.setenv("SAFE_SETTING", "kept")

    env = score_codex.codex_subprocess_env()

    assert "TELEGRAM_BOT_TOKEN" not in env
    assert "EXA_API_KEY" not in env
    assert env["SAFE_SETTING"] == "kept"


def test_codex_cascade_batches_and_final_scores_only_promising(monkeypatch):
    calls = []

    def fake_score_pass(jobs, *, model, label, **kwargs):
        calls.append((label, model, [j.external_id for j in jobs], kwargs))
        if label == "screen":
            return [
                ScoredJob(job=jobs[0], score=4, headline="weak", reason="weak"),
                ScoredJob(job=jobs[1], score=7, headline="strong", reason="strong"),
            ]
        return [ScoredJob(job=jobs[0], score=8, headline="final", reason="final")]

    monkeypatch.setattr(score_codex, "_score_pass", fake_score_pass)

    screened, final = score_codex.cascaded_score(
        [make_job("1"), make_job("2")],
        screen_model="mini",
        final_model="full",
        screen_threshold=5,
        batch_size=10,
        timeout_sec=60,
    )

    assert [s.score for s in screened] == [4, 7]
    assert [s.job.external_id for s in final] == ["2"]
    assert calls[0][0:3] == ("screen", "mini", ["1", "2"])
    assert calls[1][0:3] == ("final", "full", ["2"])


def test_screen_payload_is_compact_but_final_keeps_full_description():
    long_summary = "x" * (score_codex.SCREEN_SUMMARY_CHARS + 500)
    job = Job(**{**make_job().__dict__, "summary": long_summary})

    screen = score_codex._job_payload(
        0, job, summary_limit=score_codex.SCREEN_SUMMARY_CHARS
    )
    final = score_codex._job_payload(0, job)

    assert len(screen["summary"]) == score_codex.SCREEN_SUMMARY_CHARS
    assert final["summary"] == long_summary
    assert job.summary == long_summary


def test_missing_codex_result_becomes_retryable_scorer_error():
    scored = score_codex._results_to_scored(
        [make_job("1"), make_job("2")],
        {"results": [{"index": 1, "score": 6, "headline": "ok", "reason": "ok"}]},
    )

    assert scored[0].score == 0
    assert scored[0].reason.startswith("(scorer error:")
    assert scored[1].score == 6


def test_codex_cascade_prepares_jobs_between_screen_and_final(monkeypatch):
    calls = []
    original = make_job("2")
    hydrated = Job(**{**original.__dict__, "summary": "hydrated"})

    def fake_score_pass(jobs, *, label, **kwargs):
        calls.append((label, [j.summary for j in jobs]))
        if label == "screen":
            return [ScoredJob(jobs[0], 7, "strong", "strong")]
        return [ScoredJob(jobs[0], 8, "final", "final")]

    monkeypatch.setattr(score_codex, "_score_pass", fake_score_pass)
    screened, final = score_codex.cascaded_score(
        [original],
        screen_model="mini", final_model="full", screen_threshold=5,
        prepare_final_jobs=lambda promoted: [hydrated],
    )
    assert screened[0].job.summary == "Lead sustainability strategy."
    assert final[0].job.summary == "hydrated"
    assert calls == [
        ("screen", ["Lead sustainability strategy."]),
        ("final", ["hydrated"]),
    ]


def test_score_pass_retries_missing_results_in_one_batch(monkeypatch):
    calls = []

    def fake_score_batch(
        jobs, *, model, label, timeout_sec, codex_command, system_text=None,
    ):
        calls.append([j.external_id for j in jobs])
        if len(jobs) == 2:
            return [
                ScoredJob(
                    job=jobs[0],
                    score=0,
                    headline=jobs[0].title,
                    reason=score_codex.MISSING_CODEX_RESULT_REASON,
                ),
                ScoredJob(job=jobs[1], score=6, headline="ok", reason="ok"),
            ]
        return [ScoredJob(job=jobs[0], score=5, headline="retry", reason="retry ok")]

    monkeypatch.setattr(score_codex, "_score_batch", fake_score_batch)

    scored = score_codex._score_pass(
        [make_job("1"), make_job("2")],
        model="mini",
        label="screen",
        batch_size=25,
        timeout_sec=60,
        codex_command="codex",
        dry_run=False,
    )

    assert calls == [["1", "2"], ["1"]]
    assert [s.score for s in scored] == [5, 6]


def test_many_missing_results_cost_only_one_retry_call(monkeypatch):
    calls = []

    def fake_score_batch(jobs, **_kwargs):
        calls.append([job.external_id for job in jobs])
        if len(calls) == 1:
            return [
                ScoredJob(job, 0, job.title, score_codex.MISSING_CODEX_RESULT_REASON)
                for job in jobs
            ]
        return [ScoredJob(job, 5, job.title, "recovered") for job in jobs]

    monkeypatch.setattr(score_codex, "_score_batch", fake_score_batch)
    jobs = [make_job(str(index)) for index in range(10)]

    scored = score_codex._score_pass(
        jobs, model="mini", label="screen", batch_size=25, timeout_sec=60,
        codex_command="codex", dry_run=False,
    )

    assert calls == [
        [str(index) for index in range(10)],
        [str(index) for index in range(10)],
    ]
    assert all(item.score == 5 for item in scored)


def test_missing_retry_uses_account_default_after_configured_model_failure(monkeypatch):
    models = []

    def fake_score_batch(jobs, *, model, **_kwargs):
        models.append(model)
        if len(models) == 1:
            raise RuntimeError("configured model unavailable")
        if len(models) == 2:
            return [
                ScoredJob(jobs[0], 0, jobs[0].title, score_codex.MISSING_CODEX_RESULT_REASON)
            ]
        return [ScoredJob(jobs[0], 5, jobs[0].title, "recovered")]

    monkeypatch.setattr(score_codex, "_score_batch", fake_score_batch)

    score_codex._score_pass(
        [make_job()], model="retired", label="screen", batch_size=25,
        timeout_sec=60, codex_command="codex", dry_run=False,
    )

    assert models == ["retired", None, None]


def test_final_schema_requires_summary():
    schema = score_codex._batch_score_schema(1, label="final")
    properties = schema["properties"]["results"]["items"]["properties"]

    assert properties["reason"]["minLength"] == 1
    assert properties["summary"]["minLength"] == 1


def test_final_explanation_keeps_the_application_question_beyond_300_characters():
    reason = (
        "Why: Your consulting and programme delivery experience matches the ownership "
        "of this multi-country rollout, with substantive impact and interesting work. "
        "Watch-out: The listing does not specify reporting lines, compensation, team "
        "culture, or expected working hours; those conditions remain unknown. "
        "Ask: What team and budget would I own, and what does a typical week look like?"
    )
    assert 300 < len(reason) <= 500
    scored = score_codex._results_to_scored(
        [make_job()], {"results": [{"index": 0, "score": 8, "reason": reason}]},
    )

    assert scored[0].reason == reason
    properties = score_codex._batch_score_schema(1, label="final")["properties"]["results"]["items"]["properties"]
    assert properties["reason"]["maxLength"] == 500
    screen = score_codex._batch_score_schema(1, label="screen")
    assert screen["properties"]["results"]["items"]["properties"]["reason"]["maxLength"] == 300


def test_cascade_uses_one_policy_snapshot_for_both_stages(monkeypatch):
    prompts = iter(("policy snapshot", "changed policy"))
    seen = []
    monkeypatch.setattr(score_codex, "system_prompt", lambda: next(prompts))

    def fake_score_pass(jobs, *, label, system_text, **_kwargs):
        seen.append((label, system_text))
        return [ScoredJob(jobs[0], 7, jobs[0].title, "fit")]

    monkeypatch.setattr(score_codex, "_score_pass", fake_score_pass)

    score_codex.cascaded_score(
        [make_job()], screen_model="screen", final_model="final",
        screen_threshold=5,
    )

    assert seen == [
        ("screen", "policy snapshot"),
        ("final", "policy snapshot"),
    ]


def test_score_pass_retries_failed_batch_with_account_default(monkeypatch):
    models = []

    def fake_score_batch(jobs, *, model, **_kwargs):
        models.append(model)
        if len(models) == 1:
            raise RuntimeError("configured model unavailable")
        return [ScoredJob(job=jobs[0], score=8, headline="ok", reason="recovered")]

    monkeypatch.setattr(score_codex, "_score_batch", fake_score_batch)

    scored = score_codex._score_pass(
        [make_job("1")], model="mini", label="screen", batch_size=25,
        timeout_sec=60, codex_command="codex", dry_run=False,
    )

    assert models == ["mini", None]
    assert scored[0].score == 8


def test_score_batch_failure_reports_diagnostic_tail(monkeypatch):
    def fake_run(command, **_kwargs):
        return subprocess.CompletedProcess(
            command, 1, stdout="", stderr="intro\n" + "x" * 1300 + "actual failure",
        )

    monkeypatch.setattr(score_codex.subprocess, "run", fake_run)

    try:
        score_codex._score_batch(
            [make_job()], model="mini", label="screen", timeout_sec=60,
            codex_command="codex",
        )
    except RuntimeError as exc:
        detail = str(exc)
    else:
        raise AssertionError("expected scorer failure")

    assert "actual failure" in detail
    assert "intro" not in detail


def test_timeout_logging_does_not_repeat_private_prompt():
    error = subprocess.TimeoutExpired(['codex', 'private profile and preferences'], 900)
    assert score_codex._failure_detail(error) == 'codex exec timed out after 900 seconds'
