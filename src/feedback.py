"""Cache recent scoring results for feedback-triggered re-scoring."""

from __future__ import annotations

import json
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .models import ScoredJob


def load_deferred_job_keys(path: Path | str, *, threshold: int) -> set[tuple[str, str]]:
    """Recover qualified or temporarily unevaluated jobs from run packets."""
    checked: set[tuple[str, str]] = set()
    deferred: set[tuple[str, str]] = set()
    for packet_path in sorted(Path(path).glob("run-*.json"), reverse=True):
        try:
            packet = json.loads(packet_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(packet, dict):
            continue
        items = packet.get("final_scored", [])
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict) or not isinstance(item.get("job"), dict):
                continue
            if str(item.get("reason", "")).startswith("(scorer error"):
                continue
            job = item["job"]
            key = (job.get("source"), job.get("external_id"))
            if not all(isinstance(value, str) for value in key) or key in checked:
                continue
            checked.add(key)
            score = item.get("score", 0)
            if isinstance(score, int) and score >= threshold and not item.get("posted"):
                deferred.add(key)
        keys = packet.get("deferred_keys", [])
        if isinstance(keys, list):
            for item in keys:
                if (not isinstance(item, list) or len(item) != 2
                        or not all(isinstance(value, str) for value in item)):
                    continue
                key = tuple(item)
                if key not in checked:
                    checked.add(key)
                    deferred.add(key)
    return deferred


def write_run_packet(
    *,
    path: Path | str,
    scorer: str,
    screen_model: str,
    final_model: str,
    threshold: int,
    screened: list[ScoredJob],
    final_scored: list[ScoredJob],
    posted: list[ScoredJob],
    source_errors: list[str],
    deferred_keys: set[tuple[str, str]] | None = None,
) -> Path:
    """Persist recent scored jobs for cache-only feedback re-scoring."""
    out_dir = Path(path)
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / ".job-digest-runtime-data").touch()
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out_path = out_dir / f"run-{stamp}.json"

    posted_ids = {_job_key(s) for s in posted}
    final_ids = {_job_key(s) for s in final_scored}
    # Feedback can make a previously weak-looking role relevant. Keep a bounded
    # cache of screened-out jobs instead of permanently hiding anything below an
    # arbitrary score from the feedback refresh.
    screen_near_misses = [s for s in screened if _job_key(s) not in final_ids]
    payload: dict[str, Any] = {
        "created_at": datetime.now(timezone.utc).isoformat(),
        "scorer": scorer,
        "screen_model": screen_model,
        "final_model": final_model,
        "threshold": threshold,
        "counts": {
            "screened": len(screened),
            "final_scored": len(final_scored),
            "posted": len(posted),
            "source_errors": len(source_errors),
        },
        "source_errors": source_errors,
        "deferred_keys": [list(key) for key in sorted(deferred_keys or set())],
        "posted": [_scored_payload(s) for s in posted],
        "screen_near_misses": [
            _scored_payload(s)
            for s in sorted(screen_near_misses, key=lambda x: (-x.score, x.job.title.lower()))[:100]
        ],
        "final_scored": [
            dict(_scored_payload(s), posted=_job_key(s) in posted_ids)
            for s in sorted(final_scored, key=lambda x: (-x.score, x.job.title.lower()))
        ],
    }
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return out_path


def _job_key(scored: ScoredJob) -> tuple[str, str]:
    return scored.job.source, scored.job.external_id


def _scored_payload(scored: ScoredJob) -> dict[str, Any]:
    job = asdict(scored.job)
    posted_at = job.get("posted_at")
    if isinstance(posted_at, datetime):
        job["posted_at"] = posted_at.isoformat()
    return {
        "score": scored.score,
        "headline": scored.headline,
        "reason": scored.reason,
        "summary": scored.summary,
        "job": job,
    }
