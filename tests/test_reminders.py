from datetime import datetime
from zoneinfo import ZoneInfo

from src.reminders import deliver_due_reminders, reminder_time, reminder_label
from src.store import Store, job_feedback_key
from src.models import Job
from src.telegram_feedback import process_updates


class Telegram:
    def __init__(self):
        self.sent, self.answers, self.edits = [], [], []
        self.fail = False
        self.edit_ids = []

    def send_message(self, text, **kwargs):
        if self.fail:
            raise RuntimeError('offline')
        self.sent.append((text, kwargs))
        return {'message_id': 900}

    def answer_callback_query(self, key, **kwargs):
        self.answers.append(kwargs['text'])

    def edit_message_reply_markup(self, chat, message, **kwargs):
        self.edits.append(kwargs['reply_markup'])
        self.edit_ids.append(message)


def setup(tmp_path):
    store = Store(tmp_path / 'state.db')
    job = Job('test', '1', 'Lead', 'Company', 'Rome', False, 'https://example.com/job', None, None, '')
    key = job_feedback_key(job)
    store.mark_posted(job, score=8, tg_message_id=100, tg_chat_id=-1, feedback_key=key)
    return store, key, Telegram()


def click(key, action, update=1, user=100001):
    return {'update_id': update, 'callback_query': {'id': str(update), 'data': f'rem:{key}:{action}',
        'from': {'id': user}, 'message': {'message_id': 100, 'chat': {'id': -1}}}}


def test_picker_back_and_unauthorized_do_not_schedule(tmp_path):
    store, key, tg = setup(tmp_path)
    for action, user in [('choose', 100001), ('back', 100001), ('tomorrow', 123)]:
        process_updates(store, tg, [click(key, action, user=user)], chat_id=-1)
        assert reminder_label(store, key, '-1') is None
    assert tg.edits[0]['inline_keyboard'][0][0]['text'] == 'Tomorrow · 09:00'
    assert tg.edits[1]['inline_keyboard'][0][1]['text'] == 'Remind me later'


def test_schedule_survives_restart_deduplicates_and_delivers_once(tmp_path, monkeypatch):
    store, key, tg = setup(tmp_path)
    now = 1000
    monkeypatch.setattr('src.reminders.reminder_time', lambda choice: now + 100)
    process_updates(store, tg, [click(key, 'tomorrow')], chat_id=-1)
    now = 2000
    process_updates(store, tg, [click(key, 'tomorrow')], chat_id=-1)
    with store._conn() as c:
        assert c.execute('select due_at from job_reminders').fetchone()[0] == 1100
    monkeypatch.setattr('src.reminders.time.time', lambda: 1200)
    store = Store(tmp_path / 'state.db')
    deliver_due_reminders(store, tg)
    deliver_due_reminders(store, tg)
    assert len(tg.sent) == 1
    assert tg.sent[0][1]['reply_to_message_id'] == 100
    assert reminder_label(store, key, '-1') is None
    assert store.preference_context() == ''
    assert store.resolve_feedback_key(900, -1) == key


def test_delivery_retries_and_cancellation_stops_it(tmp_path, monkeypatch):
    store, key, tg = setup(tmp_path)
    monkeypatch.setattr('src.reminders.reminder_time', lambda choice: 100)
    monkeypatch.setattr('src.reminders.time.time', lambda: 200)
    process_updates(store, tg, [click(key, 'week')], chat_id=-1)
    tg.fail = True
    deliver_due_reminders(store, tg)
    with store._conn() as c:
        assert c.execute('select status,retry_at from job_reminders').fetchone() == ('pending', 260)
    process_updates(store, tg, [click(key, 'cancel', update=2)], chat_id=-1)
    tg.fail = False
    monkeypatch.setattr('src.reminders.time.time', lambda: 300)
    deliver_due_reminders(store, tg)
    assert tg.sent == []


def test_applied_and_no_cancel_reminders(tmp_path, monkeypatch):
    store, key, tg = setup(tmp_path)
    for i, action in enumerate(('applied', 'no')):
        process_updates(store, tg, [click(key, 'tomorrow', update=i*2+1)], chat_id=-1)
        update = click(key, action, update=i*2+2)
        update['callback_query']['data'] = f'fb:{key}:{action}'
        process_updates(store, tg, [update], chat_id=-1)
        assert reminder_label(store, key, '-1') is None
        assert store.active_reactions(key) == {action}
        update['update_id'] += 10
        process_updates(store, tg, [update], chat_id=-1)
        assert store.active_reactions(key) == set()


def test_calendar_day_choices_respect_daylight_saving():
    zone = ZoneInfo('Europe/Rome')
    now = datetime(2026, 10, 24, 23, 30, tzinfo=zone)
    due = datetime.fromtimestamp(reminder_time('tomorrow', now), zone)
    assert (due.day, due.hour, due.utcoffset().total_seconds()) == (25, 9, 3600)


def test_expired_unauthorized_callback_does_not_block_later_updates(tmp_path):
    store, key, tg = setup(tmp_path)
    def expired(*args, **kwargs):
        raise RuntimeError("query is too old")
    tg.answer_callback_query = expired
    assert process_updates(store, tg, [click(key, "tomorrow", user=123)], chat_id=-1) == 1
    assert store.get_kv_int("telegram_feedback_update_offset") == 2
    assert reminder_label(store, key, '-1') is None


def test_reaction_on_reminder_updates_original_card_too(tmp_path, monkeypatch):
    from src.format import job_keyboard
    store, key, tg = setup(tmp_path)
    monkeypatch.setattr('src.reminders.reminder_time', lambda choice: 100)
    monkeypatch.setattr('src.reminders.time.time', lambda: 200)
    process_updates(store, tg, [click(key, 'tomorrow')], chat_id=-1)
    deliver_due_reminders(store, tg)
    tg.edits.clear()
    tg.edit_ids.clear()
    update = click(key, 'applied', update=2)
    update['callback_query']['data'] = f'fb:{key}:applied'
    update['callback_query']['message']['message_id'] = 900
    update['callback_query']['message']['reply_markup'] = job_keyboard(key, 'https://example.com/job')
    process_updates(store, tg, [update], chat_id=-1)
    assert set(tg.edit_ids) == {100, 900}
    assert all(k['inline_keyboard'][1][0]['text'] == 'Applied ✓' for k in tg.edits)
