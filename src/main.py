"""Weekly orchestrator: fetch → dedup → score → post.

Usage (with Telegram env vars set; Codex scorer uses local `codex login`):
    python -m src.main                       # full weekly run
    python -m src.main --dry-run             # fetch + score, print to stdout, no Telegram
    python -m src.main --seed-only           # fetch, mark all as seen, no scoring/posting
    python -m src.main --source pg           # only run one source
    python -m src.main --threshold 6         # override config threshold
    python -m src.main --skip-score          # skip LLM (treat all as score 0; for source debugging)
"""

from __future__ import annotations

import argparse
import fcntl
import logging
import os
import re
import sys
import time
import tomllib
from datetime import datetime, time as dt_time, timedelta, timezone
from pathlib import Path

from .format import render, render_digest_messages
from .digest import queue_digest, deliver_digest_part
from .feedback import load_deferred_job_keys, write_run_packet
from .impact_hydrator import (
    IMPACT_SOURCES, ImpactFinalistPreparer, cap_incomplete_impact_scores,
)
from .linkedin_hydrator import LinkedInFinalistPreparer
from .models import Job, ScoredJob
from .prefilter import should_skip
from .sources.arbeitnow import ArbeitnowSource
from .sources.ats import ATSSource
from .sources.base import JobSource
from .sources.ea_opportunities import EAOpportunitiesSource
from .sources.eighty_thousand_hours import EightyThousandHoursSource
from .sources.exa import ExaSource
from .sources.global_jobs import GlobalJobsSource
from .sources.jobs_ch import JobsChSource
from .sources.jobspy_source import JobSpySource
from .sources.probably_good import ProbablyGoodSource
from .sources.theirstack import TheirStackSource
from .sources.wttj import WttjFinalistPreparer, WttjSource
from .score_codex import cascaded_score
from .store import Store, canonical_url, job_feedback_key
from .telegram import TelegramClient

log = logging.getLogger("job-digest")

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG = ROOT / "config.toml"
DEFAULT_DB = ROOT / "state.db"

SOURCE_TYPES: tuple[tuple[str, type[JobSource], bool], ...] = (
    ("eighty_thousand_hours", EightyThousandHoursSource, True),
    ("probably_good", ProbablyGoodSource, True),
    ("ea_opportunities", EAOpportunitiesSource, True),
    ("global_jobs", GlobalJobsSource, True),
    ("jobs_ch", JobsChSource, False),
    ("ats", ATSSource, True),
    ("arbeitnow", ArbeitnowSource, True),
    ("jobspy", JobSpySource, False),
    ("theirstack", TheirStackSource, False),
    ("exa", ExaSource, False),
    ("wttj", WttjSource, True),
)


def build_sources(cfg: dict) -> list[JobSource]:
    configured = cfg.get("sources", {})
    scope = cfg.get("search_scope", {})
    sources: list[JobSource] = []
    for name, source_type, uses_scope in SOURCE_TYPES:
        source_config = configured.get(name, {})
        if not source_config.get("enabled"):
            continue
        if uses_scope:
            source_config = {**source_config, "search_scope": scope}
        if name == "global_jobs" and "prefilter" in cfg:
            # GlobalJobs exposes dates, titles, and employers in RSS. Reuse the
            # safe metadata rules before paying for one detail request per job.
            source_config = {**source_config, "prefilter": cfg["prefilter"]}
        sources.append(source_type(source_config))
    return sources


def load_config(path: Path) -> dict:
    return tomllib.loads(path.read_text(encoding="utf-8"))


def fetch_all(sources: list[JobSource]) -> tuple[list[Job], list[str]]:
    """Fan out source fetches concurrently via asyncio.to_thread.

    Each source's fetch() is sync (requests / feedparser / etc.). asyncio.to_thread
    runs each on its own thread, asyncio.gather waits for all of them in parallel.
    Exceptions are isolated per source (return_exceptions=True) — one failed
    source can't kill the run.
    """
    import asyncio

    async def _one(src: JobSource):
        try:
            jobs = await asyncio.to_thread(src.fetch)
        except Exception as first_error:  # noqa: BLE001
            # Retry only failures that abort the whole source. Multi-query
            # adapters already retain successful queries and report partial ones.
            log.warning("source %s failed once; retrying: %s", src.name, first_error)
            jobs = await asyncio.to_thread(src.fetch)
        log.info("source %s: %d jobs", src.name, len(jobs))
        return src.name, jobs

    async def _all():
        results = await asyncio.gather(
            *(_one(s) for s in sources),
            return_exceptions=True,
        )
        fetched: list[Job] = []
        errors: list[str] = []
        for src, r in zip(sources, results, strict=True):
            if isinstance(r, BaseException):
                log.exception("source %s failed", src.name, exc_info=r)
                errors.append(f"{src.name}: {r}")
                continue
            _name, jobs = r
            fetched.extend(jobs)
            errors.extend(f"{src.name}: {detail}" for detail in src.errors)
        return fetched, errors

    return asyncio.run(_all())


def try_acquire_run_lock(
    path: Path, *, wait_sec: float = 0, poll_sec: float = 0.5,
):
    """Acquire the shared run lock, optionally waiting for a short refresh."""
    deadline = time.monotonic() + max(0.0, wait_sec)
    while True:
        lock = path.open("w")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return lock
        except BlockingIOError:
            lock.close()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        time.sleep(min(max(0.01, poll_sec), remaining))


def dedup_within_batch(jobs: list[Job]) -> list[Job]:
    """Drop only exact ID/URL duplicates before scoring.

    Same-title openings can differ by team or scope. Approximate employer/title
    deduplication therefore happens only after both copies have been scored.
    """
    seen_ids: set[tuple[str, str]] = set()
    seen_urls: set[str] = set()
    out: list[Job] = []
    for j in jobs:
        key = (j.source, j.external_id)
        if key in seen_ids:
            continue
        cu = canonical_url(j.url)
        if cu and cu in seen_urls:
            continue
        seen_ids.add(key)
        if cu:
            seen_urls.add(cu)
        out.append(j)
    return out


def _norm(s: str | None) -> str:
    """Normalize for role-dedup: lowercase, collapse whitespace, strip punctuation edges."""
    if not s:
        return ""
    return " ".join(s.lower().split()).strip(" -–—·,.()[]")


def _norm_employer(s: str | None) -> str:
    """Normalize harmless board badges and legal suffixes for deduplication."""
    value = _norm(s)
    if value in {"unknown", "(unknown)", "n/a", "na"}:
        return ""
    value = re.sub(r"\s*[·|]\s*new$", "", value)
    return re.sub(
        r"\s+(?:ag|gmbh|ltd|limited|inc|llc|plc|sa|sarl|bv|nv)$",
        "",
        value,
    )


def dedup_scored_for_posting(scored: list[ScoredJob]) -> list[ScoredJob]:
    """Drop likely duplicate postings after scoring, preserving the current ranking.

    Source-level dedupe catches exact URL/id/employer-title matches before scoring,
    but high-scoring duplicates can still arrive via different boards with small
    title/employer variations. At posting time we prefer one strong copy over
    spending multiple Telegram slots on the same role.
    """
    seen: set[tuple[str, str]] = set()
    out: list[ScoredJob] = []
    for s in scored:
        key = posting_role_key(s.job)
        if key in seen:
            log.info("posting dedupe: skipping duplicate role %s @ %s",
                     s.job.title, s.job.employer)
            continue
        seen.add(key)
        out.append(s)
    return out


def eligible_for_posting(
    scored: list[ScoredJob], *, threshold: int,
    exploration_floor: int, exploration_cap: int,
    allow_exploration: bool = True,
) -> list[ScoredJob]:
    """Return apply-today jobs plus a small, clearly labelled learning sample."""
    ranked = dedup_scored_for_posting(sorted(scored, key=_posting_sort_key))
    recommended = [job for job in ranked if job.score >= threshold]
    if not allow_exploration or exploration_cap <= 0:
        return recommended
    exploratory = [
        job for job in ranked
        if exploration_floor <= job.score < threshold
    ][:exploration_cap]
    return recommended + exploratory


def posting_role_key(job: Job) -> tuple[str, str]:
    """Best-effort same-role key for final posting selection."""
    title = _norm_role_title(job.title, job.location)
    employer = _norm_employer(job.employer)
    if not title:
        return ("source-id", f"{job.source}:{job.external_id}")
    if employer:
        return ("employer-title", f"{employer}:{title}")
    return ("source-id", f"{job.source}:{job.external_id}")


def _norm_role_title(title: str | None, location: str | None = None) -> str:
    if not title:
        return ""
    cleaned = title.lower()
    location_tokens = set(re.findall(r"[a-z0-9]+", (location or "").lower()))

    def parenthetical(match: re.Match[str]) -> str:
        content = match.group(1) or match.group(2) or ""
        tokens = set(re.findall(r"[a-z0-9]+", content))
        gender_or_workload = bool(re.fullmatch(
            r"\s*(?:m|f|w|d|x)(?:\s*[/|]\s*(?:m|f|w|d|x))+\s*|"
            r"\s*\d{1,3}\s*[-–]\s*\d{1,3}\s*%\s*",
            content,
        ))
        if gender_or_workload or (
            tokens and location_tokens and tokens.issubset(location_tokens)
        ):
            return " "
        return match.group(0)

    cleaned = re.sub(r"\(([^)]*)\)|\[([^]]*)\]", parenthetical, cleaned)
    cleaned = _drop_trailing_location_segment(cleaned, location)
    cleaned = re.sub(r"[^a-z0-9]+", " ", cleaned)
    return " ".join(cleaned.split())


def _drop_trailing_location_segment(title: str, location: str | None) -> str:
    if not location or "," not in title:
        return title
    loc_tokens = set(re.findall(r"[a-z0-9]+", location.lower()))
    parts = [p.strip() for p in title.split(",")]
    while len(parts) > 1:
        tail_tokens = set(re.findall(r"[a-z0-9]+", parts[-1].lower()))
        if tail_tokens and tail_tokens.issubset(loc_tokens):
            parts.pop()
            continue
        break
    return " ".join(parts)


def filter_unseen(jobs: list[Job], store: Store) -> list[Job]:
    return [j for j in jobs if not store.is_seen(j)]


def apply_prefilter(
    jobs: list[Job], cfg: dict, *, deferred: set[tuple[str, str]] | None = None,
) -> tuple[list[Job], list[tuple[Job, str]]]:
    """Split jobs into (kept, rejected_with_reason)."""
    kept: list[Job] = []
    rejected: list[tuple[Job, str]] = []
    from collections import Counter
    reasons: Counter[str] = Counter()
    for j in jobs:
        skip, reason = should_skip(j, cfg)
        if skip and reason and reason.startswith("age>") and deferred and (
            j.source, j.external_id
        ) in deferred:
            # Previously qualified, unposted jobs still returned by a source
            # must not age out just because a busy week used all normal slots.
            skip, reason = should_skip(j, {**cfg, "max_age_days": 0})
        if skip:
            rejected.append((j, reason or "?"))
            reasons[reason or "?"] += 1
        else:
            kept.append(j)
    if rejected:
        log.info("prefilter: dropped %d/%d  ·  %s",
                 len(rejected), len(jobs),
                 ", ".join(f"{r}={n}" for r, n in reasons.most_common()))
    return kept, rejected


def build_finalist_preparer(
    cfg: dict, *, errors: list[str] | None = None,
    deferred: set[tuple[str, str]] | None = None,
):
    """Build the description-hydration gate between Codex scoring stages."""
    # Age was checked before screening, including the deferred-job exception.
    # Hydration should recheck requirements without discarding that exception.
    prefilter_cfg = {**cfg.get("prefilter", {}), "max_age_days": 0}
    linkedin = LinkedInFinalistPreparer(
        prefilter_config=prefilter_cfg,
        hydration_config=cfg.get("linkedin_hydration", {}),
        errors=errors,
        deferred=deferred,
    )
    wttj = WttjFinalistPreparer(
        prefilter_config=prefilter_cfg,
        config=cfg.get("sources", {}).get("wttj", {}),
        errors=errors,
        deferred=deferred,
    )
    impact = ImpactFinalistPreparer(config=cfg.get("impact_hydration", {}))

    def prepare(promoted: list[ScoredJob]) -> list[Job]:
        ordinary = [
            scored.job for scored in promoted
            if scored.job.source not in {
                "linkedin", "jobspy-linkedin", "wttj", *IMPACT_SOURCES,
            }
        ]
        linkedin_jobs = [
            scored for scored in promoted
            if scored.job.source in {"linkedin", "jobspy-linkedin"}
        ]
        wttj_jobs = [scored for scored in promoted if scored.job.source == "wttj"]
        impact_jobs = [
            scored for scored in promoted
            if scored.job.source in IMPACT_SOURCES
        ]
        return ordinary + impact(impact_jobs) + linkedin(linkedin_jobs) + wttj(wttj_jobs)

    return prepare


def post_all(scored: list[ScoredJob], *, telegram: TelegramClient, store: Store) -> list[ScoredJob]:
    posted: list[ScoredJob] = []
    for i, s in enumerate(scored):
        text, markup = render(s)
        try:
            result = telegram.send_message(text, reply_markup=markup or None)
            posted.append(s)
        except Exception:  # noqa: BLE001
            log.exception("telegram post failed for %s", s.job.title)
            result = {}
        if isinstance(result, dict) and result.get("message_id") is not None:
            store.mark_posted(
                s.job,
                s.score,
                tg_message_id=result["message_id"],
                tg_chat_id=getattr(telegram, "chat_id", None),
                feedback_key=job_feedback_key(s.job),
            )
        if i < len(scored) - 1:
            time.sleep(3.5)
    return posted


def mark_scored_seen(*, store: Store, screened: list[ScoredJob],
                     final_scored: list[ScoredJob],
                     retryable: set[tuple[str, str]] | None = None) -> None:
    """Record evaluated jobs, leaving errors and qualifying unposted jobs retryable."""
    retryable = retryable or set()
    best_by_id: dict[tuple[str, str], ScoredJob] = {
        (s.job.source, s.job.external_id): s for s in screened
    }
    for s in final_scored:
        best_by_id[(s.job.source, s.job.external_id)] = s
    for s in best_by_id.values():
        if is_scorer_error(s) or (s.job.source, s.job.external_id) in retryable:
            continue
        store.mark_posted(s.job, score=s.score)


def is_scorer_error(scored: ScoredJob) -> bool:
    return scored.reason.startswith("(scorer error")


def scoring_error_summary(
    screened: list[ScoredJob], final_scored: list[ScoredJob],
) -> str | None:
    """Compact durable signal for partial or total Codex failures."""
    screen_count = sum(is_scorer_error(item) for item in screened)
    final_count = sum(is_scorer_error(item) for item in final_scored)
    if not screen_count and not final_count:
        return None
    return f"codex scoring errors: screen={screen_count}, final={final_count}"


def cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Job Digest listing and delivery run")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--dry-run", action="store_true",
                        help="Don't post to Telegram; print scored jobs to stdout.")
    parser.add_argument("--seed-only", action="store_true",
                        help="Mark all fetched jobs as seen; do not score or post.")
    parser.add_argument("--source", action="append",
                        help="Only run sources matching this name (can be passed multiple times).")
    parser.add_argument("--threshold", type=int, help="Override config threshold.")
    parser.add_argument("--skip-score", action="store_true",
                        help="Skip LLM scoring (every job gets score 0).")
    parser.add_argument("--cap", type=int, help="Override per-run job cap.")
    parser.add_argument("--no-feedback-packet", action="store_true",
                        help="Don't write feedback/runs scoring packet.")
    parser.add_argument("--limit-scored", type=int,
                        help="Score at most N jobs (random sample of new jobs). For testing.")
    parser.add_argument("--top-n", type=int,
                        help="Bootstrap mode: post top N by score (excluding 0/10 hard "
                             "rejects), still respecting the per-run cap. Use with --ignore-seen "
                             "to re-evaluate already-seeded jobs.")
    parser.add_argument("--ignore-seen", action="store_true",
                        help="Re-evaluate previously seen jobs, while excluding jobs "
                             "already delivered to Telegram.")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    run_lock = try_acquire_run_lock(
        Path(args.db).resolve().parent / ".job-digest-run.lock",
        # Never lose a scheduled run because a feedback refresh
        # happened to start first. A genuinely stuck owner still times out.
        wait_sec=3 * 3600,
    )
    if run_lock is None:
        log.info("another job run is active; skipping this invocation")
        return 0
    cfg = load_config(args.config)
    threshold = args.threshold if args.threshold is not None else cfg["run"]["threshold"]
    configured_job_cap = cfg["run"]["job_cap"]
    exploration_floor = int(cfg["run"].get("exploration_floor", 6))
    exploration_cap = int(cfg["run"].get("exploration_cap", 2))
    job_cap = args.cap if args.cap is not None else configured_job_cap
    scoring_cfg = cfg["scoring"]
    scorer = "codex"
    screen_model = scoring_cfg["screen_model"]
    final_model = scoring_cfg["final_model"]
    scorer_extra: dict = {
        "batch_size": int(scoring_cfg.get("batch_size", 25)),
        "timeout_sec": int(scoring_cfg.get("timeout_sec", 900)),
        "codex_command": str(scoring_cfg.get("command", "codex")),
    }
    screen_threshold = int(scoring_cfg.get("screen_threshold", 5))
    feedback_dir = resolve_config_path(
        cfg.get("feedback", {}).get("dir", ROOT / "feedback" / "runs")
    )

    store = Store(args.db, readonly=args.dry_run)
    sources = build_sources(cfg)

    if args.source:
        keep = set(args.source)
        sources = [s for s in sources if s.name in keep]
        log.info("filtered sources: %s", [s.name for s in sources])

    run_id = None if args.dry_run else store.start_run()
    log.info("run %s: starting (sources=%s, scorer=%s, dry=%s, seed=%s)",
             run_id if run_id is not None else "dry-run",
             [s.name for s in sources], scorer, args.dry_run, args.seed_only)

    fetched, errors = fetch_all(sources)
    log.info("fetched: %d", len(fetched))

    fetched = dedup_within_batch(fetched)
    if args.ignore_seen:
        new_jobs = [job for job in fetched if not store.was_delivered(job)]
        log.info(
            "ignore-seen: reconsidering %d fetched jobs; excluded %d already delivered",
            len(new_jobs), len(fetched) - len(new_jobs),
        )
    else:
        new_jobs = filter_unseen(fetched, store)
        log.info("new (after dedup vs store): %d", len(new_jobs))

    if args.seed_only:
        if args.dry_run:
            log.info("dry-run seed-only: would mark %d jobs as seen", len(new_jobs))
            return 0
        for j in new_jobs:
            store.mark_posted(j, score=None)
        assert run_id is not None
        store.finish_run(run_id, fetched=len(fetched), new_jobs=len(new_jobs),
                         errors="\n".join(errors) or None)
        log.info("seed-only: marked %d jobs as seen", len(new_jobs))
        return 0

    # Cheap deterministic exclusions before we hit the LLM.
    prefilter_cfg = cfg.get("prefilter", {})
    survivors, rejected = apply_prefilter(
        new_jobs, prefilter_cfg,
        deferred=load_deferred_job_keys(feedback_dir, threshold=threshold),
    )
    # Do not persist cheap rejects: a later preference/configuration change
    # must be able to reconsider a still-open role. Re-filtering is inexpensive.
    new_jobs = survivors

    to_score = new_jobs
    if args.limit_scored is not None and len(to_score) > args.limit_scored:
        import random
        to_score = random.sample(to_score, args.limit_scored)
        log.info("limit-scored: sampling %d of %d", len(to_score), len(new_jobs))

    hydration_deferred: set[tuple[str, str]] = set()
    if args.skip_score:
        # Fake-score every candidate as 0 so the pipeline still runs.
        screened = [ScoredJob(job=j, score=0, headline=j.title, reason="(skipped)") for j in to_score]
        final_scored: list[ScoredJob] = []
    else:
        try:
            prepare_final_jobs = build_finalist_preparer(
                cfg, errors=errors, deferred=hydration_deferred,
            )
            screened, final_scored = cascaded_score(
                to_score,
                screen_model=screen_model,
                final_model=final_model,
                screen_threshold=screen_threshold,
                dry_run=args.dry_run,
                prepare_final_jobs=prepare_final_jobs,
                **scorer_extra,
            )
            final_scored = cap_incomplete_impact_scores(final_scored)
        except Exception:  # noqa: BLE001
            log.exception("scoring failed")
            screened = [
                ScoredJob(job=j, score=0, headline=j.title, reason="(scorer error)")
                for j in to_score
            ]
            final_scored = []
    if summary := scoring_error_summary(screened, final_scored):
        errors.append(summary)

    # Posting decisions use the final-model scores only. The screen stage is
    # just a cost-saving filter — screen-only jobs aren't eligible to post.
    # Scores at/above threshold are apply-today recommendations. A small configured
    # 6/10 sample is allowed only on normal runs and is labelled as exploration.
    keepers = eligible_for_posting(
        final_scored,
        threshold=threshold,
        exploration_floor=exploration_floor,
        exploration_cap=exploration_cap,
        allow_exploration=args.top_n is None,
    )

    remaining_weekly = max(
        0, int(configured_job_cap)
        - (store.count_posted_since(current_week_start_ts()) if not args.dry_run else 0),
    )
    effective_cap = min(job_cap, remaining_weekly)
    candidates = keepers
    keepers = select_keepers_for_run(
        candidates,
        job_cap=effective_cap,
        top_n=args.top_n,
    )
    # Ten is a normal weekly target. Exceptional matches must not wait for
    # another week, while explicit operator limits remain authoritative.
    if args.cap is None and args.top_n is None:
        keepers.extend(s for s in candidates if s.score >= 9 and s not in keepers)
        keepers.sort(key=_posting_sort_key)
    if not args.dry_run:
        retryable = {
            (s.job.source, s.job.external_id)
            for s in final_scored if s.score >= threshold
        }
        retryable.update(
            (s.job.source, s.job.external_id)
            for s in keepers if s.score < threshold
        )
        retryable.update(hydration_deferred)
        mark_scored_seen(
            store=store, screened=screened, final_scored=final_scored,
            retryable=retryable,
        )
    if args.top_n is not None:
        log.info("top-n=%d threshold=%d job_cap=%d: posting %d",
                 args.top_n, threshold, job_cap, len(keepers))
    else:
        log.info("threshold=%d job_cap=%d: posting %d", threshold, job_cap, len(keepers))

    if args.dry_run:
        print("\n" + "=" * 60)
        print(f"DRY RUN — would post {len(keepers)} of {len(final_scored)} final-scored jobs "
              f"(screened {len(screened)}, of which {len(final_scored)} promoted past screen)")
        print("=" * 60)
        for s in keepers:
            text, _ = render(s)
            print("\n" + "-" * 60)
            print(text)
        return 1 if errors else 0

    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        log.error("TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID env vars not set; cannot post")
        assert run_id is not None
        store.finish_run(run_id, fetched=len(fetched), new_jobs=len(new_jobs),
                         errors="missing telegram env")
        return 2

    tg = TelegramClient(token, chat_id)
    posted_items = post_all(keepers, telegram=tg, store=store)
    posted = len(posted_items)
    if posted < len(keepers):
        errors.append(f"telegram job delivery failed: {len(keepers) - posted}")
    if posted_items or (not keepers and not errors):
        try:
            if posted_items:
                queued = queue_digest(store, chat_id, render_digest_messages(posted_items))
                for item in queued:
                    if not deliver_digest_part(store, tg, item):
                        errors.append("telegram digest delivery failed")
                        break
            else:
                if remaining_weekly == 0:
                    reason = (
                        f"The weekly target of {configured_job_cap} jobs was already "
                        "reached earlier this week."
                    )
                elif effective_cap <= 0:
                    reason = "The job limit for this run is zero."
                else:
                    reason = "No new jobs met the posting criteria."
                tg.send_message(
                    "<b>Job Digest this week</b>\n"
                    f"Search completed. No new jobs posted. {reason}"
                )
        except Exception:
            log.exception("failed to send digest")
            errors.append("telegram digest delivery failed")

    if not args.no_feedback_packet:
        try:
            packet = write_run_packet(
                path=feedback_dir,
                scorer=scorer,
                screen_model=screen_model,
                final_model=final_model,
                threshold=threshold,
                screened=screened,
                final_scored=final_scored,
                posted=posted_items,
                source_errors=errors,
                deferred_keys=hydration_deferred | {
                    (s.job.source, s.job.external_id)
                    for s in [*screened, *final_scored] if is_scorer_error(s)
                },
            )
            log.info("wrote feedback packet: %s", packet)
        except Exception:
            log.exception("failed to write feedback packet")

    assert run_id is not None
    store.finish_run(run_id, fetched=len(fetched), new_jobs=len(new_jobs),
                     errors="\n".join(errors) or None)
    log.info("run %d: done (fetched=%d new=%d posted=%d errors=%d)",
             run_id, len(fetched), len(new_jobs), posted, len(errors))
    return 0 if not errors else 1


def current_week_start_ts(now: datetime | None = None) -> int:
    """Unix timestamp for Monday 00:00 UTC of the current ISO week."""
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    now = now.astimezone(timezone.utc)
    start_date = now.date() - timedelta(days=now.weekday())
    start = datetime.combine(start_date, dt_time.min, tzinfo=timezone.utc)
    return int(start.timestamp())


def select_keepers_for_run(
    keepers: list[ScoredJob],
    *,
    job_cap: int,
    top_n: int | None,
) -> list[ScoredJob]:
    """Apply the cap, reserving one qualifying impact slot."""
    requested = len(keepers) if top_n is None else max(0, int(top_n))
    limit = min(requested, max(0, int(job_cap)))
    if limit <= 0:
        return []
    selected = keepers[:limit]
    best_ea = next(
        (s for s in keepers if s.score >= 7 and _is_ea_aligned(s.job)),
        None,
    ) if limit >= 2 else None
    if best_ea and best_ea not in selected and selected:
        replace_at = next(
            (i for i in range(len(selected) - 1, -1, -1)
             if not _is_ea_aligned(selected[i].job)),
            None,
        )
        if replace_at is not None:
            selected[replace_at] = best_ea
            selected.sort(key=_posting_sort_key)
    return selected


def _posting_sort_key(scored: ScoredJob) -> tuple[int, float]:
    posted_ts = scored.job.posted_at.timestamp() if scored.job.posted_at else 0
    return (-scored.score, -posted_ts)


_EA_ORG_TERMS = (
    "effective altruism", "effective ventures", "centre for effective altruism",
    "center for effective altruism", "giving what we can", "givewell",
    "open philanthropy", "rethink priorities", "founders pledge",
    "80,000 hours", "80000 hours", "ea switzerland",
    "future of life institute", "global challenges project", "givedirectly",
    "coefficient giving", "centre for the governance of ai",
    "center for the governance of ai", "govai", "bluedot impact",
)
_EA_WORK_RE = re.compile(
    r"\b(effective altru(?:ism|ist)|global priorit(?:y|ies)|cause priorit(?:y|isation|ization)|"
    r"high[- ]impact (?:philanthropy|grantmaking)|philanthropic (?:strategy|operations)|"
    r"foundation strategy|impact evaluation|grantmaking strategy|ea ecosystem)\b",
    re.IGNORECASE,
)


def _is_ea_aligned(job: Job) -> bool:
    # These are curated impact boards. A role still needs a final score of 7+
    # before it can use the reserved slot; source membership is not a quality pass.
    if job.source in IMPACT_SOURCES:
        return True
    text = " ".join(filter(None, [
        job.employer, job.title, job.summary, " ".join(job.tags),
    ])).lower()
    return any(term in text for term in _EA_ORG_TERMS) or bool(_EA_WORK_RE.search(text))


def resolve_config_path(path: str | Path) -> Path:
    p = Path(path)
    return p if p.is_absolute() else ROOT / p


if __name__ == "__main__":
    sys.exit(cli())
