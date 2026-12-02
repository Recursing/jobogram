from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime


@dataclass(frozen=True)
class Job:
    source: str
    external_id: str
    title: str
    employer: str
    location: str | None
    is_remote: bool | None
    url: str
    board_url: str | None
    posted_at: datetime | None
    summary: str
    salary: str | None = None
    tags: tuple[str, ...] = field(default_factory=tuple)


@dataclass
class ScoredJob:
    job: Job
    score: int
    headline: str
    reason: str
    summary: str = ""
