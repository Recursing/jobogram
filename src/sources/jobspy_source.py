"""Wrapper around `python-jobspy` (LinkedIn / Indeed / Glassdoor / Google Jobs).

JobSpy returns a pandas DataFrame; we convert each row to our `Job` dataclass.

The sites are scraped without auth so they're aggressive about blocking — keep
`results_wanted` small per query. LinkedIn is the most restrictive (rate-limits
around the 10th page).

Each (site, search_term, location) tuple is one query. We batch them with a
small delay in between.
"""

from __future__ import annotations

import logging
import time
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from ..models import Job
from .base import JobSource, SUMMARY_LIMIT, parse_datetime, strip_html

log = logging.getLogger(__name__)


class JobSpySource(JobSource):
    name = "jobspy"

    def fetch(self) -> list[Job]:
        try:
            from jobspy import scrape_jobs
        except ImportError:
            self.errors.append("package 'python-jobspy' is not installed")
            log.warning("jobspy: package 'python-jobspy' not installed; skipping")
            return []

        _patch_jobspy_linkedin_job_level()

        searches: list[dict[str, Any]] = self.config.get("searches", [])
        sites: list[str] = self.config.get("sites", ["indeed", "linkedin"])
        results_wanted: int = int(self.config.get("results_wanted", 25))
        hours_old: int | None = self.config.get("hours_old")  # e.g. 24*14 = 336 for 14d
        proxies: list[str] | None = self.config.get("proxies")
        delay_between: float = float(self.config.get("delay_sec", 3.0))
        # Detail hydration happens only after the cheap scoring pass. Keeping
        # this off prevents JobSpy from requesting every search result's page.
        linkedin_fetch_description: bool = bool(
            self.config.get("linkedin_fetch_description", False)
        )

        all_jobs: dict[str, Job] = {}

        for index, s in enumerate(searches):
            # Empty or failed queries need pacing too, particularly after 429s.
            if index:
                time.sleep(delay_between)
            term = s.get("search_term") or s.get("query") or ""
            location = s.get("location") or ""
            country = s.get("country_indeed", s.get("country", "switzerland"))
            site_subset = s.get("sites") or sites

            try:
                df = scrape_jobs(
                    site_name=site_subset,
                    search_term=term,
                    location=location,
                    country_indeed=country,
                    results_wanted=results_wanted,
                    hours_old=hours_old,
                    proxies=proxies,
                    description_format="markdown",
                    linkedin_fetch_description=linkedin_fetch_description,
                    verbose=0,
                )
            except Exception as e:  # noqa: BLE001
                self.errors.append(f"query {term!r}/{location!r} failed: {e}")
                log.warning("jobspy: query %r/%r failed: %s", term, location, e)
                continue

            log.info("jobspy[%s · %s @ %s]: %d hits",
                     ",".join(site_subset), term, location, 0 if df is None else len(df))

            if df is None or len(df) == 0:
                continue

            for _, row in df.iterrows():
                job = _row_to_job(row)
                if job is None:
                    continue
                all_jobs.setdefault(job.external_id, job)

        out = list(all_jobs.values())
        log.info("jobspy: %d unique listings across %d queries", len(out), len(searches))
        return out


def _row_to_job(row) -> Job | None:
    # Coerce each candidate individually — pandas NaN is truthy, so a chained
    # `or` would silently keep a NaN and the fallback gets skipped.
    job_id = _coerce_str(row.get("id")) or _coerce_str(row.get("job_url")) or _coerce_str(row.get("url"))
    if not job_id:
        return None
    site = _coerce_str(row.get("site")) or "unknown"

    title = _coerce_str(row.get("title")) or "(untitled)"
    employer = _coerce_str(row.get("company")) or "(unknown)"
    url = _coerce_str(row.get("job_url")) or _coerce_str(row.get("url")) or ""
    if site.lower() == "indeed":
        url = _english_indeed_url(url)

    location = _format_location(row)
    is_remote = _bool(row.get("is_remote"))

    posted_at = parse_datetime(row.get("date_posted"))

    description = _coerce_str(row.get("description")) or ""
    description = strip_html(description)[:SUMMARY_LIMIT]

    salary_min = _finite_number(row.get("min_amount"))
    salary_max = _finite_number(row.get("max_amount"))
    salary = None
    if salary_min is not None or salary_max is not None:
        salary_currency = _coerce_str(row.get("currency")) or ""
        salary_interval = _coerce_str(row.get("interval")) or ""
        if salary_min is not None and salary_max is not None:
            amount = f"{salary_min:g}–{salary_max:g}"
        else:
            amount = f"{salary_min if salary_min is not None else salary_max:g}"
        salary = f"{salary_currency} {amount} {salary_interval}".strip()

    job_type = _coerce_str(row.get("job_type"))
    tags = tuple(t for t in [job_type] if t)

    return Job(
        source=f"jobspy-{site}",
        external_id=job_id,
        title=title,
        employer=employer,
        location=location,
        is_remote=is_remote,
        url=url,
        board_url=url,
        posted_at=posted_at,
        summary=description,
        salary=salary,
        tags=tags,
    )


def _english_indeed_url(url: str) -> str:
    """Use Indeed's global host so links do not force a country-site language."""
    if not url:
        return url
    try:
        parts = urlsplit(url)
    except ValueError:
        return url
    host = (parts.hostname or "").lower()
    if host == "indeed.com" or host.endswith(".indeed.com"):
        return urlunsplit((parts.scheme or "https", "indeed.com", parts.path,
                           parts.query, parts.fragment))
    return url


def _format_location(row) -> str | None:
    # JobSpy returns a single pre-formatted "City, State, Country" string.
    loc = _coerce_str(row.get("location"))
    if loc:
        return loc
    # Fallback for older versions or other schemas:
    pieces = []
    for key in ("city", "state", "country"):
        v = _coerce_str(row.get(key))
        if v and v not in pieces:
            pieces.append(v)
    return ", ".join(pieces) if pieces else None


def _coerce_str(v: Any) -> str | None:
    if v is None:
        return None
    try:
        # pandas NaN / NaT
        import math
        if isinstance(v, float) and math.isnan(v):
            return None
    except Exception:
        pass
    s = str(v).strip()
    return s or None


def _finite_number(value: Any) -> float | None:
    """Return a finite salary amount without relying on pandas truthiness."""
    import math

    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


_jobspy_patched = False


def _patch_jobspy_linkedin_job_level() -> None:
    # Upstream bug: jobspy/linkedin/__init__.py does
    #   job_level=job_details.get("job_level", "").lower()
    # but parse_job_level() returns None when the LinkedIn detail page omits
    # the "Seniority level" criterion (common on non-US/UK locales). dict.get
    # only uses the default when the key is missing, not when the value is
    # None — so this raises AttributeError and aborts the entire query
    # (Indeed results included). Coerce None → "" at the parse_job_level
    # boundary so the downstream .lower() is safe.
    global _jobspy_patched
    if _jobspy_patched:
        return
    try:
        from jobspy import linkedin as _li_mod
    except Exception:  # noqa: BLE001
        return
    orig = getattr(_li_mod, "parse_job_level", None)
    if orig is None:
        return

    def safe_parse_job_level(soup):
        return orig(soup) or ""

    _li_mod.parse_job_level = safe_parse_job_level
    _jobspy_patched = True


def _bool(v: Any) -> bool | None:
    if v is None:
        return None
    if isinstance(v, bool):
        return v
    s = str(v).strip().lower()
    if s in ("true", "1", "yes"):
        return True
    if s in ("false", "0", "no", "nan", ""):
        return False
    return None
