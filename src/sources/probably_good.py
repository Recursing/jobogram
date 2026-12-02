"""Probably Good job board (Algolia-backed)."""

from __future__ import annotations

import logging
import os

import requests

from ..models import Job
from .base import (
    JobSource, SUMMARY_LIMIT, USER_AGENT, deadline_has_passed, names, parse_datetime,
    probably_good_locations, strip_html,
)

log = logging.getLogger(__name__)

ALGOLIA_URL = "https://OJJMNNBR0H-dsn.algolia.net/1/indexes/jobs_prod/query"
APP_ID = "OJJMNNBR0H"
LISTING_BASE = "https://jobs.probablygood.org/jobs/"


class ProbablyGoodSource(JobSource):
    name = "pg"

    def fetch(self) -> list[Job]:
        key = os.environ.get("PROBABLY_GOOD_ALGOLIA_KEY")
        if not key:
            self.errors.append("PROBABLY_GOOD_ALGOLIA_KEY is required")
            return []
        loc_filters = probably_good_locations(self.config)
        exp_filters: list[str] = self.config.get("experience_levels", [])
        wl_filters: list[str] = self.config.get("workloads", [])

        facet_filters: list[list[str]] = []
        if loc_filters:
            facet_filters.append([f"locations.algolia_filter_name:{v}" for v in loc_filters])
        if exp_filters:
            facet_filters.append([f"tags_experience.name:{v}" for v in exp_filters])
        if wl_filters:
            facet_filters.append([f"tags_workload.name:{v}" for v in wl_filters])

        body = {
            "hitsPerPage": 1000,
            "page": 0,
            "facetFilters": facet_filters,
        }
        log.info("pg: querying Algolia (%d facet groups)", len(facet_filters))

        r = requests.post(
            ALGOLIA_URL,
            headers={
                "X-Algolia-Application-Id": APP_ID,
                "X-Algolia-API-Key": key,
                "Content-Type": "application/json",
                "User-Agent": USER_AGENT,
            },
            json=body,
            timeout=30,
        )
        r.raise_for_status()
        hits = r.json().get("hits", [])
        log.info("pg: %d hits", len(hits))

        jobs: list[Job] = []
        for hit in hits:
            if deadline_has_passed(hit.get("closes_at")):
                continue
            url = hit.get("url_external_with_utm") or hit.get("url_external") or ""
            slug = hit.get("slug") or str(hit.get("id") or "")
            board_url = LISTING_BASE + slug if slug else None

            org = hit.get("org") or {}
            employer = org.get("name") or ""

            location, is_remote = _format_location(hit.get("locations") or [])
            posted_at = parse_datetime(
                hit.get("published_at")
                or hit.get("created_at")
                or hit.get("posted_at")
            )

            description = strip_html(hit.get("description") or "")[:SUMMARY_LIMIT]

            tags = tuple(names(hit.get("tags_area")) + names(hit.get("tags_skill")))

            jobs.append(Job(
                source=self.name,
                external_id=str(hit.get("id") or slug),
                title=str(hit.get("title", "")).strip(),
                employer=str(employer).strip(),
                location=location,
                is_remote=is_remote,
                url=url,
                board_url=board_url,
                posted_at=posted_at,
                summary=description,
                salary=hit.get("salary_text") or None,
                tags=tags,
            ))

        return jobs
def _format_location(locations: list[dict]) -> tuple[str | None, bool]:
    if not locations:
        return None, False
    parts: list[str] = []
    is_remote = False
    seen = set()
    for loc in locations:
        if loc.get("is_remote"):
            is_remote = True
        # Prefer the algolia_filter_name; fall back to name.
        s = (loc.get("algolia_filter_name") or loc.get("name") or "").replace("[country] ", "").replace("[city] ", "").replace("[remote] ", "")
        if s and s not in seen:
            parts.append(s)
            seen.add(s)
    return ("; ".join(parts) if parts else None), is_remote
