#!/usr/bin/env python3
"""Saturday 18:00 task note for the shared WhatsApp group (the parents).

Reads the personal Notion workspace (NOTION_PERSONAL_TOKEN), drops anything
snoozed through today, and sends one message. If the integration cannot see
any pages, it exits quietly instead of texting the group.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import sys
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path("/opt/assistant")
if str(ROOT) not in sys.path and ROOT.exists():
    sys.path.insert(0, str(ROOT))
else:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bot.task_reminder import (  # noqa: E402
    is_snoozed,
    load_memory,
    propose,
    remember_digest,
    render_message,
    tasks_from_blocks,
    tasks_from_pages,
)

IL = ZoneInfo("Asia/Jerusalem")
SHARED_GROUP = "עוזר אישי"
log = logging.getLogger("daily_tasks_whatsapp")


def _notion(token: str, path: str, payload: dict | None = None) -> dict:
    data = None if payload is None else json.dumps(payload).encode()
    req = urllib.request.Request(
        "https://api.notion.com/v1" + path,
        data=data,
        headers={
            "Authorization": f"Bearer {token}",
            "Notion-Version": "2022-06-28",
            "Content-Type": "application/json",
        },
        method="POST" if payload is not None else "GET",
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode())


def _search_pages(token: str) -> list[dict]:
    pages: list[dict] = []
    cursor = None
    for _ in range(8):
        body: dict = {
            "page_size": 25,
            "filter": {"value": "page", "property": "object"},
            "sort": {"direction": "descending", "timestamp": "last_edited_time"},
        }
        if cursor:
            body["start_cursor"] = cursor
        data = _notion(token, "/search", body)
        pages.extend(data.get("results") or [])
        if not data.get("has_more"):
            break
        cursor = data.get("next_cursor")
    return pages


def _search_databases(token: str) -> list[str]:
    ids: list[str] = []
    data = _notion(token, "/search", {
        "page_size": 20,
        "filter": {"value": "database", "property": "object"},
    })
    for db in data.get("results") or []:
        if db.get("id"):
            ids.append(db["id"])
    return ids


def _query_database(token: str, database_id: str) -> list[dict]:
    rows: list[dict] = []
    cursor = None
    for _ in range(4):
        body: dict = {"page_size": 25}
        if cursor:
            body["start_cursor"] = cursor
        try:
            data = _notion(token, f"/databases/{database_id}/query", body)
        except urllib.error.HTTPError as e:
            log.info("database query %s", e.code)
            return rows
        rows.extend(data.get("results") or [])
        if not data.get("has_more"):
            break
        cursor = data.get("next_cursor")
    return rows


def _block_children(token: str, block_id: str) -> list[dict]:
    blocks: list[dict] = []
    cursor = None
    for _ in range(6):
        path = f"/blocks/{block_id}/children?page_size=100"
        if cursor:
            path += "&start_cursor=" + cursor
        data = _notion(token, path)
        blocks.extend(data.get("results") or [])
        if not data.get("has_more"):
            break
        cursor = data.get("next_cursor")
    return blocks


def fetch_open_tasks(token: str) -> list:
    pages = _search_pages(token)
    for database_id in _search_databases(token):
        pages.extend(_query_database(token, database_id))
    tasks = tasks_from_pages(pages)
    seen = {task.page_id for task in tasks}
    # The personal list is often a page of checkboxes, not a database.
    for page in pages[:25]:
        page_id = page.get("id")
        if not page_id:
            continue
        try:
            blocks = _block_children(token, page_id)
        except urllib.error.HTTPError as e:
            log.info("blocks %s", e.code)
            continue
        for task in tasks_from_blocks(blocks):
            if task.page_id in seen:
                continue
            seen.add(task.page_id)
            tasks.append(task)
    return tasks


def shared_group_jid() -> str | None:
    db = Path(os.environ.get(
        "WHATSAPP_MESSAGES_DB",
        "/home/assistant/tools/whatsapp-mcp/whatsapp-bridge/store/messages.db",
    ))
    if not db.exists():
        return None
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
        rows = con.execute(
            "SELECT jid FROM chats WHERE jid LIKE '%@g.us' AND name = ? "
            "ORDER BY last_message_time DESC",
            (SHARED_GROUP,),
        ).fetchall()
    except sqlite3.Error as e:
        log.info("group lookup failed: %s", type(e).__name__)
        return None
    return rows[0][0] if rows else None


def send_whatsapp(jid: str, message: str) -> bool:
    base = os.environ.get("WHATSAPP_BRIDGE_URL", "http://127.0.0.1:8080/api").rstrip("/")
    req = urllib.request.Request(
        base + "/send",
        data=json.dumps({"recipient": jid, "message": message}).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status < 400
    except urllib.error.HTTPError as e:
        log.error("whatsapp send failed %s", e.code)
        return False


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    dry = "--dry-run" in sys.argv
    token = os.environ.get("NOTION_PERSONAL_TOKEN", "").strip()
    if not token:
        log.error("NOTION_PERSONAL_TOKEN is empty")
        return 1
    try:
        tasks = fetch_open_tasks(token)
    except urllib.error.HTTPError as e:
        log.error("notion http %s", e.code)
        return 1
    except urllib.error.URLError as e:
        log.error("notion network %s", type(e.reason).__name__ if getattr(e, "reason", None) else "url")
        return 1
    if not tasks and not _saw_any_page(token):
        log.info("personal notion shared no pages; not sending")
        return 0
    today = datetime.now(IL).date()
    memory = load_memory()
    snoozed_ids = {
        page_id
        for page_id, entry in (memory.get("snoozes") or {}).items()
        if is_snoozed(entry, today)
    }
    visible = [task for task in tasks if task.page_id not in snoozed_ids]
    hidden = len(tasks) - len(visible)
    # Cap the phone note. The rest stay in Notion.
    shown = visible[:20]
    extra = len(visible) - len(shown)
    message = render_message(shown, hidden, today)
    if extra:
        message += f"\nועוד {extra}"
    remember_digest(shown, today)
    if dry:
        log.info(
            "dry-run tasks=%d offers=%d snoozed=%d chars=%d",
            len(shown), sum(1 for task in shown if propose(task.title)), hidden, len(message),
        )
        return 0
    if not shown and hidden == 0:
        log.info("no open tasks; not sending")
        return 0
    jid = shared_group_jid()
    if not jid:
        log.error("shared group %s is not in the bridge yet", SHARED_GROUP)
        return 1
    if not send_whatsapp(jid, message):
        return 1
    log.info(
        "sent tasks=%d offers=%d snoozed=%d",
        len(shown), sum(1 for task in shown if propose(task.title)), hidden,
    )
    return 0


def _saw_any_page(token: str) -> bool:
    try:
        data = _notion(token, "/search", {"page_size": 1})
    except urllib.error.HTTPError:
        return False
    return bool(data.get("results"))


if __name__ == "__main__":
    sys.exit(main())
