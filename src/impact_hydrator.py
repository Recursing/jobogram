"""Best-effort full descriptions for finalists from curated impact boards."""

from __future__ import annotations

import logging
import math
import re
import time
from dataclasses import dataclass, replace
from datetime import timezone
from typing import Callable
from urllib.parse import urlparse

from bs4 import BeautifulSoup
from curl_cffi import requests

from .models import Job, ScoredJob
from .sources.base import SUMMARY_LIMIT, strip_html

log = logging.getLogger(__name__)
IMPACT_SOURCES = {"80k", "pg", "ea-opps"}
INCOMPLETE_EVIDENCE_TAG = "impact-detail-incomplete"
_BLOCK_TEXT = ("access denied", "captcha", "cloudflare", "enable javascript")
_ROLE_MARKERS = (
    "responsibil", "about the role", "what you'll", "what you’ll", "your role",
    "key activities", "duties",
)
_REQUIREMENT_MARKERS = (
    "requirement", "qualification", "about you", "who you are", "experience",
    "skills", "ideal candidate", "what we're looking for", "what we’re looking for",
)


@dataclass
class ImpactHydrationStats:
    candidates: int = 0
    attempted: int = 0
    hydrated: int = 0
    unavailable: int = 0


class ImpactFinalistPreparer:
    """Append public employer-page text while retaining the board summary on failure."""

    def __init__(
        self, *, config: dict | None = None, session=None,
        sleep: Callable[[float], None] = time.sleep,
    ):
        cfg = config or {}
        self.enabled = bool(cfg.get("enabled", True))
        self.max_jobs = max(0, int(cfg.get("max_jobs", 50)))
        self.delay_sec = max(0.0, float(cfg.get("delay_sec", 0.5)))
        self.timeout_sec = max(1.0, float(cfg.get("timeout_sec", 20)))
        self.session = session or requests.Session(impersonate="chrome")
        self.sleep = sleep
        self.stats = ImpactHydrationStats()

    def __call__(self, promoted: list[ScoredJob]) -> list[Job]:
        candidates = [s for s in promoted if s.job.source in IMPACT_SOURCES]
        other = [s.job for s in promoted if s.job.source not in IMPACT_SOURCES]
        self.stats.candidates = len(candidates)
        if not self.enabled:
            return other + [_mark_incomplete_evidence(s.job) for s in candidates]

        def recency(scored: ScoredJob) -> float:
            value = scored.job.posted_at
            if value is None:
                return float("-inf")
            if value.tzinfo is None:
                value = value.replace(tzinfo=timezone.utc)
            return value.timestamp()

        candidates.sort(key=lambda s: (s.score, recency(s)), reverse=True)
        jobs: list[Job] = []
        for index, scored in enumerate(candidates):
            if index >= self.max_jobs:
                jobs.append(_mark_incomplete_evidence(scored.job))
                continue
            if index and self.delay_sec:
                self.sleep(self.delay_sec)
            jobs.append(
                self._hydrate(scored.job) or _mark_incomplete_evidence(scored.job)
            )

        log.info(
            "impact hydration: candidates=%d attempted=%d hydrated=%d unavailable=%d",
            self.stats.candidates, self.stats.attempted,
            self.stats.hydrated, self.stats.unavailable,
        )
        return other + jobs

    def _hydrate(self, job: Job) -> Job | None:
        try:
            host = (urlparse(job.url).hostname or "").lower()
        except ValueError:
            host = ""
        if not host or host.endswith("linkedin.com"):
            self.stats.unavailable += 1
            return None
        self.stats.attempted += 1
        try:
            response = self.session.get(
                job.url, timeout=self.timeout_sec, allow_redirects=True,
            )
            if int(response.status_code) != 200:
                raise RuntimeError(f"HTTP {response.status_code}")
            body = response.text or ""
        except Exception as exc:  # curl_cffi has requests-compatible exceptions
            self.stats.unavailable += 1
            log.info("impact detail unavailable for %s: %s", job.url, exc)
            return None

        soup = BeautifulSoup(body, "lxml")
        for node in soup.select("script, style, noscript, nav, header, footer, svg"):
            node.decompose()
        root = soup.select_one("main, article, [role='main']") or soup.body
        text = strip_html(str(root)) if root else ""
        lowered = text[:1000].lower()
        if (
            len(text) < max(800, len(job.summary) + 200)
            or any(marker in lowered for marker in _BLOCK_TEXT)
            or not _contains_job_title(text, job.title)
        ):
            self.stats.unavailable += 1
            return None

        prefix = f"{job.summary}\n\nFull posting:\n".strip() + "\n"
        budget = max(0, SUMMARY_LIMIT - len(prefix) - 7)
        detail = _condense_detail(text, budget)
        combined = prefix + detail
        self.stats.hydrated += 1
        return _mark_incomplete_evidence(replace(job, summary=combined))


def cap_incomplete_impact_scores(scored: list[ScoredJob]) -> list[ScoredJob]:
    """Keep teaser-only impact roles exploratory rather than apply-today."""
    out: list[ScoredJob] = []
    for item in scored:
        if INCOMPLETE_EVIDENCE_TAG not in item.job.tags or item.score < 7:
            out.append(item)
            continue
        reason = item.reason.rstrip(" .")[:210]
        reason = (
            f"{reason}. Full responsibilities and requirements were unavailable, "
            "so this remains exploratory."
        )
        out.append(ScoredJob(
            job=item.job, score=6, headline=item.headline,
            reason=reason, summary=item.summary,
        ))
    return out


def _mark_incomplete_evidence(job: Job) -> Job:
    text = job.summary.lower()
    sufficiently_detailed = (
        len(text) >= 1200
        and any(marker in text for marker in _ROLE_MARKERS)
        and any(marker in text for marker in _REQUIREMENT_MARKERS)
    )
    if sufficiently_detailed:
        if INCOMPLETE_EVIDENCE_TAG in job.tags:
            return replace(
                job,
                tags=tuple(tag for tag in job.tags if tag != INCOMPLETE_EVIDENCE_TAG),
            )
        return job
    if INCOMPLETE_EVIDENCE_TAG in job.tags:
        return job
    return replace(job, tags=(*job.tags, INCOMPLETE_EVIDENCE_TAG))


def _contains_job_title(text: str, title: str) -> bool:
    """Reject generic careers pages that do not identify this vacancy."""
    words = [
        word for word in re.findall(r"[a-z0-9]+", title.lower())
        if len(word) >= 3 and word not in {"the", "and", "for", "with", "all"}
    ]
    if not words:
        return False
    page_words = set(re.findall(r"[a-z0-9]+", text.lower()))
    required = min(len(words), max(2, math.ceil(len(words) * 0.6)))
    return sum(word in page_words for word in set(words)) >= required


def _condense_detail(text: str, budget: int) -> str:
    if len(text) <= budget:
        return text
    lowered = text.lower()

    def first(markers: tuple[str, ...]) -> int | None:
        positions = [lowered.find(marker) for marker in markers]
        found = [position for position in positions if position >= 0]
        return min(found) if found else None

    role = first(("about the role", "responsibilities", "what you'll own", "what you’ll own"))
    requirements = first((
        "about you", "requirements", "qualifications", "what we're looking for",
        "what we’re looking for", "who you are",
    ))
    if role is None and requirements is None:
        head = budget // 2
        return f"{text[:head]}\n[...]\n{text[-(budget - head - 7):]}"

    chunks = [text[:800]]
    if role is not None:
        chunks.append(text[role:role + 1800])
    if requirements is not None:
        chunks.append(text[requirements:requirements + 2400])
    chunks.append(text[-400:])
    return "\n[...]\n".join(chunks)[:budget]
