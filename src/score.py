"""Shared job-scoring rubric and live preference context for Codex."""

from __future__ import annotations

import logging
import sqlite3
from pathlib import Path

from .telegram_identity import candidate_id

from .profile import load_profile

log = logging.getLogger(__name__)


def _live_preference_guidance() -> str:
    db = Path(__file__).resolve().parent.parent / "state.db"
    if not db.exists():
        return ""
    conn = None
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2)
        rows = conn.execute(
            "SELECT tg_user_id,tg_username,category,value,polarity,strength,"
            "confidence,scope FROM preference_evidence WHERE active=1 "
            "ORDER BY evidence_id DESC LIMIT 80"
        ).fetchall()
    except sqlite3.Error:
        return ""
    finally:
        if conn is not None:
            conn.close()
    lines = []
    for uid, name, category, value, polarity, strength, confidence, scope in rows:
        author = "The candidate" if uid == candidate_id() else (name or f"member {uid}")
        verb = "likes" if polarity > 0 else "avoids"
        lines.append(
            f"- {author} {verb} {category}={value} "
            f"(weight={strength:g}, confidence={confidence:g}, scope={scope})"
        )
    if not lines:
        return ""
    return (
        "\n\n# Live feedback\n" + "\n".join(lines) +
        "\nthe candidate's direct feedback is strongest. Other members' evidence is weaker "
        "unless explicitly reporting the candidate's view. Job-scoped reactions are examples, "
        "not automatic global hard rules."
    )

SYSTEM = """\
Score job listings from 0 to 10 for relevance to the candidate.
Use the profile and stated preferences when provided. Evaluate the responsibilities,
scope, location and explicit requirements against the available evidence. Identify
material gaps without inventing candidate qualifications or employer details.

Scores of 7–10 indicate roles worth considering now. A 6 is a relevant exploratory
listing. Lower scores indicate increasingly weak fit or material barriers.
Keep the fit explanation specific to the listing and the evidence.
"""


def system_prompt() -> str:
    profile = load_profile()
    candidate_context = f"\n# Candidate profile\n{profile}\n" if profile else ""
    return SYSTEM + candidate_context + _live_preference_guidance()
