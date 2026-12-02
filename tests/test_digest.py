from src.digest import deliver_digest_part, queue_digest
from src.feedback_agent import FeedbackAgent
from src.store import Store


def test_digest_retries_failed_tail_in_order_after_restart(tmp_path, monkeypatch):
    now = 1000
    monkeypatch.setattr("time.time", lambda: now)
    store = Store(tmp_path / "state.db")
    messages = [{"text": str(i), "entities": []} for i in range(4)]
    items = queue_digest(store, "-1", messages)

    class Telegram:
        sent = []
        fail = True

        def send_message(self, text, **kwargs):
            assert kwargs["chat_id"] == "-1"
            if text == "1" and self.fail:
                raise RuntimeError("temporary outage")
            self.sent.append(text)
            return {"message_id": len(self.sent)}

    telegram = Telegram()
    assert deliver_digest_part(store, telegram, items[0])
    assert not deliver_digest_part(store, telegram, items[1])
    assert not deliver_digest_part(store, telegram, items[2])
    assert telegram.sent == ["0"]
    telegram.fail = False
    now += 61
    reopened = Store(tmp_path / "state.db")
    worker = FeedbackAgent(reopened, telegram, model="unused", debounce_sec=0)
    worker._triage = lambda _: (_ for _ in ()).throw(AssertionError("digest delivery must not call a model"))
    worker.drain_once()
    assert telegram.sent == ["0", "1", "2", "3"]
    assert reopened.pending_feedback() == []
    assert deliver_digest_part(store, telegram, items[0])
    assert telegram.sent == ["0", "1", "2", "3"]


def test_digest_delivery_lease_prevents_two_senders(tmp_path):
    store = Store(tmp_path / "state.db")
    [item] = queue_digest(store, "-1", [{"text": "recap", "entities": []}])

    class Telegram:
        calls = 0

        def send_message(self, _text, **_kwargs):
            self.calls += 1
            assert not deliver_digest_part(store, self, item)
            return {"message_id": 1}

    telegram = Telegram()
    assert deliver_digest_part(store, telegram, item)
    assert telegram.calls == 1


def test_rate_limit_persists_deadline_beyond_delivery_lease(tmp_path, monkeypatch):
    from src.telegram import TelegramRateLimit
    now = 1000
    monkeypatch.setattr("time.time", lambda: now)
    store = Store(tmp_path / "state.db")
    [item] = queue_digest(store, "-1", [{"text": "recap", "entities": []}])
    class Telegram:
        def send_message(self, _text, **kwargs):
            assert kwargs["defer_rate_limits"]
            raise TelegramRateLimit(601)
    assert not deliver_digest_part(store, Telegram(), item)
    now += 301
    assert store.pending_feedback() == []
    now += 300
    assert store.pending_feedback()[0].inbox_id == item.inbox_id
