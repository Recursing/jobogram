"""Welcome to the Jungle jobs via its public production Algolia index.

Adapted from speedyapply/JobSpy PR #358. We keep WTTJ as a first-class source
here until that PR ships upstream, and retain the ``profile`` HTML because it
contains requirements (especially language requirements) needed by our filters.
"""

from __future__ import annotations

import logging
import os
import time
from dataclasses import replace
from urllib.parse import urlencode

from bs4 import BeautifulSoup
from curl_cffi import requests

from ..models import Job, ScoredJob
from ..prefilter import should_skip
from .base import JobSource, SUMMARY_LIMIT, location_pattern, parse_datetime, strip_html

log = logging.getLogger(__name__)

API_URL = "https://csekhvms53-dsn.algolia.net/1/indexes/wk_cms_jobs_production/query"
ALGOLIA_APP_ID = "CSEKHVMS53"


class WttjSource(JobSource):
    name = "wttj"

    def __init__(self, config: dict, *, session=None, sleep=time.sleep):
        super().__init__(config)
        self.session = session or requests.Session(impersonate="chrome")
        self.sleep = sleep
        self.session.headers.update({
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Origin": "https://www.welcometothejungle.com",
            "Referer": "https://www.welcometothejungle.com/",
            "x-algolia-application-id": ALGOLIA_APP_ID,
        })

    def fetch(self) -> list[Job]:
        key = os.environ.get("WTTJ_ALGOLIA_KEY")
        if not key:
            self.errors.append("WTTJ_ALGOLIA_KEY is required")
            return []
        self.session.headers["x-algolia-api-key"] = key
        queries = list(self.config.get("queries") or [""])
        results_per_query = min(100, max(1, int(self.config.get("results_per_query", 50))))
        pages_per_query = max(1, int(self.config.get("pages_per_query", 1)))
        delay_sec = max(0.0, float(self.config.get("delay_sec", 1.0)))
        location_re = location_pattern(self.config, default=r".")

        jobs: dict[str, Job] = {}
        for query_no, query in enumerate(queries):
            for page in range(pages_per_query):
                try:
                    hits = self._fetch_page(query, page, results_per_query)
                except Exception as exc:  # curl_cffi uses requests-compatible exceptions
                    self.errors.append(
                        f"query {query!r} page {page + 1} failed: {exc}"
                    )
                    log.warning("wttj query %r page %d failed: %s", query, page + 1, exc)
                    break
                if not hits:
                    break
                for hit in hits:
                    parsed = _hit_to_job(hit)
                    if parsed is None:
                        continue
                    location_text = parsed.location or ""
                    if not location_re.search(location_text) and not (
                        parsed.is_remote and location_re.search("Remote Europe")
                    ):
                        continue
                    # WTTJ can replicate a URL under multiple ephemeral objectIDs.
                    jobs.setdefault(parsed.url, parsed)
            if query_no + 1 < len(queries) and delay_sec:
                self.sleep(delay_sec)

        out = list(jobs.values())
        log.info("wttj: %d unique relevant listings across %d queries", len(out), len(queries))
        return out

    def _fetch_page(self, query: str, page: int, hits_per_page: int) -> list[dict]:
        params = urlencode({
            "query": query,
            "page": page,
            "hitsPerPage": hits_per_page,
        })
        response = self.session.post(
            API_URL,
            json={"params": params},
            timeout=float(self.config.get("timeout_sec", 30)),
        )
        response.raise_for_status()
        body = response.json()
        return body.get("hits", []) if isinstance(body, dict) else []


class WttjFinalistPreparer:
    """Hydrate promoted WTTJ jobs from their public detail pages."""

    def __init__(
        self,
        *,
        prefilter_config: dict,
        config: dict,
        errors: list[str] | None = None,
        deferred: set[tuple[str, str]] | None = None,
        session=None,
        sleep=time.sleep,
    ):
        self.prefilter_config = prefilter_config
        self.config = config
        self.errors = errors
        self.deferred = deferred
        self.session = session or requests.Session(impersonate="chrome")
        self.sleep = sleep

    def __call__(self, promoted: list[ScoredJob]) -> list[Job]:
        candidates = sorted(
            (scored for scored in promoted if scored.job.source == "wttj"),
            key=lambda scored: (
                scored.score,
                scored.job.posted_at.timestamp() if scored.job.posted_at else float("-inf"),
            ),
            reverse=True,
        )
        maximum = max(0, int(self.config.get("hydrate_max_jobs", 100)))
        delay = max(0.0, float(self.config.get("hydrate_delay_sec", 10.0)))
        capped = max(0, len(candidates) - maximum)
        hydrated: list[Job] = []
        unavailable = 0
        parse_failures = 0
        blocked = False
        processed = 0
        for index, scored in enumerate(candidates[:maximum]):
            processed = index + 1
            if index and delay:
                self.sleep(delay)
            try:
                response = self.session.get(
                    scored.job.url,
                    timeout=float(self.config.get("timeout_sec", 30)),
                    allow_redirects=True,
                )
                # WTTJ returns a 202 AWS WAF challenge page after throttling.
                # Further requests in this run only repeat the challenge.
                if response.status_code == 202 and "awsWafCookieDomainList" in response.text:
                    blocked = True
                    processed = index
                    break
                response.raise_for_status()
            except Exception as exc:
                unavailable += 1
                log.warning("wttj detail failed for %s: %s", scored.job.url, exc)
                continue
            node = BeautifulSoup(response.text or "", "lxml").select_one(
                '[data-testid="job-section-description"]'
            )
            summary = strip_html(str(node))[:SUMMARY_LIMIT] if node else ""
            if not summary:
                parse_failures += 1
                continue
            job = replace(scored.job, summary=summary)
            skip, reason = should_skip(job, self.prefilter_config)
            if skip:
                log.info("wttj detail prefilter: %s (%s)", job.title, reason)
                continue
            hydrated.append(job)

        if self.deferred is not None:
            self.deferred.update(
                (scored.job.source, scored.job.external_id)
                for scored in candidates[processed:]
            )

        log.info(
            "wttj hydration: candidates=%d hydrated=%d unavailable=%d "
            "parse_failures=%d capped=%d blocked=%s",
            len(candidates), len(hydrated), unavailable, parse_failures, capped, blocked,
        )
        if capped and self.errors is not None:
            self.errors.append(f"wttj hydration capped: {capped} finalists")
        if blocked and self.errors is not None:
            self.errors.append("wttj hydration blocked by site challenge")
        return hydrated


def _hit_to_job(hit: dict) -> Job | None:
    slug = str(hit.get("slug") or "").strip()
    organization = hit.get("organization") or {}
    company_slug = str(organization.get("slug") or "").strip()
    if not slug or not company_slug:
        return None

    language = str(hit.get("language") or "en").lower()
    locale = language if language in {"en", "fr", "es", "cs", "sk"} else "en"
    url = f"https://www.welcometothejungle.com/{locale}/companies/{company_slug}/jobs/{slug}"

    office = hit.get("office") or {}
    location_parts = [
        office.get("city"),
        office.get("state"),
        office.get("country") or office.get("country_code"),
    ]
    location = ", ".join(
        str(value).strip() for value in location_parts if value and str(value).strip()
    )
    remote = str(hit.get("remote") or "").lower()
    is_remote = remote in {"full", "partial"} or hit.get("workplace_type") == "remote"

    # Algolia exposes the candidate profile/requirements, not the responsibilities
    # body. This is still materially better than PR #358's empty description and
    # lets the deterministic language and seniority gates work.
    summary = strip_html(hit.get("profile") or "")[:SUMMARY_LIMIT]
    salary = _format_salary(hit)
    contract = str(hit.get("contract_type") or "").lower()
    sectors = tuple(str(value) for value in (hit.get("sectors_name") or []) if value)

    return Job(
        source="wttj",
        external_id=f"wttj-{company_slug}-{slug}",
        title=str(hit.get("name") or "(untitled)").strip(),
        employer=str(organization.get("name") or "(unknown)").strip(),
        location=location or None,
        is_remote=is_remote,
        url=url,
        board_url=url,
        posted_at=parse_datetime(hit.get("published_at") or hit.get("created_at")),
        summary=summary,
        salary=salary,
        tags=tuple(filter(None, (contract, *sectors))),
    )


def _format_salary(hit: dict) -> str | None:
    low = hit.get("salary_minimum")
    high = hit.get("salary_maximum")
    if low is None and high is None:
        return None
    currency = hit.get("salary_currency") or ""
    period = hit.get("salary_period") or ""
    if low is not None and high is not None:
        amount = f"{low}–{high}"
    else:
        amount = str(low if low is not None else high)
    return " ".join(str(value) for value in (currency, amount, period) if value).strip()
