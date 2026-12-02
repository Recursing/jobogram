"""jobs.ch — keyword sweep via HTML scraping.

Each search results page contains <a> wrappers with `data-cy="vacancy-serp-item"`
divs, each carrying a title attribute and a structured "definition list" in the
card body: "<age> | <title> | Place of work | : | <city> | Workload | : | <%> |
Contract type | : | <type> | <employer>". We parse this directly.

We then fetch each detail page to pull the full description — without it, the
prefilter can't see language requirements (e.g. "fluent in German required") and
the LLM has nothing meaningful to score against.
"""

from __future__ import annotations

import logging
import re
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode, urljoin

import requests
from bs4 import BeautifulSoup

from ..models import Job
from .base import JobSource, USER_AGENT

log = logging.getLogger(__name__)

BASE = "https://www.jobs.ch"
SEARCH_URL = BASE + "/en/vacancies/"
DETAIL_RE = re.compile(r"^/en/vacancies/detail/([0-9a-f-]{8,})/?$", re.IGNORECASE)
AGE_RE = re.compile(r"^(\d+)\s+(day|week|month|year|hour|minute)s?\s+ago$", re.IGNORECASE)


class JobsChSource(JobSource):
    name = "jobs-ch"

    def fetch(self) -> list[Job]:
        queries: list[str] = self.config.get("queries", [])
        max_pages: int = int(self.config.get("max_pages_per_query", 2))
        detail_delay = float(self.config.get("detail_delay_sec", 0.5))

        all_jobs: dict[str, Job] = {}

        for q in queries:
            try:
                for page in range(1, max_pages + 1):
                    new = self._fetch_page(q, page)
                    if not new:
                        break
                    for j in new:
                        all_jobs.setdefault(j.external_id, j)
                    time.sleep(1.0)
            except requests.RequestException as e:
                self.errors.append(f"query {q!r} failed: {e}")
                log.warning("jobs-ch: query %r failed: %s", q, e)
                continue

        # Hydrate each listing with its full detail-page description so the
        # prefilter and LLM can see language requirements etc.
        listings = list(all_jobs.values())
        log.info("jobs-ch: hydrating %d listings with detail pages…", len(listings))
        hydrated: list[Job] = []
        unavailable = 0
        for i, j in enumerate(listings):
            try:
                desc = _fetch_detail_description(j.url)
                if not desc:
                    raise ValueError("empty description")
                j = replace(j, summary=desc)
            except Exception as e:  # noqa: BLE001 — never abort hydration on a single bad page
                log.warning("jobs-ch: detail fetch failed for %s: %s", j.external_id[:8], e)
                unavailable += 1
            else:
                hydrated.append(j)
            if i + 1 < len(listings):
                time.sleep(detail_delay)

        if unavailable:
            self.errors.append(
                f"{unavailable} detail page(s) unavailable; excluded before scoring"
            )

        log.info("jobs-ch: %d unique listings (across %d queries) after hydration",
                 len(hydrated), len(queries))
        return hydrated

    def _fetch_page(self, query: str, page: int) -> list[Job]:
        params = {"term": query, "page": page} if page > 1 else {"term": query}
        url = SEARCH_URL + "?" + urlencode(params)
        log.info("jobs-ch: GET %s", url)
        r = requests.get(url, headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml",
            "Accept-Language": "en;q=0.9",
        }, timeout=30)
        r.raise_for_status()
        return _parse_listing_page(r.text)


def _parse_listing_page(html: str) -> list[Job]:
    soup = BeautifulSoup(html, "lxml")
    jobs: list[Job] = []
    seen_ids: set[str] = set()

    for card in soup.select('div[data-cy="vacancy-serp-item"]'):
        link = card.find_parent("a")
        if link is None:
            continue
        href = link.get("href")
        if not isinstance(href, str):
            continue
        m = DETAIL_RE.match(href.split("?", 1)[0])
        if not m:
            continue
        ext_id = m.group(1)
        if ext_id in seen_ids:
            continue
        seen_ids.add(ext_id)

        raw_title = link.get("title")
        title = raw_title.strip() if isinstance(raw_title, str) else ""
        if not title:
            continue

        fields, employer, age = _extract_card_fields(card, title)
        location = fields.get("Place of work")
        workload = fields.get("Workload")
        contract = fields.get("Contract type")

        summary_bits: list[str] = []
        if workload:
            summary_bits.append(f"Workload: {workload}")
        if contract:
            summary_bits.append(f"Contract: {contract}")
        summary = " · ".join(summary_bits)

        url = urljoin(BASE, href)
        posted_at = _parse_age(age)

        jobs.append(Job(
            source="jobs-ch",
            external_id=ext_id,
            title=title,
            employer=employer or "(unknown)",
            location=location,
            is_remote=None,
            url=url,
            board_url=url,
            posted_at=posted_at,
            summary=summary,
            salary=None,
            tags=(),
        ))

    return jobs


def _extract_card_fields(card, title: str) -> tuple[dict[str, str], str, str | None]:
    """Pull structured fields out of a card's text content.

    The card renders as a sequence: "<age> | <title> | <key> | : | <value> | ... | <employer>".
    Splitting on " | " between get_text segments isolates each field.
    """
    parts = [p.strip() for p in card.get_text(" | ", strip=True).split(" | ") if p.strip()]
    fields: dict[str, str] = {}
    age: str | None = None
    employer = ""

    # First chunk before the title is typically the age
    if parts and AGE_RE.match(parts[0]):
        age = parts[0]
        parts = parts[1:]

    # Drop the title if it appears verbatim
    while parts and parts[0] == title:
        parts = parts[1:]

    # Now parse "<key> : <value>" triples; whatever is left at the end is the employer.
    i = 0
    last_value_end = -1
    while i < len(parts):
        if i + 2 < len(parts) and parts[i + 1] == ":":
            fields[parts[i]] = parts[i + 2]
            last_value_end = i + 2
            i += 3
        else:
            i += 1

    # Anything after last_value_end is employer (joined back if multi-piece).
    tail = parts[last_value_end + 1:] if last_value_end >= 0 else parts
    if len(tail) > 1 and tail[-1].casefold() == "new":
        tail = tail[:-1]
    if tail:
        employer = " · ".join(tail)

    return fields, employer, age


def _fetch_detail_description(url: str) -> str:
    """Fetch a jobs.ch detail page and return the cleaned-up description text."""
    # Tuple timeout = (connect, read). Single int applies separately to each
    # phase so a slow page can take 2x.
    r = requests.get(url, headers={
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml",
    }, timeout=(5, 15))
    r.raise_for_status()
    soup = BeautifulSoup(r.text, "lxml")
    main = soup.select_one("main") or soup.select_one("article") or soup
    text = main.get_text(" ", strip=True)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:6000]


def _parse_age(age: str | None) -> datetime | None:
    if not age:
        return None
    m = AGE_RE.match(age)
    if not m:
        return None
    n = int(m.group(1))
    unit = m.group(2).lower()
    delta_kwargs: dict[str, int] = {
        "minute": {"minutes": n},
        "hour": {"hours": n},
        "day": {"days": n},
        "week": {"weeks": n},
        "month": {"days": n * 30},
        "year": {"days": n * 365},
    }[unit]
    return datetime.now(timezone.utc) - timedelta(**delta_kwargs)
