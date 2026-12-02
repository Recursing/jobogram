"""Telegram sendMessage wrapper with retry, rate-limit, and pacing."""

from __future__ import annotations

import logging
import time

import requests

log = logging.getLogger(__name__)


class TelegramError(RuntimeError):
    """Non-retryable Telegram API error."""


class TelegramRateLimit(TelegramError):
    def __init__(self, retry_after: int):
        self.retry_after = max(1, retry_after)
        super().__init__(f"telegram rate limited for {self.retry_after} seconds")


class TelegramClient:
    def __init__(self, token: str, chat_id: str):
        # urllib3 DEBUG output includes the full URL, and Telegram puts its bot
        # token in that URL. Suppress it at the transport boundary for all callers.
        logging.getLogger("urllib3.connectionpool").setLevel(logging.WARNING)
        self.token = token
        self.chat_id = chat_id
        self.api = f"https://api.telegram.org/bot{token}"
        # The feedback daemon polls continuously. Reusing one connection avoids
        # a TLS handshake every ten seconds and materially reduces network churn.
        self.session = requests.Session()

    def send_message(self, text: str, *, parse_mode: str = "HTML",
                     reply_markup: dict | None = None,
                     disable_web_page_preview: bool = True,
                     reply_to_message_id: int | None = None,
                     chat_id: str | int | None = None,
                     entities: list[dict] | None = None,
                     defer_rate_limits: bool = False) -> dict:
        if len(text) > 4096:
            text = text[:4093] + "..."
        payload: dict[str, object] = {
            "chat_id": self.chat_id if chat_id is None else str(chat_id),
            "text": text,
            "parse_mode": parse_mode,
            "disable_web_page_preview": disable_web_page_preview,
        }
        if entities is not None:
            payload.pop("parse_mode")
            payload["entities"] = entities
        if reply_markup:
            payload["reply_markup"] = reply_markup
        if reply_to_message_id is not None:
            payload["reply_parameters"] = {
                "message_id": int(reply_to_message_id),
                "allow_sending_without_reply": True,
            }
        return self._post("sendMessage", payload, defer_rate_limits=defer_rate_limits)

    def get_updates(self, *, offset: int | None = None, timeout: int = 10,
                    allowed_updates: list[str] | None = None) -> list[dict]:
        payload: dict = {"timeout": timeout}
        if offset is not None:
            payload["offset"] = offset
        if allowed_updates is not None:
            payload["allowed_updates"] = allowed_updates
        # Telegram holds the request for `timeout` seconds. Leave enough read
        # margin for transit instead of treating normal long polls as failures.
        result = self._post("getUpdates", payload, request_timeout=max(15, timeout + 15))
        return result if isinstance(result, list) else []

    def answer_callback_query(self, callback_query_id: str, *,
                              text: str | None = None) -> dict:
        payload = {"callback_query_id": callback_query_id}
        if text:
            payload["text"] = text
        return self._post("answerCallbackQuery", payload)

    def edit_message_reply_markup(self, chat_id: str | int, message_id: int, *,
                                  reply_markup: dict) -> dict:
        """Replace an existing message's inline keyboard."""
        return self._post("editMessageReplyMarkup", {
            "chat_id": chat_id,
            "message_id": message_id,
            "reply_markup": reply_markup,
        })

    def edit_message_text(self, chat_id: str | int, message_id: int, *,
                          text: str, parse_mode: str = "HTML",
                          reply_markup: dict | None = None) -> dict:
        """Replace an existing message's text without sending a new message."""
        payload: dict[str, object] = {
            "chat_id": chat_id,
            "message_id": message_id,
            "text": text[:4093] + "..." if len(text) > 4096 else text,
            "parse_mode": parse_mode,
            "disable_web_page_preview": True,
        }
        if reply_markup:
            payload["reply_markup"] = reply_markup
        return self._post("editMessageText", payload)

    def delete_message(self, chat_id: str | int, message_id: int) -> dict:
        """Delete one known Telegram message."""
        return self._post("deleteMessage", {
            "chat_id": chat_id,
            "message_id": message_id,
        })

    def _post(
        self, method: str, payload: dict, *, max_attempts: int = 4,
        request_timeout: float = 15,
        defer_rate_limits: bool = False,
    ) -> dict:
        url = f"{self.api}/{method}"
        for attempt in range(max_attempts):
            try:
                r = self.session.post(url, json=payload, timeout=request_timeout)
                data = r.json()
            except requests.RequestException as e:
                log.warning(
                    "telegram %s: network error %s (attempt %d)",
                    method, type(e).__name__, attempt + 1,
                )
                if attempt == max_attempts - 1:
                    raise TelegramError("telegram: network request failed") from None
                time.sleep(2 ** attempt)
                continue
            except ValueError as e:
                log.warning("telegram %s: invalid JSON response %s (attempt %d)", method, e, attempt + 1)
                if attempt == max_attempts - 1:
                    raise TelegramError("telegram: invalid JSON response") from e
                time.sleep(2 ** attempt)
                continue

            if data.get("ok"):
                return data["result"]

            code = data.get("error_code")
            desc = data.get("description", "")
            if code == 429:
                wait = int(data.get("parameters", {}).get("retry_after", 5))
                if defer_rate_limits:
                    raise TelegramRateLimit(wait + 1)
                log.warning("telegram 429: sleeping %ss then retrying", wait + 1)
                time.sleep(wait + 1)
                continue
            migrate_to = data.get("parameters", {}).get("migrate_to_chat_id")
            if code == 400 and migrate_to is not None and "chat_id" in payload:
                log.warning("telegram chat migrated from %s to %s",
                            payload["chat_id"], migrate_to)
                payload["chat_id"] = str(migrate_to)
                self.chat_id = str(migrate_to)
                continue
            if code in (400, 401, 403, 404):
                raise TelegramError(f"telegram {code}: {desc}")
            if code is not None and 500 <= code < 600:
                log.warning("telegram %d: %s (attempt %d)", code, desc, attempt + 1)
                time.sleep(2 ** attempt)
                continue
            raise TelegramError(f"telegram {code}: {desc}")

        raise TelegramError("telegram: exhausted retries")
