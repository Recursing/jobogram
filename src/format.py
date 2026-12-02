"""Render a ScoredJob into Telegram HTML + inline-keyboard buttons."""

from __future__ import annotations

import html
from datetime import datetime, timezone

from .models import ScoredJob
from .store import job_feedback_key
from .text import split_text, utf16_length

SOURCE_NAMES = {
    "80k": "80,000 Hours",
    "pg": "Probably Good",
    "ea-opps": "EA Opportunities",
    "jobs-ch": "jobs.ch",
    "ats-greenhouse": "Greenhouse",
    "ats-ashby": "Ashby",
    "ats-lever": "Lever",
    "ats-workable": "Workable",
    "arbeitnow": "Arbeitnow",
}


def render(scored: ScoredJob) -> tuple[str, dict]:
    j = scored.job

    # Header line
    location_bits: list[str] = []
    if j.location:
        location_bits.append(j.location)
    if j.is_remote and (not j.location or "remote" not in j.location.lower()):
        location_bits.append("Remote")
    location = " · ".join(location_bits) if location_bits else "Location unspecified"

    posted = _humanize_date(j.posted_at) if j.posted_at else None
    src_label = SOURCE_NAMES.get(j.source, j.source)
    meta_bits = [src_label]
    if posted:
        meta_bits.append(f"posted {posted}")
    if j.salary:
        meta_bits.append(j.salary)

    # Keep the employer's exact role title. Generated reframings can subtly
    # change the job; AI-generated prose belongs in the summary and rationale.
    title = " ".join(j.title.split())
    reason = " ".join(scored.reason.split())
    role_summary = " ".join(scored.summary.split())
    rating = (
        f"🎯 <b>{scored.score}/10</b>"
        if scored.score >= 7 else
        f"🔎 <b>{scored.score}/10 · Worth a look</b>"
    )
    text = (
        f"{rating} · <b>{html.escape(title)}</b>\n"
        f"🏢 <b>{html.escape(j.employer)}</b> — {html.escape(location)}\n"
        f"📅 {html.escape(' · '.join(meta_bits))}"
    )
    if role_summary:
        text += (
            f"\n\n📝 {html.escape(role_summary)}"
            f"\n\n💡 <i>{html.escape(reason)}</i>"
        )
    else:
        text += f"\n💡 <i>{html.escape(reason)}</i>"

    key = job_feedback_key(j)
    return text, job_keyboard(key, j.url or j.board_url)


def job_keyboard(key: str, url: str | None, active: set[str] | None = None,
                 reminder: str | None = None) -> dict:
    active = active or set()
    first = [{"text": "Apply ↗", "url": url}] if url else []
    first.append({"text": reminder or "Remind me later", "callback_data": f"rem:{key}:choose"})
    return {"inline_keyboard": [first, [
        {"text": "Applied" + (" ✓" if "applied" in active else ""),
         "callback_data": f"fb:{key}:applied"},
        {"text": "No thanks" + (" ✓" if "no" in active else ""),
         "callback_data": f"fb:{key}:no"},
    ]]}


def render_digest(scored: list[ScoredJob]) -> str:
    lines = ["*Job Digest this week*"]
    for idx, s in enumerate(scored, start=1):
        j = s.job
        title = _escape_markdown_v2(j.title)
        url = j.url or j.board_url
        if url:
            # Telegram MarkdownV2 link targets escape only backslash and ')'.
            target = url.replace("\\", "\\\\").replace(")", "\\)")
            title = f"[{title}]({target})"
        bits = [
            f"{s.score}/10",
            title,
            "@",
            _escape_markdown_v2(j.employer),
        ]
        if j.location:
            bits.extend(["\\-", _escape_markdown_v2(j.location)])
        lines.append(f"{idx}\\. {' '.join(bits)}")
    lines.append("")
    lines.append("_Reply to any job message with why it is good or bad\\._")
    return "\n".join(lines)


def render_digest_messages(scored: list[ScoredJob]) -> list[dict]:
    """Use Telegram entities so long URLs never consume or break message text."""
    text = "Job Digest this week"
    entities = [{"type": "bold", "offset": 0, "length": utf16_length(text)}]
    for idx, scored_job in enumerate(scored, 1):
        job = scored_job.job
        text += f"\n{idx}. {scored_job.score}/10 "
        title = " ".join(job.title.split())
        url = job.url or job.board_url
        if url and title:
            entities.append({"type": "text_link", "offset": utf16_length(text),
                             "length": utf16_length(title), "url": url})
        text += title + " @ " + " ".join(job.employer.split())
        if job.location:
            text += " - " + " ".join(job.location.split())
    text += "\n\n"
    footer = "Reply to any job message with why it is good or bad."
    entities.append({"type": "italic", "offset": utf16_length(text), "length": utf16_length(footer)})
    text += footer
    messages, offset = [], 0
    for chunk in split_text(text):
        end = offset + utf16_length(chunk)
        clipped = []
        for entity in entities:
            start = max(offset, entity["offset"])
            stop = min(end, entity["offset"] + entity["length"])
            if start < stop:
                clipped.append({**entity, "offset": start - offset, "length": stop - start})
        messages.append({"text": chunk, "entities": clipped})
        offset = end
    return messages


def _humanize_date(d: datetime) -> str:
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    delta = datetime.now(timezone.utc) - d
    days = delta.days
    if days <= 0:
        return "today"
    if days == 1:
        return "yesterday"
    if days < 14:
        return f"{days} days ago"
    if days < 60:
        return f"{days // 7} weeks ago"
    return f"{days // 30} months ago"


def _normalize(u: str) -> str:
    return u.split("?", 1)[0].rstrip("/").lower()


def _escape_markdown_v2(text: str | None) -> str:
    if not text:
        return ""
    text = " ".join(str(text).split())
    specials = r"_*[]()~`>#+-=|{}.!"
    return "".join(f"\\{ch}" if ch in specials else ch for ch in text)
