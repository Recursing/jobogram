from __future__ import annotations

import subprocess

import pytest

from src.schedule import (
    BEGIN_MARKER,
    END_MARKER,
    Schedule,
    install_schedule,
    load_schedule,
    merge_crontab,
    render_crontab,
)


def write_config(path, *, timezone="Europe/Rome", weekday="saturday", time="09:30"):
    path.write_text(
        "[schedule]\n"
        f'timezone = "{timezone}"\n'
        f'weekday = "{weekday}"\n'
        f'time = "{time}"\n',
        encoding="utf-8",
    )


def test_load_and_render_schedule(tmp_path):
    write_config(tmp_path / "config.toml")

    schedule = load_schedule(tmp_path / "config.toml")

    assert schedule == Schedule("Europe/Rome", "saturday", 9, 30)
    assert render_crontab(schedule, root=tmp_path) == (
        f"{BEGIN_MARKER}\n"
        "# Edit [schedule] in config.toml.\n"
        "CRON_TZ=Europe/Rome\n"
        f"30 9 * * 6 {tmp_path}/bin/run >> {tmp_path}/run.log 2>&1\n"
        f"{END_MARKER}\n"
    )


@pytest.mark.parametrize(
    ("field", "value"),
    [("timezone", "Not/AZone"), ("weekday", "someday"), ("time", "morning")],
)
def test_invalid_schedule_is_rejected(tmp_path, field, value):
    values = {"timezone": "Europe/Rome", "weekday": "friday", "time": "15:00"}
    values[field] = value
    write_config(tmp_path / "config.toml", **values)

    with pytest.raises(ValueError):
        load_schedule(tmp_path / "config.toml")


def test_merge_replaces_only_managed_section():
    existing = (
        "MAILTO=maintainer@localhost\n"
        "30 * * * * run-comics\n"
        f"{BEGIN_MARKER}\nold the candidate schedule\n{END_MARKER}\n"
        "1 0 * * * run-birthdays\n"
    )
    managed = f"{BEGIN_MARKER}\nnew the candidate schedule\n{END_MARKER}\n"

    assert merge_crontab(existing, managed) == (
        "MAILTO=maintainer@localhost\n"
        "30 * * * * run-comics\n"
        "1 0 * * * run-birthdays\n\n"
        f"{managed}"
    )


def test_merge_migrates_legacy_single_entry():
    existing = (
        "# Managed by Job Digest; edit [schedule] in config.toml.\n"
        "CRON_TZ=Europe/Rome\n"
        "0 14 * * 5 /srv/candidate/bin/run >> /srv/candidate/run.log 2>&1\n"
    )
    managed = f"{BEGIN_MARKER}\nnew the candidate schedule\n{END_MARKER}\n"

    assert merge_crontab(existing, managed) == managed


def test_install_preserves_existing_crontab(monkeypatch, tmp_path):
    schedule = Schedule("Europe/Rome", "saturday", 9, 0)
    calls = []

    def fake_run(command, **kwargs):
        calls.append((command, kwargs))
        if command == ["crontab", "-l"]:
            return subprocess.CompletedProcess(
                command, 0, "30 * * * * run-comics\n", "",
            )
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr("src.schedule.subprocess.run", fake_run)

    install_schedule(schedule, root=tmp_path)

    assert calls[0][0] == ["crontab", "-l"]
    assert calls[1][0] == ["crontab", "-"]
    assert "30 * * * * run-comics" in calls[1][1]["input"]
    assert "0 9 * * 6" in calls[1][1]["input"]
    assert calls[1][1]["text"] is True


def test_install_accepts_no_existing_crontab(monkeypatch, tmp_path):
    calls = []

    def fake_run(command, **kwargs):
        calls.append((command, kwargs))
        if command == ["crontab", "-l"]:
            return subprocess.CompletedProcess(
                command, 1, "", "no crontab for test-user\n",
            )
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr("src.schedule.subprocess.run", fake_run)

    install_schedule(Schedule("Europe/Rome", "friday", 14, 0), root=tmp_path)

    assert calls[1][1]["input"].startswith(BEGIN_MARKER)
