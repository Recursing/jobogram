"""Exa — semantic web search over ATS-hosted job boards.

Exa indexes the public web (including most ATS-hosted job pages) and lets us
restrict results to specific domains. We sweep configured queries
across boards.greenhouse.io / jobs.lever.co / jobs.ashbyhq.com /
apply.workable.com / jobs.smartrecruiters.com / careers.jobvite.com.

This complements JobSpy / TheirStack by reaching mid-market EU companies that
don't actively post to LinkedIn (the JobSpy backend) or aren't covered by
TheirStack's index. Expect significant overlap with LinkedIn-indexed roles —
the unique signal is non-LinkedIn EU SMEs.

`search_and_contents` returns the page text inline so we don't need a separate
hydration step (compare with jobs_ch which does its own detail-page fetch).

Auth: `EXA_API_KEY` env var.
"""

from __future__ import annotations

import logging
import os
import re
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

import requests

from ..models import Job
from .base import JobSource, USER_AGENT, parse_datetime, strip_html

log = logging.getLogger(__name__)

DEFAULT_DOMAINS = [
    "boards.greenhouse.io",   # hydrated via boards-api.greenhouse.io (clean)
    "jobs.lever.co",
    "jobs.ashbyhq.com",
    "apply.workable.com",
]
# Greenhouse pages are JS-rendered — Exa only sees layout chrome. We hydrate
# `boards.greenhouse.io/{slug}/jobs/{id}` URLs against the public Greenhouse
# JSON API to recover clean job data. SmartRecruiters and Jobvite have the
# same JS issue without an equivalent free API, so they stay excluded by
# default.


class ExaSource(JobSource):
    name = "exa"

    def fetch(self) -> list[Job]:
        api_key = os.environ.get("EXA_API_KEY")
        if not api_key:
            log.info("exa: EXA_API_KEY not set; skipping")
            return []

        try:
            from exa_py import Exa
        except ImportError:
            self.errors.append("package 'exa-py' is not installed")
            log.warning("exa: package 'exa-py' not installed; skipping")
            return []

        queries: list[str] = self.config.get("queries", [])
        domains: list[str] = self.config.get("domains", DEFAULT_DOMAINS)
        max_age_days: int = int(self.config.get("max_age_days", 14))
        results_per_query: int = int(self.config.get("results_per_query", 15))
        delay_sec: float = float(self.config.get("delay_sec", 0.5))
        text_chars: int = int(self.config.get("text_max_chars", 4000))
        wide_pass: bool = bool(self.config.get("wide_pass", False))
        wide_results: int = int(self.config.get("wide_results_per_query", 5))
        wide_query_suffix: str = str(self.config.get("wide_query_suffix", " job posting hiring"))

        client = Exa(api_key=api_key)
        start_date = (datetime.now(timezone.utc) - timedelta(days=max_age_days)).strftime("%Y-%m-%d")

        all_jobs: dict[str, Job] = {}

        # Pass 1: high precision — restrict to known ATS hostnames.
        self._run_pass(
            client, queries, all_jobs,
            label="domain",
            search_kwargs=dict(
                include_domains=domains,
                start_published_date=start_date,
                num_results=results_per_query,
                type="auto",
                text={"max_characters": text_chars},
            ),
            delay_sec=delay_sec,
        )

        # Pass 2: wide — no domain filter. Exa doesn't have a "job posting"
        # category (only company / research paper / news / pdf / personal
        # site / financial report / people), so we bias toward job pages
        # via a query suffix. Catches white-label careers.foo.com pages and
        # in-house ATS systems we don't have hostnames for.
        if wide_pass:
            wide_queries = [q + wide_query_suffix for q in queries] if wide_query_suffix else queries
            self._run_pass(
                client, wide_queries, all_jobs,
                label="wide",
                search_kwargs=dict(
                    start_published_date=start_date,
                    num_results=wide_results,
                    type="auto",
                    text={"max_characters": text_chars},
                ),
                delay_sec=delay_sec,
            )

        out = list(all_jobs.values())
        log.info("exa: %d unique listings total", len(out))
        return out

    def _run_pass(self, client, queries: list[str], all_jobs: dict[str, Job],
                  *, label: str, search_kwargs: dict, delay_sec: float) -> None:
        added = 0
        for q in queries:
            try:
                resp = client.search_and_contents(query=q, **search_kwargs)
            except Exception as e:  # noqa: BLE001
                self.errors.append(f"{label} query {q[:60]!r} failed: {e}")
                log.warning("exa[%s]: query %r failed: %s", label, q[:60], e)
                continue

            results = getattr(resp, "results", None) or []
            new_this_query = 0
            for r in results:
                job = _result_to_job(r)
                if job is None:
                    continue
                if job.external_id in all_jobs:
                    continue
                all_jobs[job.external_id] = job
                new_this_query += 1
                added += 1
            log.info("exa[%s · %s]: %d hits (%d new)", label, q[:40], len(results), new_this_query)
            time.sleep(delay_sec)
        log.info("exa[%s]: %d new listings across %d queries", label, added, len(queries))


_GH_URL_RE = re.compile(r"^https?://boards\.greenhouse\.io/([^/?#]+)/jobs/(\d+)")


def _result_to_job(r, gh_timeout: int = 15) -> Job | None:
    url = getattr(r, "url", None) or ""
    if not url:
        return None
    # Drop the `/apply` suffix — Lever surfaces both `…/abc` and `…/abc/apply`
    # as separate results for the same job.
    url = re.sub(r"/apply/?$", "", url)

    # Greenhouse pages are JS-rendered → Exa only captures layout chrome. The
    # public Greenhouse JSON API gives us clean structured data instead.
    gh_match = _GH_URL_RE.match(url)
    if gh_match:
        return _hydrate_greenhouse(gh_match.group(1), gh_match.group(2), url, gh_timeout)

    title_raw = (getattr(r, "title", None) or "").strip()
    text = (getattr(r, "text", None) or "").strip()
    published = getattr(r, "published_date", None)

    employer_from_text = _employer_from_text(text)
    employer = employer_from_text or _employer_from_url(url)
    title = _extract_job_title(text, title_raw, employer)
    if employer_from_text:
        title = _strip_company_suffix(title, employer_from_text)

    # Drop landing-page widget chrome that escaped the H2 parser ("Why X?",
    # "Join us on our unstoppable journey", "Company Description"). A real
    # job title doesn't end in a question mark and isn't a generic section
    # header. False negatives here are fine — the prefilter and LLM would
    # reject these anyway, and we save scoring spend.
    if not title or _looks_like_chrome(title):
        return None

    posted_at = _parse_iso(published) or _parse_posted_in_text(text)

    return Job(
        source="exa",
        external_id=_url_to_id(url),
        title=title or "(untitled)",
        employer=employer or "(unknown)",
        # Location/remote flags are buried in the page text — we leave them
        # for the LLM scorer to extract. The prefilter still reads `summary`
        # for language requirements, which is what matters most.
        location=None,
        is_remote=None,
        url=url,
        board_url=url,
        posted_at=posted_at,
        summary=text,
        salary=None,
        tags=(),
    )


def _hydrate_greenhouse(slug: str, job_id: str, original_url: str, timeout: int) -> Job | None:
    """Fetch authoritative job data from the Greenhouse JSON API."""
    api_url = f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs/{job_id}?content=true"
    try:
        resp = requests.get(api_url, headers={"User-Agent": USER_AGENT}, timeout=timeout)
        resp.raise_for_status()
        data = resp.json()
    except (requests.RequestException, ValueError) as e:
        log.debug("exa: GH hydration failed for %s/%s: %s", slug, job_id, e)
        return None

    title = (data.get("title") or "").strip()
    if not title:
        return None
    location = (data.get("location") or {}).get("name") or None
    abs_url = data.get("absolute_url") or original_url
    posted_at = parse_datetime(data.get("first_published") or data.get("updated_at"))
    content = strip_html(data.get("content") or "")[:6000]
    employer = slug.replace("-", " ").replace("_", " ").title()

    return Job(
        source="exa",
        external_id=_url_to_id(abs_url),
        title=title,
        employer=employer,
        location=location,
        is_remote="remote" in (location or "").lower(),
        url=abs_url,
        board_url=abs_url,
        posted_at=posted_at,
        summary=content,
        salary=None,
        tags=(),
    )


# Most ATS-hosted pages emit the job title as the page's first markdown
# heading. Workable uses `# H1`, Lever and Ashby use `## H2`. This is more
# reliable than the <title> tag, which Lever inverts (`<Company> - <Job
# Title>`) while Workable/Ashby keep upright.
_MD_HEADING_RE = re.compile(r"^\s*#+\s+(.+?)\s*$", re.MULTILINE)
_TITLE_SPLIT_RE = re.compile(r"\s+(?:[-–—|@]\s+|at\s+)", re.IGNORECASE)
_COMPANY_FIELD_RE = re.compile(
    r"^\s*(?:[-*]\s*)?(?:\*\*)?Company(?:\*\*)?:\s*(.+?)\s*$",
    re.IGNORECASE | re.MULTILINE,
)
# Both ATS-hosted layout chrome and standard section headers ("## Description",
# "## Responsibilities") that show up on Workable/Lever pages between the job
# title and the actual body. Real job titles never match these.
_GENERIC_TITLE_TOKENS = {"careers", "jobs", "open positions",
                         "greenhouse", "lever", "ashby", "ashbyhq",
                         "workable", "smartrecruiters", "jobvite",
                         "description", "job description", "the role",
                         "about the role", "about us", "about the company",
                         "responsibilities", "requirements", "qualifications",
                         "what you'll do", "who you are", "benefits",
                         "submit your application"}


def _extract_job_title(text: str, fallback_title: str, employer: str) -> str:
    """Find the job title — prefer the first `## heading` in the page text.

    Skip headings that look like the employer name or generic site headings
    ("Open Positions"); the actual role title is usually the second heading
    on those pages.
    """
    employer_norm = (employer or "").lower().strip()
    for m in _MD_HEADING_RE.finditer(text or ""):
        candidate = m.group(1).strip()
        c_norm = candidate.lower()
        if not candidate:
            continue
        if c_norm in _GENERIC_TITLE_TOKENS:
            continue
        if employer_norm and (c_norm == employer_norm or c_norm.startswith(employer_norm + " ")):
            continue
        return candidate

    return _strip_employer_from_title(fallback_title, employer)


def _strip_employer_from_title(s: str, employer: str) -> str:
    """Last-resort: parse `<title>` and remove the employer half.

    Handles both `Company - Job` (Lever) and `Job - Company` (Workable/Ashby)
    by removing whichever half matches the URL-derived employer slug.
    """
    if not s:
        return ""
    parts = [p.strip() for p in _TITLE_SPLIT_RE.split(s) if p.strip()]
    if not parts:
        return ""

    employer_norm = (employer or "").lower().strip()
    if employer_norm:
        non_employer = [p for p in parts if p.lower() != employer_norm
                        and p.lower() not in _GENERIC_TITLE_TOKENS]
        if non_employer:
            return non_employer[0]

    # No employer match — return first non-generic part.
    for p in parts:
        if p.lower() not in _GENERIC_TITLE_TOKENS:
            return p
    return parts[0]


def _employer_from_text(text: str) -> str:
    """Read Workable's markdown Company field when its URL is only `/j/<id>`."""
    match = _COMPANY_FIELD_RE.search(text or "")
    if not match:
        return ""
    raw = match.group(1).strip().strip("*").strip()
    # Workable sometimes exposes an internal slug such as `john-paul-4`.
    raw = re.sub(r"[-_]\d+$", "", raw)
    return raw.replace("-", " ").replace("_", " ").title()


def _strip_company_suffix(title: str, employer: str) -> str:
    """Remove a redundant `at Company` suffix from an extracted H1 title."""
    company_pattern = r"[-_\s]+".join(
        re.escape(part) for part in re.split(r"[-_\s]+", employer) if part
    )
    if not company_pattern:
        return title
    return re.sub(
        rf"\s+(?:at|@)\s+{company_pattern}(?:[-_]\d+)?\s*$",
        "", title, flags=re.IGNORECASE,
    ).strip()


_CHROME_TITLE_RE = re.compile(
    r"^(?:join\s+us|why\s+\w+\??$|looking\s+for|company\s+description|"
    r"open\s+positions|our\s+(?:mission|values|story|team)|about\s+\w+|"
    r"careers?\s*(?:at|@|with)?|come\s+work|work\s+with\s+us|"
    r"apply\s+now|submit\s+your\s+application|spontaneous\s+application|"
    r"unsolicited\s+application)\b",
    re.IGNORECASE,
)

# Words that mark a string as a real job title rather than a company name. We
# only check this on suspiciously short titles (1-2 words) where ambiguity is
# high — long titles slip through to the existing prefilter.
_ROLE_KEYWORD_RE = re.compile(
    r"\b(manager|director|lead|head|chief|vp|president|officer|"
    r"engineer|developer|consultant|analyst|specialist|coordinator|"
    r"architect|designer|founder|intern(?:ship)?|associate|assistant|"
    r"scientist|researcher|writer|editor|recruiter|advisor|executive|"
    r"controller|technician|builder|strategist|partner|principal|"
    r"counsel|attorney|representative|advocate|sales|marketing|"
    r"product|operations|finance|hr|legal|trainee|graduate|"
    r"accountant|auditor|cashier|chef|cook|nurse|doctor|teacher|"
    r"clerk|secretary|paralegal|translator|stylist|barista|driver)\b",
    re.IGNORECASE,
)

# Cookie-consent banners — these surface as the first heading on any
# JS-rendered ATS page Exa can't fully render (Teamtailor is the worst
# offender). The keyword appears in every language we'd encounter.
_COOKIE_BANNER_RE = re.compile(
    r"\b(?:cookies?|informasjonskapsler|kakor|evästeet|biscuits)\b",
    re.IGNORECASE,
)

# Company-only "directory" titles — `Acme GmbH` / `Faircado` / `Deltares`.
# A real job title contains a noun/role, not just a company name. Heuristic:
# pure-company titles are short and end in legal-entity suffixes or are a
# single word with no role keyword.
_COMPANY_SUFFIX_RE = re.compile(
    r"\b(GmbH|AG|SA|SAS|SARL|SRL|S\.p\.A\.|Ltd|Limited|Inc|Corp|Co\.|"
    r"Holding|Group|B\.V\.|N\.V\.|Oy|AB|ApS|AS|GmbH\s*&\s*Co\.\s*KG)\b\.?\s*$",
    re.IGNORECASE,
)


def _looks_like_chrome(title: str) -> bool:
    if not title:
        return True
    if title.endswith("?"):
        return True
    if _CHROME_TITLE_RE.search(title):
        return True
    if _COOKIE_BANNER_RE.search(title):
        return True
    if _COMPANY_SUFFIX_RE.search(title):
        return True
    # Short titles with no role keyword are usually company names —
    # "Faircado", "Nextcloud", "Iudex Non Calculat". A real two-word job
    # title contains a role keyword ("Sales Manager", "Engineering Lead").
    stripped = re.sub(r"\([^)]*\)", "", title).strip()
    word_count = len(stripped.split())
    if 1 <= word_count <= 3 and not _ROLE_KEYWORD_RE.search(title):
        return True
    return False


_POSTED_RE = re.compile(r"posted\s+(\d{4}-\d{2}-\d{2})", re.IGNORECASE)


def _parse_posted_in_text(text: str) -> datetime | None:
    """Some boards (Workable) write 'Posted YYYY-MM-DD' inline."""
    if not text:
        return None
    m = _POSTED_RE.search(text)
    if not m:
        return None
    try:
        return datetime.fromisoformat(m.group(1)).replace(tzinfo=timezone.utc)
    except ValueError:
        return None


_HOST_SLUG_RES = [
    re.compile(r"^https?://boards\.greenhouse\.io/([^/]+)/"),
    re.compile(r"^https?://jobs\.lever\.co/([^/]+)/"),
    re.compile(r"^https?://jobs\.ashbyhq\.com/([^/]+)/"),
    re.compile(r"^https?://apply\.workable\.com/([^/]+)/"),
    re.compile(r"^https?://jobs\.smartrecruiters\.com/([^/]+)/"),
    re.compile(r"^https?://careers\.jobvite\.com/([^/]+)/"),
]


def _employer_from_url(url: str) -> str:
    for pattern in _HOST_SLUG_RES:
        m = pattern.match(url)
        if m:
            slug = m.group(1)
            return slug.replace("-", " ").replace("_", " ").title()
    try:
        return urlparse(url).hostname or ""
    except Exception:  # noqa: BLE001
        return ""


def _url_to_id(url: str) -> str:
    """Stable external_id derived from URL (host + path)."""
    p = urlparse(url)
    return f"{p.hostname or ''}{p.path}".rstrip("/")


def _parse_iso(s) -> datetime | None:
    if not s:
        return None
    try:
        s = str(s).replace("Z", "+00:00")
        return datetime.fromisoformat(s).astimezone(timezone.utc)
    except (TypeError, ValueError):
        return None
