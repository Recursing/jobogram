"""TheirStack — paid aggregator (~10k jobs/mo on Pro tier).

Each (country × keyword) pair is one POST to /v1/jobs/search. We keep the query
matrix tight to stay well within the monthly credit budget — 10 country/keyword
sweeps × 25 jobs each = 250 records per run.

Auth: Bearer JWT in `THEIRSTACK_API_KEY`.
"""

from __future__ import annotations

import logging
import os
import time

import requests

from ..models import Job
from .base import JobSource, USER_AGENT, parse_datetime, strip_html

log = logging.getLogger(__name__)

API_URL = "https://api.theirstack.com/v1/jobs/search"


class TheirStackSource(JobSource):
    name = "theirstack"

    def fetch(self) -> list[Job]:
        token = os.environ.get("THEIRSTACK_API_KEY")
        if not token:
            log.info("theirstack: THEIRSTACK_API_KEY not set; skipping")
            return []

        searches: list[dict] = self.config.get("searches", [])
        max_age_days: int = int(self.config.get("posted_at_max_age_days", 14))
        per_query_limit: int = int(self.config.get("limit_per_query", 25))
        delay_sec: float = float(self.config.get("delay_sec", 1.0))

        all_jobs: dict[str, Job] = {}
        for s in searches:
            try:
                hits = self._search(token, s, max_age_days, per_query_limit)
            except requests.RequestException as e:
                self.errors.append(f"search {_label(s)} failed: {e}")
                log.warning("theirstack: search %s failed: %s", _label(s), e)
                continue

            log.info("theirstack[%s]: %d hits", _label(s), len(hits))
            for hit in hits:
                job = _hit_to_job(hit)
                if job is None:
                    continue
                all_jobs.setdefault(job.external_id, job)

            time.sleep(delay_sec)

        out = list(all_jobs.values())
        log.info("theirstack: %d unique listings across %d searches", len(out), len(searches))
        return out

    def _search(self, token: str, search: dict, max_age_days: int, limit: int) -> list[dict]:
        body = {
            "order_by": [
                {"desc": True, "field": "date_posted"},
                {"desc": True, "field": "discovered_at"},
            ],
            "offset": 0,
            "page": 0,
            "limit": limit,
            "posted_at_max_age_days": max_age_days,
            "job_title_or": search.get("title_or", []),
            "job_title_pattern_or": search.get("title_pattern_or", []),
            "job_country_code_or": search.get("country_code_or", []),
            "job_description_pattern_or": search.get("description_pattern_or", []),
            "job_description_pattern_is_case_insensitive": True,
            "job_seniority_or": search.get("seniority_or", []),
            "blur_company_data": False,
            "include_total_results": False,
        }
        r = requests.post(API_URL, json=body, headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "User-Agent": USER_AGENT,
        }, timeout=60)
        r.raise_for_status()
        data = r.json()
        return data.get("data", data) if isinstance(data, dict) else data


def _label(search: dict) -> str:
    bits = []
    if search.get("country_code_or"):
        bits.append("/".join(search["country_code_or"]))
    if search.get("title_pattern_or"):
        bits.append(",".join(search["title_pattern_or"])[:40])
    elif search.get("title_or"):
        bits.append(",".join(search["title_or"])[:40])
    return " · ".join(bits) or "?"


def _hit_to_job(hit: dict) -> Job | None:
    job_id = hit.get("id") or hit.get("job_id") or hit.get("url")
    if not job_id:
        return None

    title = (hit.get("job_title") or hit.get("title") or "").strip()
    # `company` is usually a plain string; `company_object` is the structured form.
    employer = ""
    raw_company = hit.get("company")
    if isinstance(raw_company, str):
        employer = raw_company
    elif isinstance(raw_company, dict):
        employer = raw_company.get("name", "")
    if not employer:
        co = hit.get("company_object") or {}
        if isinstance(co, dict):
            employer = co.get("name", "")
    if not employer:
        employer = hit.get("company_name", "")
    employer = (employer or "").strip() or "(unknown)"

    location_parts = []
    for k in ("location", "short_location"):
        v = hit.get(k)
        if v:
            location_parts.append(str(v))
    if hit.get("country") and not location_parts:
        location_parts.append(str(hit["country"]))
    location = ", ".join(dict.fromkeys(location_parts)) or None

    is_remote = bool(hit.get("remote") or hit.get("is_remote"))
    posted_at = parse_datetime(hit.get("date_posted") or hit.get("discovered_at"))
    description = strip_html(hit.get("description") or "")[:6000]
    url = hit.get("url") or hit.get("final_url") or ""

    salary = None
    sal_min = hit.get("salary_min") or hit.get("min_annual_salary_usd")
    sal_max = hit.get("salary_max") or hit.get("max_annual_salary_usd")
    if sal_min or sal_max:
        salary = f"{sal_min or '?'}–{sal_max or '?'}"

    return Job(
        source="theirstack",
        external_id=str(job_id),
        title=title or "(untitled)",
        employer=employer,
        location=location,
        is_remote=is_remote,
        url=url,
        board_url=url,
        posted_at=posted_at,
        summary=description,
        salary=salary,
        tags=tuple(t for t in (hit.get("seniority"),) if t),
    )
