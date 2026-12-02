"""Durable, ordered recap delivery shared by searches and the feedback worker."""

import json
import time

from .store import InboxItem, Store
from .telegram import TelegramClient, TelegramRateLimit


def queue_digest(store: Store, chat_id: str, messages: list[dict]) -> list[InboxItem]:
    items = []
    now = int(time.time())
    # Enqueue the complete sequence atomically so a crash cannot lose its tail.
    with store._conn() as connection:
        connection.execute("BEGIN IMMEDIATE")
        for message in messages:
            content = json.dumps({**message, "previous_id": items[-1].inbox_id if items else None})
            cursor = connection.execute(
                "INSERT INTO feedback_inbox (chat_id,message_id,kind,content,created_at) "
                "VALUES (?,0,'digest_delivery',?,?)",
                (str(chat_id), content, now),
            )
            items.append(InboxItem(
                inbox_id=int(cursor.lastrowid), update_id=None, chat_id=str(chat_id),
                message_id=0, reply_to_id=None, feedback_key=None, tg_user_id=None,
                tg_username=None, kind="digest_delivery", content=content,
                status="pending", created_at=now,
            ))
        connection.commit()
    return items


def deliver_digest_part(store: Store, telegram: TelegramClient, item: InboxItem) -> bool:
    payload = json.loads(item.content)
    previous = payload.get("previous_id")
    if previous is not None and store.feedback_status(previous) != "applied":
        store.defer_feedback(item.inbox_id, "waiting for previous digest part", delay_sec=10)
        return False
    now = int(time.time())
    with store._conn() as connection:
        claimed = connection.execute(
            "UPDATE feedback_inbox SET processed_at=? WHERE inbox_id=? AND status='pending' "
            "AND (processed_at IS NULL OR processed_at<=?)",
            (now + 300, item.inbox_id, now),
        ).rowcount
    if not claimed:
        return store.feedback_status(item.inbox_id) == "applied"
    try:
        telegram.send_message(payload["text"], entities=payload["entities"], chat_id=item.chat_id,
                              defer_rate_limits=True)
    except TelegramRateLimit as exc:
        store.defer_feedback(item.inbox_id, "digest rate limited", delay_sec=exc.retry_after)
        return False
    except Exception:  # Delivery retries remain durable without invoking a model.
        store.defer_feedback(item.inbox_id, "digest delivery retry", delay_sec=60)
        return False
    store.finish_feedback(item.inbox_id, "applied", "digest delivered")
    return True
