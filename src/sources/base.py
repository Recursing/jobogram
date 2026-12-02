from __future__ import annotations

import logging
import re
from abc import ABC, abstractmethod
from datetime import datetime, timedelta, timezone
from typing import Any

from ..models import Job

USER_AGENT = "JobDigest/0.1"

SUMMARY_LIMIT = 6000

log = logging.getLogger(__name__)


class JobSource(ABC):
    """Base class for a single job source."""

    name: str = "unknown"

    def __init__(self, config: dict):
        self.config = config
        # Multi-query sources can return useful jobs while some queries fail.
        # Preserve that degraded state for the durable run record.
        self.errors: list[str] = []

    @abstractmethod
    def fetch(self) -> list[Job]:
        """Return all jobs from this source that match the configured filters."""

    def __repr__(self) -> str:
        return f"<{type(self).__name__}>"


def location_pattern(config: dict, *, default: str = r"$.^") -> re.Pattern[str]:
    """Compile the shared search scope into a location matcher."""
    scope = config.get("search_scope", {})
    terms = [
        str(term)
        for key in ("countries", "cities", "aliases")
        for term in scope.get(key, [])
        if str(term).strip()
    ]
    pattern = "|".join(re.escape(term) for term in terms)
    return re.compile(rf"\b(?:{pattern})\b" if pattern else default, re.IGNORECASE)


def location_matches(
    location: str, config: dict, broad_re: re.Pattern[str] | None = None,
) -> bool:
    """Return whether a location is in scope, including honest remote filtering.

    ``Remote`` is a useful search alias, but it must not make ``US - Remote``
    (or similar country-restricted roles) globally eligible.  Bare remote roles
    and explicitly global/international roles remain eligible.
    """
    broad_re = broad_re or location_pattern(config)
    if not broad_re.search(location):
        return False
    if not re.search(r"\bremote\b", location, re.IGNORECASE):
        return True

    scope = config.get("search_scope", {})
    specific_config = {
        "search_scope": {
            **scope,
            "aliases": [
                alias for alias in scope.get("aliases", [])
                if str(alias).strip().lower() != "remote"
            ],
        }
    }
    if location_pattern(specific_config).search(location):
        return True
    if re.search(r"\b(global|international|worldwide|anywhere)\b", location, re.IGNORECASE):
        return True

    # If removing work-arrangement words leaves a place or restriction behind,
    # fail closed.  This keeps plain "Remote-friendly" while rejecting strings
    # such as "US - Remote" and "Remote-Friendly | San Francisco".
    remainder = re.sub(
        r"\b(?:fully|remote|friendly|first|eligible|position|role|work|working)\b",
        " ",
        location,
        flags=re.IGNORECASE,
    )
    return not re.sub(r"[^a-z0-9]+", "", remainder, flags=re.IGNORECASE)


def probably_good_locations(config: dict) -> list[str]:
    """Translate shared countries to Probably Good's public facet labels."""
    countries = [str(x) for x in config.get("search_scope", {}).get("countries", [])]
    return (
        [f"[country] {country}" for country in countries]
        + ["[remote] Remote, Global", "[remote] Remote, Europe"]
        + [f"[remote] Remote, {country}" for country in countries]
    )


def strip_html(s: str) -> str:
    """Lightweight HTML → plaintext (preserves line breaks for <li>/<br>/<p>)."""
    if not s:
        return ""
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(s, "lxml")
    # collapse <li> to "- "
    for li in soup.find_all("li"):
        li.insert_before("- ")
        li.unwrap()
    text = soup.get_text("\n")
    # collapse runs of whitespace (but keep newlines)
    lines = [ln.strip() for ln in text.splitlines()]
    return "\n".join(ln for ln in lines if ln)


def parse_datetime(v: Any) -> datetime | None:
    """Parse an ISO-8601 string OR Unix epoch (seconds, int/float) to UTC datetime.

    Returns None on any failure. Used by every source's date parser.
    """
    if v is None:
        return None
    if isinstance(v, datetime):
        return v.astimezone(timezone.utc) if v.tzinfo else v.replace(tzinfo=timezone.utc)
    if isinstance(v, (int, float)):
        try:
            return datetime.fromtimestamp(int(v), tz=timezone.utc)
        except (TypeError, ValueError, OSError):
            return None
    try:
        s = str(v).replace("Z", "+00:00")
        return datetime.fromisoformat(s).astimezone(timezone.utc)
    except (TypeError, ValueError):
        return None


def deadline_has_passed(value: object, *, now: datetime | None = None) -> bool:
    """Return true after a closing instant; date-only deadlines include that day."""
    deadline = parse_datetime(value)
    if deadline is None:
        return False
    if isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value.strip()):
        deadline += timedelta(days=1)
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    return deadline <= current.astimezone(timezone.utc)


def names(field: Any) -> list[str]:
    """Normalise a tag-list field which may be list[str] or list[{name: str, …}].

    Used by Algolia-style sources (80k Hours, Probably Good, ATS).
    """
    if not field:
        return []
    out: list[str] = []
    for item in field:
        if isinstance(item, str):
            out.append(item)
        elif isinstance(item, dict):
            n = item.get("name")
            if n:
                out.append(n)
    return out
