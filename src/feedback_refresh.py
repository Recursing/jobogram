"""Small cache-only refresh after preference feedback.

This deliberately does not refetch the web. It re-scores recent near misses from
run packets with the now-updated live preference context and can surface a small,
weekly-capped set of exceptional, never-delivered matches.
"""

from __future__ import annotations

import json
import logging
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .main import (
    apply_prefilter, build_finalist_preparer, current_week_start_ts, load_config,
    post_all, scoring_error_summary, select_keepers_for_run, try_acquire_run_lock,
)
from .models import Job
from .impact_hydrator import cap_incomplete_impact_scores
from .score_codex import cascaded_score
from .store import Store
from .telegram import TelegramClient

log = logging.getLogger(__name__)
ROOT = Path(__file__).resolve().parent.parent
COOLDOWN_KEY = "feedback_refresh_last_attempt"


def refresh_recent_candidates(
    store: Store, *, root: Path = ROOT, cooldown_sec: int = 900,
    max_candidates: int = 40, post_cap: int | None = None,
) -> int:
    run_lock = try_acquire_run_lock(store.db_path.resolve().parent / ".job-digest-run.lock")
    if run_lock is None:
        log.info("targeted refresh skipped: another job run is active")
        return 0
    now = int(time.time())
    if now - store.get_kv_int(COOLDOWN_KEY, 0) < cooldown_sec:
        return 0
    store.set_kv_int(COOLDOWN_KEY, now)
    token, chat_id = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        log.warning("targeted refresh skipped: Telegram environment missing")
        return 0
    cfg = load_config(root / "config.toml")
    prefilter = cfg.get("prefilter", {})
    cache_days = max(
        int(prefilter.get("max_age_days", 14)),
        int(prefilter.get("age_exempt_max_days", 28)),
    )
    candidates = _load_recent(
        root / "feedback" / "runs", max_candidates, max_age_days=cache_days,
    )
    candidates = [job for job in candidates if not store.was_delivered(job)]
    if not candidates:
        return 0
    feedback_cap = int(
        post_cap if post_cap is not None
        else cfg.get("feedback", {}).get("rescore_weekly_cap", 10)
    )
    total_weekly_cap = int(cfg["run"]["job_cap"]) + feedback_cap
    remaining_feedback = max(
        0,
        total_weekly_cap - store.count_posted_since(current_week_start_ts()),
    )
    if remaining_feedback == 0:
        return 0
    candidates, _ = apply_prefilter(candidates, prefilter)
    if not candidates:
        return 0
    scoring = cfg["scoring"]
    errors: list[str] = []
    screened, final = cascaded_score(
        candidates,
        screen_model=scoring["screen_model"],
        final_model=scoring["final_model"],
        screen_threshold=int(scoring.get("screen_threshold", 5)),
        batch_size=int(scoring.get("batch_size", 25)),
        prepare_final_jobs=build_finalist_preparer(cfg, errors=errors),
    )
    if summary := scoring_error_summary(screened, final):
        errors.append(summary)
    final = cap_incomplete_impact_scores(final)
    keepers = sorted(
        (s for s in final if s.score >= 8 and not store.was_delivered(s.job)),
        key=lambda s: -s.score,
    )
    keepers = select_keepers_for_run(
        keepers,
        job_cap=remaining_feedback,
        top_n=None,
    )
    if not keepers and not errors:
        return 0
    run_id = store.start_run()
    posted = (
        post_all(keepers, telegram=TelegramClient(token, chat_id), store=store)
        if keepers else []
    )
    store.finish_run(
        run_id, fetched=len(candidates), new_jobs=len(candidates),
        errors="\n".join(errors) or None,
    )
    if errors:
        log.warning("feedback refresh completed with errors: %s", "; ".join(errors))
    return len(posted)


def _load_recent(
    directory: Path, limit: int, *, max_age_days: int = 14,
) -> list[Job]:
    cutoff = datetime.now(timezone.utc) - timedelta(days=max(1, max_age_days))
    screened: dict[tuple[str, str], Job] = {}
    finalists: dict[tuple[str, str], Job] = {}
    for path in sorted(directory.glob("run-*.json"), reverse=True)[:20]:
        try:
            packet = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        created_at = packet.get("created_at")
        if created_at:
            try:
                packet_date = datetime.fromisoformat(
                    str(created_at).replace("Z", "+00:00")
                )
                if packet_date.tzinfo is None:
                    packet_date = packet_date.replace(tzinfo=timezone.utc)
                if packet_date < cutoff:
                    continue
            except ValueError:
                pass
        for group, jobs in (("screen_near_misses", screened), ("final_scored", finalists)):
            for item in packet.get(group, []):
                raw = item.get("job") if isinstance(item, dict) else None
                if not isinstance(raw, dict):
                    continue
                posted_at = raw.get("posted_at")
                if posted_at:
                    try:
                        parsed = datetime.fromisoformat(str(posted_at).replace("Z", "+00:00"))
                        if parsed.tzinfo is None:
                            parsed = parsed.replace(tzinfo=timezone.utc)
                        if parsed < cutoff:
                            continue
                        raw = dict(raw, posted_at=parsed)
                    except ValueError:
                        raw = dict(raw, posted_at=None)
                try:
                    job = Job(**raw)
                except TypeError:
                    continue
                jobs.setdefault((job.source, job.external_id), job)

    # A final-scored packet can contain hundreds of jobs. Reserve half the small
    # refresh budget for screen misses so new feedback can actually change which
    # jobs reach final scoring.
    screen_limit = (limit + 1) // 2
    result = list(screened.values())[:screen_limit]
    seen = {(job.source, job.external_id) for job in result}
    result.extend(
        job for key, job in finalists.items()
        if key not in seen
    )
    if len(result) < limit:
        chosen = {(job.source, job.external_id) for job in result}
        result.extend(
            job for key, job in list(screened.items())[screen_limit:]
            if key not in chosen
        )
    return result[:limit]
