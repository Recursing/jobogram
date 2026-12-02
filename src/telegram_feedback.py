"""Collect Telegram button/reply feedback for posted jobs."""

from __future__ import annotations

import argparse
import fcntl
import logging
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any, cast

from .telegram_identity import candidate_id, maintainer_id

from .main import DEFAULT_DB, load_config
from .feedback_agent import FeedbackAgent
from .store import Store
from .reminders import handle_reminder, deliver_due_reminders, cancel_reminder, refresh_job_keyboards
from .telegram import TelegramClient

log = logging.getLogger("job-digest-feedback")

OFFSET_KEY = "telegram_feedback_update_offset"

REACTION_LABELS = {
    "applied": "Applied",
    "love": "❤️ Love",
    "maybe": "🤔 Maybe",
    "no": "No thanks",
    "wrong_geo": "Wrong location",
    "wrong_level": "Wrong level",
    "wrong_field": "Wrong field",
}


def _as_dict(value: object) -> dict[str, Any]:
    """Narrow one untrusted Telegram JSON object at the boundary."""
    return cast(dict[str, Any], value) if isinstance(value, dict) else {}


def _keyboard_with_reactions(
    keyboard: list[list[dict]], active: set[str],
) -> dict:
    """Put a checkmark on the candidate's current selections."""
    rendered: list[list[dict]] = []
    for row in keyboard:
        rendered_row: list[dict] = []
        for button in row:
            updated = dict(button)
            data = str(button.get("callback_data") or "")
            if data.startswith("fb:"):
                try:
                    reaction = data.split(":", 2)[2]
                except IndexError:
                    reaction = ""
                base = REACTION_LABELS.get(reaction)
                if base:
                    updated["text"] = base + (" ✓" if reaction in active else "")
            rendered_row.append(updated)
        rendered.append(rendered_row)
    return {"inline_keyboard": rendered}


def process_updates(
    store: Store,
    tg: TelegramClient,
    updates: list[dict],
    *,
    chat_id: str | int | None = None,
) -> int:
    processed = 0
    expected_chat_id = str(chat_id) if chat_id is not None else None
    max_update_id: int | None = None
    for update in updates:
        update_id = update.get("update_id")
        if isinstance(update_id, int):
            max_update_id = update_id if max_update_id is None else max(max_update_id, update_id)
        if expected_chat_id is not None and not _is_expected_chat(
            update, expected_chat_id
        ):
            continue
        if handle_reminder(store, tg, update, candidate_id=candidate_id()):
            processed += 1
            continue
        if _process_agent_callback(store, tg, update):
            processed += 1
            continue
        if _process_callback(store, tg, update):
            processed += 1
            continue
        if _process_message(store, update):
            processed += 1
    if max_update_id is not None:
        store.set_kv_int(OFFSET_KEY, max_update_id + 1)
    return processed


def _update_chat_id(update: dict) -> str | None:
    callback = update.get("callback_query")
    if isinstance(callback, dict):
        message = callback.get("message")
        if isinstance(message, dict):
            chat = message.get("chat")
            if isinstance(chat, dict) and chat.get("id") is not None:
                return str(chat["id"])
    message = update.get("message")
    if isinstance(message, dict):
        chat = message.get("chat")
        if isinstance(chat, dict) and chat.get("id") is not None:
            return str(chat["id"])
    return None


def _is_expected_chat(update: dict, expected_group_id: str) -> bool:
    """Accept the configured group plus the candidate's and maintainer's private messages."""
    if _update_chat_id(update) == expected_group_id:
        return True
    message = update.get("message")
    if not isinstance(message, dict):
        return False
    chat = message.get("chat")
    user = message.get("from")
    return (
        isinstance(chat, dict)
        and chat.get("type") == "private"
        and isinstance(user, dict)
        and user.get("id") in {candidate_id(), maintainer_id()}
    )


def _process_callback(store: Store, tg: TelegramClient, update: dict) -> bool:
    callback = update.get("callback_query")
    if not isinstance(callback, dict):
        return False
    data = str(callback.get("data") or "")
    if not data.startswith("fb:"):
        return False
    try:
        _prefix, feedback_key, reaction = data.split(":", 2)
    except ValueError:
        return False
    user = _as_dict(callback.get("from"))
    msg = _as_dict(callback.get("message"))
    user_id = user.get("id") if isinstance(user.get("id"), int) else None
    callback_id = callback.get("id")
    if user_id != candidate_id():
        if callback_id:
            try:
                tg.answer_callback_query(
                    str(callback_id), text="Only the candidate can rate jobs."
                )
            except Exception as exc:  # noqa: BLE001
                _log_callback_delivery_failure(exc, "unauthorized callback")
        return True
    if reaction not in REACTION_LABELS:
        if callback_id:
            try:
                tg.answer_callback_query(
                    str(callback_id), text="Unsupported feedback button."
                )
            except Exception as exc:  # noqa: BLE001
                _log_callback_delivery_failure(exc, "invalid callback")
        return True
    toggle_off = store.has_active_reaction(
        feedback_key=feedback_key, tg_user_id=user_id, reaction=reaction,
    )
    recorded_reaction = f"undo_{reaction}" if toggle_off else reaction
    raw_message_id = msg.get("message_id")
    message_id = raw_message_id if isinstance(raw_message_id, int) else 0
    inserted = store.enqueue_feedback(
        update_id=update.get("update_id") if isinstance(update.get("update_id"), int) else None,
        chat_id=_update_chat_id(update) or "",
        message_id=message_id,
        reply_to_id=None, feedback_key=feedback_key,
        tg_user_id=user_id,
        tg_username=_username(user), kind="reaction",
        content=recorded_reaction,
    )
    if inserted is None:
        if callback_id:
            try:
                tg.answer_callback_query(str(callback_id), text="Already processed.")
            except Exception as exc:  # noqa: BLE001
                _log_callback_delivery_failure(exc, "duplicate callback")
        return True
    if not toggle_off and reaction in {"applied", "no"}:
        cancel_reminder(store, feedback_key, _update_chat_id(update))
    if callback_id:
        try:
            label = REACTION_LABELS.get(reaction, reaction.replace("_", " ").title())
            if reaction == "applied":
                confirmation = (
                    "Application mark removed" if toggle_off else "Marked as applied"
                )
            else:
                confirmation = "Vote removed" if toggle_off else f"Saved: {label}"
            tg.answer_callback_query(str(callback_id), text=confirmation)
        except Exception as exc:  # noqa: BLE001
            _log_callback_delivery_failure(exc, "callback")
    keyboard = _as_dict(msg.get("reply_markup")).get("inline_keyboard")
    chat_id = _update_chat_id(update)
    if isinstance(keyboard, list) and message_id > 0 and chat_id:
        if refresh_job_keyboards(store, tg, feedback_key, chat_id, message_id):
            return True
        try:
            tg.edit_message_reply_markup(
                chat_id, message_id,
                reply_markup=_keyboard_with_reactions(
                    keyboard, store.active_reactions(feedback_key)
                ),
            )
        except Exception:
            # The vote is durable even if Telegram temporarily rejects the edit.
            log.exception("failed to show reaction state on message %s", message_id)
    return True


def _process_agent_callback(store: Store, tg: TelegramClient, update: dict) -> bool:
    callback = update.get("callback_query")
    if not isinstance(callback, dict):
        return False
    data = str(callback.get("data") or "")
    if not data.startswith("agent:undo:"):
        return False
    try:
        target = int(data.rsplit(":", 1)[1])
    except ValueError:
        return False
    user = _as_dict(callback.get("from"))
    if user.get("id") != candidate_id():
        if callback.get("id"):
            try:
                tg.answer_callback_query(
                    str(callback["id"]), text="Only the candidate can use buttons."
                )
            except Exception as exc:  # noqa: BLE001
                _log_callback_delivery_failure(exc, "unauthorized undo callback")
        return True
    msg = _as_dict(callback.get("message"))
    raw_message_id = msg.get("message_id")
    message_id = raw_message_id if isinstance(raw_message_id, int) else 0
    store.enqueue_feedback(
        update_id=update.get("update_id") if isinstance(update.get("update_id"), int) else None,
        chat_id=_update_chat_id(update) or "",
        message_id=message_id,
        reply_to_id=None, feedback_key=None,
        tg_user_id=user.get("id") if isinstance(user.get("id"), int) else None,
        tg_username=_username(user), kind="undo", content=str(target),
    )
    if callback.get("id"):
        try:
            tg.answer_callback_query(str(callback["id"]), text="Undo queued")
        except Exception as exc:  # noqa: BLE001
            _log_callback_delivery_failure(exc, "undo callback")
    return True


def _process_message(store: Store, update: dict) -> bool:
    message = update.get("message")
    if not isinstance(message, dict):
        return False
    text = message.get("text")
    if not isinstance(text, str) or not text.strip():
        return False
    user = _as_dict(message.get("from"))
    if user.get("is_bot"):
        return False
    reply_to = _as_dict(message.get("reply_to_message"))
    reply_to_id = reply_to.get("message_id")
    reply_from = _as_dict(reply_to.get("from"))
    addressed_to_bot = bool(
        reply_from.get("is_bot")
    )
    chat = _as_dict(message.get("chat"))
    is_private = chat.get("type") == "private"
    feedback_key = store.resolve_feedback_key(
        reply_to_id if isinstance(reply_to_id, int) else None,
        _update_chat_id(update),
    )
    message_id = message.get("message_id")
    if not isinstance(message_id, int):
        return False
    inserted = store.enqueue_feedback(
        update_id=update.get("update_id") if isinstance(update.get("update_id"), int) else None,
        chat_id=_update_chat_id(update) or "", message_id=message_id,
        reply_to_id=reply_to_id if isinstance(reply_to_id, int) else None,
        feedback_key=feedback_key,
        tg_user_id=user.get("id") if isinstance(user.get("id"), int) else None,
        tg_username=_username(user),
        kind="direct_text" if addressed_to_bot or is_private else "text",
        content=text.strip(),
        message_date=message.get("date") if type(message.get("date")) is int else None,
    )
    if inserted is None:
        return True
    return True


def _username(user: dict) -> str | None:
    username = user.get("username")
    if username:
        return str(username)
    first = str(user.get("first_name") or "").strip()
    last = str(user.get("last_name") or "").strip()
    name = " ".join(x for x in (first, last) if x)
    return name or None


def _log_callback_delivery_failure(exc: Exception, context: str) -> None:
    """An expired Telegram callback is expected; its vote is already durable."""
    detail = str(exc).lower()
    if "query is too old" in detail or "query id is invalid" in detail:
        log.info("%s acknowledgment expired; stored feedback remains valid", context)
        return
    log.exception("failed to answer %s", context, exc_info=exc)


def cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Collect Telegram feedback for Job Digest")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--timeout", type=int, default=10)
    parser.add_argument(
        "--watch", action="store_true",
        help="keep long-polling so button feedback is handled immediately",
    )
    parser.add_argument("-v", "--verbose", action="store_true")
    parser.add_argument("--debounce", type=float, default=4.0)
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        log.error("TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID env vars not set")
        return 2
    store = Store(args.db)
    tg = TelegramClient(token, chat_id="")
    # requests.Session is not thread-safe. Keep long polling/callbacks and the
    # reply worker on separate persistent sessions.
    reply_tg = TelegramClient(token, chat_id="")
    config = load_config(Path(__file__).resolve().parent.parent / "config.toml")
    agent = FeedbackAgent(
        store, reply_tg, debounce_sec=args.debounce,
        model=str(config["scoring"]["final_model"]),
        codex_command=str(config["scoring"].get("command", "codex")),
    )
    if args.watch:
        lock_path = Path(args.db).resolve().parent / ".feedback-agent.lock"
        lock_file = lock_path.open("w")
        try:
            fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log.error("another feedback poller already owns %s", lock_path)
            return 3
        log.info("watching Telegram feedback for chat %s", chat_id)
        stop = threading.Event()
        worker = threading.Thread(
            target=_worker_loop, args=(agent, stop), name="feedback-agent", daemon=True
        )
        worker.start()
        while True:
            try:
                processed = _poll_once(store, tg, chat_id, args.timeout)
                if processed:
                    log.info("processed %d feedback update(s)", processed)
                if agent.restart_requested:
                    stop.set()
                    worker.join()
                    log.info("feedback code changed; exiting for supervised restart")
                    return 75
            except KeyboardInterrupt:
                stop.set()
                worker.join(timeout=5)
                log.info("feedback watcher stopped")
                return 0
            except Exception:
                log.exception("feedback poll failed; retrying in 5 seconds")
                time.sleep(5)
    processed = _poll_once(store, tg, chat_id, args.timeout)
    agent.drain_once()
    log.info("processed %d feedback update(s)", processed)
    return 0


def _poll_once(
    store: Store, tg: TelegramClient, chat_id: str, timeout: int,
) -> int:
    offset = store.get_kv_int(OFFSET_KEY, 0)
    updates = tg.get_updates(
        offset=offset or None,
        timeout=max(0, int(timeout)),
        allowed_updates=["callback_query", "message"],
    )
    processed = process_updates(store, tg, updates, chat_id=chat_id)
    deliver_due_reminders(store, tg)
    return processed


def _worker_loop(agent: FeedbackAgent, stop: threading.Event) -> None:
    while not stop.is_set():
        try:
            processed = agent.drain_once()
            if agent.restart_requested:
                return
            stop.wait(0.5 if processed else 2.0)
        except Exception:  # noqa: BLE001
            log.exception("feedback worker failed")
            stop.wait(5.0)


if __name__ == "__main__":
    sys.exit(cli())
