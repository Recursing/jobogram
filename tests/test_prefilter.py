"""Conservative-by-design pre-LLM filter.

False NEGATIVES (filter passes a bad job to LLM) are fine — the LLM rejects it.
False POSITIVES (filter rejects a good job) are catastrophic — the candidate never sees
it. Tests focus heavily on the "must keep" side.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from src.models import Job
from src.prefilter import should_skip


def make_job(**overrides) -> Job:
    base = dict(
        source="test",
        external_id="x",
        title="Head of Innovation",
        employer="Acme",
        location="Zurich",
        is_remote=False,
        url="https://x",
        board_url=None,
        posted_at=datetime.now(timezone.utc) - timedelta(days=2),
        summary="Strategic role leading the innovation portfolio.",
    )
    base.update(overrides)
    return Job(**base)


CFG = {
    "max_age_days": 14,
    "reject_wrong_function": True,
    "reject_junior": True,
    "reject_blocker_languages": True,
}


def test_required_language_table_row_is_not_cancelled_by_optional_next_row():
    summary = ('Language Requirements\nEnglish\nFluent\nRequired\n'
               'French\nFluent\nRequired\nSpanish\nBasic\nDesirable')
    assert should_skip(make_job(summary=summary), CFG) == (True, 'lang:french')


def test_optional_language_table_stays_eligible():
    summary = 'Language Requirements\nEnglish\nFluent\nRequired\nFrench\nFluent\nDesirable'
    assert should_skip(make_job(summary=summary), CFG) == (False, None)


def test_impact_board_language_exemption_applies_to_tables():
    summary = 'French\nFluent\nRequired\nSpanish\nBasic\nDesirable'
    assert should_skip(make_job(source='ea-opps', summary=summary), {
        **CFG, 'language_exempt_sources': ['ea-opps'],
    }) == (False, None)


# ─── Must-keep cases (no false positives) ────────────────────────────────────

@pytest.mark.parametrize("title", [
    "Head of Innovation",
    "Head of Acceleration",
    "Director, Open Innovation",
    "Country Manager Italy",
    "Senior Manager, ESG Strategy",
    "Programme Manager, Grants Analytics",
    "Vice President, Sustainability",
    "VP of Strategic Accounts",
    "Chief of Staff to the CEO",                       # "Chief" prefix shouldn't reject
    "Senior Engagement Manager",                       # "Engagement Manager" not "Engineer"
    "Manager, Corporate Venture Capital",
    "Lead, Venture Building Studio",
    "Associate Director, Climate Strategy",            # "Associate Director" — director-track
    "Assistant General Counsel, Sustainability",       # "Assistant General Counsel" is high-level
    "Applied AI Architect, Industries",                # "Architect" not "Engineer"
    "Head of BI & Analytics",
])
def test_must_keep(title):
    skip, reason = should_skip(make_job(title=title), CFG)
    assert not skip, f"must keep {title!r}, got reason={reason}"


def test_keeps_when_french_or_german_is_optional():
    """FR/DE listed as 'a plus' / 'preferred' / 'basic' / 'nice to have' should PASS.

    The LLM scorer reads the full description and decides. The prefilter is
    conservative: it only rejects when a REQUIRED marker is present AND no
    optional opt-out is also nearby.
    """
    for s in [
        "Basic German would be a plus, but English fluency is the main requirement.",
        "German preferred but not required. Italian or English is fine.",
        "Conversational German is a plus.",
        "Knowledge of German would be helpful.",
        "Some basic French is helpful.",
        # The exact phrasing the user flagged from jobs.ch:
        "Professional proficiency in English (written and spoken) is a requirement, "
        "additional proficiency in Italian, German or French is a plus.",
        "Italian or French would be welcome.",
        "Other European languages (German, Spanish, French) are a bonus.",
    ]:
        skip, reason = should_skip(make_job(summary=s), CFG)
        assert not skip, f"should keep {s!r}, got reason={reason}"


def test_rejects_required_french_or_german():
    """When FR/DE is REQUIRED with no opt-out wording, reject."""
    for s in [
        "Native German speaker required.",
        "Working proficiency in French is mandatory.",
        "Muttersprache Deutsch erforderlich.",
        "Französisch C1.",
        "Fluent German is essential for this role.",
        "Must have C2 German to liaise with the Frankfurt office.",
        "Excellent communication skills in German and English essential.",  # the actual Hapimag wording
        "Business fluent in German and English is a requirement.",         # the actual Hapimag wording
    ]:
        skip, reason = should_skip(make_job(summary=s), CFG)
        assert skip, f"should reject {s!r}"
        assert reason in ("lang:german", "lang:french"), (s, reason)


def test_keeps_when_no_french_or_german_at_all():
    summary = "We work in English. Italian is a plus given our Milan team."
    skip, _ = should_skip(make_job(summary=summary), CFG)
    assert not skip


# ─── Must-reject cases ───────────────────────────────────────────────────────

@pytest.mark.parametrize("title,expected_prefix", [
    ("Software Engineer", "tech-ic-title"),
    ("Senior Backend Engineer", "tech-ic-title"),
    ("Staff ML Engineer", "tech-ic-title"),
    ("Security Engineer, Insider Threat Detection", "tech-ic-title"),
    ("Principal Software Engineer, Infrastructure Security", "tech-ic-title"),
    ("Senior Visual Merchandising Designer", "wrong-function"),
    ("Brand Designer", "wrong-function"),
    ("Legal Counsel", "wrong-function"),
    ("Tax Manager", "wrong-function"),
    ("Senior Researcher, AI Policy", "wrong-function"),  # research scientist track
    ("Postdoc, LLM Factuality", "wrong-function"),
    ("Internship, Trade Fair Fundraising", "junior-title"),
    ("Software Engineering Intern", "junior-title"),
    ("Communications Assistant Traineeship", "junior-title"),
    ("Working Student – Marketing", "junior-title"),
    ("Praktikant Sustainability", "junior-title"),
    ("Alternance - Sustainability Solutions", "junior-title"),
    ("Stage Corporate Sustainability", "junior-title"),
    ("Junior Marketing Specialist", "sub-manager-title"),
    ("Associate Recruiter", "sub-manager-title"),
    ("CTO Office Associate (m/f/d)", "associate-title"),
    ("CEO Associate", "associate-title"),
])
def test_must_reject(title, expected_prefix):
    skip, reason = should_skip(make_job(title=title), CFG)
    assert skip, f"should reject {title!r}"
    assert reason.startswith(expected_prefix), (title, reason)


def test_rejects_old_postings():
    old = datetime.now(timezone.utc) - timedelta(days=20)
    skip, reason = should_skip(make_job(posted_at=old), CFG)
    assert skip
    assert reason == "age>14d"


def test_keeps_recent_postings():
    recent = datetime.now(timezone.utc) - timedelta(days=3)
    skip, _ = should_skip(make_job(posted_at=recent), CFG)
    assert not skip


def test_keeps_when_posted_at_unknown():
    skip, _ = should_skip(make_job(posted_at=None), CFG)
    assert not skip


def test_curated_board_uses_28_day_age_window():
    recent = datetime.now(timezone.utc) - timedelta(days=20)
    old = datetime.now(timezone.utc) - timedelta(days=29)
    cfg = dict(
        CFG,
        age_exempt_sources=["ea-opps"],
        age_exempt_max_days=28,
    )

    skip, reason = should_skip(make_job(source="ea-opps", posted_at=recent), cfg)

    assert not skip
    assert reason is None

    skip, reason = should_skip(make_job(source="ea-opps", posted_at=old), cfg)

    assert skip
    assert reason == "age>28d"


def test_curated_ats_job_uses_28_day_age_window():
    old = datetime.now(timezone.utc) - timedelta(days=29)
    cfg = dict(
        CFG,
        age_exempt_sources=["ats-greenhouse"],
        age_exempt_max_days=28,
    )

    skip, reason = should_skip(
        make_job(source="ats-greenhouse", employer="GiveWell", posted_at=old),
        cfg,
    )

    assert skip
    assert reason == "age>28d"


def test_disabling_age_filter_also_disables_curated_source_limit():
    old = datetime.now(timezone.utc) - timedelta(days=90)
    cfg = dict(
        CFG,
        max_age_days=0,
        age_exempt_sources=["ea-opps"],
        age_exempt_max_days=28,
    )

    skip, reason = should_skip(make_job(source="ea-opps", posted_at=old), cfg)

    assert not skip
    assert reason is None


def test_language_exemption_defers_curated_board_job_to_scorer():
    cfg = dict(CFG, language_exempt_sources=["80k"])
    job = make_job(source="80k", summary="Fluent German is required.")

    skip, reason = should_skip(job, cfg)

    assert not skip
    assert reason is None


@pytest.mark.parametrize("title", [
    "Technical Recruiter", "Recruitment Specialist", "Talent Acquisition Partner",
    "HR Operations Manager",
])
def test_people_roles_reach_the_scorer(title):
    skip, reason = should_skip(make_job(title=title), CFG)

    assert not skip
    assert reason is None


# ─── Language requirements ───────────────────────────────────────────────────

@pytest.mark.parametrize("summary,expected_lang", [
    ("Fluent Dutch is required for this role.",          "dutch"),
    ("You must be a native Polish speaker.",             "polish"),
    ("Swedish at native level is mandatory.",            "swedish"),
    ("Are fluent in Danish, Norwegian, or Swedish.",      "swedish"),
    ("Professional Finnish required.",                   "finnish"),
    ("Working proficiency in Norwegian is essential.",   "norwegian"),
    ("Russian fluency required for liaising with HQ.",   "russian"),
    # French + German require an explicit REQUIRED marker (no opt-out) to reject.
    ("Native German (Muttersprache) is essential.",      "german"),
    ("Candidates must have C2 German.",                  "german"),
    ("Français courant obligatoire, écrit et parlé.",    "french"),
    # Spanish / Portuguese — Example language requirements.
    # The Doctoralia (Barcelona) job that slipped through previously:
    ("You are native Spanish and can communicate in English (B2+).", "spanish"),
    ("Spanish strongly preferred.",                      "spanish"),
    ("Castellano nativo es imprescindible.",             "spanish"),
    ("Fluent Portuguese is required.",                   "portuguese"),
])
def test_rejects_blocker_languages(summary, expected_lang):
    skip, reason = should_skip(make_job(summary=summary), CFG)
    assert skip, summary
    assert reason == f"lang:{expected_lang}", (summary, reason)


def test_keeps_when_language_is_a_plus():
    skip, _ = should_skip(make_job(summary="Dutch is a plus but not required."), CFG)
    # NOTE: this test documents that "Dutch is a plus" CURRENTLY passes through
    # to the LLM (we don't try to parse "is a plus / nice to have"). The LLM
    # will judge correctly. Conservative-by-design.
    assert not skip


# ─── Per-config disable ──────────────────────────────────────────────────────

def test_can_disable_age_filter():
    cfg = dict(CFG, max_age_days=0)
    old = datetime.now(timezone.utc) - timedelta(days=200)
    # max_age_days=0 means no filter — but the way we check is `< cutoff`, with cutoff = now - 0 days = now.
    # All jobs older than 'now' would be rejected. So setting 0 to mean disabled needs explicit handling.
    # For now, test that a very large value disables effectively.
    cfg["max_age_days"] = 10**6
    skip, _ = should_skip(make_job(posted_at=old), cfg)
    assert not skip


def test_can_disable_wrong_function():
    cfg = dict(CFG, reject_wrong_function=False)
    skip, _ = should_skip(make_job(title="Recruitment Specialist"), cfg)
    assert not skip


def test_can_disable_blocker_languages():
    cfg = dict(CFG, reject_blocker_languages=False)
    skip, _ = should_skip(make_job(summary="Fluent Dutch required."), cfg)
    assert not skip


# ─── Big 4 + MBB employers ───────────────────────────────────────────────────

@pytest.mark.parametrize("employer", [
    # Big 4
    "EY",
    "Ernst & Young AG",
    "Ernst & Young",
    "EY-Parthenon",
    "Deloitte",
    "Deloitte Consulting LLP",
    "Deloitte Digital",
    "PwC",
    "PricewaterhouseCoopers",
    "PwC Strategy&",
    "KPMG",
    "KPMG AG Switzerland",
    # MBB — including BCG Platinion (a matching subsidiary).
    "McKinsey",
    "McKinsey & Company",
    "Bain",
    "Bain & Company",
    "Bain Capital",
    "BCG",
    "BCG Platinion",
    "Boston Consulting Group",
])
def test_rejects_big_consulting(employer):
    skip, reason = should_skip(make_job(employer=employer), CFG)
    assert skip, employer
    assert reason == "big-consulting"


@pytest.mark.parametrize("employer", [
    # Tier-2 / niche consulting — pass through, the LLM scores normally.
    "Roland Berger",
    "Oliver Wyman",
    "Accenture",
    "Capgemini",
    "IBM Consulting",
    "Reply",
    "South Pole",            # climate-specialty boutique
    "Quantis",               # sustainability-specialty boutique
    "3Degrees",              # carbon-specialty
    # Sound-alikes that shouldn't false-trigger on the regex.
    "Eyetech",
    "Pelo-Tonic",
    "Bainbridge Capital",    # 'Bain' embedded but not standalone
    "McKinney Industries",   # 'McKinney' not 'McKinsey'
])
def test_keeps_non_big_consulting(employer):
    skip, reason = should_skip(make_job(employer=employer), CFG)
    assert not skip, f"{employer} got rejected with reason={reason}"


def test_can_disable_big_consulting():
    cfg = dict(CFG, reject_big_consulting=False)
    skip, _ = should_skip(make_job(employer="Deloitte"), cfg)
    assert not skip
    skip, _ = should_skip(make_job(employer="McKinsey"), cfg)
    assert not skip


def test_real_linkedin_iese_description_rejects_native_spanish():
    assert should_skip(
        make_job(summary="Native English and Spanish. Lead partnerships for IESE."),
        CFG,
    ) == (True, "lang:spanish")


def test_real_linkedin_enpal_description_rejects_fluent_german():
    assert should_skip(
        make_job(summary="Du sprichst Deutsch und Englisch fließend."),
        CFG,
    ) == (True, "lang:german")
