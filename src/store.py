from __future__ import annotations

import hashlib
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse, urlunparse, parse_qsl, urlencode

from .telegram_identity import candidate_id

from .models import Job

SCHEMA = """
CREATE TABLE IF NOT EXISTS posted_jobs (
    source        TEXT NOT NULL,
    external_id   TEXT NOT NULL,
    url_canonical TEXT NOT NULL,
    title         TEXT NOT NULL,
    employer      TEXT,
    score         INTEGER,
    tg_message_id INTEGER,
    tg_chat_id    TEXT,
    feedback_key  TEXT,
    posted_to_tg_at INTEGER NOT NULL,
    PRIMARY KEY (source, external_id)
);
CREATE INDEX IF NOT EXISTS idx_posted_url ON posted_jobs(url_canonical);

CREATE TABLE IF NOT EXISTS runs (
    run_id     INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at INTEGER NOT NULL,
    ended_at   INTEGER,
    fetched    INTEGER,
    new_jobs   INTEGER,
    errors     TEXT
);

CREATE TABLE IF NOT EXISTS feedback_inbox (
    inbox_id       INTEGER PRIMARY KEY AUTOINCREMENT,
    update_id      INTEGER UNIQUE,
    chat_id        TEXT NOT NULL,
    message_id     INTEGER NOT NULL,
    reply_to_id    INTEGER,
    feedback_key   TEXT,
    tg_user_id     INTEGER,
    tg_username    TEXT,
    kind           TEXT NOT NULL,
    content        TEXT NOT NULL,
    status         TEXT NOT NULL DEFAULT 'pending',
    result         TEXT,
    created_at     INTEGER NOT NULL,
    processed_at   INTEGER
);
CREATE INDEX IF NOT EXISTS idx_feedback_inbox_status
ON feedback_inbox(status, inbox_id);

CREATE TABLE IF NOT EXISTS preference_evidence (
    evidence_id    INTEGER PRIMARY KEY AUTOINCREMENT,
    inbox_id       INTEGER,
    tg_user_id     INTEGER,
    tg_username    TEXT,
    category       TEXT NOT NULL,
    value          TEXT NOT NULL,
    polarity       INTEGER NOT NULL,
    strength       REAL NOT NULL,
    confidence     REAL NOT NULL,
    scope          TEXT NOT NULL DEFAULT 'job',
    active         INTEGER NOT NULL DEFAULT 1,
    created_at     INTEGER NOT NULL,
    FOREIGN KEY(inbox_id) REFERENCES feedback_inbox(inbox_id)
);
CREATE INDEX IF NOT EXISTS idx_preference_active
ON preference_evidence(active, category);

CREATE TABLE IF NOT EXISTS feedback_conversations (
    bot_message_id INTEGER NOT NULL,
    inbox_id       INTEGER NOT NULL,
    chat_id        TEXT NOT NULL,
    prompt         TEXT NOT NULL,
    created_at     INTEGER NOT NULL,
    PRIMARY KEY (chat_id, bot_message_id),
    FOREIGN KEY(inbox_id) REFERENCES feedback_inbox(inbox_id)
);

CREATE TABLE IF NOT EXISTS job_reminders (
    feedback_key TEXT NOT NULL,
    chat_id TEXT NOT NULL,
    message_id INTEGER NOT NULL,
    due_at INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    retry_at INTEGER NOT NULL DEFAULT 0,
    attempts INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (feedback_key, chat_id)
);
CREATE TABLE IF NOT EXISTS reminder_updates (update_id INTEGER PRIMARY KEY);

CREATE TABLE IF NOT EXISTS kv (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

_TRACKING_PARAMS = {
    "utm", "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
    "ref", "ref_src", "source", "gh_jid", "gh_src", "lever-source",
}


@dataclass(frozen=True)
class InboxItem:
    inbox_id: int
    update_id: int | None
    chat_id: str
    message_id: int
    reply_to_id: int | None
    feedback_key: str | None
    tg_user_id: int | None
    tg_username: str | None
    kind: str
    content: str
    status: str
    created_at: int
    message_date: int | None = None

    @property
    def requested_at(self) -> int:
        return self.message_date if self.message_date is not None else self.created_at


def canonical_url(url: str) -> str:
    """Normalise a URL for cross-source dedup."""
    if not url or not url.strip():
        return ""
    try:
        parts = urlparse(url.strip())
    except ValueError:
        return url
    scheme = parts.scheme.lower() or "https"
    host = parts.netloc.lower()
    path = parts.path.rstrip("/") or "/"
    kept = [
        (k, v) for k, v in parse_qsl(parts.query, keep_blank_values=False)
        if k.lower() not in _TRACKING_PARAMS
    ]
    query = urlencode(kept)
    return urlunparse((scheme, host, path, "", query, ""))


class Store:
    def __init__(self, db_path: Path | str, *, readonly: bool = False):
        self.db_path = Path(db_path)
        self.readonly = readonly
        if readonly:
            self.exists = self.db_path.exists()
            return
        self.exists = True
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        # WAL mode is persistent in the file header — set once and never again.
        with self._conn() as c:
            c.execute("PRAGMA journal_mode=WAL")
            c.executescript(SCHEMA)
            c.execute("BEGIN IMMEDIATE")
            self._migrate(c)
            c.commit()

    @contextmanager
    def _conn(self):
        if self.readonly:
            uri = f"file:{self.db_path}?mode=ro"
            conn = sqlite3.connect(uri, uri=True, isolation_level=None, timeout=30)
        else:
            conn = sqlite3.connect(str(self.db_path), isolation_level=None, timeout=30)
        conn.execute("PRAGMA foreign_keys=ON")
        try:
            yield conn
        finally:
            conn.close()

    def is_seen(self, job: Job) -> bool:
        if not self.exists:
            return False
        canonical = canonical_url(job.url)
        with self._conn() as c:
            if canonical:
                row = c.execute(
                    "SELECT 1 FROM posted_jobs WHERE source=? AND external_id=? "
                    "UNION ALL SELECT 1 FROM posted_jobs WHERE url_canonical=? LIMIT 1",
                    (job.source, job.external_id, canonical),
                ).fetchone()
            else:
                row = c.execute(
                    "SELECT 1 FROM posted_jobs WHERE source=? AND external_id=? LIMIT 1",
                    (job.source, job.external_id),
                ).fetchone()
        return row is not None

    def was_delivered(self, job: Job) -> bool:
        """Return whether this exact job was already sent to Telegram."""
        if not self.exists:
            return False
        canonical = canonical_url(job.url)
        with self._conn() as c:
            if canonical:
                row = c.execute(
                    "SELECT 1 FROM posted_jobs "
                    "WHERE tg_message_id IS NOT NULL AND "
                    "((source=? AND external_id=?) OR url_canonical=?) LIMIT 1",
                    (job.source, job.external_id, canonical),
                ).fetchone()
            else:
                row = c.execute(
                    "SELECT 1 FROM posted_jobs WHERE source=? AND external_id=? "
                    "AND tg_message_id IS NOT NULL LIMIT 1",
                    (job.source, job.external_id),
                ).fetchone()
        return row is not None

    def mark_posted(
        self,
        job: Job,
        score: int | None,
        *,
        tg_message_id: int | None = None,
        tg_chat_id: str | int | None = None,
        feedback_key: str | None = None,
    ) -> None:
        if self.readonly:
            raise RuntimeError("cannot mark jobs in read-only store")
        explicit_feedback_key = feedback_key
        feedback_key = feedback_key or job_feedback_key(job)
        with self._conn() as c:
            existing = c.execute(
                "SELECT tg_message_id, tg_chat_id, feedback_key, posted_to_tg_at, "
                "url_original, url_canonical FROM posted_jobs "
                "WHERE source=? AND external_id=?",
                (job.source, job.external_id),
            ).fetchone()
            posted_at = int(time.time())
            original_url = job.url or job.board_url or ""
            if existing:
                if tg_message_id is None and existing[0] is not None:
                    # Re-scoring an already delivered job is not a new delivery.
                    posted_at = existing[3]
                    original_url = existing[4] or existing[5]
                tg_message_id = tg_message_id if tg_message_id is not None else existing[0]
                tg_chat_id = tg_chat_id if tg_chat_id is not None else existing[1]
                if explicit_feedback_key is None:
                    feedback_key = existing[2] or feedback_key
            c.execute(
                "INSERT OR REPLACE INTO posted_jobs "
                "(source, external_id, url_canonical, title, employer, score, "
                "tg_message_id, tg_chat_id, feedback_key, posted_to_tg_at, url_original) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    job.source, job.external_id, canonical_url(job.url),
                    job.title, job.employer, score, tg_message_id,
                    str(tg_chat_id) if tg_chat_id is not None else None, feedback_key,
                    posted_at, original_url,
                ),
            )

    def start_run(self) -> int:
        if self.readonly:
            raise RuntimeError("cannot start runs in read-only store")
        with self._conn() as c:
            c.execute(
                "UPDATE runs SET ended_at=?,errors=COALESCE(errors,'run interrupted') "
                "WHERE ended_at IS NULL AND started_at<?",
                (int(time.time()), int(time.time()) - 6 * 3600),
            )
            cur = c.execute(
                "INSERT INTO runs (started_at) VALUES (?)",
                (int(time.time()),),
            )
            return cur.lastrowid

    def finish_run(self, run_id: int, *, fetched: int, new_jobs: int,
                   errors: str | None) -> None:
        if self.readonly:
            raise RuntimeError("cannot finish runs in read-only store")
        with self._conn() as c:
            c.execute(
                "UPDATE runs SET ended_at=?, fetched=?, new_jobs=?, errors=? "
                "WHERE run_id=?",
                (int(time.time()), fetched, new_jobs, errors, run_id),
            )

    def count_seen(self) -> int:
        if not self.exists:
            return 0
        with self._conn() as c:
            return c.execute("SELECT COUNT(*) FROM posted_jobs").fetchone()[0]

    def count_posted_since(self, since_ts: int) -> int:
        """Count durable Telegram posts since `since_ts`, including interrupted runs."""
        if not self.exists:
            return 0
        with self._conn() as c:
            row = c.execute(
                "SELECT COUNT(*) FROM posted_jobs "
                "WHERE tg_message_id IS NOT NULL AND posted_to_tg_at >= ?",
                (int(since_ts),),
            ).fetchone()
            return int(row[0] or 0)

    def enqueue_feedback(
        self, *, update_id: int | None, chat_id: str | int, message_id: int,
        reply_to_id: int | None, feedback_key: str | None,
        tg_user_id: int | None, tg_username: str | None, kind: str,
        content: str, message_date: int | None = None,
    ) -> int | None:
        """Durably enqueue an interaction; duplicate Telegram updates are harmless."""
        with self._conn() as c:
            cur = c.execute(
                "INSERT OR IGNORE INTO feedback_inbox "
                "(update_id,chat_id,message_id,reply_to_id,feedback_key,tg_user_id,"
                "tg_username,kind,content,created_at,message_date) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (update_id, str(chat_id), int(message_id), reply_to_id, feedback_key,
                 tg_user_id, tg_username, kind, content, int(time.time()), message_date),
            )
            return int(cur.lastrowid) if cur.rowcount else None

    def posted_job_links(
        self, *, chat_id: str, since: int, until: int,
        feedback_key: str | None = None,
    ) -> list[dict]:
        """Delivered jobs only, bounded by the request time and originating chat."""
        if not self.exists:
            return []
        with self._conn() as c:
            rows = c.execute(
                "SELECT title,employer,COALESCE(NULLIF(url_original,''),url_canonical),"
                "posted_to_tg_at FROM posted_jobs "
                "WHERE tg_message_id IS NOT NULL AND tg_chat_id=? "
                "AND posted_to_tg_at>=? AND posted_to_tg_at<=? "
                "AND (? IS NULL OR feedback_key=?) "
                "ORDER BY posted_to_tg_at,source,external_id",
                (str(chat_id), int(since), int(until), feedback_key, feedback_key),
            ).fetchall()
        result = []
        seen = set()
        for title, employer, url, posted_at in rows:
            if not url.startswith(("https://", "http://")) or url in seen:
                continue
            seen.add(url)
            result.append(dict(title=title, employer=employer, url=url, posted_at=posted_at))
        return result

    def pending_feedback(self, *, older_than: int = 0, limit: int = 20) -> list[InboxItem]:
        now = int(time.time())
        with self._conn() as c:
            rows = c.execute(
                "SELECT inbox_id,update_id,chat_id,message_id,reply_to_id,feedback_key,"
                "tg_user_id,tg_username,kind,content,status,created_at,message_date "
                "FROM feedback_inbox WHERE status='pending' AND created_at<=? "
                "AND (processed_at IS NULL OR processed_at<=?) "
                "ORDER BY inbox_id LIMIT ?",
                (int(older_than or now), now, int(limit)),
            ).fetchall()
        return [InboxItem(*row) for row in rows]

    def finish_feedback(self, inbox_id: int, status: str, result: str) -> None:
        with self._conn() as c:
            c.execute(
                "UPDATE feedback_inbox SET status=?,result=?,processed_at=? "
                "WHERE inbox_id=?",
                (status, result, int(time.time()), int(inbox_id)),
            )

    def feedback_status(self, inbox_id: int) -> str | None:
        with self._conn() as c:
            row = c.execute(
                "SELECT status FROM feedback_inbox WHERE inbox_id=?",
                (int(inbox_id),),
            ).fetchone()
        return str(row[0]) if row else None

    def defer_feedback(self, inbox_id: int, result: str, *, delay_sec: int) -> None:
        """Requeue an item later without changing its original conversation time."""
        retry_at = int(time.time()) + max(1, int(delay_sec))
        with self._conn() as c:
            c.execute(
                "UPDATE feedback_inbox SET status='pending',result=?,processed_at=? "
                "WHERE inbox_id=?",
                (result, retry_at, int(inbox_id)),
            )

    def add_preference_evidence(
        self, *, inbox_id: int | None, tg_user_id: int | None,
        tg_username: str | None, category: str, value: str, polarity: int,
        strength: float, confidence: float, scope: str,
    ) -> int:
        with self._conn() as c:
            cur = c.execute(
                "INSERT OR IGNORE INTO preference_evidence "
                "(inbox_id,tg_user_id,tg_username,category,value,polarity,strength,"
                "confidence,scope,created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (inbox_id, tg_user_id, tg_username, category, value, int(polarity),
                 float(strength), float(confidence), scope, int(time.time())),
            )
            if cur.rowcount:
                return int(cur.lastrowid)
            row = c.execute(
                "SELECT evidence_id FROM preference_evidence WHERE inbox_id=?",
                (inbox_id,),
            ).fetchone()
            return int(row[0])

    def undo_inbox_preferences(self, inbox_id: int) -> int:
        with self._conn() as c:
            cur = c.execute(
                "UPDATE preference_evidence SET active=0 WHERE inbox_id=? AND active=1",
                (int(inbox_id),),
            )
            return int(cur.rowcount)

    def resolve_feedback_key(
        self, tg_message_id: int | None, tg_chat_id: str | int | None = None,
    ) -> str | None:
        if tg_message_id is None:
            return None
        with self._conn() as c:
            if tg_chat_id is not None:
                row = c.execute(
                    "SELECT feedback_key FROM posted_jobs "
                    "WHERE tg_message_id=? AND (tg_chat_id=? OR tg_chat_id IS NULL) "
                    "ORDER BY (tg_chat_id=?) DESC, posted_to_tg_at DESC LIMIT 1",
                    (int(tg_message_id), str(tg_chat_id), str(tg_chat_id)),
                ).fetchone()
            else:
                row = c.execute(
                    "SELECT feedback_key FROM posted_jobs WHERE tg_message_id=? "
                    "ORDER BY posted_to_tg_at DESC LIMIT 1",
                    (int(tg_message_id),),
                ).fetchone()
            if row is None:
                # A reply to the bot's feedback question belongs to the same job.
                query = (
                    "SELECT i.feedback_key FROM feedback_conversations c "
                    "JOIN feedback_inbox i ON i.inbox_id=c.inbox_id "
                    "WHERE c.bot_message_id=?"
                )
                params = (int(tg_message_id),)
                if tg_chat_id is not None:
                    query += " AND c.chat_id=?"
                    params += (str(tg_chat_id),)
                row = c.execute(query, params).fetchone()
        return row[0] if row else None

    def has_written_job_feedback(self, feedback_key: str | None, tg_user_id: int) -> bool:
        """Avoid asking for a reason already given in active written feedback."""
        with self._conn() as c:
            return c.execute(
                "SELECT 1 FROM preference_evidence e "
                "JOIN feedback_inbox i ON i.inbox_id=e.inbox_id "
                "WHERE e.active=1 AND i.feedback_key=? AND i.tg_user_id=? "
                "AND i.kind IN ('text','direct_text') LIMIT 1",
                (feedback_key, tg_user_id),
            ).fetchone() is not None

    def feedback_job_label(self, feedback_key: str | None) -> str:
        if not feedback_key:
            return ""
        with self._conn() as c:
            row = c.execute(
                "SELECT title,employer,source FROM posted_jobs WHERE feedback_key=?",
                (feedback_key,),
            ).fetchone()
        if not row:
            return ""
        title, employer, source = row
        return f"{title} @ {employer or 'unknown'} ({source})"

    def record_agent_reply(
        self, *, bot_message_id: int, inbox_id: int, chat_id: str, prompt: str,
        reply_part: int = 0,
    ) -> None:
        with self._conn() as c:
            c.execute(
                "INSERT OR REPLACE INTO feedback_conversations "
                "(bot_message_id,inbox_id,chat_id,prompt,created_at,reply_part) VALUES (?,?,?,?,?,?)",
                (int(bot_message_id), int(inbox_id), str(chat_id), prompt, int(time.time()), reply_part),
            )

    def agent_reply_message_id(self, inbox_id: int, *, reply_part: int = 0) -> int | None:
        with self._conn() as c:
            row = c.execute(
                "SELECT bot_message_id FROM feedback_conversations "
                "WHERE inbox_id=? AND reply_part=? ORDER BY created_at DESC LIMIT 1",
                (int(inbox_id), reply_part),
            ).fetchone()
        return int(row[0]) if row else None

    def remove_agent_reply(self, inbox_id: int, *, reply_part: int = 0) -> None:
        with self._conn() as c:
            c.execute(
                "DELETE FROM feedback_conversations WHERE inbox_id=? AND reply_part=?",
                (int(inbox_id), reply_part),
            )

    def conversation_context(self, reply_to_id: int | None, *, chat_id: str) -> str:
        if reply_to_id is None:
            return ""
        with self._conn() as c:
            row = c.execute(
                "SELECT c.prompt,i.content,i.tg_username FROM feedback_conversations c "
                "JOIN feedback_inbox i ON i.inbox_id=c.inbox_id "
                "WHERE c.bot_message_id=? AND c.chat_id=? AND c.created_at>=?",
                (int(reply_to_id), str(chat_id), int(time.time()) - 86400),
            ).fetchone()
        if not row:
            return ""
        prompt, original, author = row
        return f"Earlier feedback from {author or 'member'}: {original}\nBot asked/reported: {prompt}"

    def recent_conversation_context(
        self, *, inbox_id: int, chat_id: str, since: int, limit: int = 6,
    ) -> str:
        """Return a small same-chat window to disambiguate noisy conversation."""
        with self._conn() as c:
            rows = c.execute(
                "SELECT i.tg_username,i.content,(SELECT c.prompt "
                "FROM feedback_conversations c WHERE c.inbox_id=i.inbox_id "
                "ORDER BY c.created_at DESC LIMIT 1) FROM feedback_inbox i "
                "WHERE i.chat_id=? AND i.inbox_id<? AND i.created_at>=? "
                "AND i.kind NOT IN ('reply_retry','reply_record_retry','digest_delivery') "
                "ORDER BY i.inbox_id DESC LIMIT ?",
                (str(chat_id), int(inbox_id), int(since), int(limit)),
            ).fetchall()
        lines: list[str] = []
        for author, content, reply in reversed(rows):
            lines.append(f"{author or 'member'}: {content}")
            if reply:
                lines.append(f"Bot: {reply}")
        return "\n".join(lines)

    def retract_reaction_evidence(
        self, *, feedback_key: str | None, tg_user_id: int | None,
        reactions: tuple[str, ...],
    ) -> int:
        """Retract earlier active reaction evidence for this person and job."""
        if not feedback_key or not reactions:
            return 0
        placeholders = ",".join("?" for _ in reactions)
        with self._conn() as c:
            cur = c.execute(
                "UPDATE preference_evidence SET active=0 WHERE active=1 AND inbox_id IN ("
                "SELECT inbox_id FROM feedback_inbox WHERE feedback_key=? "
                "AND tg_user_id IS ? AND kind='reaction' AND content IN ("
                + placeholders + "))",
                (feedback_key, tg_user_id, *reactions),
            )
            return int(cur.rowcount)

    def has_active_reaction(
        self, *, feedback_key: str | None, tg_user_id: int | None, reaction: str,
    ) -> bool:
        """Whether this member currently has this reaction selected for the job."""
        return bool(feedback_key and reaction in self.active_reactions(feedback_key, tg_user_id=tg_user_id))

    def active_reactions(
        self, feedback_key: str, *, tg_user_id: int | None = None,
    ) -> set[str]:
        """Return one member's current application and preference selections."""
        supported = {
            "applied", "love", "maybe", "no", "wrong_geo", "wrong_level",
            "wrong_field",
        }
        with self._conn() as c:
            rows = c.execute(
                "SELECT content FROM feedback_inbox WHERE feedback_key=? "
                "AND tg_user_id=? AND kind='reaction' ORDER BY inbox_id",
                (feedback_key, tg_user_id if tg_user_id is not None else candidate_id()),
            ).fetchall()
        active: dict[str, str] = {}
        for (content,) in rows:
            reaction = str(content)
            undone = reaction.removeprefix("undo_")
            group = "applied" if undone == "applied" else "preference"
            if reaction.startswith("undo_"):
                if active.get(group) == undone:
                    active.pop(group)
                continue
            if reaction in supported:
                if reaction == "no":
                    active.pop("applied", None)
                elif reaction == "applied" and active.get("preference") == "no":
                    active.pop("preference", None)
                active[group] = reaction
        return set(active.values())

    def preference_context(self, limit: int = 80) -> str:
        """Compact evidence summary for scorers; the candidate's direct evidence weighs most."""
        with self._conn() as c:
            rows = c.execute(
                "SELECT tg_user_id,tg_username,category,value,polarity,strength,"
                "confidence,scope FROM preference_evidence WHERE active=1 "
                "ORDER BY evidence_id DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
        if not rows:
            return ""
        lines = []
        for uid, name, category, value, polarity, strength, confidence, scope in rows:
            author = "The candidate" if uid == candidate_id() else (name or f"user {uid}")
            sign = "likes" if polarity > 0 else "avoids"
            lines.append(
                f"- {author} {sign} {category}={value} "
                f"(strength {strength:g}, confidence {confidence:g}, scope {scope})"
            )
        return "\n".join(lines)

    def get_kv_int(self, key: str, default: int = 0) -> int:
        if not self.exists:
            return default
        with self._conn() as c:
            row = c.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        if row is None:
            return default
        try:
            return int(row[0])
        except (TypeError, ValueError):
            return default

    def set_kv_int(self, key: str, value: int) -> None:
        if self.readonly:
            raise RuntimeError("cannot update kv in read-only store")
        with self._conn() as c:
            c.execute(
                "INSERT OR REPLACE INTO kv (key, value) VALUES (?, ?)",
                (key, str(int(value))),
            )

    def _migrate(self, c: sqlite3.Connection) -> None:
        inbox_cols = {row[1] for row in c.execute("PRAGMA table_info(feedback_inbox)")}
        if "message_date" not in inbox_cols:
            c.execute("ALTER TABLE feedback_inbox ADD COLUMN message_date INTEGER")
        reply_cols = {row[1] for row in c.execute("PRAGMA table_info(feedback_conversations)")}
        if "reply_part" not in reply_cols:
            c.execute("ALTER TABLE feedback_conversations ADD COLUMN reply_part INTEGER NOT NULL DEFAULT 0")
        reply_pk = {row[1] for row in c.execute("PRAGMA table_info(feedback_conversations)") if row[5]}
        if reply_pk != {"chat_id", "bot_message_id"}:
            c.execute("ALTER TABLE feedback_conversations RENAME TO feedback_conversations_legacy")
            c.execute(
                "CREATE TABLE feedback_conversations (bot_message_id INTEGER NOT NULL, "
                "inbox_id INTEGER NOT NULL, chat_id TEXT NOT NULL, prompt TEXT NOT NULL, "
                "created_at INTEGER NOT NULL, reply_part INTEGER NOT NULL DEFAULT 0, "
                "PRIMARY KEY (chat_id,bot_message_id), "
                "FOREIGN KEY(inbox_id) REFERENCES feedback_inbox(inbox_id))"
            )
            c.execute("INSERT INTO feedback_conversations SELECT bot_message_id,inbox_id,chat_id,"
                      "prompt,created_at,reply_part FROM feedback_conversations_legacy")
            c.execute("DROP TABLE feedback_conversations_legacy")
        cols = {row[1] for row in c.execute("PRAGMA table_info(posted_jobs)").fetchall()}
        if "url_original" not in cols:
            # Existing records retain their canonical URL as a legacy fallback.
            c.execute("ALTER TABLE posted_jobs ADD COLUMN url_original TEXT")
        if "tg_message_id" not in cols:
            c.execute("ALTER TABLE posted_jobs ADD COLUMN tg_message_id INTEGER")
        if "feedback_key" not in cols:
            c.execute("ALTER TABLE posted_jobs ADD COLUMN feedback_key TEXT")
        if "tg_chat_id" not in cols:
            c.execute("ALTER TABLE posted_jobs ADD COLUMN tg_chat_id TEXT")
        c.execute("CREATE INDEX IF NOT EXISTS idx_posted_feedback_key ON posted_jobs(feedback_key)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_posted_tg_message ON posted_jobs(tg_message_id)")
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_posted_tg_chat_message "
            "ON posted_jobs(tg_chat_id,tg_message_id)"
        )
        # One Telegram item must contribute at most one preference, even if the
        # worker dies after the insert but before marking the inbox item done.
        c.execute(
            "DELETE FROM preference_evidence WHERE inbox_id IS NOT NULL "
            "AND evidence_id NOT IN (SELECT MAX(evidence_id) "
            "FROM preference_evidence WHERE inbox_id IS NOT NULL GROUP BY inbox_id)"
        )
        c.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_preference_one_per_inbox "
            "ON preference_evidence(inbox_id) WHERE inbox_id IS NOT NULL"
        )


def job_feedback_key(job: Job) -> str:
    raw = f"{job.source}\0{job.external_id}\0{canonical_url(job.url)}"
    return hashlib.blake2s(raw.encode("utf-8"), digest_size=8).hexdigest()
