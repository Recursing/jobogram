"""GlobalJobs.org — broad international-impact roles via its public RSS feed."""

from __future__ import annotations

import logging
import re
import time
from collections import Counter
from dataclasses import replace
from datetime import datetime
from email.utils import parsedate_to_datetime
from urllib.parse import urljoin

import feedparser
import requests
from bs4 import BeautifulSoup

from ..models import Job
from ..prefilter import should_skip
from .base import (
    JobSource, SUMMARY_LIMIT, USER_AGENT, location_matches, location_pattern, strip_html,
)

log = logging.getLogger(__name__)

FEED_URL = "https://www.globaljobs.org/jobs/feed.rss"
_TITLE_LOCATION_RE = re.compile(r"^(.*?)\s+job in\s+(.+)$", re.IGNORECASE)
_ID_RE = re.compile(r"/jobs/(\d+)")


class GlobalJobsSource(JobSource):
    name = "global-jobs"

    def fetch(self) -> list[Job]:
        timeout = int(self.config.get("timeout_sec", 30))
        delay = max(0.0, float(self.config.get("detail_delay_sec", 0.2)))
        location_re = location_pattern(self.config)
        headers = {"User-Agent": USER_AGENT, "Accept": "application/rss+xml,text/html"}
        prefilter_config = self.config.get("prefilter")
        metadata_rejections: Counter[str] = Counter()

        response = requests.get(FEED_URL, headers=headers, timeout=timeout)
        response.raise_for_status()
        feed = feedparser.parse(response.content)
        log.info("global-jobs: %d RSS entries", len(feed.entries))

        jobs: list[Job] = []
        for entry in feed.entries:
            title, location = _title_and_location(entry.get("title") or "")
            if not title or not _location_matches(location, self.config, location_re):
                continue
            board_url = str(entry.get("link") or "").strip()
            external_id = _external_id(board_url)
            if not board_url or not external_id:
                continue

            employer = _employer(entry.get("summary") or "")
            posted_at = _published_at(entry.get("published"))
            metadata_job = Job(
                source=self.name,
                external_id=external_id,
                title=title,
                employer=employer or "(unknown)",
                location=location,
                is_remote="remote" in location.lower(),
                url=board_url,
                board_url=board_url,
                posted_at=posted_at,
                summary="",
            )
            if prefilter_config is not None:
                # Language rules need the full description, so leave them for the
                # normal post-fetch prefilter. All other current rules are metadata-safe.
                skip, reason = should_skip(
                    metadata_job,
                    {**prefilter_config, "reject_blocker_languages": False},
                )
                if skip:
                    metadata_rejections[reason or "unknown"] += 1
                    continue

            description, detail_employer, apply_url = _detail(
                board_url, headers=headers, timeout=timeout
            )
            if delay:
                time.sleep(delay)
            if not description:
                continue

            jobs.append(replace(
                metadata_job,
                employer=employer or detail_employer or "(unknown)",
                url=apply_url or board_url,
                summary=description,
            ))

        if metadata_rejections:
            log.info(
                "global-jobs: skipped %d detail requests via metadata prefilter (%s)",
                sum(metadata_rejections.values()),
                ", ".join(
                    f"{reason}={count}"
                    for reason, count in metadata_rejections.most_common()
                ),
            )
        log.info("global-jobs: %d jobs after geography filtering and hydration", len(jobs))
        return jobs


def _title_and_location(value: str) -> tuple[str, str]:
    match = _TITLE_LOCATION_RE.match(value.strip())
    if not match:
        return value.strip(), ""
    return match.group(1).strip(), match.group(2).strip()


def _external_id(url: str) -> str:
    match = _ID_RE.search(url)
    return match.group(1) if match else ""


def _employer(summary_html: str) -> str:
    image = BeautifulSoup(summary_html, "lxml").find("img", alt=True)
    return str(image.get("alt") or "").strip() if image else ""


def _location_matches(location: str, config: dict, broad_re) -> bool:
    return location_matches(location, config, broad_re)


def _detail(
    url: str, *, headers: dict[str, str], timeout: int,
) -> tuple[str, str, str]:
    try:
        response = requests.get(url, headers=headers, timeout=timeout)
        response.raise_for_status()
    except requests.RequestException as exc:
        log.warning("global-jobs: detail fetch failed for %s: %s", url, exc)
        return "", "", ""
    soup = BeautifulSoup(response.text, "lxml")
    node = soup.select_one(".prose-job-description")
    employer_node = soup.select_one(".atlas-job-show-org")
    apply_node = soup.select_one("a.atlas-btn-gold[href]")
    description = strip_html(str(node))[:SUMMARY_LIMIT] if node else ""
    employer = employer_node.get_text(" ", strip=True) if employer_node else ""
    apply_url = urljoin(url, str(apply_node.get("href") or "").strip()) if apply_node else ""
    return description, employer, apply_url


def _published_at(value: object) -> datetime | None:
    if not value:
        return None
    try:
        parsed = parsedate_to_datetime(str(value))
    except (TypeError, ValueError):
        return None
    return parsed
