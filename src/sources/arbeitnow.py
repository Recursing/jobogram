"""arbeitnow.com — free EU-focused job aggregator (no auth)."""

from __future__ import annotations

import logging
import time

import requests

from ..models import Job
from .base import (
    JobSource, SUMMARY_LIMIT, USER_AGENT, location_pattern, parse_datetime, strip_html,
)

log = logging.getLogger(__name__)

API_URL = "https://www.arbeitnow.com/api/job-board-api"


class ArbeitnowSource(JobSource):
    name = "arbeitnow"

    def fetch(self) -> list[Job]:
        location_re = location_pattern(self.config)
        max_pages = int(self.config.get("max_pages", 3))

        all_jobs: dict[str, Job] = {}
        for page in range(1, max_pages + 1):
            try:
                hits = self._fetch_page(page)
            except requests.RequestException as e:
                self.errors.append(f"page {page} failed: {e}")
                log.warning("arbeitnow page %d failed: %s", page, e)
                break
            if not hits:
                break

            for hit in hits:
                location = hit.get("location") or ""
                if not location_re.search(location):
                    # arbeitnow tags are sometimes the only geographic signal
                    tags = " ".join(hit.get("tags") or []) + " " + " ".join(hit.get("job_types") or [])
                    if not location_re.search(tags):
                        continue

                slug = str(hit.get("slug") or hit.get("id") or "")
                if not slug:
                    continue
                if slug in all_jobs:
                    continue

                title = (hit.get("title") or "").strip()
                employer = (hit.get("company_name") or "").strip()
                description = strip_html(hit.get("description") or "")[:SUMMARY_LIMIT]
                posted_at = parse_datetime(hit.get("created_at"))
                is_remote = bool(hit.get("remote"))

                all_jobs[slug] = Job(
                    source=self.name,
                    external_id=slug,
                    title=title,
                    employer=employer or "(unknown)",
                    location=location or None,
                    is_remote=is_remote,
                    url=hit.get("url") or "",
                    board_url=f"https://www.arbeitnow.com/jobs/companies/{slug}",
                    posted_at=posted_at,
                    summary=description,
                    salary=None,
                    tags=tuple(hit.get("tags") or []),
                )

            time.sleep(1.0)

        out = list(all_jobs.values())
        log.info("arbeitnow: %d unique listings across %d pages", len(out), min(page, max_pages))
        return out

    def _fetch_page(self, page: int) -> list[dict]:
        url = f"{API_URL}?page={page}"
        log.info("arbeitnow: GET %s", url)
        r = requests.get(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"}, timeout=30)
        r.raise_for_status()
        body = r.json()
        return body.get("data", body if isinstance(body, list) else [])
