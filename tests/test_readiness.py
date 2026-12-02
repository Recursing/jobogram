from __future__ import annotations

import subprocess
from pathlib import Path

from src import readiness
from src.schedule import Schedule


def test_codex_cli_checks_require_global_and_exec_flags(monkeypatch):
    monkeypatch.setattr(readiness.shutil, "which", lambda _cmd: "/usr/bin/codex")

    def fake_run(cmd):
        if cmd == ["codex", "--help"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="--ask-for-approval", stderr="")
        if cmd == ["codex", "exec", "--help"]:
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout="--output-schema --skip-git-repo-check --ephemeral --sandbox --model",
                stderr="",
            )
        raise AssertionError(cmd)

    monkeypatch.setattr(readiness, "_run", fake_run)

    checks = readiness._codex_cli_checks("codex")

    assert all(c.ok for c in checks)


def test_codex_cli_checks_fail_when_exec_schema_flag_missing(monkeypatch):
    monkeypatch.setattr(readiness.shutil, "which", lambda _cmd: "/usr/bin/codex")
    monkeypatch.setattr(
        readiness,
        "_run",
        lambda cmd: subprocess.CompletedProcess(cmd, 0, stdout="--ask-for-approval", stderr="")
        if cmd == ["codex", "--help"]
        else subprocess.CompletedProcess(cmd, 0, stdout="--sandbox --model", stderr=""),
    )

    checks = readiness._codex_cli_checks("codex")

    by_name = {c.name: c for c in checks}
    assert not by_name["codex exec required flags"].ok
    assert "--output-schema" in by_name["codex exec required flags"].detail


def test_env_checks_require_telegram_credentials(monkeypatch):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)

    checks = readiness._env_checks()

    assert not any(c.ok for c in checks)


def test_run_checks_non_live_has_expected_core_checks(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "chat")
    monkeypatch.setattr(readiness.shutil, "which", lambda _cmd: "/usr/bin/codex")
    monkeypatch.setattr(
        readiness,
        "_run",
        lambda cmd: subprocess.CompletedProcess(
            cmd,
            0,
            stdout=("--ask-for-approval" if cmd == ["codex", "--help"]
                    else "--output-schema --skip-git-repo-check --ephemeral --sandbox --model"),
            stderr="",
        ),
    )

    checks = readiness.run_checks()

    by_name = {c.name: c for c in checks}
    assert by_name["config.scoring.screen_model"].ok
    assert by_name["config.scoring.final_model"].ok
    assert by_name["config.run.job_cap"].ok
    assert by_name["TELEGRAM_BOT_TOKEN env"].ok
    assert by_name["TELEGRAM_CHAT_ID env"].ok
    assert not any(name.startswith("live codex model ") for name in by_name)


def test_live_checks_cover_every_distinct_production_model(monkeypatch):
    seen = []

    def fake_score(_jobs, *, model, label, **_kwargs):
        seen.append((model, label))
        from src.models import ScoredJob
        job = _jobs[0]
        return [ScoredJob(
            job=job, score=5, headline=job.title, reason="ok",
            summary="Role summary" if label == "final" else "",
        )]

    monkeypatch.setattr(readiness, "_score_batch", fake_score)
    cfg = {
        "scoring": {
            "screen_model": "gpt-6-luna",
            "final_model": "gpt-6.2-sol",
            "command": "codex",
        }
    }

    checks = readiness._live_codex_checks(cfg)

    assert seen == [
        ("gpt-6-luna", "screen"), ("gpt-6.2-sol", "final"),
    ]
    assert all(check.ok for check in checks)


def test_live_runtime_checks_detect_installed_schedule_and_service(monkeypatch):
    monkeypatch.setattr(
        readiness, "load_schedule",
        lambda: Schedule("Europe/Rome", "friday", 14, 0),
    )
    expected = readiness.render_crontab(readiness.load_schedule()).strip()
    launcher = Path(readiness.__file__).resolve().parents[1] / "bin" / "collect-feedback"

    def fake_run(cmd):
        if cmd == ["crontab", "-l"]:
            return subprocess.CompletedProcess(cmd, 0, expected, "")
        return subprocess.CompletedProcess(
            cmd, 0,
            "ActiveState=active\nRestart=always\n"
            f"ExecStart={launcher}",
            "",
        )

    monkeypatch.setattr(readiness, "_run", fake_run)

    assert all(check.ok for check in readiness._live_runtime_checks())


def test_live_telegram_check_does_not_expose_private_invite_link(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "-1001")

    class Response:
        def __init__(self, payload):
            self.payload = payload

        def json(self):
            return self.payload

    replies = iter((
        Response({"ok": True, "result": {"username": "bot"}}),
        Response({
            "ok": True,
            "result": {
                "id": -1001, "type": "supergroup", "title": "Job Digest",
                "invite_link": "https://t.me/private-secret",
            },
        }),
    ))
    monkeypatch.setattr(readiness.requests, "get", lambda *_args, **_kwargs: next(replies))

    check = readiness._live_telegram_check()

    assert check.ok
    assert check.detail == "id=-1001 type=supergroup title='Job Digest'"
    assert "private-secret" not in check.detail
