"""One-shot job reminders, handled by the poller independently of model work."""
from datetime import datetime, timedelta
import logging
import time
from zoneinfo import ZoneInfo

from .format import job_keyboard

log = logging.getLogger(__name__)
ZONE = ZoneInfo("Europe/Rome")


def reminder_time(choice: str, now: datetime | None = None) -> int:
    local = (now or datetime.now(ZONE)).astimezone(ZONE)
    day = local.date() + timedelta(days=1 if choice == "tomorrow" else 7)
    return int(datetime(day.year, day.month, day.day, 9, tzinfo=ZONE).timestamp())


def job_details(store, key, chat):
    with store._conn() as c:
        return c.execute(
            "SELECT title,employer,url_canonical FROM posted_jobs "
            "WHERE feedback_key=? AND tg_chat_id=? AND tg_message_id IS NOT NULL LIMIT 1",
            (key, str(chat)),
        ).fetchone()


def cancel_reminder(store, key, chat):
    with store._conn() as c:
        c.execute("UPDATE job_reminders SET status='cancelled' WHERE feedback_key=? AND chat_id=?",
                  (key, str(chat)))


def reminder_label(store, key, chat):
    with store._conn() as c:
        row = c.execute(
            "SELECT due_at FROM job_reminders WHERE feedback_key=? AND chat_id=? AND status='pending'",
            (key, str(chat)),
        ).fetchone()
    return datetime.fromtimestamp(row[0], ZONE).strftime("%d %b, %H:%M ✓") if row else None


def _answer(tg, callback_id, text):
    try:
        tg.answer_callback_query(callback_id, text=text)
    except Exception:
        log.exception("reminder confirmation failed")


def handle_reminder(store, tg, update, *, candidate_id):
    callback = update.get("callback_query") or {}
    data = str(callback.get("data") or "")
    if not data.startswith("rem:"):
        return False
    if (callback.get("from") or {}).get("id") != candidate_id:
        _answer(tg, callback["id"], text="Only the candidate can set job reminders.")
        return True
    parts = data.split(":")
    if len(parts) != 3 or parts[2] not in {"choose", "tomorrow", "week", "cancel", "back"}:
        _answer(tg, callback["id"], text="This reminder button is unavailable.")
        return True
    _, key, choice = parts
    msg = callback.get("message") or {}
    chat = str((msg.get("chat") or {}).get("id"))
    job = job_details(store, key, chat)
    if not job:
        _answer(tg, callback["id"], text="This job is no longer available.")
        return True
    if choice in {"choose", "tomorrow", "week"} and store.active_reactions(key) & {"applied", "no"}:
        _answer(tg, callback["id"], text="Clear Applied or No thanks first by tapping it again.")
        return True
    label = reminder_label(store, key, chat)
    confirmation = "Choose a time (Italian time)."
    if choice in {"tomorrow", "week", "cancel"}:
        # Persist the schedule and update deduplication together before acknowledging.
        with store._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            inserted = c.execute("INSERT OR IGNORE INTO reminder_updates VALUES (?)",
                                 (int(update["update_id"]),)).rowcount
            if inserted and choice == "cancel":
                c.execute("UPDATE job_reminders SET status='cancelled' WHERE feedback_key=? AND chat_id=?",
                          (key, chat))
            elif inserted:
                c.execute(
                    "INSERT INTO job_reminders(feedback_key,chat_id,message_id,due_at) VALUES (?,?,?,?) "
                    "ON CONFLICT(feedback_key,chat_id) DO UPDATE SET message_id=excluded.message_id,"
                    "due_at=excluded.due_at,status='pending',retry_at=0,attempts=0",
                    (key, chat, msg["message_id"], reminder_time(choice)),
                )
            c.commit()
        label = reminder_label(store, key, chat)
        confirmation = f"Reminder set: {label.removesuffix(' ✓')} (Italian time)." if label else "Reminder cancelled."
    keyboard = job_keyboard(key, job[2], store.active_reactions(key), label)
    if choice == "choose":
        keyboard = {"inline_keyboard": [
            [{"text": "Tomorrow · 09:00", "callback_data": f"rem:{key}:tomorrow"},
             {"text": "In one week · 09:00", "callback_data": f"rem:{key}:week"}],
            *([[{"text": "Cancel reminder", "callback_data": f"rem:{key}:cancel"}]] if label else []),
            [{"text": "Back", "callback_data": f"rem:{key}:back"}],
        ]}
    elif choice == "back":
        confirmation = "Reminder unchanged." if label else "No reminder set."
    # Callback expiry or markup failures must not erase a saved reminder.
    _answer(tg, callback["id"], text=confirmation)
    try:
        tg.edit_message_reply_markup(chat, msg["message_id"], reply_markup=keyboard)
    except Exception:
        log.exception("reminder keyboard update failed")
    return True


def refresh_job_keyboards(store, tg, key, chat, current_message):
    job = job_details(store, key, chat)
    if not job:
        return False
    with store._conn() as c:
        rows = c.execute(
            "SELECT tg_message_id FROM posted_jobs WHERE feedback_key=? AND tg_chat_id=? "
            "UNION SELECT c.bot_message_id FROM feedback_conversations c "
            "JOIN feedback_inbox i ON i.inbox_id=c.inbox_id "
            "WHERE i.feedback_key=? AND c.chat_id=? AND i.kind='reminder'",
            (key, str(chat), key, str(chat)),
        ).fetchall()
    keyboard = job_keyboard(key, job[2], store.active_reactions(key), reminder_label(store, key, chat))
    for message_id in {current_message, *(row[0] for row in rows)} - {None}:
        try:
            tg.edit_message_reply_markup(chat, message_id, reply_markup=keyboard)
        except Exception as exc:
            if "message is not modified" not in str(exc).lower():
                log.exception("job action state update failed")
    return True


def deliver_due_reminders(store, tg):
    now = int(time.time())
    with store._conn() as c:
        rows = c.execute(
            "SELECT feedback_key,chat_id,message_id,attempts FROM job_reminders "
            "WHERE status='pending' AND due_at<=? AND retry_at<=? LIMIT 10", (now, now),
        ).fetchall()
    for key, chat, message_id, attempts in rows:
        if store.active_reactions(key) & {"applied", "no"}:
            cancel_reminder(store, key, chat)
            continue
        job = job_details(store, key, chat)
        if not job:
            cancel_reminder(store, key, chat)
            continue
        try:
            result = tg.send_message(
                f"Your reminder: {job[0]} at {job[1] or 'this employer'}.\nStill interested?",
                chat_id=chat, parse_mode="", reply_to_message_id=message_id,
                reply_markup=job_keyboard(key, job[2], store.active_reactions(key)),
            )
        except Exception:
            log.exception("job reminder delivery failed")
            with store._conn() as c:
                c.execute("UPDATE job_reminders SET attempts=attempts+1,retry_at=? WHERE feedback_key=? AND chat_id=?",
                          (now + min(3600, 60 * 2 ** min(attempts, 6)), key, chat))
            continue
        with store._conn() as c:
            c.execute("UPDATE job_reminders SET status='delivered' WHERE feedback_key=? AND chat_id=?", (key, chat))
        if isinstance(result, dict) and isinstance(result.get("message_id"), int):
            inbox_id = store.enqueue_feedback(
                update_id=None, chat_id=chat, message_id=message_id,
                reply_to_id=None, feedback_key=key, tg_user_id=None,
                tg_username=None, kind="reminder", content="Scheduled job reminder",
            )
            store.finish_feedback(inbox_id, "applied", "reminder delivered")
            store.record_agent_reply(bot_message_id=result["message_id"], inbox_id=inbox_id,
                                     chat_id=chat, prompt="Scheduled job reminder")
        try:
            tg.edit_message_reply_markup(chat, message_id, reply_markup=job_keyboard(key, job[2], store.active_reactions(key)))
        except Exception:
            log.exception("delivered reminder keyboard update failed")
