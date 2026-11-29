"""SQLite schema + tiny helpers.

Single DB file shared by: main bot process, scheduler, and the self-MCP
subprocess that cursor-agent spawns. SQLite WAL mode handles concurrent
writers fine for this tiny workload.
"""
from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterator

_SCHEMA = """
CREATE TABLE IF NOT EXISTS threads (
    thread_ts    TEXT PRIMARY KEY,
    chat_id      TEXT NOT NULL,
    last_poll_ts TEXT NOT NULL DEFAULT '0',
    last_activity TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    created_at   TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_threads_last_activity
    ON threads(last_activity);

CREATE TABLE IF NOT EXISTS processed_messages (
    ts TEXT PRIMARY KEY,
    processed_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS bot_posted (
    ts TEXT PRIMARY KEY,
    posted_at TEXT DEFAULT CURRENT_TIMESTAMP
);

-- Separate dedup table for the PR auto-approve trigger. Kept apart from
-- processed_messages because the trigger runs independently of the agent
-- dispatch path (different ts ownership, different security model).
CREATE TABLE IF NOT EXISTS pr_trigger_processed (
    ts TEXT PRIMARY KEY,
    processed_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS scheduled_tasks (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    schedule     TEXT NOT NULL,          -- ISO datetime or 'cron:<expr>'
    prompt       TEXT NOT NULL,
    description  TEXT,
    status       TEXT NOT NULL DEFAULT 'pending', -- pending|registered|cancelled|done
    silent       INTEGER NOT NULL DEFAULT 0,      -- 1 = don't auto-post result to #uri-assistant
    target_chat_jid TEXT,                         -- WhatsApp group JID to deliver to; NULL = Slack
    created_at   TEXT DEFAULT CURRENT_TIMESTAMP,
    last_run_at  TEXT
);

CREATE INDEX IF NOT EXISTS idx_scheduled_tasks_status
    ON scheduled_tasks(status);

-- One row per WhatsApp chat the bot listens to (currently only the
-- 'עוזר אישי' group). Stores the cursor-agent session id so replies in the
-- same chat resume the same chat, plus a watermark to avoid scanning
-- already-seen messages on every poll.
CREATE TABLE IF NOT EXISTS whatsapp_sessions (
    chat_jid           TEXT PRIMARY KEY,
    chat_id            TEXT,                  -- cursor-agent session id; NULL = next msg starts fresh
    session_started_at TEXT,                  -- ISO ts when current chat_id was minted
    last_seen_ts       TEXT NOT NULL,         -- ISO ts of the latest message we've evaluated
    created_at         TEXT DEFAULT CURRENT_TIMESTAMP
);

-- Per-message dedup. Bridge persists outgoing replies into the same
-- messages.db with is_from_me=1, so without this we'd echo our own replies
-- if the agent ever responded with text starting with the trigger prefix.
CREATE TABLE IF NOT EXISTS whatsapp_processed (
    msg_id       TEXT PRIMARY KEY,
    chat_jid     TEXT NOT NULL,
    processed_at TEXT DEFAULT CURRENT_TIMESTAMP
);

-- PRs that have been approved by the bot via the Slack-message trigger.
-- Used by bot.auto_approve_sweeper to re-approve after GitHub branch
-- protection dismisses a stale approval on a new push. A row here means
-- "User (or someone in #uri-assistant) explicitly opted this PR into
-- auto-approval at some point" - the sweeper keeps re-approving until
-- the PR closes/merges (rows removed) or someone manually cancels.
CREATE TABLE IF NOT EXISTS auto_approve_tracked_prs (
    owner       TEXT NOT NULL,
    repo        TEXT NOT NULL,
    number      INTEGER NOT NULL,
    last_sha    TEXT NOT NULL,
    tracked_at  TEXT DEFAULT CURRENT_TIMESTAMP,
    last_reapprove_at TEXT,
    PRIMARY KEY (owner, repo, number)
);
"""


class DB:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()
        self._ensure()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=10.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def _ensure(self) -> None:
        with self._connect() as conn:
            conn.executescript(_SCHEMA)
            cols = {r[1] for r in conn.execute("PRAGMA table_info(scheduled_tasks)").fetchall()}
            if "silent" not in cols:
                conn.execute(
                    "ALTER TABLE scheduled_tasks ADD COLUMN silent INTEGER NOT NULL DEFAULT 0"
                )
            if "target_chat_jid" not in cols:
                conn.execute(
                    "ALTER TABLE scheduled_tasks ADD COLUMN target_chat_jid TEXT"
                )

    @contextmanager
    def conn(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            conn = self._connect()
            try:
                yield conn
            finally:
                conn.close()

    # --- threads ---

    def get_chat_id(self, thread_ts: str) -> str | None:
        with self.conn() as c:
            row = c.execute(
                "SELECT chat_id FROM threads WHERE thread_ts=?", (thread_ts,)
            ).fetchone()
            return row["chat_id"] if row else None

    def set_chat_id(self, thread_ts: str, chat_id: str) -> None:
        with self.conn() as c:
            c.execute(
                """INSERT INTO threads(thread_ts, chat_id, last_poll_ts, last_activity)
                   VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                   ON CONFLICT(thread_ts) DO UPDATE SET
                       chat_id=excluded.chat_id,
                       last_activity=CURRENT_TIMESTAMP""",
                (thread_ts, chat_id, thread_ts),
            )

    def touch_thread(self, thread_ts: str, last_seen_ts: str | None = None) -> None:
        with self.conn() as c:
            if last_seen_ts is not None:
                c.execute(
                    """UPDATE threads
                       SET last_poll_ts = MAX(last_poll_ts, ?),
                           last_activity = CURRENT_TIMESTAMP
                       WHERE thread_ts=?""",
                    (last_seen_ts, thread_ts),
                )
            else:
                c.execute(
                    "UPDATE threads SET last_activity=CURRENT_TIMESTAMP WHERE thread_ts=?",
                    (thread_ts,),
                )

    def active_threads(self, max_age_hours: int = 24) -> list[sqlite3.Row]:
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=max_age_hours)).strftime(
            "%Y-%m-%d %H:%M:%S"
        )
        with self.conn() as c:
            return list(c.execute(
                "SELECT * FROM threads WHERE last_activity >= ? ORDER BY last_activity DESC",
                (cutoff,),
            ).fetchall())

    # --- message dedup ---

    def is_processed(self, ts: str) -> bool:
        with self.conn() as c:
            row = c.execute(
                "SELECT 1 FROM processed_messages WHERE ts=?", (ts,)
            ).fetchone()
            return row is not None

    def mark_processed(self, ts: str) -> None:
        with self.conn() as c:
            c.execute(
                "INSERT OR IGNORE INTO processed_messages(ts) VALUES (?)", (ts,)
            )

    def is_pr_trigger_processed(self, ts: str) -> bool:
        with self.conn() as c:
            row = c.execute(
                "SELECT 1 FROM pr_trigger_processed WHERE ts=?", (ts,)
            ).fetchone()
            return row is not None

    def mark_pr_trigger_processed(self, ts: str) -> None:
        with self.conn() as c:
            c.execute(
                "INSERT OR IGNORE INTO pr_trigger_processed(ts) VALUES (?)", (ts,)
            )

    def is_bot_posted(self, ts: str) -> bool:
        with self.conn() as c:
            row = c.execute(
                "SELECT 1 FROM bot_posted WHERE ts=?", (ts,)
            ).fetchone()
            return row is not None

    def mark_bot_posted(self, ts: str) -> None:
        with self.conn() as c:
            c.execute(
                "INSERT OR IGNORE INTO bot_posted(ts) VALUES (?)", (ts,)
            )

    # --- scheduled tasks ---

    def add_scheduled(
        self,
        schedule: str,
        prompt: str,
        description: str | None,
        silent: bool = False,
        target_chat_jid: str | None = None,
    ) -> int:
        with self.conn() as c:
            cur = c.execute(
                "INSERT INTO scheduled_tasks(schedule, prompt, description, silent, "
                "target_chat_jid) VALUES (?, ?, ?, ?, ?)",
                (schedule, prompt, description, 1 if silent else 0, target_chat_jid),
            )
            return int(cur.lastrowid)

    def list_scheduled(self, include_done: bool = False) -> list[sqlite3.Row]:
        query = "SELECT * FROM scheduled_tasks"
        if not include_done:
            query += " WHERE status != 'done' AND status != 'cancelled'"
        query += " ORDER BY id"
        with self.conn() as c:
            return list(c.execute(query).fetchall())

    def list_pending(self) -> list[sqlite3.Row]:
        with self.conn() as c:
            return list(c.execute(
                "SELECT * FROM scheduled_tasks WHERE status='pending' ORDER BY id"
            ).fetchall())

    def list_active(self) -> list[sqlite3.Row]:
        """Tasks the scheduler should keep alive in APScheduler memory.

        Includes both `pending` (never registered) and `registered` (was
        registered in a previous process; in-memory APScheduler state is lost
        on bot restart, so the new process needs to re-register them).
        Excludes `done`/`cancelled`. One-shot tasks self-transition to `done`
        in `_run_scheduled` after they fire.
        """
        with self.conn() as c:
            return list(c.execute(
                "SELECT * FROM scheduled_tasks "
                "WHERE status IN ('pending','registered') ORDER BY id"
            ).fetchall())

    def mark_registered(self, task_id: int) -> None:
        with self.conn() as c:
            c.execute(
                "UPDATE scheduled_tasks SET status='registered' WHERE id=?",
                (task_id,),
            )

    def mark_done(self, task_id: int) -> None:
        with self.conn() as c:
            c.execute(
                "UPDATE scheduled_tasks SET status='done', last_run_at=CURRENT_TIMESTAMP WHERE id=?",
                (task_id,),
            )

    def touch_ran(self, task_id: int) -> None:
        with self.conn() as c:
            c.execute(
                "UPDATE scheduled_tasks SET last_run_at=CURRENT_TIMESTAMP WHERE id=?",
                (task_id,),
            )

    def cancel(self, task_id: int) -> bool:
        with self.conn() as c:
            cur = c.execute(
                "UPDATE scheduled_tasks SET status='cancelled' WHERE id=? AND status IN ('pending','registered')",
                (task_id,),
            )
            return cur.rowcount > 0

    # --- whatsapp listener ---

    def get_wa_session(self, chat_jid: str) -> sqlite3.Row | None:
        with self.conn() as c:
            return c.execute(
                "SELECT chat_jid, chat_id, session_started_at, last_seen_ts "
                "FROM whatsapp_sessions WHERE chat_jid=?",
                (chat_jid,),
            ).fetchone()

    def init_wa_session(self, chat_jid: str, last_seen_ts: str) -> None:
        """Create the row on first poll. last_seen_ts becomes the watermark
        new messages must be strictly greater than to be considered."""
        with self.conn() as c:
            c.execute(
                "INSERT OR IGNORE INTO whatsapp_sessions(chat_jid, chat_id, "
                "session_started_at, last_seen_ts) VALUES (?, NULL, NULL, ?)",
                (chat_jid, last_seen_ts),
            )

    def set_wa_chat_id(
        self, chat_jid: str, chat_id: str, session_started_at: str
    ) -> None:
        with self.conn() as c:
            c.execute(
                "UPDATE whatsapp_sessions SET chat_id=?, session_started_at=? "
                "WHERE chat_jid=?",
                (chat_id, session_started_at, chat_jid),
            )

    def clear_wa_chat_id(self, chat_jid: str) -> None:
        with self.conn() as c:
            c.execute(
                "UPDATE whatsapp_sessions SET chat_id=NULL, session_started_at=NULL "
                "WHERE chat_jid=?",
                (chat_jid,),
            )

    def bump_wa_last_seen(self, chat_jid: str, last_seen_ts: str) -> None:
        """Monotonic — never moves the watermark backwards even if called
        out of order (e.g. processing an older message after a newer one)."""
        with self.conn() as c:
            c.execute(
                "UPDATE whatsapp_sessions SET last_seen_ts = MAX(last_seen_ts, ?) "
                "WHERE chat_jid=?",
                (last_seen_ts, chat_jid),
            )

    def is_wa_processed(self, msg_id: str) -> bool:
        with self.conn() as c:
            return c.execute(
                "SELECT 1 FROM whatsapp_processed WHERE msg_id=?", (msg_id,)
            ).fetchone() is not None

    def mark_wa_processed(self, msg_id: str, chat_jid: str) -> None:
        with self.conn() as c:
            c.execute(
                "INSERT OR IGNORE INTO whatsapp_processed(msg_id, chat_jid) "
                "VALUES (?, ?)",
                (msg_id, chat_jid),
            )

    # --- auto-approve tracked PRs ---

    def track_pr_approval(
        self, owner: str, repo: str, number: int, sha: str,
    ) -> None:
        """Persist that we just approved this PR. Idempotent — re-running
        bumps `last_sha` + `last_reapprove_at` so the sweeper has a fresh
        watermark and we can tell from the DB when a PR was last re-approved.
        """
        with self.conn() as c:
            c.execute(
                """INSERT INTO auto_approve_tracked_prs(
                       owner, repo, number, last_sha, last_reapprove_at
                   ) VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)
                   ON CONFLICT(owner, repo, number) DO UPDATE SET
                       last_sha = excluded.last_sha,
                       last_reapprove_at = CURRENT_TIMESTAMP""",
                (owner.lower(), repo.lower(), int(number), sha),
            )

    def list_tracked_prs(self) -> list[sqlite3.Row]:
        with self.conn() as c:
            return list(c.execute(
                "SELECT owner, repo, number, last_sha, tracked_at, "
                "last_reapprove_at FROM auto_approve_tracked_prs "
                "ORDER BY owner, repo, number"
            ).fetchall())

    def untrack_pr(self, owner: str, repo: str, number: int) -> None:
        with self.conn() as c:
            c.execute(
                "DELETE FROM auto_approve_tracked_prs "
                "WHERE owner=? AND repo=? AND number=?",
                (owner.lower(), repo.lower(), int(number)),
            )
