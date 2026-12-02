"""Production readiness checks for the weekly Job Digest run."""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import requests

from .main import DEFAULT_CONFIG, load_config
from .models import Job
from .schedule import load_schedule, render_crontab
from .score_codex import _score_batch


@dataclass(frozen=True)
class Check:
    name: str
    ok: bool
    detail: str


def run_checks(
    *, live_codex: bool = False, live_telegram: bool = False,
    live_runtime: bool = False,
) -> list[Check]:
    cfg = load_config(DEFAULT_CONFIG)
    checks: list[Check] = []
    checks.extend(_config_checks(cfg))
    checks.extend(_codex_cli_checks(cfg["scoring"].get("command", "codex")))
    checks.extend(_env_checks())
    if live_codex:
        checks.extend(_live_codex_checks(cfg))
    if live_telegram:
        checks.append(_live_telegram_check())
    if live_runtime:
        checks.extend(_live_runtime_checks())
    return checks


def _config_checks(cfg: dict) -> list[Check]:
    checks = [
        Check("config.scoring.screen_model", bool(cfg.get("scoring", {}).get("screen_model")),
              f"model={cfg.get('scoring', {}).get('screen_model')!r}"),
        Check("config.scoring.final_model", bool(cfg.get("scoring", {}).get("final_model")),
              f"model={cfg.get('scoring', {}).get('final_model')!r}"),
        Check("config.run.job_cap", int(cfg.get("run", {}).get("job_cap", -1)) >= 0,
              f"job_cap={cfg.get('run', {}).get('job_cap')!r}"),
    ]

    return checks


def _codex_cli_checks(codex_command: str) -> list[Check]:
    codex_path = shutil.which(codex_command)
    checks = [Check("codex command", codex_path is not None, codex_path or codex_command)]
    if codex_path is None:
        return checks

    top = _run([codex_command, "--help"])
    checks.append(Check("codex global approval flag", "--ask-for-approval" in top.stdout,
                        "global flag required before `exec`"))

    exec_help = _run([codex_command, "exec", "--help"])
    needed = ("--output-schema", "--skip-git-repo-check", "--ephemeral", "--sandbox", "--model")
    missing = [flag for flag in needed if flag not in exec_help.stdout]
    checks.append(Check("codex exec required flags", not missing,
                        "missing=" + ",".join(missing) if missing else "ok"))
    return checks


def _env_checks() -> list[Check]:
    return [
        Check("TELEGRAM_BOT_TOKEN env", bool(os.environ.get("TELEGRAM_BOT_TOKEN")),
              "set" if os.environ.get("TELEGRAM_BOT_TOKEN") else "missing"),
        Check("TELEGRAM_CHAT_ID env", bool(os.environ.get("TELEGRAM_CHAT_ID")),
              "set" if os.environ.get("TELEGRAM_CHAT_ID") else "missing"),
    ]


def _live_codex_checks(cfg: dict) -> list[Check]:
    """Smoke-test every distinct production model, including feedback's model."""
    job = Job(
        source="readiness",
        external_id="codex-smoke",
        title="Head of Innovation",
        employer="Example Co",
        location="Zurich",
        is_remote=False,
        url="https://example.com/codex-smoke",
        board_url=None,
        posted_at=None,
        summary="Lead a strategic innovation program in English.",
    )
    models = dict.fromkeys((
        cfg["scoring"]["screen_model"],
        cfg["scoring"]["final_model"],
    ))
    checks: list[Check] = []
    for model in models:
        label = "final" if model == cfg["scoring"]["final_model"] else "screen"
        try:
            scored = _score_batch(
                [job], model=model, label=label,
                timeout_sec=int(cfg["scoring"].get("timeout_sec", 900)),
                codex_command=cfg["scoring"].get("command", "codex"),
            )[0]
        except Exception as e:  # noqa: BLE001
            checks.append(Check(
                f"live codex model {model}", False, f"{type(e).__name__}: {e}"
            ))
            continue
        valid = 0 <= scored.score <= 10 and bool(scored.reason.strip())
        if label == "final":
            valid = valid and bool(scored.summary.strip())
        checks.append(Check(
            f"live codex model {model}", valid,
            f"{scored.score}/10 {scored.headline}",
        ))
    return checks


def _live_telegram_check() -> Check:
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID")
    if not token:
        return Check("live telegram getMe", False, "TELEGRAM_BOT_TOKEN missing")
    if not chat_id:
        return Check("live telegram getChat", False, "TELEGRAM_CHAT_ID missing")
    try:
        get_me = requests.get(f"https://api.telegram.org/bot{token}/getMe", timeout=15).json()
        if not get_me.get("ok"):
            return Check("live telegram getMe", False, str(get_me)[:240])
        get_chat = requests.get(
            f"https://api.telegram.org/bot{token}/getChat",
            params={"chat_id": chat_id},
            timeout=15,
        ).json()
    except (requests.RequestException, ValueError) as e:
        return Check("live telegram getChat", False, f"{type(e).__name__}: request failed")
    if not get_chat.get("ok"):
        return Check(
            "live telegram getChat", False,
            str(get_chat.get("description") or "Telegram rejected getChat")[:240],
        )
    result = get_chat.get("result")
    public = result if isinstance(result, dict) else {}
    detail = f"id={public.get('id')} type={public.get('type')} title={public.get('title')!r}"
    return Check("live telegram getChat", True, detail)


def _live_runtime_checks() -> list[Check]:
    """Verify the installed timer and long-running feedback process, not just config."""
    expected = render_crontab(load_schedule()).strip()
    cron = _run(["crontab", "-l"])
    cron_ok = cron.returncode == 0 and expected in cron.stdout

    service = _run([
        "systemctl", "--user", "show", "job-digest-feedback-user.service",
        "-p", "ActiveState", "-p", "ExecStart", "-p", "Restart", "--no-pager",
    ])
    launcher = str(Path(__file__).resolve().parent.parent / "bin" / "collect-feedback")
    service_ok = (
        service.returncode == 0
        and "ActiveState=active" in service.stdout
        and "Restart=always" in service.stdout
        and launcher in service.stdout
    )
    return [
        Check("installed weekly schedule", cron_ok, "matches config" if cron_ok else "drifted"),
        Check("feedback service", service_ok, "active" if service_ok else "inactive or stale"),
    ]


def _run(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, text=True, capture_output=True, timeout=30, check=False)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check Job Digest production readiness")
    parser.add_argument("--live-codex", action="store_true",
                        help="Run one real Codex scoring call.")
    parser.add_argument("--live-telegram", action="store_true",
                        help="Call Telegram getMe with TELEGRAM_BOT_TOKEN.")
    parser.add_argument("--live-runtime", action="store_true",
                        help="Verify installed cron and feedback user service.")
    args = parser.parse_args(argv)

    checks = run_checks(
        live_codex=args.live_codex, live_telegram=args.live_telegram,
        live_runtime=args.live_runtime,
    )
    for check in checks:
        status = "ok" if check.ok else "FAIL"
        print(f"{status:4} {check.name}: {check.detail}")
    return 0 if all(c.ok for c in checks) else 1


if __name__ == "__main__":
    sys.exit(main())
