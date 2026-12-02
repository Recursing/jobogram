"""Cheap, deterministic pre-LLM exclusion filters.

Rule: be conservative. False negatives (a bad job slips through to the LLM) are
cheap — the scorer will reject it. False positives (we reject a good job here) are
catastrophic — the candidate never sees it. So every regex below is tight and only
fires on clear signal.

Filters layered in order of cheapness:

1. age           — stale postings (default >14 days)
2. junior/intern — title says "Intern", "Working Student", "Apprenticeship"
3. wrong_role   — title is a pure-IC tech role (Software/Backend/ML/Data/Security
                   Engineer …) or a clearly unrelated function. People and recruiting
                   roles reach the scorer because the organisation and scope determine
                   whether the candidate’s experience transfers.
4. language     — description explicitly requires fluent Finnish / Polish /
                   Swedish / Dutch / Norwegian / Danish (or "native German" etc.).
                   "Strongly preferred" is treated as a practical requirement.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone

from .models import Job

log = logging.getLogger(__name__)


# ─── Title patterns ──────────────────────────────────────────────────────────

# "(Senior )?(Software|Backend|...) Engineer" — pure-IC tech roles
_TECH_IC_TITLE = re.compile(
    r"\b(Software|Backend|Front[- ]?End|Frontend|Full[- ]?Stack|Web|Mobile|"
    r"iOS|Android|Embedded|DevOps|SRE|Site Reliability|Platform|Infrastructure|"
    r"Security|Data|ML|Machine[- ]?Learning|AI Research|Network|Cloud|"
    r"Systems|Hardware|Firmware|QA|Test|Reliability)\s+Engineer\b",
    re.IGNORECASE,
)

# Internships, traineeships, working-student, volunteer
_TOO_JUNIOR_TITLE = re.compile(
    r"\b(Intern|Internship|Working\s+Student|Apprentice(ship)?|Trainee(ship)?|"
    r"Trainee\s+Program(me)?|"
    r"Graduate\s+Program(me)?|Volunteer|Praktikant|Werkstudent|Stagiaire|"
    r"Alternan(?:t|te|ce)|Stage(?!\s+Gate\b))\b",
    re.IGNORECASE,
)

# Default role exclusions across seniority levels.
# Keep this list tight — only patterns where ALL recent low-scoring examples fit.
_WRONG_FUNCTION_TITLE = re.compile(
    r"\b("
    r"Visual\s+(Merchandising|Designer)|Brand\s+Designer|Graphic\s+Designer|"
    r"Illustrator|Animator|"
    r"Legal\s+Counsel|Lawyer|Paralegal|Tax\s+(Specialist|Manager|Advisor|Accountant)|"
    r"Bookkeeper|Accounts?\s+Payable|Accounts?\s+Receivable|"
    r"Postdoc(toral)?|Researcher|Research\s+(Scientist|Fellow|Assistant|Associate)|"
    r"Veterinarian|Field\s+Veterinarian|"
    r"Translator|Copywriter|Copy\s+Editor"
    r")\b",
    re.IGNORECASE,
)

# Sub-manager seniority cues. Only fires if the WHOLE title is at this level.
_SUB_MANAGER_TITLE = re.compile(
    r"^\s*(Junior|Entry[- ]?Level|Associate|Assistant)\s+"
    r"(?!Director|Manager|VP|Vice\s+President|Partner|General\s+Counsel)",
    re.IGNORECASE,
)

_ASSOCIATE_TITLE = re.compile(
    r"\bAssociate\b(?!\s+(Director|Manager|VP|Vice\s+President|Partner|Principal))",
    re.IGNORECASE,
)


# Large consulting employers, matched on the employer field only.
_REJECT_BIG_CONSULTING_EMPLOYER_RE = re.compile(
    r"\b("
    # Big 4
    r"EY|EY-Parthenon|Ernst\s*&\s*Young|"
    r"Deloitte|"
    r"PwC|PricewaterhouseCoopers|"
    r"KPMG|"
    # MBB
    r"McKinsey|"
    r"Bain|"
    r"BCG|Boston\s+Consulting\s+Group"
    r")\b",
    re.IGNORECASE,
)


# ─── Language patterns ───────────────────────────────────────────────────────

# All blocker languages reject only when REQUIRED with no optional-marker reprieve.
# French and German used to be hard-blockers (any mention rejected), but that
# threw out jobs like "professional English required, German is a plus" — the
# correct read is that German is offered as one of several optional extras.
# We let the windowed REQUIRED-AND-NO-OPTIONAL gate handle them now.
_REQ_BLOCKER_LANGS = ("French", "German", "Français", "Französisch", "Deutsch",
                      "Deutschkenntnisse",
                      "Spanish", "Español", "Castellano", "Catalan", "Català",
                      "Portuguese", "Português",
                      "Finnish", "Polish", "Swedish", "Dutch", "Norwegian", "Danish",
                      "Mandarin", "Cantonese", "Japanese", "Korean", "Russian", "Arabic",
                      "Hebrew", "Czech", "Slovak", "Hungarian", "Greek", "Turkish")

# Subset that indicates the language is required (not just nice-to-have).
# Includes EN and DE phrasings.
_LANG_REQUIRED_MARKERS = re.compile(
    r"\b("
    r"fluent|fluency|native|mother\s*tongue|muttersprache|"
    r"required|mandatory|essential|necessary|must\s+speak|must\s+have|"
    r"strongly\s+preferred|highly\s+preferred|"
    r"erforderlich|notwendig|verpflichtend|zwingend|obligatorisch|"
    r"fließend|Deutschkenntnisse|verhandlungssicher|"
    r"advanced|professional|business|excellent|proficient|proficiency|working\s+proficiency|"
    r"courant(?:e)?|obligatoire|impératif|impérative|"
    # Spanish / Portuguese / Italian-language required markers
    r"nativ[oa]|imprescindible|obligatorio|dominio|fluidez|"
    r"obrigatóri[oa]|nativ[oa]?|fluência|"
    r"c1|c2"
    r")\b",
    re.IGNORECASE,
)

# Subset that indicates the language is OPTIONAL (overrides a requirement
# marker for non-hard blockers).
_LANG_OPTIONAL_MARKERS = re.compile(
    r"\b("
    r"plus|(?<!strongly\s)(?<!highly\s)preferred|nice\s+to\s+have|asset|would\s+be|bonus|optional|"
    r"appreciated|welcome|advantageous?|beneficial|helpful|desired|desirable|"
    r"basic|some\s+knowledge"
    r")\b",
    re.IGNORECASE,
)


def _find_blocker_language_requirement(text: str) -> str | None:
    """Return the offending language (lowercased) if the text REQUIRES it.

    For each language mention, look ±80 chars for a REQUIRED marker
    (fluent / native / required / C1 / C2 / Muttersprache / erforderlich / …)
    AND verify no OPTIONAL marker (plus / nice to have / preferred / basic /
    a plus / would be welcome) appears in that window. Both must hold to reject.

    This is conservative on purpose: when in doubt, the LLM scorer reads the
    full description and applies judgment. Phrasings like "Italian, German or
    French is a plus" should pass through to the LLM.
    """
    for lang in _REQ_BLOCKER_LANGS:
        for m in re.finditer(rf"\b{lang}\b", text, re.IGNORECASE):
            window = text[max(0, m.start() - 80): m.end() + 80]
            # Flattened language tables have one field per line. An optional
            # Spanish/Arabic row must not cancel a required French row nearby.
            required_table_row = re.match(
                rf"{re.escape(m.group())}\s*\n\s*"
                r"(?:Fluent|Native|Professional|C1|C2)\s*\n\s*"
                r"(?:Required|Mandatory)\s*(?:\n|$)",
                text[m.start():], re.IGNORECASE,
            )
            if not required_table_row and not _LANG_REQUIRED_MARKERS.search(window):
                continue
            if not required_table_row and _LANG_OPTIONAL_MARKERS.search(window):
                continue
            label = lang.lower()
            if label in ("français", "französisch"):
                label = "french"
            elif label in ("deutsch", "deutschkenntnisse"):
                label = "german"
            elif label in ("español", "castellano"):
                label = "spanish"
            elif label == "català":
                label = "catalan"
            elif label == "português":
                label = "portuguese"
            return label
    return None


def should_skip(job: Job, config: dict) -> tuple[bool, str | None]:
    """Return (skip, reason). Reason is a short tag like 'age', 'lang:Dutch'."""
    max_age_days = int(config.get("max_age_days", 14))
    age_exempt_sources = set(config.get("age_exempt_sources", ()))
    age_exempt_max_days = int(config.get("age_exempt_max_days", 28))

    # 1. Age — curated impact sources get a wider window, not an unlimited one.
    #    Only filter when we know the date and the applicable limit is enabled.
    #    Cap at 36500 (100 years) to dodge timedelta overflow.
    age_limit_days = max_age_days
    if max_age_days > 0 and job.source in age_exempt_sources:
        age_limit_days = age_exempt_max_days
    if job.posted_at is not None and 0 < age_limit_days < 36500:
        cutoff = datetime.now(timezone.utc) - timedelta(days=age_limit_days)
        if job.posted_at < cutoff:
            return True, f"age>{age_limit_days}d"

    title = job.title or ""

    # 2. Internships / traineeships / volunteer
    if config.get("reject_junior", True):
        if _TOO_JUNIOR_TITLE.search(title):
            return True, "junior-title"
        if _SUB_MANAGER_TITLE.search(title):
            return True, "sub-manager-title"
        if _ASSOCIATE_TITLE.search(title):
            return True, "associate-title"

    # 3. Wrong-function title patterns
    if config.get("reject_wrong_function", True):
        if _TECH_IC_TITLE.search(title):
            return True, "tech-ic-title"
        m = _WRONG_FUNCTION_TITLE.search(title)
        if m:
            return True, f"wrong-function:{m.group(1).split()[0].lower()}"

    # 4. Language requirements (windowed scan)
    language_exempt_sources = set(config.get("language_exempt_sources", ()))
    if (config.get("reject_blocker_languages", True)
            and job.source not in language_exempt_sources):
        text = " ".join(filter(None, [title, job.summary]))
        lang = _find_blocker_language_requirement(text)
        if lang:
            return True, f"lang:{lang}"

    # 5. Big 4 + MBB employer
    if config.get("reject_big_consulting", True):
        if _REJECT_BIG_CONSULTING_EMPLOYER_RE.search(job.employer or ""):
            return True, "big-consulting"

    return False, None
