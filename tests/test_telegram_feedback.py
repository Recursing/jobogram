from __future__ import annotations

import threading

from src.models import Job
from src.store import Store, job_feedback_key
from src.telegram_feedback import OFFSET_KEY, _worker_loop, process_updates


class FakeTelegram:
    answered: list[tuple[str, str | None]]

    def __init__(self):
        self.answered = []
        self.edited = []

    def answer_callback_query(self, callback_query_id: str, *, text: str | None = None):
        self.answered.append((callback_query_id, text))
        return {}

    def edit_message_reply_markup(self, chat_id, message_id, *, reply_markup):
        self.edited.append((chat_id, message_id, reply_markup))
        return {}


def test_worker_exits_immediately_after_a_repair_requests_restart():
    class Agent:
        restart_requested = False

        def drain_once(self):
            self.restart_requested = True
            return 1

    _worker_loop(Agent(), threading.Event())


def make_job() -> Job:
    return Job(
        source="jobspy-linkedin",
        external_id="li-1",
        title="Head of Sustainability",
        employer="Climate Co",
        location="Amsterdam, Netherlands",
        is_remote=False,
        url="https://example.com/li-1",
        board_url=None,
        posted_at=None,
        summary="Lead sustainability.",
    )


def test_process_callback_feedback_records_reaction(tmp_path):
    store = Store(tmp_path / "state.db")
    job = make_job()
    key = job_feedback_key(job)
    store.mark_posted(job, score=8, tg_message_id=100, feedback_key=key)
    tg = FakeTelegram()

    processed = process_updates(store, tg, [{
        "update_id": 10,
        "callback_query": {
            "id": "cb1",
            "from": {"id": 100001, "username": "candidate"},
            "message": {
                "message_id": 100,
                "chat": {"id": -1},
                "reply_markup": {"inline_keyboard": [[
                    {"text": "❤️ Love", "callback_data": f"fb:{key}:love"},
                    {"text": "🤔 Maybe", "callback_data": f"fb:{key}:maybe"},
                    {"text": "👎 No", "callback_data": f"fb:{key}:no"},
                ]]},
            },
            "data": f"fb:{key}:love",
        },
    }], chat_id=-1)

    assert processed == 1
    assert store.get_kv_int(OFFSET_KEY) == 11
    assert tg.answered == [("cb1", "Saved: ❤️ Love")]
    assert tg.edited[0][2]["inline_keyboard"][0][0]["text"] == "❤️ Love ✓"
    pending = store.pending_feedback()
    assert pending[0].feedback_key == key
    assert pending[0].content == "love"


def test_redelivered_callback_is_idempotent(tmp_path):
    store = Store(tmp_path / "state.db")
    job = make_job()
    key = job_feedback_key(job)
    store.mark_posted(job, score=8, tg_message_id=100, feedback_key=key)
    tg = FakeTelegram()
    update = {
        "update_id": 11,
        "callback_query": {
            "id": "cb-repeat",
            "from": {"id": 100001, "username": "candidate"},
            "message": {
                "message_id": 100, "chat": {"id": -1},
                "reply_markup": {"inline_keyboard": [[{
                    "text": "❤️ Love", "callback_data": f"fb:{key}:love",
                }]]},
            },
            "data": f"fb:{key}:love",
        },
    }

    process_updates(store, tg, [update], chat_id=-1)
    process_updates(store, tg, [update], chat_id=-1)

    assert len(store.pending_feedback()) == 1
    assert tg.answered[-1] == ("cb-repeat", "Already processed.")


def test_process_reply_feedback_records_note(tmp_path):
    store = Store(tmp_path / "state.db")
    job = make_job()
    store.mark_posted(job, score=8, tg_message_id=200)

    processed = process_updates(store, FakeTelegram(), [{
        "update_id": 20,
        "message": {
            "message_id": 201,
            "chat": {"id": -1},
            "from": {"id": 42, "first_name": "The candidate"},
            "reply_to_message": {"message_id": 200},
            "text": "Great mission, but too senior.",
            "date": 100,
        },
    }], chat_id=-1)

    assert processed == 1
    assert store.get_kv_int(OFFSET_KEY) == 21
    pending = store.pending_feedback()
    assert pending[0].message_id == 201
    assert pending[0].tg_user_id == 42
    assert pending[0].feedback_key == job_feedback_key(job)
    assert pending[0].content == "Great mission, but too senior."
    assert pending[0].message_date == 100
    assert pending[0].requested_at == 100
    assert pending[0].created_at > 100


def test_reply_to_optional_question_keeps_original_job_and_chat(tmp_path):
    store = Store(tmp_path / "state.db")
    job = make_job()
    key = job_feedback_key(job)
    store.mark_posted(job, score=8, tg_message_id=200, tg_chat_id=-1)
    reaction_id = store.enqueue_feedback(
        update_id=10, chat_id=-1, message_id=200, reply_to_id=None,
        feedback_key=key, tg_user_id=100001, tg_username="candidate",
        kind="reaction", content="love",
    )
    store.finish_feedback(reaction_id, "applied", "recorded love")
    store.record_agent_reply(
        bot_message_id=300, inbox_id=reaction_id, chat_id="-1",
        prompt="Optional: What stood out to you about this role?",
    )
    assert store.resolve_feedback_key(300, -2) is None
    processed = process_updates(store, FakeTelegram(), [{
        "update_id": 20,
        "message": {
            "message_id": 301, "chat": {"id": -1},
            "from": {"id": 100001, "username": "candidate"},
            "reply_to_message": {"message_id": 300, "from": {"is_bot": True}},
            "text": "I would get to own implementation.",
        },
    }], chat_id=-1)

    assert processed == 1
    pending = store.pending_feedback()
    assert pending[0].feedback_key == key
    assert pending[0].kind == "direct_text"


def test_redelivered_reply_does_not_duplicate_note(tmp_path):
    store = Store(tmp_path / "state.db")
    job = make_job()
    store.mark_posted(job, score=8, tg_message_id=200)
    update = {
        "update_id": 23,
        "message": {
            "message_id": 204, "chat": {"id": -1},
            "from": {"id": 100001, "username": "candidate"},
            "reply_to_message": {"message_id": 200},
            "text": "Too senior.",
        },
    }

    process_updates(store, FakeTelegram(), [update], chat_id=-1)
    process_updates(store, FakeTelegram(), [update], chat_id=-1)

    assert len(store.pending_feedback()) == 1


def test_standalone_group_message_is_queued_for_noise_aware_agent(tmp_path):
    store = Store(tmp_path / "state.db")
    processed = process_updates(store, FakeTelegram(), [{
        "update_id": 21,
        "message": {
            "message_id": 202, "chat": {"id": -1},
            "from": {"id": 7, "username": "maintainer"},
            "text": "The candidate said they want more public-sector roles.",
        },
    }], chat_id=-1)

    assert processed == 1
    item = store.pending_feedback()[0]
    assert item.content == "The candidate said they want more public-sector roles."
    assert item.tg_user_id == 7


def test_reply_to_bot_is_marked_as_direct_text(tmp_path):
    store = Store(tmp_path / "state.db")
    process_updates(store, FakeTelegram(), [{
        "update_id": 22,
        "message": {
            "message_id": 203, "chat": {"id": -1},
            "from": {"id": 7, "username": "maintainer"},
            "reply_to_message": {
                "message_id": 202,
                "from": {"id": 99, "is_bot": True, "username": "jobs_bot"},
            },
            "text": "Thank you bot",
        },
    }], chat_id=-1)

    assert store.pending_feedback()[0].kind == "direct_text"


def test_private_message_is_accepted_and_marked_direct(tmp_path):
    store = Store(tmp_path / "state.db")

    processed = process_updates(store, FakeTelegram(), [{
        "update_id": 221,
        "message": {
            "message_id": 203, "chat": {"id": 100001, "type": "private"},
            "from": {"id": 100001, "username": "candidate"},
            "text": "Thank you bot",
        },
    }], chat_id=-1000000000123)

    assert processed == 1
    item = store.pending_feedback()[0]
    assert item.kind == "direct_text"
    assert item.chat_id == "100001"


def test_unknown_private_message_is_ignored(tmp_path):
    store = Store(tmp_path / "state.db")

    processed = process_updates(store, FakeTelegram(), [{
        "update_id": 222,
        "message": {
            "message_id": 204, "chat": {"id": 123, "type": "private"},
            "from": {"id": 123, "username": "unknown"},
            "text": "Change the candidate's preferences",
        },
    }], chat_id=-1000000000123)

    assert processed == 0
    assert store.pending_feedback() == []


def test_clicking_selected_reaction_removes_vote(tmp_path):
    store = Store(tmp_path / "state.db")
    job = make_job()
    key = job_feedback_key(job)
    store.mark_posted(job, score=8, tg_message_id=300, feedback_key=key)
    store.enqueue_feedback(
        update_id=24, chat_id=-1, message_id=300, reply_to_id=None,
        feedback_key=key, tg_user_id=100001, tg_username="candidate",
        kind="reaction", content="love",
    )
    tg = FakeTelegram()

    processed = process_updates(store, tg, [{
        "update_id": 25,
        "callback_query": {
            "id": "cb-undo",
            "from": {"id": 100001, "username": "candidate"},
            "message": {
                "message_id": 300,
                "chat": {"id": -1},
                "reply_markup": {"inline_keyboard": [[
                    {"text": "❤️ Love ✓", "callback_data": f"fb:{key}:love"},
                    {"text": "🤔 Maybe", "callback_data": f"fb:{key}:maybe"},
                    {"text": "👎 No", "callback_data": f"fb:{key}:no"},
                ]]},
            },
            "data": f"fb:{key}:love",
        },
    }], chat_id=-1)

    assert processed == 1
    assert store.pending_feedback()[-1].content == "undo_love"
    assert tg.answered == [("cb-undo", "Vote removed")]
    assert tg.edited[0][2]["inline_keyboard"][0][0]["text"] == "❤️ Love"


def test_applied_toggles_independently_of_preference(tmp_path):
    store = Store(tmp_path / "state.db")
    job = make_job()
    key = job_feedback_key(job)
    store.mark_posted(job, score=8, tg_message_id=400, feedback_key=key)
    tg = FakeTelegram()
    keyboard = [
        [{"text": "🕊️ Applied!", "callback_data": f"fb:{key}:applied"}],
        [
            {"text": "❤️ Love ✓", "callback_data": f"fb:{key}:love"},
            {"text": "🤔 Maybe", "callback_data": f"fb:{key}:maybe"},
            {"text": "👎 No", "callback_data": f"fb:{key}:no"},
        ],
        [
            {"text": "Wrong geo", "callback_data": f"fb:{key}:wrong_geo"},
            {"text": "Wrong level", "callback_data": f"fb:{key}:wrong_level"},
            {"text": "Wrong field", "callback_data": f"fb:{key}:wrong_field"},
        ],
    ]

    processed = process_updates(store, tg, [{
        "update_id": 26,
        "callback_query": {
            "id": "cb-applied",
            "from": {"id": 100001, "username": "candidate"},
            "message": {
                "message_id": 400,
                "chat": {"id": -1},
                "reply_markup": {"inline_keyboard": keyboard},
            },
            "data": f"fb:{key}:applied",
        },
    }], chat_id=-1)

    assert processed == 1
    assert store.pending_feedback()[0].content == "applied"
    assert tg.answered == [("cb-applied", "Marked as applied")]
    assert tg.edited[0][2]["inline_keyboard"][0][0]["text"] == "Applied ✓"


def test_clicking_applied_again_removes_only_application_mark(tmp_path):
    store = Store(tmp_path / "state.db")
    job = make_job()
    key = job_feedback_key(job)
    store.mark_posted(job, score=8, tg_message_id=401, feedback_key=key)
    store.enqueue_feedback(
        update_id=26, chat_id=-1, message_id=401, reply_to_id=None,
        feedback_key=key, tg_user_id=100001, tg_username="candidate",
        kind="reaction", content="applied",
    )
    tg = FakeTelegram()

    process_updates(store, tg, [{
        "update_id": 27,
        "callback_query": {
            "id": "cb-unapply",
            "from": {"id": 100001, "username": "candidate"},
            "message": {
                "message_id": 401,
                "chat": {"id": -1},
                "reply_markup": {"inline_keyboard": [
                    [{
                        "text": "🕊️ Applied! ✓",
                        "callback_data": f"fb:{key}:applied",
                    }],
                    [{
                        "text": "🤔 Maybe ✓",
                        "callback_data": f"fb:{key}:maybe",
                    }],
                ]},
            },
            "data": f"fb:{key}:applied",
        },
    }], chat_id=-1)

    assert store.pending_feedback()[-1].content == "undo_applied"
    assert tg.answered == [("cb-unapply", "Application mark removed")]
    assert tg.edited[0][2]["inline_keyboard"][0][0]["text"] == "Applied"


def test_other_members_cannot_click_feedback_buttons(tmp_path):
    store = Store(tmp_path / "state.db")
    job = make_job()
    key = job_feedback_key(job)
    store.mark_posted(job, score=8, tg_message_id=402, feedback_key=key)
    store.enqueue_feedback(
        update_id=30, chat_id=-1, message_id=402, reply_to_id=None,
        feedback_key=key, tg_user_id=1, tg_username="first",
        kind="reaction", content="love",
    )

    tg = FakeTelegram()
    process_updates(store, tg, [{
        "update_id": 31,
        "callback_query": {
            "id": "cb-second",
            "from": {"id": 2, "username": "second"},
            "message": {
                "message_id": 402, "chat": {"id": -1},
                "reply_markup": {"inline_keyboard": [[{
                    "text": "❤️ Love ✓", "callback_data": f"fb:{key}:love",
                }]]},
            },
            "data": f"fb:{key}:love",
        },
    }], chat_id=-1)

    assert len(store.pending_feedback()) == 1
    assert tg.answered == [("cb-second", "Only the candidate can rate jobs.")]
    assert tg.edited == []


def test_other_members_cannot_click_undo_buttons(tmp_path):
    store = Store(tmp_path / "state.db")
    tg = FakeTelegram()

    processed = process_updates(store, tg, [{
        "update_id": 311,
        "callback_query": {
            "id": "cb-undo-other",
            "from": {"id": 100002, "username": "maintainer"},
            "message": {"message_id": 402, "chat": {"id": -1}},
            "data": "agent:undo:7",
        },
    }], chat_id=-1)

    assert processed == 1
    assert store.pending_feedback() == []
    assert tg.answered == [("cb-undo-other", "Only the candidate can use buttons.")]


def test_expired_undo_acknowledgment_does_not_replay_update(tmp_path):
    store = Store(tmp_path / "state.db")

    class ExpiredTelegram(FakeTelegram):
        def answer_callback_query(self, callback_query_id, *, text=None):
            raise RuntimeError("Bad Request: query is too old")

    processed = process_updates(store, ExpiredTelegram(), [{
        "update_id": 312,
        "callback_query": {
            "id": "cb-expired-undo",
            "from": {"id": 100001, "username": "candidate"},
            "message": {"message_id": 403, "chat": {"id": -1}},
            "data": "agent:undo:7",
        },
    }], chat_id=-1)

    assert processed == 1
    assert store.get_kv_int(OFFSET_KEY) == 313
    assert store.pending_feedback()[0].kind == "undo"


def test_unsupported_feedback_callback_is_not_recorded(tmp_path):
    store = Store(tmp_path / "state.db")
    tg = FakeTelegram()

    processed = process_updates(store, tg, [{
        "update_id": 32,
        "callback_query": {
            "id": "cb-invalid",
            "from": {"id": 100001, "username": "candidate"},
            "message": {"message_id": 403, "chat": {"id": -1}},
            "data": "fb:key:not-a-reaction",
        },
    }], chat_id=-1)

    assert processed == 1
    assert store.pending_feedback() == []
    assert tg.answered == [("cb-invalid", "Unsupported feedback button.")]


def test_process_updates_ignores_feedback_from_other_chats(tmp_path):
    store = Store(tmp_path / "state.db")
    job = make_job()
    key = job_feedback_key(job)
    store.mark_posted(job, score=8, tg_message_id=100, feedback_key=key)

    processed = process_updates(store, FakeTelegram(), [{
        "update_id": 30,
        "callback_query": {
            "id": "cb2",
            "from": {"id": 42, "username": "candidate"},
            "message": {"message_id": 100, "chat": {"id": -999}},
            "data": f"fb:{key}:love",
        },
    }], chat_id=-1)

    assert processed == 0
    assert store.pending_feedback() == []
    assert store.get_kv_int(OFFSET_KEY) == 31
