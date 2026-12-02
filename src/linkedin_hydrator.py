"""Hydrate screened LinkedIn finalists through LinkedIn's anonymous guest API."""

from __future__ import annotations

import logging
import random
import re
import time
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Callable

from bs4 import BeautifulSoup

from .models import Job, ScoredJob
from .prefilter import should_skip
from .sources.base import strip_html

log = logging.getLogger(__name__)
DETAIL_URL = "https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{job_id}"
MAX_DESCRIPTION_CHARS = 30000
_BLOCK_MARKERS = ("authwall", "join linkedin", "sign in to linkedin", "linkedin login")


@dataclass
class HydrationStats:
    candidates: int = 0
    attempted: int = 0
    hydrated: int = 0
    unavailable: int = 0
    closed: int = 0
    parse_failures: int = 0
    capped: int = 0
    circuit_break_reason: str | None = None


def is_linkedin_job(job: Job) -> bool:
    return job.source.lower() in {"linkedin", "jobspy-linkedin"}


def linkedin_job_id(job: Job) -> str | None:
    for value in (job.external_id, job.url, job.board_url or ""):
        matches = re.findall(r"(?<!\d)(\d{6,})(?!\d)", value)
        if matches:
            return matches[-1]
    return None


def _new_session():
    from curl_cffi import requests

    return requests.Session(impersonate="chrome")


class LinkedInHydrator:
    def __init__(
        self,
        *,
        delay_sec: float = 10.0,
        jitter: float = 0.25,
        max_jobs: int = 200,
        timeout_sec: float = 20.0,
        session=None,
        sleep: Callable[[float], None] = time.sleep,
        uniform: Callable[[float, float], float] = random.uniform,
    ):
        self.delay_sec = max(0.0, float(delay_sec))
        self.jitter = max(0.0, float(jitter))
        self.max_jobs = max(0, int(max_jobs))
        self.timeout_sec = float(timeout_sec)
        self.session = session
        self.sleep = sleep
        self.uniform = uniform
        self.stats = HydrationStats()
        self._made_request = False
        self._rate_limit_retried = False

    def hydrate(self, job: Job) -> Job | None:
        job_id = linkedin_job_id(job)
        if not job_id:
            self.stats.unavailable += 1
            return None

        self.stats.attempted += 1
        for attempt in range(2):
            if self._made_request and self.delay_sec:
                factor = self.uniform(1.0 - self.jitter, 1.0 + self.jitter)
                self.sleep(self.delay_sec * factor)
            self._made_request = True
            try:
                if self.session is None:
                    self.session = _new_session()
                response = self.session.get(
                    DETAIL_URL.format(job_id=job_id),
                    timeout=self.timeout_sec,
                    allow_redirects=True,
                )
            except Exception as exc:  # curl_cffi has its own requests exception types
                if attempt == 0 and _is_transient_exception(exc):
                    continue
                log.warning("linkedin hydration failed for %s: %s", job_id, exc)
                self.stats.unavailable += 1
                return None

            status = int(response.status_code)
            body = response.text or ""
            lowered_body = body.lower()
            final_url = str(getattr(response, "url", "") or "").lower()
            if status == 429 and attempt == 0 and not self._rate_limit_retried:
                wait = _retry_after_seconds(getattr(response, "headers", {}))
                if wait <= 300:
                    # One cooldown per run. Respect longer server delays by
                    # opening the circuit instead of retrying prematurely.
                    self._rate_limit_retried = True
                    log.warning("linkedin hydration rate limited; cooling down for %.0fs", wait)
                    self.sleep(wait)
                    continue
            blocked = (
                status in (401, 403, 429, 999)
                or any(marker in lowered_body for marker in _BLOCK_MARKERS)
                or any(marker in final_url for marker in ("authwall", "signup", "login"))
            )
            if blocked:
                self.stats.circuit_break_reason = (
                    f"http-{status}" if status in (401, 403, 429, 999) else "authwall"
                )
                return None
            if status == 404:
                self.stats.unavailable += 1
                self.stats.closed += 1
                return None
            if status >= 500:
                if attempt == 0:
                    continue
                self.stats.unavailable += 1
                return None
            if status != 200:
                self.stats.unavailable += 1
                return None

            node = BeautifulSoup(body, "lxml").select_one(".show-more-less-html__markup")
            summary = strip_html(str(node)) if node else ""
            # Qualifications and language requirements often follow a long
            # responsibilities section. Never silently score only the head.
            # Unusually large documents remain retryable for inspection.
            if len(summary) > MAX_DESCRIPTION_CHARS:
                self.stats.parse_failures += 1
                return None
            if not summary.strip():
                self.stats.parse_failures += 1
                return None
            self.stats.hydrated += 1
            return replace(job, summary=summary)
        return None


def _is_transient_exception(exc: Exception) -> bool:
    if isinstance(exc, (ConnectionError, TimeoutError)):
        return True
    try:
        from curl_cffi.requests.errors import RequestsError

        return isinstance(exc, RequestsError)
    except ImportError:
        return False


def _retry_after_seconds(headers) -> float:
    value = headers.get("Retry-After", headers.get("retry-after", ""))
    try:
        return max(60.0, float(value))
    except (TypeError, ValueError):
        try:
            date = parsedate_to_datetime(value)
            return max(60.0, (date - datetime.now(timezone.utc)).total_seconds())
        except (TypeError, ValueError, OverflowError):
            return 120.0


class LinkedInFinalistPreparer:
    """Cascade hook that hydrates and re-prefilters promoted finalists."""

    def __init__(
        self,
        *,
        prefilter_config: dict,
        hydration_config: dict | None = None,
        errors: list[str] | None = None,
        deferred: set[tuple[str, str]] | None = None,
        hydrator: LinkedInHydrator | None = None,
    ):
        cfg = hydration_config or {}
        self.prefilter_config = prefilter_config
        self.errors = errors
        self.deferred = deferred
        self.hydrator = hydrator or LinkedInHydrator(
            delay_sec=cfg.get("delay_sec", 10.0),
            jitter=cfg.get("jitter", 0.25),
            max_jobs=cfg.get("max_jobs", 200),
            timeout_sec=cfg.get("timeout_sec", 20.0),
        )

    def __call__(self, promoted: list[ScoredJob]) -> list[Job]:
        linked = [s for s in promoted if is_linkedin_job(s.job)]
        other = [s.job for s in promoted if not is_linkedin_job(s.job)]
        stats = self.hydrator.stats
        stats.candidates = len(linked)

        def recency(scored: ScoredJob) -> float:
            value = scored.job.posted_at
            if value is None:
                return float("-inf")
            if value.tzinfo is None:
                value = value.replace(tzinfo=timezone.utc)
            return value.timestamp()

        linked.sort(key=lambda s: (s.score, recency(s)), reverse=True)
        unique_linked: list[ScoredJob] = []
        seen_ids: set[str] = set()
        for scored in linked:
            job_id = linkedin_job_id(scored.job)
            dedup_key = job_id or f"{scored.job.source}:{scored.job.external_id}"
            if dedup_key in seen_ids:
                continue
            seen_ids.add(dedup_key)
            unique_linked.append(scored)
        stats.capped = max(0, len(unique_linked) - self.hydrator.max_jobs)
        hydrated: list[Job] = []
        processed = 0
        for scored in unique_linked[: self.hydrator.max_jobs]:
            processed += 1
            closed_before = stats.closed
            job = self.hydrator.hydrate(scored.job)
            if (job is None and self.deferred is not None
                    and stats.closed == closed_before):
                self.deferred.add((scored.job.source, scored.job.external_id))
            if job is not None:
                skip, reason = should_skip(job, self.prefilter_config)
                if skip:
                    log.info("linkedin hydration prefilter: %s (%s)", job.title, reason)
                else:
                    hydrated.append(job)
            if stats.circuit_break_reason:
                processed -= 1  # The blocked listing should be retried too.
                break
        if self.deferred is not None:
            self.deferred.update(
                (scored.job.source, scored.job.external_id)
                for scored in unique_linked[processed:]
            )

        log.info(
            "linkedin hydration: candidates=%d attempted=%d hydrated=%d "
            "unavailable=%d parse_failures=%d capped=%d circuit_break=%s",
            stats.candidates, stats.attempted, stats.hydrated, stats.unavailable,
            stats.parse_failures, stats.capped, stats.circuit_break_reason or "none",
        )
        if self.errors is not None:
            retryable_unavailable = stats.unavailable - stats.closed
            if retryable_unavailable or stats.parse_failures:
                self.errors.append(
                    "linkedin hydration incomplete: "
                    f"unavailable={retryable_unavailable}, parse_failures={stats.parse_failures}"
                )
            if stats.capped:
                self.errors.append(f"linkedin hydration capped: {stats.capped} finalists")
            if stats.circuit_break_reason:
                self.errors.append(
                    f"linkedin hydration circuit breaker: {stats.circuit_break_reason}"
                )
        return other + hydrated
