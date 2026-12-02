"""Validate and install the weekly job-search schedule."""

from __future__ import annotations

import argparse
import re
import shlex
import subprocess
import tomllib
from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

ROOT = Path(__file__).resolve().parent.parent
CONFIG = ROOT / "config.toml"
BEGIN_MARKER = "# BEGIN Job Digest managed schedule"
END_MARKER = "# END Job Digest managed schedule"

_WEEKDAYS = {
    "monday": 1,
    "tuesday": 2,
    "wednesday": 3,
    "thursday": 4,
    "friday": 5,
    "saturday": 6,
    "sunday": 0,
}
_TIME = re.compile(r"([01]\d|2[0-3]):([0-5]\d)\Z")


@dataclass(frozen=True)
class Schedule:
    timezone: str
    weekday: str
    hour: int
    minute: int


def load_schedule(path: Path = CONFIG) -> Schedule:
    """Load and validate [schedule] from config.toml."""
    config = tomllib.loads(path.read_text(encoding="utf-8"))
    raw = config.get("schedule")
    if not isinstance(raw, dict):
        raise ValueError("config.toml needs a [schedule] section")

    timezone = str(raw.get("timezone", ""))
    try:
        ZoneInfo(timezone)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError(f"invalid schedule timezone: {timezone!r}") from exc

    weekday = str(raw.get("weekday", "")).lower()
    if weekday not in _WEEKDAYS:
        raise ValueError("schedule weekday must be a full English weekday name")

    clock = str(raw.get("time", ""))
    match = _TIME.fullmatch(clock)
    if not match:
        raise ValueError("schedule time must be HH:MM in 24-hour time")
    return Schedule(timezone, weekday, int(match.group(1)), int(match.group(2)))


def render_crontab(schedule: Schedule, *, root: Path = ROOT) -> str:
    """Render the candidate's delimited crontab section."""
    command = shlex.quote(str(root.resolve() / "bin" / "run"))
    log_path = shlex.quote(str(root.resolve() / "run.log"))
    return (
        f"{BEGIN_MARKER}\n"
        "# Edit [schedule] in config.toml.\n"
        f"CRON_TZ={schedule.timezone}\n"
        f"{schedule.minute} {schedule.hour} * * {_WEEKDAYS[schedule.weekday]} "
        f"{command} >> {log_path} 2>&1\n"
        f"{END_MARKER}\n"
    )


def merge_crontab(existing: str, managed: str) -> str:
    """Replace the candidate's marked section while preserving every other entry."""
    kept: list[str] = []
    in_managed_section = False
    found_begin = False
    for line in existing.splitlines():
        if line == BEGIN_MARKER:
            if in_managed_section:
                raise ValueError("nested the candidate cron markers")
            in_managed_section = True
            found_begin = True
            continue
        if line == END_MARKER:
            if not in_managed_section:
                raise ValueError("The candidate cron end marker without begin marker")
            in_managed_section = False
            continue
        if not in_managed_section:
            kept.append(line)
    if in_managed_section:
        raise ValueError("The candidate cron begin marker without end marker")

    # The original installer owned the complete crontab and emitted this header.
    # Treat that exact legacy format as replaceable during the migration.
    if not found_begin and kept[:1] == [
        "# Managed by Job Digest; edit [schedule] in config.toml."
    ]:
        kept = kept[3:]

    prefix = "\n".join(kept).rstrip()
    return f"{prefix}\n\n{managed}" if prefix else managed


def install_schedule(
    schedule: Schedule | None = None, *, root: Path = ROOT,
) -> None:
    """Install the candidate's schedule without changing unrelated cron entries."""
    schedule = schedule or load_schedule(root / "config.toml")
    current = subprocess.run(
        ["crontab", "-l"], text=True, capture_output=True, check=False,
    )
    if current.returncode not in (0, 1):
        detail = (current.stderr or current.stdout).strip()
        raise RuntimeError(detail or f"crontab -l exited {current.returncode}")
    if current.returncode == 1 and "no crontab" not in current.stderr.lower():
        detail = (current.stderr or current.stdout).strip()
        raise RuntimeError(detail or "could not read current crontab")

    merged = merge_crontab(current.stdout, render_crontab(schedule, root=root))
    result = subprocess.run(
        ["crontab", "-"], input=merged,
        text=True, capture_output=True, check=False,
    )
    if result.returncode:
        detail = (result.stderr or result.stdout).strip()
        raise RuntimeError(detail or f"crontab exited {result.returncode}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--install", action="store_true",
        help="install the schedule; otherwise print the generated crontab",
    )
    args = parser.parse_args()
    schedule = load_schedule()
    if args.install:
        install_schedule(schedule)
    else:
        print(render_crontab(schedule), end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
