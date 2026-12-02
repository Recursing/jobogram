"""Per-company ATS feeds — Greenhouse, Ashby, Lever, Workable.

Each platform exposes a public per-board JSON endpoint. We sweep a curated
list of companies (in config) and union the results. Filtering by location
keyword happens in this module so we keep the LLM scorer cheap.

Greenhouse:  https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true
Ashby:       https://api.ashbyhq.com/posting-api/job-board/{slug}?includeCompensation=true
Lever:       https://api.lever.co/v0/postings/{slug}?mode=json
Workable:    https://apply.workable.com/api/v1/widget/accounts/{slug}?details=true
"""

from __future__ import annotations

import logging
import re
from dataclasses import replace
from datetime import datetime, timezone

import requests

from ..models import Job
from .base import (
    JobSource, SUMMARY_LIMIT, USER_AGENT, location_matches, location_pattern,
    parse_datetime, strip_html,
)

log = logging.getLogger(__name__)


class ATSSource(JobSource):
    name = "ats"

    def fetch(self) -> list[Job]:
        boards: list[dict] = self.config.get("boards", [])
        location_re = location_pattern(self.config)
        timeout = int(self.config.get("timeout_sec", 20))

        all_jobs: list[Job] = []
        for entry in boards:
            ats = entry.get("ats", "").lower()
            slug = entry.get("slug", "")
            if not ats or not slug:
                continue
            try:
                fetcher = _FETCHERS[ats]
                try:
                    jobs = fetcher(slug, location_re, timeout, self.config)
                except Exception as first_error:  # noqa: BLE001
                    log.warning(
                        "ats[%s/%s] failed once; retrying: %s", ats, slug, first_error
                    )
                    jobs = fetcher(slug, location_re, timeout, self.config)
                if name := str(entry.get("name") or "").strip():
                    jobs = [replace(job, employer=name) for job in jobs]
                log.info("ats[%s/%s]: %d matched", ats, slug, len(jobs))
                all_jobs.extend(jobs)
            except KeyError:
                detail = f"unknown platform {ats!r} ({slug})"
                self.errors.append(detail)
                log.warning("ats: %s", detail)
            except Exception as e:  # noqa: BLE001
                self.errors.append(f"{ats}/{slug} failed after retry: {e}")
                log.warning("ats[%s/%s] failed after retry: %s", ats, slug, e)
        return all_jobs


# ─── Greenhouse ──────────────────────────────────────────────────────────────

def _greenhouse(
    slug: str, location_re: re.Pattern, timeout: int, config: dict | None = None,
) -> list[Job]:
    url = f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true"
    r = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=timeout)
    r.raise_for_status()
    data = r.json()

    jobs: list[Job] = []
    for j in data.get("jobs", []):
        loc_name = (j.get("location") or {}).get("name") or ""
        if not _location_matches(loc_name, location_re, config):
            continue
        ext_id = str(j.get("id"))
        url_ext = j.get("absolute_url") or ""
        title = (j.get("title") or "").strip()
        posted = parse_datetime(j.get("first_published") or j.get("updated_at"))
        summary = strip_html(j.get("content") or "")[:SUMMARY_LIMIT]

        jobs.append(Job(
            source="ats-greenhouse",
            external_id=f"{slug}/{ext_id}",
            title=title,
            employer=_pretty_slug(slug),
            location=loc_name or None,
            is_remote="remote" in loc_name.lower(),
            url=url_ext,
            board_url=url_ext,
            posted_at=posted,
            summary=summary,
            salary=None,
            tags=(),
        ))
    return jobs


# ─── Ashby ───────────────────────────────────────────────────────────────────

def _ashby(
    slug: str, location_re: re.Pattern, timeout: int, config: dict | None = None,
) -> list[Job]:
    url = f"https://api.ashbyhq.com/posting-api/job-board/{slug}?includeCompensation=true"
    r = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=timeout)
    r.raise_for_status()
    data = r.json()

    jobs: list[Job] = []
    for j in data.get("jobs", []):
        # Ashby reports primary + secondary locations. Search across both,
        # including structured countries so a US-only "Remote" is not global.
        primary = j.get("location") or ""
        secondaries = j.get("secondaryLocations") or []
        location_records = [(primary, j)] + [
            (s.get("location", ""), s) if isinstance(s, dict) else (str(s), {})
            for s in secondaries
        ]
        all_locs = [loc for loc, _record in location_records]
        candidates = [
            " ".join(part for part in (loc, _address_country(record)) if part).strip()
            for loc, record in location_records
        ]
        matched_locations = [
            raw for raw, candidate in zip(all_locs, candidates, strict=False)
            if _location_matches(candidate, location_re, config)
        ]
        if not matched_locations:
            continue

        ext_id = str(j.get("id"))
        title = (j.get("title") or "").strip()
        posted = parse_datetime(j.get("publishedAt"))
        summary = strip_html(j.get("descriptionHtml") or "")[:SUMMARY_LIMIT]
        is_remote = bool(j.get("isRemote") or (j.get("workplaceType") or "").lower() == "remote")
        url_ext = j.get("jobUrl") or j.get("applyUrl") or ""

        jobs.append(Job(
            source="ats-ashby",
            external_id=f"{slug}/{ext_id}",
            title=title,
            employer=_pretty_slug(slug),
            # If only a secondary location is eligible, show that rather than
            # the out-of-scope primary location.
            location=(primary if primary in matched_locations else "; ".join(matched_locations)) or None,
            is_remote=is_remote,
            url=url_ext,
            board_url=url_ext,
            posted_at=posted,
            summary=summary,
            salary=None,
            tags=tuple(t for t in [j.get("department"), j.get("team")] if t),
        ))
    return jobs


# ─── Lever ───────────────────────────────────────────────────────────────────

def _lever(
    slug: str, location_re: re.Pattern, timeout: int, config: dict | None = None,
) -> list[Job]:
    url = f"https://api.lever.co/v0/postings/{slug}?mode=json"
    r = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=timeout)
    r.raise_for_status()
    data = r.json()

    jobs: list[Job] = []
    for j in data:
        cats = j.get("categories") or {}
        loc = cats.get("location") or ""
        country = j.get("country") or ""
        if not _location_matches(" ".join((loc, country)), location_re, config):
            continue
        ext_id = str(j.get("id"))
        title = (j.get("text") or "").strip()
        posted = _parse_ms_ts(j.get("createdAt"))
        summary = strip_html(j.get("descriptionPlain") or j.get("description") or "")[:SUMMARY_LIMIT]
        is_remote = (j.get("workplaceType") or "").lower() == "remote"
        url_ext = j.get("hostedUrl") or j.get("applyUrl") or ""

        jobs.append(Job(
            source="ats-lever",
            external_id=f"{slug}/{ext_id}",
            title=title,
            employer=_pretty_slug(slug),
            location=loc or None,
            is_remote=is_remote,
            url=url_ext,
            board_url=url_ext,
            posted_at=posted,
            summary=summary,
            salary=None,
            tags=tuple(t for t in [cats.get("team"), cats.get("department"), cats.get("commitment")] if t),
        ))
    return jobs


# ─── Workable ────────────────────────────────────────────────────────────────

def _workable(
    slug: str, location_re: re.Pattern, timeout: int, config: dict | None = None,
) -> list[Job]:
    url = f"https://apply.workable.com/api/v1/widget/accounts/{slug}?details=true"
    r = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=timeout)
    r.raise_for_status()
    data = r.json()

    jobs: list[Job] = []
    for j in data.get("jobs", []):
        loc_pieces = [j.get("city") or "", j.get("country") or "", j.get("state") or ""]
        loc = ", ".join([p for p in loc_pieces if p]).strip(", ")
        if not _location_matches(loc, location_re, config):
            continue

        shortcode = str(j.get("shortcode") or j.get("id") or "")
        title = (j.get("title") or "").strip()
        posted = parse_datetime(j.get("published_on") or j.get("created_at"))
        summary = strip_html(j.get("description") or "")[:SUMMARY_LIMIT]
        is_remote = bool(j.get("telecommuting"))
        url_ext = j.get("application_url") or j.get("url") or ""

        jobs.append(Job(
            source="ats-workable",
            external_id=f"{slug}/{shortcode}",
            title=title,
            employer=_pretty_slug(slug),
            location=loc or None,
            is_remote=is_remote,
            url=url_ext,
            board_url=url_ext,
            posted_at=posted,
            summary=summary,
            salary=None,
            tags=tuple(t for t in [j.get("department"), j.get("industry")] if t),
        ))
    return jobs


_FETCHERS = {
    "greenhouse": _greenhouse,
    "ashby": _ashby,
    "lever": _lever,
    "workable": _workable,
}


# ─── helpers ─────────────────────────────────────────────────────────────────

def _parse_ms_ts(v) -> datetime | None:
    """Lever returns milliseconds since epoch."""
    if not v:
        return None
    try:
        return datetime.fromtimestamp(int(v) / 1000, tz=timezone.utc)
    except (TypeError, ValueError, OSError):
        return None


def _pretty_slug(slug: str) -> str:
    """Best-effort 'watershed' → 'Watershed'."""
    return slug.replace("-", " ").replace("_", " ").title()


def _location_matches(
    location: str, location_re: re.Pattern, config: dict | None,
) -> bool:
    # Keep the fetcher helpers backwards-compatible for direct callers.
    return (
        location_matches(location, config, location_re)
        if config is not None
        else bool(location_re.search(location))
    )


def _address_country(record: dict) -> str:
    address = record.get("address") or {}
    postal = address.get("postalAddress") or {}
    return str(postal.get("addressCountry") or "")
