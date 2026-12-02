from __future__ import annotations

import pytest
import requests

from src.telegram import TelegramClient, TelegramError


class FakeResponse:
    def __init__(self, payload=None, *, json_error: Exception | None = None):
        self.payload = payload
        self.json_error = json_error

    def json(self):
        if self.json_error:
            raise self.json_error
        return self.payload


def client_with_post(monkeypatch, post, chat_id="chat"):
    client = TelegramClient("token", chat_id)
    monkeypatch.setattr(client.session, "post", post)
    return client


def test_telegram_retries_invalid_json_response(monkeypatch):
    calls = []

    def fake_post(url, json, timeout):
        calls.append((url, json, timeout))
        if len(calls) == 1:
            return FakeResponse(json_error=ValueError("not json"))
        return FakeResponse({"ok": True, "result": {"message_id": 1}})

    monkeypatch.setattr("src.telegram.time.sleep", lambda _seconds: None)

    result = client_with_post(monkeypatch, fake_post).send_message("hello")

    assert result == {"message_id": 1}
    assert len(calls) == 2


def test_link_entities_are_sent_without_parse_mode_or_url_truncation(monkeypatch):
    captured = {}
    def post(_url, json, timeout):
        captured.update(json)
        return FakeResponse({"ok": True, "result": {"message_id": 1}})
    url = "https://example.com/?q=" + "x" * 5000
    entities = [{"type": "text_link", "offset": 0, "length": 4, "url": url}]
    client_with_post(monkeypatch, post).send_message("Role", entities=entities)
    assert "parse_mode" not in captured
    assert captured["entities"] == entities


def test_queued_delivery_defers_long_rate_limit_without_sleeping(monkeypatch):
    from src.telegram import TelegramRateLimit
    client = client_with_post(monkeypatch, lambda *_args, **_kwargs: FakeResponse(
        {"ok": False, "error_code": 429, "parameters": {"retry_after": 600}},
    ))
    monkeypatch.setattr("src.telegram.time.sleep", lambda _: pytest.fail("queue must own the delay"))
    with pytest.raises(TelegramRateLimit) as error:
        client.send_message("recap", defer_rate_limits=True)
    assert error.value.retry_after == 601


def test_telegram_invalid_json_exhaustion_raises_telegram_error(monkeypatch):
    client = client_with_post(
        monkeypatch,
        lambda url, json, timeout: FakeResponse(json_error=ValueError("not json")),
    )
    monkeypatch.setattr("src.telegram.time.sleep", lambda _seconds: None)

    with pytest.raises(TelegramError):
        client.send_message("hello")


def test_telegram_network_failure_does_not_leak_token_url(monkeypatch, caplog):
    secret = "secret-token"

    def fail(url, json, timeout):
        raise requests.ConnectionError(f"failed at {url}")

    monkeypatch.setattr("src.telegram.time.sleep", lambda _seconds: None)
    client = TelegramClient(secret, "chat")
    monkeypatch.setattr(client.session, "post", fail)

    with pytest.raises(TelegramError, match="network request failed") as raised:
        client.send_message("hello")

    assert secret not in str(raised.value)
    assert secret not in caplog.text


def test_send_message_can_reply_to_feedback_message(monkeypatch):
    payloads = []

    def fake_post(url, json, timeout):
        payloads.append(json)
        return FakeResponse({"ok": True, "result": {"message_id": 2}})

    client_with_post(monkeypatch, fake_post, "-1").send_message(
        "Updated.", reply_to_message_id=123
    )

    assert payloads[0]["reply_parameters"] == {
        "message_id": 123,
        "allow_sending_without_reply": True,
    }


def test_edit_message_text_preserves_keyboard(monkeypatch):
    calls = []

    def fake_post(url, json, timeout):
        calls.append((url, json))
        return FakeResponse({"ok": True, "result": {"message_id": 123}})

    markup = {"inline_keyboard": [[{"text": "Apply", "url": "https://example.com"}]]}

    client_with_post(monkeypatch, fake_post, "-1").edit_message_text(
        "-1", 123, text="Corrected", reply_markup=markup,
    )

    assert calls[0][0].endswith("/editMessageText")
    assert calls[0][1]["text"] == "Corrected"
    assert calls[0][1]["reply_markup"] == markup


def test_delete_message_targets_exact_chat_and_message(monkeypatch):
    calls = []

    def fake_post(url, json, timeout):
        calls.append((url, json))
        return FakeResponse({"ok": True, "result": True})

    client_with_post(monkeypatch, fake_post, "-1").delete_message("-100", 116)

    assert calls == [(
        "https://api.telegram.org/bottoken/deleteMessage",
        {"chat_id": "-100", "message_id": 116},
    )]


def test_send_retries_with_migrated_supergroup_id(monkeypatch):
    payloads = []

    def fake_post(url, json, timeout):
        payloads.append(dict(json))
        if len(payloads) == 1:
            return FakeResponse({
                "ok": False,
                "error_code": 400,
                "description": "group chat was upgraded to a supergroup chat",
                "parameters": {"migrate_to_chat_id": -1000000000123},
            })
        return FakeResponse({"ok": True, "result": {"message_id": 2}})

    client = client_with_post(monkeypatch, fake_post, "-5236554023")
    result = client.send_message("hello")

    assert result == {"message_id": 2}
    assert payloads[1]["chat_id"] == "-1000000000123"
    assert client.chat_id == "-1000000000123"


def test_long_poll_allows_server_timeout_plus_network_margin(monkeypatch):
    calls = []

    def fake_post(url, json, timeout):
        calls.append((json, timeout))
        return FakeResponse({"ok": True, "result": []})

    client_with_post(monkeypatch, fake_post).get_updates(timeout=30)

    assert calls == [({"timeout": 30}, 45)]
