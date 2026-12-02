from __future__ import annotations

import subprocess
import time
from pathlib import Path

import pytest

from src.models import Job
from src.feedback_agent import (
    FeedbackAgent, REACTION_LEARNING_REPLIES, _blocks_change, _is_protected_path, _run_tests,
    _test_failure_detail, _process_failure, _runtime_scope_denied,
    _implementation_orchestration_failed, _contains_runtime_secret,
)
from src.schedule import Schedule
from src.store import InboxItem, Store, job_feedback_key

MODEL = "gpt-6.2-sol"


class FakeTelegram:
    def __init__(self):
        self.chat_id = ""
        self.sent = []
        self.deleted = []

    def send_message(self, text, **kwargs):
        self.sent.append((text, kwargs))
        return {"message_id": 99}

    def edit_message_text(self, chat_id, message_id, **kwargs):
        self.sent.append((kwargs["text"], {**kwargs, "message_id": message_id}))
        return {"message_id": message_id}

    def delete_message(self, chat_id, message_id):
        self.deleted.append((chat_id, message_id))
        return True


def enqueue(
    store, *, kind="reaction", content="love", user=100001, update=1,
    feedback_key="job",
):
    return store.enqueue_feedback(
        update_id=update, chat_id=-1, message_id=50, reply_to_id=None,
        feedback_key=feedback_key, tg_user_id=user, tg_username="candidate",
        kind=kind, content=content,
    )


def test_love_and_applied_are_strong_positive_feedback(tmp_path):
    store = Store(tmp_path / "state.db")
    tg = FakeTelegram()
    enqueue(store, content="love", update=1)
    enqueue(store, content="applied", update=2)

    assert FeedbackAgent(store, tg, model=MODEL, debounce_sec=0).drain_once() == 2
    context = store.preference_context()
    assert "The candidate likes job_reaction=love" in context
    assert "The candidate likes job_reaction=applied" in context
    assert len(tg.sent) == 2
    assert tg.sent[0][0] == "I’ll give similar roles more weight in future scoring."
    assert tg.sent[1][0] == "I’ll give similar roles more weight in future scoring."
    assert tg.sent[0][1]["reply_to_message_id"] == 50
    assert tg.sent[0][1]["reply_markup"]["inline_keyboard"][0][0]["text"] == "Undo"


def posted_key(store, external_id):
    job = Job(
        source="test", external_id=external_id, title="Innovation Programme Lead",
        employer="Example", location="Milan", is_remote=False,
        url=f"https://example.com/{external_id}", board_url=None,
        posted_at=None, summary="Own a transformation programme.",
    )
    store.mark_posted(job, score=8)
    return job_feedback_key(job)


def test_optional_reason_question_is_weekly_and_once_per_job(tmp_path, monkeypatch):
    now = 1_000_000
    monkeypatch.setattr("src.feedback_agent.time.time", lambda: now)
    store = Store(tmp_path / "state.db")
    first = posted_key(store, "first")
    second = posted_key(store, "second")
    tg = FakeTelegram()
    agent = FeedbackAgent(store, tg, model=MODEL, debounce_sec=0)
    enqueue(store, feedback_key=first)
    agent.drain_once()
    assert "Optional: What stood out" in tg.sent[-1][0]
    assert store.feedback_status(1) == "applied"
    assert "job_reaction=love" in store.preference_context()

    enqueue(store, feedback_key=first, content="applied", update=2)
    agent.drain_once()
    assert "Optional:" not in tg.sent[-1][0]
    enqueue(store, feedback_key=second, content="no", update=3)
    # Cooldown survives recreating the worker.
    agent = FeedbackAgent(store, tg, model=MODEL, debounce_sec=0)
    agent.drain_once()
    assert "Optional:" not in tg.sent[-1][0]

    now += 7 * 86400
    enqueue(store, feedback_key=first, content="love", update=4)
    agent.drain_once()
    assert "Optional:" not in tg.sent[-1][0]
    enqueue(store, feedback_key=second, content="no", update=5)
    agent.drain_once()
    assert "Optional: What put you off" in tg.sent[-1][0]
    assert agent.drain_once() == 0  # No reminder for the unanswered question.


def test_written_reason_and_specific_buttons_do_not_trigger_questions(tmp_path):
    store = Store(tmp_path / "state.db")
    key = posted_key(store, "explained")
    inbox_id = enqueue(
        store, kind="text", feedback_key=key, content="I like owning implementation",
    )
    store.add_preference_evidence(
        inbox_id=inbox_id, tg_user_id=100001, tg_username="candidate",
        category="work", value="ownership of implementation", polarity=1,
        strength=1, confidence=1, scope="job",
    )
    store.finish_feedback(inbox_id, "applied", "reason recorded")
    tg = FakeTelegram()
    agent = FeedbackAgent(store, tg, model=MODEL, debounce_sec=0)
    enqueue(store, feedback_key=key, update=2)
    agent.drain_once()
    assert "Optional:" not in tg.sent[-1][0]
    for update, reaction in enumerate(("wrong_geo", "wrong_level", "wrong_field", "maybe", "undo_love"), 3):
        enqueue(store, feedback_key=posted_key(store, str(update)), content=reaction, update=update)
        agent.drain_once()
    assert not any("Optional:" in text for text, _kwargs in tg.sent)


def test_reason_question_delivery_failure_keeps_feedback_and_cooldown(tmp_path):
    store = Store(tmp_path / "state.db")
    key = posted_key(store, "outage")

    class UnavailableTelegram(FakeTelegram):
        def send_message(self, text, **kwargs):
            raise RuntimeError("Telegram unavailable")

    enqueue(store, feedback_key=key)
    agent = FeedbackAgent(store, UnavailableTelegram(), model=MODEL, debounce_sec=0)
    agent.drain_once()

    assert store.feedback_status(1) == "applied"
    assert "job_reaction=love" in store.preference_context()
    assert store.get_kv_int(f"reaction_reason_prompted:{key}") == 1
    retry = store.pending_feedback()[0]
    assert retry.kind == "reply_retry"
    assert "Optional:" in retry.content


def test_other_members_count_with_lower_weight(tmp_path):
    store = Store(tmp_path / "state.db")
    tg = FakeTelegram()
    enqueue(store, content="love", user=123, update=1)
    FeedbackAgent(store, tg, model=MODEL, debounce_sec=0).drain_once()
    assert "strength 0.65" in store.preference_context()
    assert tg.sent[0][0] == "I’ll give similar roles more weight in future scoring."


def test_negative_reactions_explain_the_specific_scoring_effect(tmp_path):
    expected = {
        "no": "I’ll give similar roles less weight in future scoring.",
        "wrong_level": "I’ll penalize roles at this seniority in future scoring.",
        "wrong_field": "I’ll penalize roles in this field in future scoring.",
        "wrong_geo": "I’ll penalize roles in this location in future scoring.",
    }
    for update, (reaction, reply) in enumerate(expected.items(), start=1):
        store = Store(tmp_path / f"state-{update}.db")
        tg = FakeTelegram()
        enqueue(store, content=reaction, update=update)
        FeedbackAgent(store, tg, model=MODEL, debounce_sec=0).drain_once()
        assert tg.sent[0][0] == reply


def test_undo_retracts_evidence(tmp_path):
    store = Store(tmp_path / "state.db")
    original = enqueue(store)
    agent = FeedbackAgent(store, FakeTelegram(), model=MODEL, debounce_sec=0)
    agent.drain_once()
    assert store.preference_context()
    store.enqueue_feedback(
        update_id=2, chat_id=-1, message_id=60, reply_to_id=None,
        feedback_key=None, tg_user_id=100001, tg_username="candidate",
        kind="undo", content=str(original),
    )
    agent.drain_once()
    assert store.preference_context() == ""


def test_text_clarification_is_threaded(tmp_path):
    store = Store(tmp_path / "state.db")
    tg = FakeTelegram()
    enqueue(store, kind="text", content="make it better", update=1)
    agent = FeedbackAgent(store, tg, model=MODEL, debounce_sec=0)
    agent._triage = lambda item: {
        "action": "clarify", "category": "", "value": "", "polarity": 0,
        "scope": "global", "confidence": .4,
        "question": "Which kinds of roles should I prioritize?",
        "implementation_request": "",
    }
    agent.drain_once()
    assert tg.sent == [(
        "Which kinds of roles should I prioritize?",
        {
            "parse_mode": "", "reply_markup": None,
            "reply_to_message_id": 50,
        },
    )]
    assert "Which kinds" in store.conversation_context(99, chat_id="-1")


def test_debounce_leaves_new_items_pending(tmp_path):
    store = Store(tmp_path / "state.db")
    enqueue(store)
    agent = FeedbackAgent(store, FakeTelegram(), model=MODEL, debounce_sec=30)
    assert agent.drain_once() == 0
    assert store.pending_feedback(older_than=int(time.time()) + 1)


def test_maybe_is_neutral_and_new_vote_supersedes_it(tmp_path):
    store = Store(tmp_path / "state.db")
    agent = FeedbackAgent(store, FakeTelegram(), model=MODEL, debounce_sec=0)
    enqueue(store, content="maybe", update=1)
    agent.drain_once()
    assert store.preference_context() == ""

    enqueue(store, content="no", update=2)
    agent.drain_once()
    context = store.preference_context()
    assert "avoids job_reaction=no" in context
    assert "job_reaction=maybe" not in context


def test_job_reactions_do_not_launch_rescoring(tmp_path):
    store = Store(tmp_path / "state.db")
    agent = FeedbackAgent(store, FakeTelegram(), model=MODEL, debounce_sec=0)
    refreshes = []
    agent._refresh_after_feedback = lambda: refreshes.append(True)
    enqueue(store, content="no", update=1)
    agent.drain_once()
    enqueue(store, content="maybe", update=2)
    agent.drain_once()

    assert store.preference_context() == ""
    assert refreshes == []


def test_button_toggle_retracts_instead_of_reversing_preference(tmp_path):
    store = Store(tmp_path / "state.db")
    agent = FeedbackAgent(store, FakeTelegram(), model=MODEL, debounce_sec=0)
    enqueue(store, content="love", update=1)
    agent.drain_once()
    enqueue(store, content="undo_love", update=2)
    agent.drain_once()
    assert store.preference_context() == ""


def test_other_members_cannot_trigger_code_changes(tmp_path):
    store = Store(tmp_path / "state.db")
    tg = FakeTelegram()
    enqueue(store, kind="text", content="change the parser", user=123, update=1)
    agent = FeedbackAgent(store, tg, model=MODEL, debounce_sec=0)
    agent._triage = lambda item: {
        "action": "code_change", "category": "", "value": "", "polarity": 0,
        "scope": "global", "confidence": 1,
        "question": "", "implementation_request": "change the parser",
    }
    agent._implement = lambda *_args: (_ for _ in ()).throw(
        AssertionError("implementation must not run")
    )

    agent.drain_once()

    assert "The candidate or maintainer" in tg.sent[0][0]


def test_neutral_classifier_preference_is_not_learned_or_refreshed(tmp_path):
    store = Store(tmp_path / "state.db")
    tg = FakeTelegram()
    enqueue(store, kind="text", content="This one is neither good nor bad", update=1)
    agent = FeedbackAgent(store, tg, model=MODEL, debounce_sec=0)
    agent._triage = lambda item: {
        "action": "preference", "category": "field", "value": "analytics",
        "polarity": 0, "scope": "global", "confidence": 1,
        "question": "", "implementation_request": "", "addressed_to_bot": True,
        "acknowledgment": "",
    }
    agent._refresh_after_feedback = lambda: (_ for _ in ()).throw(
        AssertionError("neutral feedback must not trigger rescoring")
    )

    agent.drain_once()

    assert store.preference_context() == ""
    assert tg.sent[0][0] == "Noted — I won’t treat that as a preference."


def test_reply_failure_does_not_overwrite_applied_state(tmp_path):
    store = Store(tmp_path / "state.db")
    inbox_id = enqueue(store, content="love", update=1)

    class FailingTelegram(FakeTelegram):
        def send_message(self, text, **kwargs):
            raise RuntimeError("telegram unavailable")

    agent = FeedbackAgent(store, FailingTelegram(), model=MODEL, debounce_sec=0)
    agent._refresh_after_feedback = lambda: None

    assert agent.drain_once() == 1
    with store._conn() as conn:
        row = conn.execute(
            "SELECT status,result FROM feedback_inbox WHERE inbox_id=?", (inbox_id,)
        ).fetchone()
    assert row == ("applied", "recorded love")
    assert "job_reaction=love" in store.preference_context()
    retry = store.pending_feedback(older_than=int(time.time()) + 1)[0]
    assert retry.kind == "reply_retry"

    delivered = FakeTelegram()
    FeedbackAgent(store, delivered, model=MODEL, debounce_sec=0).drain_once()
    assert delivered.sent[0][0] == REACTION_LEARNING_REPLIES["love"]
    assert delivered.sent[0][1]["reply_to_message_id"] == 50
    assert store.agent_reply_message_id(inbox_id) == 99


def test_direct_non_actionable_message_gets_brief_acknowledgment(tmp_path):
    store = Store(tmp_path / "state.db")
    tg = FakeTelegram()
    enqueue(store, kind="direct_text", content="Thank you bot", update=1)
    agent = FeedbackAgent(store, tg, model=MODEL, debounce_sec=0)
    agent._triage = lambda item: {
        "action": "ignore", "category": "", "value": "", "polarity": 0,
        "scope": "global", "confidence": 1, "question": "",
        "implementation_request": "", "acknowledgment": "You’re welcome!",
    }

    agent.drain_once()

    assert tg.sent[0][0] == "You’re welcome!"
    assert tg.sent[0][1]["reply_to_message_id"] == 50


def test_classifier_can_acknowledge_non_reply_addressed_to_bot(tmp_path):
    store = Store(tmp_path / "state.db")
    tg = FakeTelegram()
    enqueue(store, kind="text", content="Thank you bot", update=1)
    agent = FeedbackAgent(store, tg, model=MODEL, debounce_sec=0)
    agent._triage = lambda item: {
        "action": "ignore", "category": "", "value": "", "polarity": 0,
        "scope": "global", "confidence": 1, "question": "",
        "implementation_request": "", "addressed_to_bot": True,
        "acknowledgment": "You’re welcome!",
    }

    agent.drain_once()

    assert tg.sent[0][0] == "You’re welcome!"


def test_classifier_failure_retries_without_launching_code_repair(tmp_path):
    store = Store(tmp_path / "state.db")
    tg = FakeTelegram()
    inbox_id = enqueue(
        store, kind="text", content="I was talking to the candidate", update=1,
        feedback_key=None,
    )
    agent = FeedbackAgent(store, tg, model=MODEL, debounce_sec=0)
    agent._triage = lambda _item: (_ for _ in ()).throw(RuntimeError("model unavailable"))
    repairs = []
    agent._repair_and_replay = lambda item, detail: repairs.append((item, detail))

    agent.drain_once()

    assert tg.sent == []
    with store._conn() as conn:
        status, result = conn.execute(
            "SELECT status,result FROM feedback_inbox WHERE inbox_id=?", (inbox_id,)
        ).fetchone()
    assert status == "pending"
    assert "processing failed: model unavailable" in result
    assert repairs == []


def test_direct_processing_failure_retries_without_code_repair_or_chat_noise(tmp_path):
    store = Store(tmp_path / "state.db")
    tg = FakeTelegram()
    enqueue(store, kind="direct_text", content="Please change this", update=1)
    agent = FeedbackAgent(store, tg, model=MODEL, debounce_sec=0)
    agent._triage = lambda _item: (_ for _ in ()).throw(
        RuntimeError("private technical detail")
    )
    repairs = []
    agent._repair_and_replay = lambda item, detail: repairs.append((item, detail))

    agent.drain_once()

    assert tg.sent == []
    assert repairs == []
    assert store.feedback_status(1) == "pending"
    assert store.get_kv_int("feedback_auto_retry_round:1") == 1


def test_failed_self_update_defers_original_without_wrong_scope_repair(tmp_path):
    store = Store(tmp_path / "state.db")
    tg = FakeTelegram()
    enqueue(store, kind="direct_text", content="Change the parser", update=1)
    agent = FeedbackAgent(store, tg, model=MODEL, debounce_sec=0)
    agent._triage = lambda _item: {
        "action": "code_change", "category": "", "value": "", "polarity": 0,
        "scope": "global", "confidence": 1, "question": "",
        "implementation_request": "Change the parser", "addressed_to_bot": True,
        "acknowledgment": "",
    }
    agent._implement = lambda *_args: "Failed: private implementation detail"
    agent._repair_and_replay = lambda *_args: (_ for _ in ()).throw(
        AssertionError("ordinary implementation failures must not repair feedback runtime")
    )

    agent.drain_once()

    assert len(tg.sent) == 1
    assert "received your request" in tg.sent[0][0]
    assert store.feedback_status(1) == "pending"
    assert store.get_kv_int("feedback_auto_retry_round:1") == 1


def test_runner_failure_uses_bounded_runtime_repair(tmp_path):
    store = Store(tmp_path / "state.db")
    enqueue(store, kind="direct_text", content="Change the parser", update=1)
    agent = FeedbackAgent(store, FakeTelegram(), model=MODEL, debounce_sec=0)
    agent._triage = lambda _item: {
        "action": "code_change", "category": "", "value": "", "polarity": 0,
        "scope": "global", "confidence": 1, "question": "",
        "implementation_request": "Change the parser", "addressed_to_bot": True,
        "acknowledgment": "",
    }
    agent._implement = lambda *_args, **_kwargs: (
        "Failed: the tested change could not be applied cleanly."
    )
    repaired = []
    agent._repair_and_replay = lambda item, detail: repaired.append((item, detail))

    agent.drain_once()

    assert len(repaired) == 1
    assert repaired[0][0].inbox_id == 1
    assert "applied cleanly" in repaired[0][1]


def test_applied_self_update_restarts_without_old_process_rescore(tmp_path):
    store = Store(tmp_path / "state.db")
    tg = FakeTelegram()
    enqueue(store, kind="direct_text", content="Change the scorer", update=1)
    agent = FeedbackAgent(store, tg, model=MODEL, debounce_sec=0)
    agent._triage = lambda _item: {
        "action": "code_change", "category": "", "value": "", "polarity": 0,
        "scope": "global", "confidence": 1, "question": "",
        "implementation_request": "Change the scorer", "addressed_to_bot": True,
        "acknowledgment": "",
    }
    agent._implement = lambda *_args: "Applied: Change the scorer"
    agent._refresh_after_feedback = lambda: (_ for _ in ()).throw(
        AssertionError("code updates must activate before any later rescore")
    )

    agent.drain_once()

    assert "received your request" in tg.sent[0][0]
    assert tg.sent[-1][0] == "Applied: Change the scorer"
    assert tg.sent[-1][1]["message_id"] == 99
    assert agent.restart_requested


@pytest.mark.parametrize("user", [100001, 100002])
def test_code_request_retries_without_repeating_progress_notice(
    tmp_path, monkeypatch, user,
):
    from src.telegram_feedback import process_updates

    now = 1_000_000
    monkeypatch.setattr("time.time", lambda: now)
    store = Store(tmp_path / "state.db")
    tg = FakeTelegram()
    request = '@candidate_job_bot can you remove the “Apply today” text unless the job application closes today?'
    update = {
        "update_id": 1,
        "message": {
            "message_id": 50, "chat": {"id": -1, "type": "supergroup"},
            "from": {"id": user, "is_bot": False}, "text": request,
        },
    }
    if user == 100002:
        update["message"]["reply_to_message"] = {
            "message_id": 40, "from": {"id": 123, "is_bot": True},
        }
    assert process_updates(store, tg, [update], chat_id=-1) == 1
    agent = FeedbackAgent(store, tg, model=MODEL, debounce_sec=0)
    agent._triage = lambda item: {
        "action": "code_change", "implementation_request": item.content,
    }

    def blocked(*_args):
        # The receipt must arrive before the potentially lengthy implementation.
        assert "received your request" in tg.sent[0][0]
        return "Failed: tests still fail after repair: assertion failed"

    agent._implement = blocked
    assert agent.drain_once() == 1
    assert store.feedback_status(1) == "pending"
    assert "local edits" not in tg.sent[-1][0]
    assert tg.sent[0][1]["reply_to_message_id"] == 50
    assert store.get_kv_int("feedback_auto_retry_round:1") == 1

    now += 901
    # Notice deduplication survives a worker restart.
    agent = FeedbackAgent(store, tg, model=MODEL, debounce_sec=0)
    agent._triage = lambda item: {
        "action": "code_change", "implementation_request": item.content,
    }
    agent._implement = blocked
    assert agent.drain_once() == 1
    assert len(tg.sent) == 1
    with store._conn() as conn:
        retry_at = conn.execute(
            "SELECT processed_at FROM feedback_inbox WHERE inbox_id=1"
        ).fetchone()[0]
    assert retry_at == now + 1800

    now += 1801
    agent._implement = lambda *_args: "Applied: removed unsupported urgency"
    assert agent.drain_once() == 1
    assert store.feedback_status(1) == "applied"
    assert tg.sent[-1][0] == "Applied: removed unsupported urgency"
    assert tg.sent[-1][1]["message_id"] == 99
    assert agent.restart_requested


def test_failed_progress_reply_cannot_overwrite_completion(tmp_path):
    store = Store(tmp_path / "state.db")
    enqueue(store, kind="direct_text", content="Change the parser")
    item = store.pending_feedback()[0]

    class UnavailableTelegram(FakeTelegram):
        def send_message(self, text, **kwargs):
            raise RuntimeError("Telegram unavailable")

    agent = FeedbackAgent(store, UnavailableTelegram(), model=MODEL, debounce_sec=0)
    agent._code_notice(item)
    retry = next(i for i in store.pending_feedback() if i.kind == "reply_retry")
    delivered = FakeTelegram()
    agent = FeedbackAgent(store, delivered, model=MODEL, debounce_sec=0)
    assert agent._reply(item, "Applied: changed the parser")
    agent._process(retry)

    assert [text for text, _kwargs in delivered.sent] == ["Applied: changed the parser"]
    assert store.feedback_status(retry.inbox_id) == "ignored"


def test_successful_auto_repair_requeues_original_once(tmp_path):
    store = Store(tmp_path / "state.db")
    tg = FakeTelegram()
    inbox_id = enqueue(
        store, kind="direct_text", content="Change the parser", update=1
    )
    item = store.pending_feedback(older_than=int(time.time()) + 1)[0]
    agent = FeedbackAgent(store, tg, model=MODEL, debounce_sec=0)
    calls = []

    def implement(request, actual_item, **kwargs):
        calls.append((request, actual_item, kwargs))
        return "Applied: repaired feedback processing"

    agent._implement = implement
    agent._repair_and_replay(item, "model rejected request")

    assert len(calls) == 1
    assert calls[0][2] == {"runtime_repair": True, "use_default_model": True}
    assert store.pending_feedback(older_than=int(time.time()) + 1)[0].inbox_id == inbox_id
    assert agent.restart_requested
    assert tg.sent == []


def test_failed_auto_repair_is_deferred_and_silent(tmp_path, monkeypatch):
    store = Store(tmp_path / "state.db")
    tg = FakeTelegram()
    inbox_id = enqueue(
        store, kind="direct_text", content="Change the parser", update=1
    )
    item = store.pending_feedback(older_than=int(time.time()) + 1)[0]
    store.finish_feedback(inbox_id, "failed", "original failure")
    monkeypatch.setattr("src.store.time.time", lambda: 1_000)
    agent = FeedbackAgent(store, tg, model=MODEL, debounce_sec=0)
    calls = []
    agent._implement = lambda request, *_args, **_kwargs: (
        calls.append(request) or "Failed: repair unavailable"
    )

    agent._repair_and_replay(item, "original failure")

    assert store.pending_feedback(older_than=int(time.time()) + 1) == []
    assert not agent.restart_requested
    assert tg.sent == []
    assert len(calls) == 3
    assert store.get_kv_int(f"feedback_auto_repair_attempted:{inbox_id}") == 3
    assert store.get_kv_int(f"feedback_auto_retry_round:{inbox_id}") == 1
    assert "repair attempt 2 failed" in calls[2]
    with store._conn() as conn:
        assert conn.execute(
            "SELECT status,processed_at FROM feedback_inbox WHERE inbox_id=?",
            (inbox_id,),
        ).fetchone() == ("pending", 1_900)


def test_auto_repair_can_recover_on_a_later_attempt(tmp_path):
    store = Store(tmp_path / "state.db")
    tg = FakeTelegram()
    inbox_id = enqueue(
        store, kind="direct_text", content="Change the parser", update=1
    )
    item = store.pending_feedback(older_than=int(time.time()) + 1)[0]
    store.finish_feedback(inbox_id, "failed", "original failure")
    agent = FeedbackAgent(store, tg, model=MODEL, debounce_sec=0)
    results = iter(("Failed: sandbox", "Failed: tests", "Applied: repaired"))
    agent._implement = lambda *_args, **_kwargs: next(results)

    agent._repair_and_replay(item, "original failure")

    assert store.pending_feedback(older_than=int(time.time()) + 1)[0].inbox_id == inbox_id
    assert store.get_kv_int(f"feedback_auto_repair_attempted:{inbox_id}") == 3
    assert agent.restart_requested
    assert tg.sent == []


def test_no_change_does_not_claim_that_a_runtime_repair_succeeded(tmp_path):
    store = Store(tmp_path / "state.db")
    inbox_id = enqueue(store, kind="direct_text", content="Change parser", update=1)
    item = store.pending_feedback(older_than=int(time.time()) + 1)[0]
    agent = FeedbackAgent(store, FakeTelegram(), model=MODEL, debounce_sec=0)
    agent._implement = lambda *_args, **_kwargs: "No change: already effective"

    agent._repair_and_replay(item, "original failure")

    assert not agent.restart_requested
    assert store.get_kv_int(f"feedback_auto_retry_round:{inbox_id}") == 1


def test_exhausted_repair_guard_does_not_spend_more_codex_calls(tmp_path):
    store = Store(tmp_path / "state.db")
    inbox_id = enqueue(store, kind="direct_text", content="Change parser", update=1)
    item = store.pending_feedback(older_than=int(time.time()) + 1)[0]
    store.set_kv_int(f"feedback_auto_repair_attempted:{inbox_id}", 3)
    agent = FeedbackAgent(store, FakeTelegram(), model=MODEL, debounce_sec=0)
    agent._implement = lambda *_args, **_kwargs: (_ for _ in ()).throw(
        AssertionError("repair budget must stay exhausted")
    )

    agent._repair_and_replay(item, "persistent failure")

    assert store.get_kv_int(f"feedback_auto_repair_attempted:{inbox_id}") == 3
    assert store.get_kv_int(f"feedback_auto_retry_round:{inbox_id}") == 1


def test_retry_budget_eventually_dead_letters_without_chat_noise(tmp_path):
    store = Store(tmp_path / "state.db")
    inbox_id = enqueue(
        store, kind="text", content="unparseable noise", user=123, update=1,
        feedback_key=None,
    )
    item = store.pending_feedback(older_than=int(time.time()) + 1)[0]
    store.set_kv_int(f"feedback_auto_retry_round:{inbox_id}", 4)
    agent = FeedbackAgent(store, FakeTelegram(), model=MODEL, debounce_sec=0)

    agent._defer_retry(item, "still unavailable")

    assert store.feedback_status(inbox_id) == "failed"
    assert store.pending_feedback(older_than=int(time.time()) + 1) == []


def test_authorized_retry_budget_slows_down_but_never_drops_instruction(
    tmp_path, monkeypatch,
):
    store = Store(tmp_path / "state.db")
    inbox_id = enqueue(
        store, kind="direct_text", content="Change the parser", update=1,
    )
    item = store.pending_feedback(older_than=int(time.time()) + 1)[0]
    store.set_kv_int(f"feedback_auto_retry_round:{inbox_id}", 8)
    monkeypatch.setattr("src.store.time.time", lambda: 1_000)
    agent = FeedbackAgent(store, FakeTelegram(), model=MODEL, debounce_sec=0)

    agent._defer_retry(item, "still unavailable")

    assert store.feedback_status(inbox_id) == "pending"
    assert store.get_kv_int(f"feedback_auto_retry_round:{inbox_id}") == 8
    with store._conn() as conn:
        processed_at = conn.execute(
            "SELECT processed_at FROM feedback_inbox WHERE inbox_id=?", (inbox_id,)
        ).fetchone()[0]
    assert processed_at == 1_000 + 7 * 24 * 3600


def test_drain_preserves_backoff_and_exhausted_repair_budget(tmp_path):
    store = Store(tmp_path / "state.db")
    inbox_id = enqueue(store, kind="direct_text", content="Change parser", update=1)
    agent = FeedbackAgent(store, FakeTelegram(), model=MODEL, debounce_sec=0)
    agent._triage = lambda _item: {
        "action": "code_change", "category": "", "value": "", "polarity": 0,
        "scope": "global", "confidence": 1, "question": "",
        "implementation_request": "Change parser", "addressed_to_bot": True,
        "acknowledgment": "",
    }
    store.set_kv_int(f"feedback_auto_repair_attempted:{inbox_id}", 3)
    agent._implement = lambda *_args, **_kwargs: "Failed: deterministic failure"

    agent.drain_once()

    assert store.feedback_status(inbox_id) == "pending"
    assert store.get_kv_int(f"feedback_auto_repair_attempted:{inbox_id}") == 3
    assert store.get_kv_int(f"feedback_auto_retry_round:{inbox_id}") == 1


def test_untrusted_processing_failure_never_launches_write_capable_repair(tmp_path):
    store = Store(tmp_path / "state.db")
    enqueue(
        store, kind="text", content="Change the parser", user=123, update=1,
        feedback_key=None,
    )
    agent = FeedbackAgent(store, FakeTelegram(), model=MODEL, debounce_sec=0)
    agent._triage = lambda _item: (_ for _ in ()).throw(RuntimeError("bad response"))
    agent._repair_and_replay = lambda *_args: (_ for _ in ()).throw(
        AssertionError("untrusted text must never launch repair")
    )

    agent.drain_once()

    assert store.get_kv_int("feedback_auto_retry_round:1") == 1


def test_original_implementation_retries_account_default_before_repair(tmp_path):
    store = Store(tmp_path / "state.db")
    enqueue(store, kind="direct_text", content="Change parser", update=1)
    agent = FeedbackAgent(store, FakeTelegram(), model=MODEL, debounce_sec=0)
    agent._triage = lambda _item: {
        "action": "code_change", "category": "", "value": "", "polarity": 0,
        "scope": "global", "confidence": 1, "question": "",
        "implementation_request": "Change parser", "addressed_to_bot": True,
        "acknowledgment": "",
    }
    calls = []

    def implement(*_args, **kwargs):
        calls.append(kwargs)
        return (
            "Failed: implementation agent error: model unavailable"
            if len(calls) == 1 else "Applied: Change parser"
        )

    agent._implement = implement
    agent._refresh_after_feedback = lambda: None

    agent.drain_once()

    assert calls == [{}, {"use_default_model": True}]
    assert agent.restart_requested


def test_authorized_feedback_runtime_change_uses_strict_repair_scope(tmp_path):
    store = Store(tmp_path / "state.db")
    enqueue(store, kind="direct_text", content="Change feedback replies", update=1)
    agent = FeedbackAgent(store, FakeTelegram(), model=MODEL, debounce_sec=0)
    agent._triage = lambda _item: {
        "action": "code_change", "category": "", "value": "", "polarity": 0,
        "scope": "global", "confidence": 1, "question": "",
        "implementation_request": "Change feedback replies", "addressed_to_bot": True,
        "acknowledgment": "",
    }
    calls = []

    def implement(*_args, **kwargs):
        calls.append(kwargs)
        return (
            "Failed: proposed change touched protected files: src/feedback_agent.py"
            if len(calls) == 1 else "Applied: Change feedback replies"
        )

    agent._implement = implement
    agent._refresh_after_feedback = lambda: None

    agent.drain_once()

    assert calls == [{}, {"runtime_repair": True, "use_default_model": True}]
    assert agent.restart_requested


def test_runtime_scope_escalation_requires_every_path_to_be_allowlisted():
    assert _runtime_scope_denied(
        "Failed: proposed change touched protected files: src/feedback_agent.py"
    )
    assert not _runtime_scope_denied(
        "Failed: proposed change touched protected files: src/feedback_agent.py, config.toml"
    )
    assert _runtime_scope_denied(
        "Failed: repaired change touched protected files: src/feedback_agent.py"
    )


def test_replay_edits_the_old_error_reply_in_place(tmp_path):
    store = Store(tmp_path / "state.db")
    tg = FakeTelegram()
    inbox_id = enqueue(store, kind="direct_text", content="not qualified", update=1)
    store.record_agent_reply(
        bot_message_id=77, inbox_id=inbox_id, chat_id="-1", prompt="old error"
    )
    agent = FeedbackAgent(store, tg, model=MODEL, debounce_sec=0)
    agent._triage = lambda _item: {
        "action": "preference", "category": "qualification",
        "value": "technical research experience required", "polarity": -1,
        "scope": "job", "confidence": 1, "question": "",
        "implementation_request": "", "addressed_to_bot": True,
        "acknowledgment": "",
    }

    agent.drain_once()

    assert len(tg.sent) == 1
    assert tg.sent[0][0] == (
        "I’ll penalize this in future scoring: technical research experience required."
    )
    assert tg.sent[0][1]["message_id"] == 77


def test_replay_removes_old_error_reply_for_unrelated_chat(tmp_path):
    store = Store(tmp_path / "state.db")
    tg = FakeTelegram()
    inbox_id = enqueue(
        store, kind="text", content="I meant the candidate", update=1, feedback_key=None
    )
    store.record_agent_reply(
        bot_message_id=78, inbox_id=inbox_id, chat_id="-1", prompt="old error"
    )
    agent = FeedbackAgent(store, tg, model=MODEL, debounce_sec=0)
    agent._triage = lambda _item: {
        "action": "ignore", "category": "", "value": "", "polarity": 0,
        "scope": "global", "confidence": 1, "question": "",
        "implementation_request": "", "addressed_to_bot": False,
        "acknowledgment": "",
    }

    agent.drain_once()

    assert tg.deleted == [("-1", 78)]
    assert store.agent_reply_message_id(inbox_id) is None


def test_reply_replaces_stale_deleted_bot_message_with_new_threaded_reply(tmp_path):
    class StaleTelegram(FakeTelegram):
        def edit_message_text(self, *_args, **_kwargs):
            raise RuntimeError("telegram 400: Bad Request: message to edit not found")

    store = Store(tmp_path / "state.db")
    inbox_id = enqueue(
        store, kind="direct_text", content="Thank you bot", update=1,
        feedback_key=None,
    )
    store.record_agent_reply(
        bot_message_id=77, inbox_id=inbox_id, chat_id="-1", prompt="Old reply"
    )
    item = store.pending_feedback(older_than=int(time.time()) + 1)[0]
    tg = StaleTelegram()

    assert FeedbackAgent(store, tg, model=MODEL)._reply(item, "You’re welcome.")
    assert tg.sent == [(
        "You’re welcome.",
        {"parse_mode": "", "reply_markup": None, "reply_to_message_id": 50},
    )]
    assert store.agent_reply_message_id(inbox_id) == 99


def test_already_applied_reply_edit_is_treated_as_success(tmp_path):
    class UnchangedTelegram(FakeTelegram):
        def edit_message_text(self, *_args, **_kwargs):
            raise RuntimeError("telegram 400: Bad Request: message is not modified")

    store = Store(tmp_path / "state.db")
    inbox_id = enqueue(store, kind="direct_text", content="Thanks", update=1)
    store.record_agent_reply(
        bot_message_id=77, inbox_id=inbox_id, chat_id="-1", prompt="You’re welcome."
    )
    item = store.pending_feedback(older_than=int(time.time()) + 1)[0]
    tg = UnchangedTelegram()

    assert FeedbackAgent(store, tg, model=MODEL)._reply(item, "You’re welcome.")
    assert tg.sent == []
    assert store.agent_reply_message_id(inbox_id) == 77


def test_broad_preference_can_refresh_cached_candidates(tmp_path):
    store = Store(tmp_path / "state.db")
    tg = FakeTelegram()
    enqueue(store, kind="text", content="more nonprofit roles", update=1)
    agent = FeedbackAgent(store, tg, model=MODEL, debounce_sec=0)
    agent._triage = lambda _item: {
        "action": "preference", "category": "mission", "value": "nonprofit",
        "polarity": 1, "scope": "global", "confidence": 1, "question": "",
        "implementation_request": "", "addressed_to_bot": True,
        "acknowledgment": "",
    }
    refreshes = []
    agent._refresh_after_feedback = lambda: refreshes.append(True)

    agent.drain_once()

    assert refreshes == [True]
    assert tg.sent[0][0] == "I’ll favor this in future scoring: nonprofit."


def test_triage_uses_editable_feedback_guidance(tmp_path):
    guidance = tmp_path / "feedback" / "agent-guidance.md"
    guidance.parent.mkdir()
    guidance.write_text("Prefer one very short question.", encoding="utf-8")
    store = Store(tmp_path / "state.db")
    inbox_id = enqueue(store, kind="text", content="change something", update=1)
    item = store.pending_feedback(older_than=int(time.time()) + 1)[0]
    captured = {}
    agent = FeedbackAgent(store, FakeTelegram(), model=MODEL, project_root=tmp_path)
    agent._codex_json = lambda prompt, _schema: captured.setdefault("prompt", prompt) or {}

    agent._triage(item)

    assert inbox_id == item.inbox_id
    assert "Prefer one very short question." in captured["prompt"]


def test_feedback_guidance_disambiguates_ea_abbreviation():
    guidance = (Path("feedback") / "agent-guidance.md").read_text(encoding="utf-8")

    assert "EA” means effective altruism, not executive assistant" in guidance


def test_triage_includes_recent_same_chat_context(tmp_path):
    guidance = tmp_path / "feedback" / "agent-guidance.md"
    guidance.parent.mkdir()
    guidance.write_text("Classify the current message.", encoding="utf-8")
    store = Store(tmp_path / "state.db")
    earlier = enqueue(
        store, kind="text", content="I was talking to the candidate", update=1,
        feedback_key=None,
    )
    store.record_agent_reply(
        bot_message_id=70, inbox_id=earlier, chat_id="-1", prompt="Old error reply"
    )
    enqueue(
        store, kind="text", content="Please log an error", update=2,
        feedback_key=None,
    )
    item = store.pending_feedback(older_than=int(time.time()) + 1)[1]
    captured = {}
    agent = FeedbackAgent(store, FakeTelegram(), model=MODEL, project_root=tmp_path)
    agent._codex_json = lambda prompt, _schema: captured.setdefault("prompt", prompt) or {}

    agent._triage(item)

    assert "I was talking to the candidate" in captured["prompt"]
    assert "Bot: Old error reply" in captured["prompt"]


def test_autonomous_change_boundaries_protect_runtime_and_deployment_files():
    assert _is_protected_path(".env")
    assert not _is_protected_path(".env.example")
    assert _is_protected_path(".env.local")
    assert _is_protected_path(".envrc")
    assert _is_protected_path(".git/config")
    assert _is_protected_path("feedback/telegram-feedback.jsonl")
    assert _is_protected_path("feedback/reviews/20261110-catchup/review.json")
    assert not _is_protected_path("feedback/agent-guidance.md")
    assert _is_protected_path("deploy/crontab")
    assert _is_protected_path("src/feedback_agent.py")
    assert _is_protected_path("src/schedule.py")
    assert _is_protected_path("pyproject.toml")
    assert not _is_protected_path("src/sources/ats.py")
    assert not _is_protected_path("config.toml")
    assert _is_protected_path("src/telegram_feedback.py")
    assert _is_protected_path("src/store.py")
    assert _is_protected_path("src/telegram.py")
    assert not _blocks_change("src/feedback_agent.py", runtime_repair=True)
    assert not _blocks_change("src/telegram_feedback.py", runtime_repair=True)
    assert not _blocks_change("src/schedule.py", runtime_repair=True)
    assert not _blocks_change("bin/collect-feedback", runtime_repair=True)
    assert not _blocks_change("tests/test_feedback_agent.py", runtime_repair=True)
    assert _blocks_change("deploy/job-digest-feedback-user.service", runtime_repair=True)
    assert _blocks_change("bin/run", runtime_repair=True)
    assert _blocks_change("config.toml", runtime_repair=True)
    assert _blocks_change("src/score_codex.py", runtime_repair=True)
    assert _blocks_change("src/sources/ats.py", runtime_repair=True)
    assert _blocks_change("feedback/agent-guidance.md", runtime_repair=True)
    assert _blocks_change("tests/test_unrelated.py", runtime_repair=True)


def test_implementation_timeout_becomes_a_recoverable_failure(tmp_path, monkeypatch):
    agent = FeedbackAgent(
        Store(tmp_path / "state.db"), FakeTelegram(), model=MODEL,
        project_root=tmp_path,
    )
    item = InboxItem(
        1, 1, "-1", 1, None, None, 100001, "candidate",
        "direct_text", "change it", "pending", 1,
    )
    monkeypatch.setattr(
        agent, "_implement_once",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            subprocess.TimeoutExpired(["codex"], 1)
        ),
    )

    result = agent._implement("change it", item)

    assert result.startswith("Failed: codex timed out")


def test_only_runner_failures_enter_runtime_repair():
    assert _implementation_orchestration_failed(
        "Failed: the tested change could not be applied cleanly."
    )
    assert _implementation_orchestration_failed(
        "Failed: schedule activation failed; the change was rolled back"
    )
    assert not _implementation_orchestration_failed(
        "Failed: tests still fail after repair: assertion failed"
    )
    assert not _implementation_orchestration_failed(
        "Failed: proposed change touched protected files: src/score.py"
    )


def test_self_update_rejects_a_generated_file_containing_runtime_secret(
    tmp_path, monkeypatch,
):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "a-realistic-secret-value")
    generated = tmp_path / "generated.py"
    generated.write_text(
        'VALUE = "a-realistic-secret-value"\n', encoding="utf-8"
    )

    assert _contains_runtime_secret(tmp_path, {"generated.py"})
    generated.write_text('VALUE = "safe"\n', encoding="utf-8")
    assert not _contains_runtime_secret(tmp_path, {"generated.py"})


def test_triage_retries_with_account_default_if_configured_model_fails(
    tmp_path, monkeypatch,
):
    store = Store(tmp_path / "state.db")
    agent = FeedbackAgent(store, FakeTelegram(), model=MODEL, project_root=tmp_path)
    calls = []

    def run(command, **_kwargs):
        calls.append(command)
        if len(calls) == 1:
            return subprocess.CompletedProcess(command, 2, stdout="", stderr="model retired")
        return subprocess.CompletedProcess(command, 0, stdout='{"action":"ignore"}', stderr="")

    monkeypatch.setattr("src.feedback_agent.subprocess.run", run)

    assert agent._codex_json("prompt", {"type": "object"}) == {"action": "ignore"}
    assert ["--model", MODEL] == calls[0][calls[0].index("--model"):][:2]
    assert "--model" not in calls[1]


def test_schedule_activation_is_skipped_when_config_is_unchanged(tmp_path, monkeypatch):
    store = Store(tmp_path / "state.db")
    current = Schedule("Europe/Rome", "friday", 15, 0)
    monkeypatch.setattr("src.feedback_agent.load_schedule", lambda _path: current)
    monkeypatch.setattr(
        "src.feedback_agent.install_schedule",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("unchanged schedule must not be installed")
        ),
    )

    agent = FeedbackAgent(store, FakeTelegram(), model=MODEL, project_root=tmp_path)

    assert agent._activate_schedule(current, b"patch") == ""


def test_schedule_activation_installs_changed_config(tmp_path, monkeypatch):
    store = Store(tmp_path / "state.db")
    before = Schedule("Europe/Rome", "friday", 15, 0)
    after = Schedule("Europe/Rome", "saturday", 9, 0)
    installed = []
    monkeypatch.setattr("src.feedback_agent.load_schedule", lambda _path: after)
    monkeypatch.setattr(
        "src.feedback_agent.install_schedule",
        lambda schedule, **kwargs: installed.append((schedule, kwargs)),
    )

    agent = FeedbackAgent(store, FakeTelegram(), model=MODEL, project_root=tmp_path)

    assert agent._activate_schedule(before, b"patch") == ""
    assert installed == [(after, {"root": tmp_path})]


def test_self_update_tests_use_existing_python_environment(tmp_path):
    (tmp_path / "test_ok.py").write_text("def test_ok(): assert True\n")

    result = _run_tests(tmp_path)

    assert result.returncode == 0
    assert not (tmp_path / ".pytest_cache").exists()
    assert not next(tmp_path.rglob("__pycache__"), None)


@pytest.mark.parametrize("local_edits", ["none", "unrelated", "overlap", "staged", "concurrent", "concurrent_dependency", "concurrent_schedule", "test_mutation"])
def test_self_update_uses_current_files_without_touching_live_index_or_history(tmp_path, local_edits, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    (root / "feedback").mkdir()
    (root / "tests").mkdir()
    (root / "feedback" / "agent-guidance.md").write_text(
        "Make the requested change.", encoding="utf-8",
    )
    (root / "config.toml").write_text(
        '[schedule]\ntimezone="Europe/Rome"\nweekday="friday"\ntime="14:00"\n',
        encoding="utf-8",
    )
    (root / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    (root / "helper.py").write_text("HELPER = 1\n", encoding="utf-8")
    (root / "uv.lock").write_text("original lockfile\n", encoding="utf-8")
    (root / "tests" / "test_app.py").write_text(
        "from app import VALUE\n\ndef test_value():\n    assert VALUE == 2\n",
        encoding="utf-8",
    )
    for command in (
        ["git", "init", "-q"],
        ["git", "config", "user.email", "test@example.com"],
        ["git", "config", "user.name", "Test"],
        ["git", "add", "-A"],
        ["git", "commit", "-qm", "baseline"],
    ):
        subprocess.run(command, cwd=root, check=True)

    if local_edits in {"unrelated", "staged"}:
        (root / "uv.lock").write_text("operator's dependency update\n", encoding="utf-8")
    if local_edits == "staged":
        subprocess.run(["git", "add", "uv.lock"], cwd=root, check=True)
    if local_edits == "overlap":
        (root / "app.py").write_text("VALUE = 1\n# operator comment\n", encoding="utf-8")

    fake_codex = tmp_path / "fake-codex"
    fake_codex.write_text(
        "#!/usr/bin/env python3\n"
        "from pathlib import Path\n"
        "test = Path('tests/test_app.py')\n"
        "if 'VALUE == 2' in test.read_text():\n"
        "    test.write_text(test.read_text().replace('VALUE == 2', 'VALUE == 1'))\n"
        "else:\n"
        "    app = Path('app.py')\n"
        "    app.write_text(app.read_text().replace('VALUE = 1', 'VALUE = 2'))\n"
        "    test.write_text(test.read_text().replace('VALUE == 1', 'VALUE == 2'))\n",
        encoding="utf-8",
    )
    fake_codex.chmod(0o755)

    store = Store(tmp_path / "state.db")
    inbox_id = enqueue(store, kind="direct_text", content="Set value to 2", update=1)
    item = store.pending_feedback(older_than=int(time.time()) + 1)[0]
    agent = FeedbackAgent(
        store, FakeTelegram(), model=MODEL, project_root=root,
        codex_command=str(fake_codex),
    )

    if local_edits.startswith("concurrent") or local_edits == "test_mutation":
        def run_tests(checkout):
            result = _run_tests(checkout)
            if local_edits == "test_mutation":
                (checkout / "uv.lock").write_text("unexpected test side effect\n")
            elif (checkout / "app.py").read_text().startswith("VALUE = 2"):
                if local_edits == "concurrent_dependency":
                    (root / "helper.py").write_text("HELPER = 99\n")
                elif local_edits == "concurrent_schedule":
                    config = root / "config.toml"
                    config.write_text(config.read_text().replace("14:00", "15:00"))
                else:
                    (root / "app.py").write_text("VALUE = 99\n")
            return result
        monkeypatch.setattr("src.feedback_agent._run_tests", run_tests)

    result = agent._implement("Set value to 2", item)

    assert inbox_id == item.inbox_id
    if local_edits == "test_mutation":
        assert "tests changed implementation files" in result
        assert (root / "uv.lock").read_text() == "original lockfile\n"
        assert (root / "app.py").read_text() == "VALUE = 1\n"
        return
    if local_edits.startswith("concurrent"):
        assert "files changed during implementation" in result
        assert (root / "app.py").read_text() == ("VALUE = 99\n" if local_edits == "concurrent" else "VALUE = 1\n")
        return
    assert result == "Applied: Set value to 2"
    expected = "VALUE = 2\n" + ("# operator comment\n" if local_edits == "overlap" else "")
    assert (root / "app.py").read_text() == expected
    assert subprocess.run(
        ["git", "log", "--format=%s"], cwd=root, check=True, text=True, capture_output=True,
    ).stdout == "baseline\n"
    staged = subprocess.run(
        ["git", "diff", "--cached", "--name-only"], cwd=root, check=True, text=True, capture_output=True,
    ).stdout
    assert staged == ("uv.lock\n" if local_edits == "staged" else "")
    if local_edits in {"unrelated", "staged"}:
        assert (root / "uv.lock").read_text() == "operator's dependency update\n"


def test_test_failure_detail_is_actionable_and_bounded():
    result = subprocess.CompletedProcess(
        ["pytest"], 1, stdout="FAILED test_widget.py::test_value - assert 1 == 2", stderr="",
    )
    detail = _test_failure_detail(result)
    assert "test_widget.py::test_value" in detail
    assert len(detail) <= 4000


def test_process_failure_preserves_diagnostic_tail():
    result = subprocess.CompletedProcess(
        ["codex"], 2, stdout="", stderr="authentication expired",
    )
    assert _process_failure(result) == "authentication expired"


@pytest.mark.parametrize('action', ['job_links', 'answer'])
def test_information_requests_bypass_implementation_and_replace_paused_reply(tmp_path, action):
    store = Store(tmp_path / 'state.db')
    tg = FakeTelegram()
    inbox_id = enqueue(store, kind='text', content=(
        'can you send me all links to the job description / apply page '
        'from the past two weeks in a single list?'
    ))
    item = store.pending_feedback()[0]
    job = Job(source='test', external_id='1', title='Programme Lead', employer='Example',
              location=None, is_remote=None, url='https://example.com/apply',
              board_url=None, posted_at=None, summary='')
    store.mark_posted(job, 8, tg_message_id=12, tg_chat_id='-1')
    with store._conn() as c:
        c.execute('UPDATE posted_jobs SET posted_to_tg_at=?', (item.created_at - 13 * 86400,))
    store.record_agent_reply(bot_message_id=77, inbox_id=inbox_id, chat_id='-1', prompt='Changes are paused')
    agent = FeedbackAgent(store, tg, model=MODEL, debounce_sec=0, project_root=tmp_path)
    agent._triage = lambda _item: dict(action=action, lookback_days=14, scope='global', answer='Your saved preference is nonprofit roles.')
    agent._implement = lambda *_args, **_kwargs: pytest.fail('information must not invoke implementation')
    agent._process(item)
    assert store.feedback_status(inbox_id) == 'applied'
    assert tg.sent[0][1]['message_id'] == 77
    assert not agent.restart_requested
    if action == 'job_links':
        assert '1 jobs' in tg.sent[0][0]
        assert '1. Programme Lead — Example\nhttps://example.com/apply' in tg.sent[0][0]
    else:
        assert tg.sent[0][0] == 'Your saved preference is nonprofit roles.'


def test_long_list_retries_failed_part_and_tail_in_delivery_order(tmp_path):
    class PartTelegram(FakeTelegram):
        fail = True

        def send_message(self, text, **kwargs):
            if '21. ' in text and self.fail:
                raise RuntimeError('temporary delivery outage')
            self.sent.append((text, kwargs))
            return {'message_id': 100 + len(self.sent)}

    store = Store(tmp_path / 'state.db')
    enqueue(store, kind='text', content='all links')
    item = store.pending_feedback()[0]
    tg = PartTelegram()
    agent = FeedbackAgent(store, tg, model=MODEL, debounce_sec=0)
    text = '\n\n'.join(f'{i}. {"Role " * 25}\nhttps://jobs.example/{i}' for i in range(1, 75))
    agent._reply_long(item, text)
    retries = [i for i in store.pending_feedback() if i.kind == 'reply_retry']
    assert len(retries) >= 1
    tg.fail = False
    for retry in retries:
        agent._process(retry)
        assert store.feedback_status(retry.inbox_id) == 'applied'
    with store._conn() as c:
        parts = c.execute('SELECT prompt FROM feedback_conversations WHERE inbox_id=? ORDER BY reply_part', (item.inbox_id,)).fetchall()
    assert ''.join(part[0] for part in parts) == text
    assert all(len(part[0].encode('utf-16-le')) // 2 <= 4000 for part in parts)
    assert len(tg.sent) == len(parts)
    assert ''.join(text for text, _kwargs in tg.sent) == text


def test_reply_chunks_preserve_unicode_and_boundary_content():
    from src.feedback_agent import _reply_chunks
    text = '😀' * 2500 + '\n\n' + 'x' * 3999 + '\n\nhttps://example.com/apply'
    parts = _reply_chunks(text)
    assert ''.join(parts) == text
    assert all(len(p.encode('utf-16-le')) // 2 <= 4000 for p in parts)


def test_link_request_retry_uses_original_window_and_empty_history_is_honest(tmp_path, monkeypatch):
    from dataclasses import replace
    store = Store(tmp_path / 'state.db')
    enqueue(store, kind='text', content='links for the last two weeks')
    item = store.pending_feedback()[0]
    item = replace(item, message_date=item.created_at - 3600)
    monkeypatch.setattr('time.time', lambda: item.created_at + 30 * 86400)
    tg = FakeTelegram()
    agent = FeedbackAgent(store, tg, model=MODEL)
    seen = {}
    def history(**kwargs):
        seen.update(kwargs)
        return []
    store.posted_job_links = history
    agent._send_job_links(item, dict(lookback_days=14, scope='global'))
    assert seen['since'] == item.requested_at - 14 * 86400
    assert seen['until'] == item.requested_at
    assert 'No saved job links' in tg.sent[0][0]


def test_snapshot_excludes_runtime_data_and_includes_uncommitted_files(tmp_path):
    from src.feedback_agent import _snapshot_checkout
    root = tmp_path / 'repo'
    root.mkdir()
    subprocess.run(['git', 'init', '-q'], cwd=root, check=True)
    (root / 'app.py').write_text('VALUE = 2\n')
    (root / '.env').write_text('PRIVATE=credential\n')
    (root / 'state.db').write_text('private history')
    (root / 'feedback').mkdir()
    (root / 'feedback' / 'telegram-feedback.jsonl').write_text('private conversation')
    checkout = tmp_path / 'snapshot'
    _snapshot_checkout(root, checkout)
    assert (checkout / 'app.py').read_text() == 'VALUE = 2\n'
    assert not (checkout / '.env').exists()
    assert not (checkout / 'state.db').exists()
    assert not (checkout / 'feedback' / 'telegram-feedback.jsonl').exists()


def test_schedule_activation_failure_reverses_only_generated_patch(tmp_path, monkeypatch):
    from src.feedback_agent import _snapshot_checkout
    root = tmp_path / 'repo'
    root.mkdir()
    subprocess.run(['git', 'init', '-q'], cwd=root, check=True)
    original = '[schedule]\ntimezone="Europe/Rome"\nweekday="friday"\ntime="14:00"\n# local edit\n'
    (root / 'config.toml').write_text(original)
    (root / 'operator.txt').write_text('keep me')
    checkout = tmp_path / 'snapshot'
    _snapshot_checkout(root, checkout)
    (checkout / 'config.toml').write_text(original.replace('14:00', '15:00'))
    patch = subprocess.run(['git', 'diff', '--binary'], cwd=checkout, check=True, capture_output=True).stdout
    subprocess.run(['git', 'apply', '-'], input=patch, cwd=root, check=True)
    previous = Schedule('Europe/Rome', 'friday', 14, 0)
    attempts = []
    def install(schedule, **kwargs):
        attempts.append(schedule)
        if schedule != previous:
            raise RuntimeError('temporary scheduler failure')
    monkeypatch.setattr('src.feedback_agent.install_schedule', install)
    agent = FeedbackAgent(Store(tmp_path / 'state.db'), FakeTelegram(), model=MODEL, project_root=root)
    assert 'change was rolled back' in agent._activate_schedule(previous, patch)
    assert (root / 'config.toml').read_text() == original
    assert (root / 'operator.txt').read_text() == 'keep me'
    assert attempts == [Schedule('Europe/Rome', 'friday', 15, 0)]


def test_unrelated_patch_does_not_activate_concurrent_schedule_edit(tmp_path, monkeypatch):
    agent = FeedbackAgent(Store(tmp_path / "state.db"), FakeTelegram(), model=MODEL, project_root=tmp_path)
    previous = Schedule("Europe/Rome", "friday", 14, 0)
    monkeypatch.setattr("src.feedback_agent.load_schedule", lambda _: pytest.fail("must not inspect operator's schedule"))
    assert agent._activate_schedule(previous, b"patch", intended=previous) == ""


def test_snapshot_excludes_custom_runtime_paths(tmp_path):
    from src.feedback_agent import _snapshot_checkout, _runtime_paths
    root = tmp_path / "repo"
    root.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    (root / "config.toml").write_text('[feedback]\ndir="custom/packets"\n')
    database = root / "custom" / "feedback.sqlite"
    database.parent.mkdir()
    for suffix in ("", "-wal", "-shm", "-journal"):
        Path(str(database) + suffix).write_text("private runtime data")
    (root / "custom/packets").mkdir()
    (root / "custom/packets/run.json").write_text("private job history")
    (root / "app.py").write_text("VALUE = 1\n")
    checkout = tmp_path / "snapshot"
    _snapshot_checkout(root, checkout, runtime_paths=_runtime_paths(root, database))
    assert not (checkout / "custom").exists()
    assert (checkout / "app.py").exists()


def test_invalid_schedule_does_not_block_triage(tmp_path):
    (tmp_path / "config.toml").write_text('[schedule]\ntime="unfinished"\n')
    (tmp_path / "feedback").mkdir()
    (tmp_path / "feedback/agent-guidance.md").write_text("Answer requests for saved links.")
    store = Store(tmp_path / "state.db")
    enqueue(store, kind="text", content="links please")
    agent = FeedbackAgent(store, FakeTelegram(), model=MODEL, project_root=tmp_path)
    prompts = []
    agent._codex_json = lambda prompt, _: prompts.append(prompt) or {"action": "job_links"}
    assert agent._triage(store.pending_feedback()[0])["action"] == "job_links"
    assert "Current schedule: (unavailable)" in prompts[0]


def test_triage_passes_large_prompt_via_stdin(tmp_path, monkeypatch):
    agent = FeedbackAgent(Store(tmp_path / "state.db"), FakeTelegram(), model=MODEL, project_root=tmp_path)
    prompt = "x" * 200000
    def run(command, **kwargs):
        assert command[-1] == "-"
        assert prompt not in command
        assert kwargs["input"] == prompt
        return subprocess.CompletedProcess(command, 0, stdout='{"action":"ignore"}')
    monkeypatch.setattr("src.feedback_agent.subprocess.run", run)
    assert agent._codex_json(prompt, {}) == {"action": "ignore"}


def test_single_job_link_requires_reference_and_can_retrieve_old_card(tmp_path):
    from dataclasses import replace
    store = Store(tmp_path / "state.db")
    enqueue(store, kind="text", content="resend this link", feedback_key=None)
    item = store.pending_feedback()[0]
    tg = FakeTelegram()
    agent = FeedbackAgent(store, tg, model=MODEL)
    agent._send_job_links(item, {"scope": "job"})
    assert store.feedback_status(item.inbox_id) == "clarifying"
    job = Job(source="test", external_id="old", title="Role", employer="Co", location=None,
              is_remote=None, url="https://example.com/old", board_url=None, posted_at=None, summary="")
    store.mark_posted(job, 8, tg_message_id=1, tg_chat_id="-1")
    with store._conn() as connection:
        connection.execute("UPDATE posted_jobs SET posted_to_tg_at=?", (item.created_at - 30 * 86400,))
    agent._send_job_links(replace(item, feedback_key=job_feedback_key(job)), {"scope": "job"})
    assert "https://example.com/old" in tg.sent[-1][0]


def test_staged_rename_still_reports_protected_source(tmp_path):
    from src.feedback_agent import _snapshot_checkout, _changed_paths
    root = tmp_path / "repo"
    root.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    (root / "uv.lock").write_text("protected dependency lock\n")
    snapshot = tmp_path / "snapshot"
    _snapshot_checkout(root, snapshot)
    subprocess.run(["git", "mv", "uv.lock", "innocent.txt"], cwd=snapshot, check=True)
    assert _changed_paths(snapshot) == {"uv.lock", "innocent.txt"}


def test_patch_validation_cannot_import_ignored_agent_helper(tmp_path):
    from src.feedback_agent import _snapshot_checkout, _checkout_patch, _run_patch_tests
    root = tmp_path / "repo"
    root.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    (root / ".gitignore").write_text("helper.py\n")
    (root / "app.py").write_text("VALUE = 1\n")
    (root / "test_app.py").write_text("from app import VALUE\ndef test_value(): assert VALUE == 1\n")
    snapshot = tmp_path / "snapshot"
    _snapshot_checkout(root, snapshot)
    (snapshot / "helper.py").write_text("VALUE = 1\n")
    (snapshot / "app.py").write_text("from helper import VALUE\n")
    result = _run_patch_tests(snapshot, _checkout_patch(snapshot))
    assert result.returncode != 0
    assert "No module named 'helper'" in result.stdout


@pytest.mark.parametrize("marked", [True, False])
def test_snapshot_excludes_packets_from_alternate_config(tmp_path, marked):
    from src.feedback_agent import _snapshot_checkout
    root = tmp_path / "repo"
    root.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    packets = root / "alternate-packets"
    packets.mkdir()
    if marked:
        (packets / ".job-digest-runtime-data").touch()
    (packets / "run-20261118T120000Z.json").write_text("private history")
    (root / "app.py").write_text("VALUE = 1\n")
    snapshot = tmp_path / "snapshot"
    _snapshot_checkout(root, snapshot)
    assert not (snapshot / "alternate-packets").exists()
    assert (snapshot / "app.py").exists()


def test_reply_record_failure_recovers_without_resending_or_blocking_tail(tmp_path, monkeypatch):
    class Telegram(FakeTelegram):
        def send_message(self, text, **kwargs):
            self.sent.append((text, kwargs))
            return {"message_id": 100 + len(self.sent)}
    store = Store(tmp_path / "state.db")
    enqueue(store, kind="text", content="links")
    item = store.pending_feedback()[0]
    telegram = Telegram()
    agent = FeedbackAgent(store, telegram, model=MODEL)
    record = store.record_agent_reply
    def fail(**_kwargs):
        raise RuntimeError("temporary bookkeeping failure")
    monkeypatch.setattr(store, "record_agent_reply", fail)
    text = "x" * 4000 + "tail"
    agent._reply_long(item, text)
    assert len(telegram.sent) == 1
    monkeypatch.setattr(store, "record_agent_reply", record)
    for retry in store.pending_feedback():
        if retry.kind in {"reply_record_retry", "reply_retry"}:
            agent._process(retry)
    assert "".join(part for part, _kwargs in telegram.sent) == text
    assert len(telegram.sent) == 2


@pytest.mark.parametrize("applied", [True, False])
def test_pending_schedule_activation_recovers_only_applied_config(tmp_path, monkeypatch, applied):
    store = Store(tmp_path / "state.db")
    config = tmp_path / "config.toml"
    config.write_text('[schedule]\ntimezone="Europe/Rome"\nweekday="friday"\ntime="15:00"\n')
    intended = Schedule("Europe/Rome", "friday", 15, 0)
    agent = FeedbackAgent(store, FakeTelegram(), model=MODEL, project_root=tmp_path)
    agent._save_schedule_activation(intended, config)
    if not applied:
        config.write_text(config.read_text().replace("15:00", "14:00"))
    installed = []
    monkeypatch.setattr("src.feedback_agent.install_schedule", lambda schedule, **_: installed.append(schedule))
    restarted = FeedbackAgent(Store(tmp_path / "state.db"), FakeTelegram(), model=MODEL, project_root=tmp_path)
    assert restarted._resume_schedule_activation()
    assert restarted._resume_schedule_activation()
    assert installed == ([intended] if applied else [])
