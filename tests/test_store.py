from __future__ import annotations

from src.models import Job
from src.store import Store, canonical_url, job_feedback_key


def make_job(**overrides) -> Job:
    base = dict(
        source="80k",
        external_id="abc123",
        title="Head of Innovation",
        employer="Acme",
        location="Zurich",
        is_remote=False,
        url="https://acme.example/jobs/abc?utm_source=80k&ref=foo",
        board_url=None,
        posted_at=None,
        summary="…",
    )
    base.update(overrides)
    return Job(**base)


def test_canonical_url_strips_tracking():
    assert canonical_url("https://Example.com/Path/?utm_source=x&keep=1#frag") == \
        "https://example.com/Path?keep=1"


def test_dedup_by_source_id(tmp_path):
    store = Store(tmp_path / "s.db")
    j = make_job()
    assert not store.is_seen(j)
    store.mark_posted(j, score=8)
    assert store.is_seen(j)


def test_dedup_cross_source_by_url(tmp_path):
    store = Store(tmp_path / "s.db")
    a = make_job(source="80k", external_id="a1",
                 url="https://acme.example/jobs/abc?utm_source=80k&utm_medium=board")
    b = make_job(source="pg", external_id="b9",
                 url="https://acme.example/jobs/abc?ref=probablygood")
    store.mark_posted(a, score=8)
    assert store.is_seen(b), "different source/id but same canonical URL should match"


def test_dedup_different_jobs(tmp_path):
    store = Store(tmp_path / "s.db")
    a = make_job(external_id="a1", url="https://acme.example/jobs/aaa")
    b = make_job(external_id="b9", url="https://acme.example/jobs/bbb")
    store.mark_posted(a, score=8)
    assert not store.is_seen(b)


def test_empty_urls_do_not_collide(tmp_path):
    store = Store(tmp_path / "s.db")
    a = make_job(source="one", external_id="a", url="")
    b = make_job(source="two", external_id="b", url="")
    store.mark_posted(a, score=2)
    assert canonical_url("") == ""
    assert not store.is_seen(b)


def test_readonly_missing_db_treats_everything_as_unseen(tmp_path):
    db_path = tmp_path / "missing.db"
    store = Store(db_path, readonly=True)

    assert not store.is_seen(make_job())
    assert store.count_seen() == 0
    assert not db_path.exists()


def test_run_lifecycle(tmp_path):
    store = Store(tmp_path / "s.db")
    run_id = store.start_run()
    assert run_id == 1
    store.finish_run(run_id, fetched=10, new_jobs=4, errors=None)


def test_preference_evidence_is_idempotent_per_telegram_item(tmp_path):
    store = Store(tmp_path / "s.db")
    inbox_id = store.enqueue_feedback(
        update_id=1, chat_id=-1, message_id=50, reply_to_id=None,
        feedback_key=None, tg_user_id=100001, tg_username="candidate",
        kind="text", content="More operations roles",
    )
    values = dict(
        inbox_id=inbox_id, tg_user_id=100001, tg_username="candidate",
        category="role", value="operations", polarity=1, strength=1,
        confidence=1, scope="global",
    )

    first = store.add_preference_evidence(**values)
    second = store.add_preference_evidence(**values)

    assert first == second
    with store._conn() as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM preference_evidence WHERE inbox_id=?", (inbox_id,)
        ).fetchone()[0] == 1


def test_start_run_closes_stale_interrupted_run(tmp_path, monkeypatch):
    store = Store(tmp_path / "s.db")
    monkeypatch.setattr("src.store.time.time", lambda: 1_000_000)
    with store._conn() as conn:
        conn.execute("INSERT INTO runs(started_at) VALUES (?)", (900_000,))

    store.start_run()

    with store._conn() as conn:
        stale = conn.execute(
            "SELECT ended_at,errors FROM runs WHERE run_id=1"
        ).fetchone()
    assert stale == (1_000_000, "run interrupted")


def test_count_posted_since_uses_durable_telegram_posts(tmp_path, monkeypatch):
    store = Store(tmp_path / "s.db")
    monkeypatch.setattr("src.store.time.time", lambda: 1_000)
    store.mark_posted(make_job(external_id="one"), score=8, tg_message_id=101)
    store.mark_posted(make_job(external_id="seen-only"), score=4)
    store.start_run()  # An interrupted run must not hide the successful post.

    assert store.count_posted_since(999) == 1
    assert store.count_posted_since(1_001) == 0


def test_was_delivered_distinguishes_seen_only_and_matches_canonical_url(tmp_path):
    store = Store(tmp_path / "jobs.db")
    delivered = make_job(external_id="delivered", url="https://example.com/job?utm_source=x")
    seen_only = make_job(external_id="seen-only", url="https://example.com/other")
    store.mark_posted(delivered, score=8, tg_message_id=101)
    store.mark_posted(seen_only, score=4)

    assert store.was_delivered(delivered)
    assert store.was_delivered(make_job(
        source="another-source",
        external_id="another-id",
        url="https://example.com/job?ref=board",
    ))
    assert not store.was_delivered(seen_only)


def test_mark_posted_stores_feedback_metadata(tmp_path):
    store = Store(tmp_path / "s.db")
    job = make_job()

    store.mark_posted(job, score=8, tg_message_id=123, feedback_key=job_feedback_key(job))

    assert store.resolve_feedback_key(123) == job_feedback_key(job)
    assert store.feedback_job_label(job_feedback_key(job)) == (
        "Head of Innovation @ Acme (80k)"
    )


def test_mark_posted_preserves_existing_feedback_metadata(tmp_path):
    store = Store(tmp_path / "s.db")
    job = make_job()

    store.mark_posted(job, score=8, tg_message_id=123, feedback_key="custom-key")
    store.mark_posted(job, score=6)

    assert store.resolve_feedback_key(123) == "custom-key"
    assert store.feedback_job_label("custom-key") == "Head of Innovation @ Acme (80k)"


def test_feedback_key_resolves_by_message_id(tmp_path):
    store = Store(tmp_path / "s.db")
    job = make_job()

    store.mark_posted(job, score=8, tg_message_id=456)
    assert store.resolve_feedback_key(456) == job_feedback_key(job)


def test_feedback_reply_resolution_is_scoped_to_supergroup(tmp_path):
    store = Store(tmp_path / "s.db")
    old = make_job(source="old", external_id="old", url="https://example.com/old")
    new = make_job(source="new", external_id="new", url="https://example.com/new")
    store.mark_posted(old, score=7, tg_message_id=2, tg_chat_id=-5236554023)
    store.mark_posted(new, score=7, tg_message_id=2, tg_chat_id=-1000000000123)

    assert store.resolve_feedback_key(2, -5236554023) == job_feedback_key(old)
    assert store.resolve_feedback_key(2, -1000000000123) == job_feedback_key(new)


def test_kv_int_roundtrip(tmp_path):
    store = Store(tmp_path / "s.db")

    assert store.get_kv_int("offset") == 0
    store.set_kv_int("offset", 99)

    assert store.get_kv_int("offset") == 99


def test_deferred_feedback_is_hidden_until_retry_time(tmp_path, monkeypatch):
    monkeypatch.setattr("src.store.time.time", lambda: 1_000)
    store = Store(tmp_path / "s.db")
    inbox_id = store.enqueue_feedback(
        update_id=1, chat_id=-1, message_id=1, reply_to_id=None,
        feedback_key=None, tg_user_id=100001, tg_username="candidate",
        kind="direct_text", content="change it",
    )

    store.defer_feedback(inbox_id, "retry later", delay_sec=900)

    assert store.feedback_status(inbox_id) == "pending"
    assert store.pending_feedback(older_than=10_000) == []
    monkeypatch.setattr("src.store.time.time", lambda: 1_901)
    assert store.pending_feedback(older_than=10_000)[0].inbox_id == inbox_id


def test_posted_links_are_delivered_chat_scoped_deduplicated_and_time_bounded(tmp_path):
    store = Store(tmp_path / "state.db")
    cases = [
        ("start", "-1", 100, 1, "https://jobs.example/start"),
        ("end", "-1", 200, 2, "https://jobs.example/end"),
        ("duplicate", "-1", 150, 3, "https://jobs.example/start"),
        ("old", "-1", 99, 4, "https://jobs.example/old"),
        ("future", "-1", 201, 5, "https://jobs.example/future"),
        ("other-chat", "-2", 150, 6, "https://jobs.example/other"),
        ("undelivered", "-1", 150, None, "https://jobs.example/unsent"),
        ("unsafe", "-1", 150, 7, "javascript:alert(1)"),
    ]
    for external_id, chat, posted_at, message_id, url in cases:
        job = make_job(external_id=external_id, url=url)
        store.mark_posted(job, 8, tg_message_id=message_id, tg_chat_id=chat)
        with store._conn() as c:
            c.execute("UPDATE posted_jobs SET posted_to_tg_at=? WHERE external_id=?", (posted_at, external_id))
    rows = store.posted_job_links(chat_id="-1", since=100, until=200)
    assert [row['url'] for row in rows] == ["https://jobs.example/start", "https://jobs.example/end"]


def test_posted_links_preserve_application_parameters_and_board_fallback(tmp_path):
    store = Store(tmp_path / "state.db")
    url = "https://example.com/careers?gh_jid=123#apply"
    store.mark_posted(make_job(url=url), 8, tg_message_id=1, tg_chat_id="-1")
    store.mark_posted(
        make_job(external_id="board", url="", board_url="https://example.com/board#role"),
        8, tg_message_id=2, tg_chat_id="-1",
    )
    rows = store.posted_job_links(chat_id="-1", since=0, until=10**10)
    assert {row["url"] for row in rows} == {url, "https://example.com/board#role"}


def test_rescoring_preserves_original_delivery_window(tmp_path, monkeypatch):
    store = Store(tmp_path / "state.db")
    job = make_job()
    monkeypatch.setattr("src.store.time.time", lambda: 100)
    store.mark_posted(job, 8, tg_message_id=1, tg_chat_id="-1")
    monkeypatch.setattr("src.store.time.time", lambda: 200)
    store.mark_posted(job, 6)
    assert store.posted_job_links(chat_id="-1", since=150, until=250) == []
    assert store.posted_job_links(chat_id="-1", since=50, until=150)[0]["posted_at"] == 100
    store.mark_posted(job, 8, tg_message_id=2, tg_chat_id="-1")
    assert store.posted_job_links(chat_id="-1", since=150, until=250)[0]["posted_at"] == 200


def test_posted_links_use_canonical_fallback_for_legacy_records(tmp_path):
    store = Store(tmp_path / "state.db")
    store.mark_posted(make_job(), 8, tg_message_id=1, tg_chat_id="-1")
    with store._conn() as c:
        c.execute("ALTER TABLE posted_jobs DROP COLUMN url_original")
    reopened = Store(tmp_path / "state.db")
    assert reopened.posted_job_links(chat_id="-1", since=0, until=10**10)[0]["url"] == canonical_url(make_job().url)
    reopened.mark_posted(make_job(url="https://example.com/new-destination"), 6)
    assert reopened.posted_job_links(chat_id="-1", since=0, until=10**10)[0]["url"] == canonical_url(make_job().url)


def test_conversations_keep_same_message_id_in_different_chats(tmp_path):
    store = Store(tmp_path / "state.db")
    for chat, prompt in [("-1", "public reply"), ("123", "private reply")]:
        inbox = store.enqueue_feedback(update_id=None, chat_id=chat, message_id=1,
                                       reply_to_id=None, feedback_key=None, tg_user_id=123,
                                       tg_username="user", kind="text", content="question")
        store.record_agent_reply(bot_message_id=42, inbox_id=inbox, chat_id=chat, prompt=prompt)
        assert store.agent_reply_message_id(inbox) == 42
    assert "public reply" in store.conversation_context(42, chat_id="-1")
    assert "private reply" not in store.conversation_context(42, chat_id="-1")
    assert "private reply" in store.conversation_context(42, chat_id="123")
    assert store.conversation_context(42, chat_id="unknown") == ""


def test_conversation_primary_key_migration_preserves_existing_records(tmp_path):
    store = Store(tmp_path / "state.db")
    inbox = store.enqueue_feedback(update_id=None, chat_id="-1", message_id=1,
                                   reply_to_id=None, feedback_key=None, tg_user_id=123,
                                   tg_username="user", kind="text", content="question")
    with store._conn() as connection:
        connection.execute("DROP TABLE feedback_conversations")
        connection.execute("CREATE TABLE feedback_conversations (bot_message_id INTEGER PRIMARY KEY, "
                           "inbox_id INTEGER, chat_id TEXT, prompt TEXT, created_at INTEGER)")
        connection.execute("INSERT INTO feedback_conversations VALUES (42,?,'-1','saved reply',100)", (inbox,))
    Store(tmp_path / "state.db")
    with store._conn() as connection:
        assert connection.execute("SELECT prompt,reply_part FROM feedback_conversations").fetchone() == ("saved reply", 0)
        primary = {row[1] for row in connection.execute("PRAGMA table_info(feedback_conversations)") if row[5]}
        assert primary == {"chat_id", "bot_message_id"}
