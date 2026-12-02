"""80,000 Hours job board.

Pulls the full board JSON from the public Django backend and filters client-side.
"""

from __future__ import annotations

import logging
import os

import requests

from ..models import Job
from .base import (
    JobSource, SUMMARY_LIMIT, USER_AGENT, deadline_has_passed, names,
    parse_datetime, strip_html,
)

log = logging.getLogger(__name__)

API_URL = "https://backend.eawork.org/api/jobs/"
ALGOLIA_APP_ID = "W6KM1UDIB3"
ALGOLIA_SALARY_URL = (
    f"https://{ALGOLIA_APP_ID}-dsn.algolia.net/1/indexes/jobs_prod/query"
)


class EightyThousandHoursSource(JobSource):
    name = "80k"

    def fetch(self) -> list[Job]:
        scope = self.config.get("search_scope", {})
        countries = set(scope.get("countries", []))
        countries.update(("Europe (ex UK)", "Remote, Global"))
        city_keywords = [c.lower() for c in scope.get("cities", [])]

        log.info("80k: fetching %s", API_URL)
        r = requests.get(
            API_URL,
            headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
            timeout=60,
        )
        r.raise_for_status()
        raw = r.json()
        log.info("80k: %d total jobs", len(raw))
        original_salaries = _fetch_original_salaries()

        jobs: list[Job] = []
        for rec in raw:
            if deadline_has_passed(rec.get("closes_at")):
                continue
            tag_countries = names(rec.get("tags_country"))
            tag_cities = names(rec.get("tags_city"))
            tag_role_type = names(rec.get("tags_role_type"))
            tag_location_type = names(rec.get("tags_location_type"))

            if not _any_country_match(tag_countries, tag_cities, countries, city_keywords):
                continue

            if "Full-time" not in tag_role_type and "Part-time" not in tag_role_type:
                continue

            posted_at = parse_datetime(rec.get("posted_at"))
            location = _format_location(rec)
            is_remote = "Remote" in tag_location_type

            url_external = rec.get("url_external") or ""

            post = rec.get("post") or {}
            company = post.get("company") or {}
            employer = company.get("name") or ""

            # Stable id: prefer the airtable record id from the nested 'post', else fall back to URL.
            external_id = str(post.get("id_external_80_000_hours") or "") or url_external

            description = strip_html(
                rec.get("description_short") or rec.get("description") or ""
            )[:SUMMARY_LIMIT]

            tags = tuple(
                names(rec.get("tags_area"))
                + names(rec.get("tags_skill"))
                + names(rec.get("tags_exp_required"))
            )

            jobs.append(Job(
                source=self.name,
                external_id=external_id,
                title=str(rec.get("title", "")).strip(),
                employer=str(employer).strip() or "(unknown)",
                location=location,
                is_remote=is_remote,
                url=url_external,
                board_url=None,
                posted_at=posted_at,
                summary=description,
                # salary_min/max are converted floats without a currency label.
                # Use only the board's original-currency display string.
                salary=original_salaries.get(external_id),
                tags=tags,
            ))

        log.info("80k: %d jobs after filtering", len(jobs))
        return jobs


def _fetch_original_salaries() -> dict[str, str]:
    """Fetch original-currency salary labels from the public board index."""
    key = os.environ.get("EIGHTY_THOUSAND_HOURS_ALGOLIA_KEY")
    if not key:
        return {}
    headers = {
        "X-Algolia-Application-Id": ALGOLIA_APP_ID,
        "X-Algolia-API-Key": key,
        "Content-Type": "application/json",
    }
    salaries: dict[str, str] = {}
    page = 0
    try:
        while True:
            r = requests.post(
                ALGOLIA_SALARY_URL,
                headers=headers,
                json={
                    "query": "",
                    "page": page,
                    "hitsPerPage": 1000,
                    "attributesToRetrieve": ["id_external_80_000_hours", "salary"],
                },
                timeout=30,
            )
            r.raise_for_status()
            data = r.json()
            for hit in data.get("hits", []):
                external_id = str(hit.get("id_external_80_000_hours") or "")
                salary = hit.get("salary")
                if external_id and isinstance(salary, str) and salary.strip():
                    salaries[external_id] = salary.strip()
            page += 1
            if page >= int(data.get("nbPages", 1)):
                break
    except (requests.RequestException, TypeError, ValueError) as exc:
        log.warning("80k: original salary lookup failed; omitting salaries: %s", exc)
        return {}
    return salaries


def _any_country_match(tag_countries: list[str], tag_cities: list[str],
                       allowed_countries: set[str], city_keywords: list[str]) -> bool:
    for c in tag_countries:
        if c in allowed_countries:
            return True
    blob = " ".join(tag_cities).lower()
    if any(kw in blob for kw in city_keywords):
        return True
    return False


def _format_location(rec: dict) -> str | None:
    cities = names(rec.get("tags_city"))
    countries = names(rec.get("tags_country"))
    loc_type = names(rec.get("tags_location_type"))
    parts: list[str] = []
    if cities:
        parts.append(", ".join(sorted(set(cities))))
    elif countries:
        parts.append(", ".join(sorted(set(countries))))
    if "Remote" in loc_type:
        parts.append("(Remote)")
    return " ".join(parts) if parts else None
