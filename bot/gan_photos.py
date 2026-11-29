"""Forward kindergarten photos of Child after someone in the family group confirms.

Source is the kindergarten group. After a few quiet minutes with no new photo,
ask in the family album group. Anyone in that group can answer, not only User
(his phone and other people both show up in the bridge, so sender is not a gate).

Confident: one photo and a yes/no question.
Not confident: a few different children, answered by number or by replying to
the photo. A "no" on the yes/no question falls through to the other candidates.

Photos and state live under ``bot/data/aviv_gan/`` (gitignored). Nothing here
sends until a person confirms.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Protocol

log = logging.getLogger("bot.gan_photos")

SOURCE_JID = ""  # Set via GAN_SOURCE_JID env var
ASK_JID = ""  # Set via GAN_ASK_JID env var (parents confirm group)
ALBUM_JID = ""  # Set via GAN_ALBUM_JID env var (family album)
BOT_TAG = "עוזר אישי:"
QUIET_SEC = 4 * 60
POLL_SEC = 15
MAX_CANDIDATES = 4

_YES_RE = re.compile(
    r"^(?:כן|כפרה|נכון|בדיוק|זאת|זאת היא|זאת הילד/ה|היא|הילד/ה|yes|y|ok|אוקי|👍|✅)"
    r"(?:\b|[\s!.?,].*)?$",
    re.IGNORECASE,
)
_NO_RE = re.compile(
    r"^(?:לא|לא היא|לא הילד/ה|זאת לא|no|n)(?:\b|[\s!.?,].*)?$",
    re.IGNORECASE,
)
_NONE_RE = re.compile(
    r"^(?:אף אחת|אף אחד|אף אחת מהן|אף אחד מהם|אף לא אחת|none|neither)(?:\b|[\s!.?,].*)?$",
    re.IGNORECASE,
)
_NUM_RE = re.compile(r"^(?:מספר\s*|#\s*)?([1-9])[.!?]?$")
_ORDS = {
    "הראשונה": 1,
    "ראשונה": 1,
    "השניה": 2,
    "השנייה": 2,
    "שניה": 2,
    "שנייה": 2,
    "השלישית": 3,
    "שלישית": 3,
    "הרביעית": 4,
    "רביעית": 4,
}


@dataclass
class Settings:
    source_jid: str = SOURCE_JID
    ask_jid: str = ASK_JID
    album_jid: str = ALBUM_JID
    quiet_sec: float = QUIET_SEC
    poll_sec: float = POLL_SEC
    use_agent: bool = True

    @classmethod
    def from_env(cls) -> Settings:
        flag = os.environ.get("GAN_PHOTOS_AGENT", "1").strip().lower()
        return cls(
            source_jid=os.environ.get("GAN_SOURCE_JID", SOURCE_JID).strip() or SOURCE_JID,
            ask_jid=os.environ.get("GAN_ASK_JID", ASK_JID).strip() or ASK_JID,
            album_jid=os.environ.get("GAN_ALBUM_JID", ALBUM_JID).strip() or ALBUM_JID,
            quiet_sec=float(os.environ.get("GAN_PHOTOS_QUIET_SEC", str(QUIET_SEC))),
            poll_sec=float(os.environ.get("GAN_PHOTOS_POLL_SEC", str(POLL_SEC))),
            use_agent=flag not in {"0", "false", "no", "off"},
        )


class Sender(Protocol):
    async def send_text(self, jid: str, text: str) -> str | None: ...

    async def send_image(self, jid: str, path: str, caption: str) -> str | None: ...


def empty_state() -> dict[str, Any]:
    return {
        "handled_through": "",
        "forwarded_source_ids": [],
        "queued": None,
        "pending": None,
    }


def load_state(root: Path) -> dict[str, Any]:
    path = root / "state.json"
    if not path.exists():
        return empty_state()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        log.exception("gan photos state unreadable, starting fresh")
        return empty_state()
    base = empty_state()
    base.update({k: data.get(k, base[k]) for k in base})
    return base


def save_state(root: Path, state: dict[str, Any]) -> None:
    root.mkdir(parents=True, exist_ok=True)
    path = root / "state.json"
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def queue_question(
    root: Path,
    question: dict[str, Any],
    *,
    handled_through: str,
    forwarded_source_ids: list[str],
) -> dict[str, Any]:
    """Park a question for the loop to send. Does not send anything itself."""
    state = load_state(root)
    state["queued"] = question
    state["pending"] = None
    state["handled_through"] = handled_through
    state["forwarded_source_ids"] = list(forwarded_source_ids)
    save_state(root, state)
    return state


def parse_ts(value: str) -> datetime | None:
    text = (value or "").strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def counts_as_answer(msg: dict[str, Any], outbound_ids: set[str]) -> bool:
    """True for any person in the group. Sender and is_from_me are not filters.

    the user's phone is is_from_me=1, everyone else is 0. Both can identify Child.
    Our own captions are dropped via the bot tag and the ids we just sent.
    """
    if str(msg.get("id") or "") in outbound_ids:
        return False
    text = str(msg.get("content") or "").strip()
    if not text:
        return False
    if text.startswith(BOT_TAG):
        return False
    return True


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip())


def parse_reply(
    text: str,
    mode: str,
    candidates: list[dict[str, Any]],
    quoted_id: str | None = None,
) -> dict[str, Any]:
    """Return {kind: yes|no|pick|unclear, index: int|None}.

    Yes/no text wins over a quote, so "לא" on the photo is a no and not a pick.
    """
    raw = _norm(text)
    if mode == "yes_no":
        if _NO_RE.match(raw) or _NONE_RE.match(raw):
            return {"kind": "no", "index": None}
        if _YES_RE.match(raw):
            return {"kind": "yes", "index": 0}
    if mode != "yes_no" and _NONE_RE.match(raw):
        return {"kind": "no", "index": None}
    if quoted_id:
        for i, cand in enumerate(candidates):
            if quoted_id and quoted_id == str(cand.get("outbound_id") or ""):
                return {"kind": "pick", "index": i}
    if mode == "yes_no":
        return {"kind": "unclear", "index": None}
    if raw in _ORDS:
        idx = _ORDS[raw] - 1
        if 0 <= idx < len(candidates):
            return {"kind": "pick", "index": idx}
    num = _NUM_RE.match(raw)
    if num:
        idx = int(num.group(1)) - 1
        if 0 <= idx < len(candidates):
            return {"kind": "pick", "index": idx}
        return {"kind": "unclear", "index": None}
    hit = _unique_note_hit(raw, candidates)
    if hit is not None:
        return {"kind": "pick", "index": hit}
    return {"kind": "unclear", "index": None}


def _unique_note_hit(text: str, candidates: list[dict[str, Any]]) -> int | None:
    folded = text.casefold()
    hits: list[int] = []
    for i, cand in enumerate(candidates):
        note = str(cand.get("note") or "").casefold()
        tokens = [t for t in re.split(r"[^\w\u0590-\u05FF]+", note) if len(t) >= 4]
        if any(tok in folded for tok in tokens):
            hits.append(i)
    if len(hits) == 1:
        return hits[0]
    return None


def ready_images(
    rows: list[dict[str, Any]],
    *,
    handled_through: str,
    now: datetime,
    quiet_sec: float,
) -> list[dict[str, Any]]:
    """Images strictly after the last handled one, once the burst has gone quiet."""
    after = parse_ts(handled_through)
    fresh: list[dict[str, Any]] = []
    for row in rows:
        ts = parse_ts(str(row.get("timestamp") or ""))
        if ts is None:
            continue
        if after is not None and ts <= after:
            continue
        fresh.append(row)
    if not fresh:
        return []
    latest = max(parse_ts(str(r["timestamp"])) for r in fresh)
    assert latest is not None
    if latest > now - timedelta(seconds=quiet_sec):
        return []
    fresh.sort(key=lambda r: str(r["timestamp"]))
    return fresh


def new_forwards(candidate: dict[str, Any], already: set[str]) -> list[dict[str, Any]]:
    out = []
    for item in candidate.get("forward") or []:
        sid = str(item.get("source_id") or "")
        if sid and sid not in already and item.get("path"):
            out.append(item)
    return out


def caption_yes(note: str) -> str:
    detail = f" ({note})" if note else ""
    return (
        f"{BOT_TAG} זאת הילד/ה{detail}? תענו כן או לא. "
        "כל מי שבקבוצה יכול לענות."
    )


def caption_pick(index: int, note: str, *, with_help: bool) -> str:
    line = f"{index}. {note}" if note else str(index)
    if not with_help:
        return f"{BOT_TAG} {line}"
    return (
        f"{BOT_TAG} {line}\n"
        "מי מהן הילד/ה? תענו עם המספר, או תגיבו על התמונה. "
        "כל מי שבקבוצה יכול לענות."
    )


def clarify_text(mode: str) -> str:
    if mode == "yes_no":
        return f"{BOT_TAG} לא בטוח שהבנתי. תענו כן או לא."
    return f"{BOT_TAG} לא בטוח שהבנתי. תענו עם המספר של התמונה."


def already_text(count: int) -> str:
    return (
        f"{BOT_TAG} זאת היא. {count} התמונות שלה כבר באלבום, אז לא שלחתי שוב."
    )


def forwarded_text(count: int) -> str:
    return f"{BOT_TAG} העברתי {count} תמונות של הילד/ה."


def missed_text() -> str:
    return (
        f"{BOT_TAG} אוקיי, לא היא. אין לי מועמדת אחרת מהסבב הזה. "
        "תגידו מה היא לובשת היום."
    )


class HttpSender:
    def __init__(self, bridge_url: str) -> None:
        self.bridge_url = bridge_url.rstrip("/")

    async def send_text(self, jid: str, text: str) -> str | None:
        return await _post_send(self.bridge_url, {"recipient": jid, "message": text})

    async def send_image(self, jid: str, path: str, caption: str) -> str | None:
        return await _post_send(
            self.bridge_url,
            {"recipient": jid, "message": caption, "media_path": path},
        )


async def _post_send(bridge_url: str, payload: dict[str, Any]) -> str | None:
    import httpx

    try:
        async with httpx.AsyncClient(
            base_url=bridge_url, timeout=httpx.Timeout(90.0, connect=5.0)
        ) as http:
            resp = await http.post("/send", json=payload)
    except httpx.HTTPError as e:
        log.error("gan photos send transport error: %s", e)
        return None
    if resp.status_code >= 400:
        log.error("gan photos send rejected: %s %s", resp.status_code, resp.text[:200])
        return None
    try:
        data = resp.json()
    except Exception:
        data = {}
    if not data.get("success", True):
        log.error("gan photos send failed: %r", data)
        return None
    return str(data.get("message_id") or "") or "ok"


async def deliver_queued(
    root: Path, state: dict[str, Any], sender: Sender, ask_jid: str
) -> dict[str, Any]:
    queued = state.get("queued")
    if not queued:
        return state
    candidates = list(queued.get("candidates") or [])
    if not candidates:
        state["queued"] = None
        save_state(root, state)
        return state
    mode = queued.get("mode") or "pick"
    scan_cost = float(queued.get("scan_cost_usd") or 0.0)
    outbound: dict[str, str] = {}
    send_list = candidates[:1] if mode == "yes_no" else candidates[:MAX_CANDIDATES]
    for i, cand in enumerate(send_list, 1):
        path = str(cand.get("path") or "")
        if not path or not Path(path).exists():
            log.error("gan photos missing photo %s", path)
            return state
        if mode == "yes_no":
            caption = caption_yes(str(cand.get("note") or ""))
        else:
            caption = caption_pick(i, str(cand.get("note") or ""), with_help=(i == 1))
        if i == 1 and scan_cost > 0:
            from .cost_tracker import format_usd

            caption = f"{caption}\n💸 עלות סריקה: {format_usd(scan_cost)}"
        mid = await sender.send_image(ask_jid, path, caption)
        if not mid:
            return state
        cand["outbound_id"] = mid
        outbound[str(cand.get("key") or i)] = mid
    state["pending"] = {
        "mode": mode,
        "burst_through": queued.get("burst_through") or "",
        "asked_at": datetime.now(timezone.utc).isoformat(),
        "candidates": send_list if mode == "pick" else candidates,
        "clarify_sent": False,
        "seen_unclear": [],
    }
    # yes/no keeps the unsent fallbacks on the candidate list for a "no".
    if mode == "yes_no":
        state["pending"]["candidates"] = candidates
        state["pending"]["candidates"][0]["outbound_id"] = outbound.get(
            str(candidates[0].get("key") or 1), ""
        )
    state["queued"] = None
    save_state(root, state)
    log.info("gan photos asked mode=%s photos=%d", mode, len(send_list))
    return state


async def handle_replies(
    root: Path,
    state: dict[str, Any],
    replies: list[dict[str, Any]],
    sender: Sender,
    ask_jid: str,
    album_jid: str | None = None,
    cfg: Any | None = None,
) -> dict[str, Any]:
    pending = state.get("pending")
    if not pending:
        return state
    outbound_ids = {
        str(c.get("outbound_id") or "")
        for c in pending.get("candidates") or []
        if c.get("outbound_id")
    }
    mode = str(pending.get("mode") or "pick")
    candidates = list(pending.get("candidates") or [])
    seen = set(pending.get("seen_unclear") or [])
    already = set(state.get("forwarded_source_ids") or [])
    for msg in replies:
        if not counts_as_answer(msg, outbound_ids):
            continue
        mid = str(msg.get("id") or "")
        if mid in seen:
            continue
        trigger = os.environ.get("WHATSAPP_TRIGGER", "עוזרי").strip()
        text = str(msg.get("content") or "")
        if trigger and trigger in text:
            # Addressed to the assistant, not an answer to the photo question.
            seen.add(mid)
            pending["seen_unclear"] = sorted(seen)
            save_state(root, state)
            log.info("gan photos left a trigger message for the listener")
            continue
        parsed = parse_reply(
            str(msg.get("content") or ""),
            "yes_no" if mode == "yes_no" else "pick",
            candidates,
            str(msg.get("quoted_message_id") or "") or None,
        )
        log.info(
            "gan photos reply from=%s is_from_me=%s kind=%s",
            msg.get("sender"), msg.get("is_from_me"), parsed["kind"],
        )
        if parsed["kind"] == "unclear":
            if not pending.get("clarify_sent"):
                text = clarify_text(mode)
                if await sender.send_text(ask_jid, text):
                    pending["clarify_sent"] = True
            seen.add(mid)
            pending["seen_unclear"] = sorted(seen)
            save_state(root, state)
            continue
        if parsed["kind"] == "no" and mode == "pick":
            await sender.send_text(ask_jid, missed_text())
            _close_pending(state, pending)
            save_state(root, state)
            return state
        if parsed["kind"] == "no" and mode == "yes_no":
            # Save the rejected photo as a hard-negative lookalike so Vision
            # stops confusing this classmate with Child in future bursts.
            try:
                rej_path = Path(str((candidates[0] if candidates else {}).get("path") or ""))
                if rej_path.is_file() and rej_path.stat().st_size > 5000:
                    neg_dir = root / "not_child"
                    neg_dir.mkdir(parents=True, exist_ok=True)
                    dest = neg_dir / f"not-child-{rej_path.name}"
                    if not dest.exists():
                        shutil.copy2(rej_path, dest)
                        log.info("gan photos saved rejected lookalike to %s", dest)
            except Exception:
                log.debug("gan photos failed saving rejected lookalike", exc_info=True)
            fallbacks = candidates[1:]
            if not fallbacks:
                await sender.send_text(ask_jid, missed_text())
                _close_pending(state, pending)
                save_state(root, state)
                return state
            state["queued"] = {
                "mode": "pick",
                "burst_through": pending.get("burst_through") or "",
                "candidates": fallbacks,
            }
            state["pending"] = None
            save_state(root, state)
            return state
        index = 0 if parsed["kind"] == "yes" else int(parsed["index"] or 0)
        if index >= len(candidates):
            continue
        await _forward_candidate(
            root, state, candidates[index], sender, ask_jid,
            album_jid or ask_jid, already, cfg,
        )
        _close_pending(state, pending)
        save_state(root, state)
        return state
    return state


def _close_pending(state: dict[str, Any], pending: dict[str, Any]) -> None:
    through = str(pending.get("burst_through") or "")
    if through and through > str(state.get("handled_through") or ""):
        state["handled_through"] = through
    state["pending"] = None


async def _forward_candidate(
    root: Path,
    state: dict[str, Any],
    candidate: dict[str, Any],
    sender: Sender,
    ask_jid: str,
    album_jid: str,
    already: set[str],
    cfg: Any | None = None,
) -> None:
    items = list(candidate.get("forward") or [])
    if not items and candidate.get("path"):
        items = [{
            "source_id": str(candidate.get("source_id") or ""),
            "path": str(candidate.get("path") or ""),
        }]
    if cfg is not None and items:
        items = await expand_same_child(cfg, candidate, items)
        candidate = {**candidate, "forward": items}
    fresh = new_forwards(candidate, already)
    if not fresh:
        total = len(candidate.get("forward") or [])
        await sender.send_text(ask_jid, already_text(total))
        return
    sent = 0
    for item in fresh:
        path = str(item.get("path") or "")
        if not Path(path).exists():
            log.error("gan photos forward missing %s", path)
            continue
        mid = await sender.send_image(album_jid, path, "")
        if not mid:
            break
        sid = str(item.get("source_id") or "")
        if sid:
            already.add(sid)
            state["forwarded_source_ids"] = sorted(already)
            save_state(root, state)
        sent += 1
    if sent:
        await sender.send_text(ask_jid, forwarded_text(sent))


def fetch_images(db_path: Path, jid: str, after_ts: str) -> list[dict[str, Any]]:
    return _fetch(
        db_path,
        """SELECT id, timestamp, filename FROM messages
           WHERE chat_jid = ? AND media_type = 'image' AND timestamp > ?
           ORDER BY timestamp ASC""",
        (jid, after_ts or "1970-01-01"),
    )


def fetch_replies(db_path: Path, jid: str, after_ts: str) -> list[dict[str, Any]]:
    # Bridge timestamps use a space ("2026-11-02 13:48:16+02:00"). asked_at is
    # an ISO string with "T". Compare in Python so a reply is not dropped.
    day = (after_ts or "1970-01-01")[:10]
    rows = _fetch(
        db_path,
        """SELECT id, sender, content, timestamp, is_from_me, quoted_message_id
           FROM messages
           WHERE chat_jid = ? AND timestamp > ?
           ORDER BY timestamp ASC""",
        (jid, day),
    )
    after = parse_ts(after_ts)
    if after is None:
        return rows
    kept = []
    for row in rows:
        ts = parse_ts(str(row.get("timestamp") or ""))
        if ts is not None and ts > after:
            kept.append(row)
    return kept


def _fetch(db_path: Path, sql: str, params: tuple[Any, ...]) -> list[dict[str, Any]]:
    if not db_path.exists():
        return []
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    except sqlite3.Error as e:
        log.warning("gan photos db open failed: %s", e)
        return []
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(sql, params).fetchall()
    except sqlite3.Error as e:
        log.warning("gan photos query failed: %s", e)
        return []
    finally:
        conn.close()
    return [dict(r) for r in rows]


def spread_question(images: list[dict[str, Any]], paths: dict[str, str]) -> dict[str, Any]:
    """Not-confident plan: a few photos spaced through the burst."""
    if not images:
        return {}
    n = len(images)
    if n <= MAX_CANDIDATES:
        chosen = list(images)
    else:
        idxs = [0, n // 3, (2 * n) // 3, n - 1]
        chosen = [images[i] for i in dict.fromkeys(idxs)]
    candidates = []
    for i, img in enumerate(chosen, 1):
        sid = str(img["id"])
        path = paths.get(sid, "")
        candidates.append({
            "key": f"c{i}",
            "source_id": sid,
            "path": path,
            "note": f"מועמדת {i}",
            "forward": [{"source_id": sid, "path": path}],
        })
    return {
        "mode": "pick",
        "burst_through": str(images[-1]["timestamp"]),
        "candidates": candidates,
    }


def parse_agent_plan(text: str, by_name: dict[str, dict[str, str]]) -> dict[str, Any] | None:
    match = re.search(r"\{.*\}", text or "", re.DOTALL)
    if not match:
        return None
    try:
        data = json.loads(match.group(0))
    except json.JSONDecodeError:
        return None
    if data.get("no_children"):
        return {"no_children": True, "mode": "skip", "burst_through": "", "candidates": []}
    raw = data.get("candidates") or []
    if not isinstance(raw, list) or not raw:
        return None
    candidates = []
    for i, item in enumerate(raw[:MAX_CANDIDATES], 1):
        if not isinstance(item, dict):
            continue
        name = Path(str(item.get("file") or "")).name
        img = by_name.get(name)
        if not img:
            continue
        files = item.get("forward_files") or [name]
        forward = []
        seen_f: set[str] = set()
        for fname in files:
            bn = Path(str(fname)).name
            if bn in seen_f:
                continue
            hit = by_name.get(bn)
            if hit:
                seen_f.add(bn)
                forward.append({"source_id": hit["id"], "path": hit["path"]})
        if not forward:
            forward = [{"source_id": img["id"], "path": img["path"]}]
        candidates.append({
            "key": f"c{i}",
            "source_id": img["id"],
            "path": img["path"],
            "note": str(item.get("note") or f"מועמדת {i}")[:80],
            "forward": forward,
        })
    if not candidates:
        return None
    confident = bool(data.get("confident")) and len(candidates) >= 1
    return {
        "mode": "yes_no" if confident else "pick",
        "burst_through": "",
        "candidates": candidates,
        "confident": confident,
    }


async def download_burst(
    bridge_url: str, jid: str, images: list[dict[str, Any]], dest_dir: Path
) -> dict[str, str]:
    """Download each image to a unique path. Returns source-id -> path.

    The bridge saves by the original filename, and kindergarten batches reuse
    names. Copy then delete the bridge file before the next download.
    """
    import httpx

    dest_dir.mkdir(parents=True, exist_ok=True)
    out: dict[str, str] = {}
    async with httpx.AsyncClient(
        base_url=bridge_url.rstrip("/"), timeout=httpx.Timeout(90.0, connect=5.0)
    ) as http:
        for img in images:
            sid = str(img["id"])
            dest = dest_dir / f"{sid}.jpg"
            if dest.exists() and dest.stat().st_size > 0:
                out[sid] = str(dest)
                continue
            try:
                resp = await http.post(
                    "/download", json={"message_id": sid, "chat_jid": jid}
                )
            except httpx.HTTPError as e:
                log.error("gan photos download error %s: %s", sid, e)
                continue
            if resp.status_code >= 400:
                log.error("gan photos download %s -> %s", sid, resp.status_code)
                continue
            try:
                data = resp.json()
            except Exception:
                continue
            src = Path(str(data.get("path") or ""))
            if not data.get("success") or not src.exists():
                log.error("gan photos download missing file %s", sid)
                continue
            shutil.copy(src, dest)
            try:
                src.unlink()
            except OSError:
                log.debug("could not unlink bridge file %s", src)
            out[sid] = str(dest)
    return out


# ---------------------------------------------------------------------------
# Native Gemini Vision matching (fast, upright EXIF, batched multimodal)
# ---------------------------------------------------------------------------

VISION_BATCH_SIZE = 15
VISION_CONCURRENCY = 1
VISION_BATCH_DELAY_SEC = 2.5


def _vision_model_name() -> str:
    raw = (
        os.environ.get("GAN_VISION_MODEL", "").strip()
        or os.environ.get("GEMINI_MODEL", "").strip()
        or os.environ.get("CURSOR_MODEL", "").strip()
        or "gemini-4-neon"
    )
    if ":" in raw:
        raw = raw.rpartition(":")[0].strip() or raw
    return raw


def _vision_screen_model_name() -> str:
    raw = os.environ.get("GAN_VISION_SCREEN_MODEL", "gemini-3.8-flash").strip()
    if ":" in raw:
        raw = raw.rpartition(":")[0].strip() or raw
    return raw or "gemini-3.8-flash"


def _vision_api_key() -> str:
    return (
        os.environ.get("GEMINI_API_KEY", "").strip()
        or os.environ.get("ANTIGRAVITY_API_KEY", "").strip()
    )


def _jpeg_bytes(path: Path, *, max_dim: int = 800, quality: int = 82) -> bytes:
    """Load an image, apply EXIF orientation, resize cleanly, and encode JPEG."""
    import io
    from PIL import Image, ImageOps

    with Image.open(path) as im:
        im = ImageOps.exif_transpose(im)
        if im.mode != "RGB":
            im = im.convert("RGB")
        if max(im.size) > max_dim:
            im.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        im.save(buf, format="JPEG", quality=quality, optimize=True)
        return buf.getvalue()


def _parse_json_obj(text: str) -> dict[str, Any] | None:
    match = re.search(r"\{.*\}", text or "", re.DOTALL)
    if not match:
        return None
    try:
        obj = json.loads(match.group(0))
        return obj if isinstance(obj, dict) else None
    except json.JSONDecodeError:
        return None


async def _genai_vision_json(
    parts: list[Any],
    *,
    model: str,
    thinking_level: str = "HIGH",
    label: str = "vision",
    cost_acc: list[float] | None = None,
) -> dict[str, Any] | None:
    from google import genai
    from google.genai import types as gtypes
    from .cost_tracker import append_cost_event, compute_cost_usd, resolve_data_dir

    api_key = _vision_api_key()
    if not api_key:
        return None

    def _call() -> tuple[str, dict[str, int]]:
        client = genai.Client(vertexai=False, api_key=api_key)
        cfg_kwargs: dict[str, Any] = {
            "response_mime_type": "application/json",
            "temperature": 0.1,
        }
        try:
            cfg_kwargs["thinking_config"] = gtypes.ThinkingConfig(
                thinking_level=thinking_level
            )
        except Exception:
            pass
        resp = client.models.generate_content(
            model=model,
            contents=parts,
            config=gtypes.GenerateContentConfig(**cfg_kwargs),
        )
        um = getattr(resp, "usage_metadata", None)
        usage = {
            "prompt_tokens": int(getattr(um, "prompt_token_count", None) or 0),
            "cached_tokens": int(getattr(um, "cached_content_token_count", None) or 0),
            "output_tokens": int(getattr(um, "candidates_token_count", None) or 0),
            "thought_tokens": int(getattr(um, "thoughts_token_count", None) or 0),
        }
        return resp.text or "", usage

    last_err: Exception | None = None
    for delay in (0, 6, 15, 30):
        if delay:
            log.warning("gan photos vision rate-limited; sleeping %ds before retry", delay)
            await asyncio.sleep(delay)
        try:
            raw, usage = await asyncio.to_thread(_call)
            cost_usd = compute_cost_usd(
                model,
                prompt_tokens=usage["prompt_tokens"],
                cached_tokens=usage["cached_tokens"],
                output_tokens=usage["output_tokens"],
                thought_tokens=usage["thought_tokens"],
            )
            if cost_acc is not None:
                cost_acc.append(cost_usd)
            append_cost_event(resolve_data_dir(), {
                "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "source": "gan_photos",
                "label": label,
                "model": f"{model}:{thinking_level.lower()}",
                "prompt_tokens": usage["prompt_tokens"],
                "cached_tokens": usage["cached_tokens"],
                "output_tokens": usage["output_tokens"],
                "thought_tokens": usage["thought_tokens"],
                "in_tokens": usage["prompt_tokens"] or None,
                "out_tokens": (usage["output_tokens"] + usage["thought_tokens"]) or None,
                "cost_usd": cost_usd,
                "status": "ok",
            })
            return _parse_json_obj(raw)
        except Exception as e:
            last_err = e
            msg = str(e)
            if "429" in msg or "RESOURCE_EXHAUSTED" in msg or "503" in msg:
                continue
            raise
    assert last_err is not None
    raise last_err


async def _vision_screen_batch(
    ref_parts: list[Any],
    neg_parts: list[Any],
    batch: list[Path],
    *,
    model: str,
    sem: asyncio.Semaphore,
    cost_acc: list[float] | None = None,
) -> dict[str, Any]:
    from google.genai import types as gtypes

    async with sem:
        parts: list[Any] = [
            "You are identifying one specific toddler girl named Child (הילד/ה) in "
            "Israeli kindergarten photos. Study the REFERENCE photos of Child first. "
            "Key identity cues: her FACE (eyes, eyebrows, nose, mouth, round cheeks, "
            "ears, facial structure) and her light-brown/dirty-blonde short curly hair. "
            "CRITICAL: Clothes change every day — NEVER match or reject based on the "
            "outfit in the reference photos! Match ONLY by facial identity + hair.\n"
            "Skip non-child images (invitations, flyers, text notices, empty rooms, food).\n"
            "Below are the REFERENCE photos of Child:"
        ]
        parts.extend(ref_parts)
        if neg_parts:
            parts.append(
                "\nIMPORTANT — NOT MY CHILD (LOOKALIKE CLASSMATES TO REJECT): "
                "The toddler(s) below are OTHER children in the same kindergarten "
                "who have similar curly hair. Do NOT confuse them with Child!"
            )
            parts.extend(neg_parts)
        parts.append("\nNow inspect each BURST photo carefully:")
        for p in batch:
            try:
                data = await asyncio.to_thread(_jpeg_bytes, p, max_dim=576, quality=76)
            except Exception as e:
                log.warning("gan photos could not read %s: %s", p.name, e)
                continue
            parts.append(f"BURST PHOTO: {p.name}")
            parts.append(gtypes.Part.from_bytes(data=data, mime_type="image/jpeg"))
        parts.append(
            "\nReturn strict JSON:\n"
            "{\n"
            '  "has_children": true/false (false ONLY if NONE of the burst photos show any children),\n'
            '  "matches": [\n'
            '    {"file": "exact_filename.jpg", "confidence": "high"|"medium"|"low", '
            '"face_clear": true/false, "outfit_he": "תיאור קצר בעברית של הבגדים שלה", '
            '"reason": "short facial comparison note"}\n'
            "  ],\n"
            '  "other_candidates": [\n'
            '    {"file": "exact_filename.jpg", "outfit_he": "תיאור קצר בעברית", '
            '"note": "only if no high match in batch and another curly-haired girl looks somewhat similar"}\n'
            "  ]\n"
            "}\n"
            "Be careful and selective: only mark confidence='high' when her face is clearly "
            "visible and genuinely matches the reference photos of Child. Mark 'medium' if she "
            "is likely Child (e.g. partial angle or slightly blurry) and 'low' if uncertain."
        )
        res = await _genai_vision_json(
            parts,
            model=model,
            thinking_level="MEDIUM",
            label=f"stage1-screen ({len(batch)} photos)",
            cost_acc=cost_acc,
        )
        return res or {"has_children": True, "matches": [], "other_candidates": []}


async def _vision_plan_burst(
    ref_dir: Path, image_dir: Path, by_name: dict[str, dict[str, str]]
) -> dict[str, Any] | None:
    """Two-stage native Gemini Vision detection across an entire kindergarten burst."""
    from google.genai import types as gtypes

    refs = sorted(
        p for p in ref_dir.glob("*")
        if p.is_file() and p.suffix.lower() in {".jpg", ".jpeg", ".png"}
    )
    photos = sorted(p for p in image_dir.glob("*.jpg") if p.is_file())
    if not refs or not photos:
        return None

    model = _vision_model_name()
    screen_model = _vision_screen_model_name()
    ref_parts: list[Any] = []
    for rp in refs:
        try:
            rdata = await asyncio.to_thread(_jpeg_bytes, rp, max_dim=1024, quality=88)
            ref_parts.append(f"REFERENCE PHOTO of Child ({rp.name}):")
            ref_parts.append(gtypes.Part.from_bytes(data=rdata, mime_type="image/jpeg"))
        except Exception as e:
            log.warning("gan photos failed reading reference %s: %s", rp, e)
    if not ref_parts:
        return None

    neg_dir = ref_dir.parent / "not_child"
    neg_parts: list[Any] = []
    if neg_dir.is_dir():
        neg_files = sorted(
            p for p in neg_dir.glob("*")
            if p.is_file() and p.suffix.lower() in {".jpg", ".jpeg", ".png"}
        )[-6:]
        for np in neg_files:
            try:
                ndata = await asyncio.to_thread(_jpeg_bytes, np, max_dim=800, quality=84)
                neg_parts.append(f"NOT MY CHILD — lookalike classmate ({np.name}):")
                neg_parts.append(gtypes.Part.from_bytes(data=ndata, mime_type="image/jpeg"))
            except Exception:
                pass

    # Stage 1: Screen all photos sequentially with gentle pacing to avoid
    # triggering Gemini's burst spend-cap rate limiter.
    batches = [
        photos[i:i + VISION_BATCH_SIZE]
        for i in range(0, len(photos), VISION_BATCH_SIZE)
    ]
    sem = asyncio.Semaphore(VISION_CONCURRENCY)
    log.info(
        "gan photos vision stage-1: screen=%s verify=%s refs=%d negs=%d photos=%d batches=%d",
        screen_model, model, len(refs), len(neg_parts) // 2, len(photos), len(batches),
    )
    cost_acc: list[float] = []
    results: list[dict[str, Any]] = []
    for idx, b in enumerate(batches):
        if idx > 0 and VISION_BATCH_DELAY_SEC > 0:
            await asyncio.sleep(VISION_BATCH_DELAY_SEC)
        results.append(
            await _vision_screen_batch(
                ref_parts, neg_parts, b, model=screen_model, sem=sem, cost_acc=cost_acc
            )
        )

    any_children = any(bool(r.get("has_children")) for r in results)
    if not any_children:
        log.info("gan photos vision: no children in burst (%d file(s)) — skipping", len(photos))
        return {"no_children": True, "mode": "skip", "burst_through": "", "candidates": []}

    raw_matches: list[dict[str, Any]] = []
    other_cands: list[dict[str, Any]] = []
    for r in results:
        for m in r.get("matches") or []:
            if isinstance(m, dict) and Path(str(m.get("file") or "")).name in by_name:
                raw_matches.append(m)
        for o in r.get("other_candidates") or []:
            if isinstance(o, dict) and Path(str(o.get("file") or "")).name in by_name:
                other_cands.append(o)

    # Deduplicate candidate filenames preserving best rank
    rank_order = {"high": 0, "medium": 1, "low": 2}
    raw_matches.sort(
        key=lambda m: (
            rank_order.get(str(m.get("confidence", "low")).lower(), 3),
            0 if m.get("face_clear") else 1,
        )
    )
    verify_files: list[str] = []
    seen: set[str] = set()
    for m in raw_matches:
        fn = Path(str(m.get("file") or "")).name
        if fn not in seen:
            seen.add(fn)
            verify_files.append(fn)
    # Include a few other_candidates if matches are sparse
    if len(verify_files) < 6:
        for o in other_cands:
            fn = Path(str(o.get("file") or "")).name
            if fn not in seen:
                seen.add(fn)
                verify_files.append(fn)
                if len(verify_files) >= 12:
                    break

    if not verify_files:
        log.info("gan photos vision: children present, 0 matches for Child in %d photos", len(photos))
        return None

    # Stage 2: High-resolution head-to-head verification of all shortlisted photos
    verify_subset = verify_files[:24]
    v_parts: list[Any] = [
        "FINAL VERIFICATION — Identify toddler girl Child (הילד/ה) accurately.\n"
        "Compare the REFERENCE photos of Child against the shortlisted CANDIDATE photos "
        "from TODAY's kindergarten burst.\n"
        "Rules:\n"
        "1. First compare FACES (eyes, nose, cheeks, eyebrows, mouth, curls) against the references.\n"
        "2. Within TODAY's burst, Child wears the SAME outfit across photos (unless changed). "
        "Use today's outfit to group all photos of the exact same child and reject lookalike "
        "children wearing different clothes.\n"
        "3. Set confident=true ONLY if you are genuinely confident one specific child in these "
        "photos IS Child (clear facial match). Put her clearest front-facing photo as `file`, "
        "write a short accurate Hebrew description of her outfit in `note`, and put EVERY "
        "confirmed photo of her in `forward_files`.\n"
        "4. If you are NOT sure which child is Child, set confident=false and return 2 to 4 "
        "distinct candidate children (one clearest photo per child in `file`, Hebrew outfit in "
        "`note`, all photos of that child in `forward_files`).\n"
        "5. If NONE of these photos actually show Child (false alarms), set confident=false and "
        "still return the 2-3 closest candidate children if any look plausible, or empty list.\n\n"
        "REFERENCE PHOTOS OF AVIV:"
    ]
    v_parts.extend(ref_parts)
    if neg_parts:
        v_parts.append(
            "\nNOT MY CHILD — KNOWN LOOKALIKE CLASSMATE(S) (strictly reject if the candidate's face matches these):"
        )
        v_parts.extend(neg_parts)
    v_parts.append("\nSHORTLISTED BURST PHOTOS:")
    for fn in verify_subset:
        p = Path(by_name[fn]["path"])
        try:
            data = await asyncio.to_thread(_jpeg_bytes, p, max_dim=1024, quality=86)
        except Exception:
            continue
        v_parts.append(f"CANDIDATE PHOTO: {fn}")
        v_parts.append(gtypes.Part.from_bytes(data=data, mime_type="image/jpeg"))
    v_parts.append(
        "\nReply with strict JSON only:\n"
        '{"confident": true/false, "aviv_present": true/false, "reasoning": "brief explanation", '
        '"candidates": [{"file": "best.jpg", "note": "תיאור קצר בעברית של הבגדים", '
        '"forward_files": ["best.jpg", "other1.jpg"]}]}'
    )

    log.info("gan photos vision stage-2: verifying %d shortlisted photo(s)", len(verify_subset))
    verified = await _genai_vision_json(
        v_parts,
        model=model,
        thinking_level="HIGH",
        label=f"stage2-verify ({len(verify_subset)} photos)",
        cost_acc=cost_acc,
    )
    if not verified:
        return None
    total_cost = round(sum(cost_acc), 6)
    log.info(
        "gan photos vision result: confident=%s aviv_present=%s cands=%d cost=$%.4f reason=%s",
        verified.get("confident"),
        verified.get("aviv_present"),
        len(verified.get("candidates") or []),
        total_cost,
        str(verified.get("reasoning") or "")[:200],
    )
    plan = parse_agent_plan(json.dumps(verified, ensure_ascii=False), by_name)
    if plan and not plan.get("confident"):
        plan.pop("confident", None)
    elif plan and plan.get("confident"):
        plan["mode"] = "yes_no"
        plan.pop("confident", None)
    if plan is not None and total_cost > 0:
        plan["scan_cost_usd"] = total_cost
    return plan


async def _vision_expand_same_child(
    sample: Path, photos: list[Path]
) -> list[str]:
    """Find every photo in `photos` showing the exact same child as `sample`."""
    from google.genai import types as gtypes

    model = _vision_model_name()
    sample_bytes = await asyncio.to_thread(_jpeg_bytes, sample, max_dim=1024, quality=88)
    sem = asyncio.Semaphore(VISION_CONCURRENCY)
    others = [p for p in photos if p.name != sample.name]
    batches = [others[i:i + VISION_BATCH_SIZE] for i in range(0, len(others), VISION_BATCH_SIZE)]

    async def _scan_one(batch: list[Path]) -> list[str]:
        async with sem:
            parts: list[Any] = [
                "A parent just confirmed the child in the CONFIRMED PHOTO below is Child. "
                "The burst photos were taken within minutes of each other, so she is wearing "
                "the exact same outfit and has the same face/hair.\n"
                f"CONFIRMED PHOTO: {sample.name}",
                gtypes.Part.from_bytes(data=sample_bytes, mime_type="image/jpeg"),
                "\nInspect each BURST PHOTO and return every photo that shows THIS EXACT SAME CHILD "
                "(even from the side/back if the outfit + hair clearly match). Leave out other children.",
            ]
            for p in batch:
                try:
                    data = await asyncio.to_thread(_jpeg_bytes, p, max_dim=768, quality=80)
                except Exception:
                    continue
                parts.append(f"BURST PHOTO: {p.name}")
                parts.append(gtypes.Part.from_bytes(data=data, mime_type="image/jpeg"))
            parts.append('\nReply with strict JSON only: {"files": ["match1.jpg", "match2.jpg"]}')
            res = await _genai_vision_json(parts, model=model, thinking_level="MEDIUM")
            if not res or not isinstance(res.get("files"), list):
                return []
            return [Path(str(x)).name for x in res["files"] if x]

    found_lists = await asyncio.gather(*[_scan_one(b) for b in batches])
    out = [sample.name]
    for lst in found_lists:
        for fn in lst:
            if fn not in out:
                out.append(fn)
    return out


def _agent_prompt(ref_dir: Path, image_dir: Path) -> str:
    refs = sorted(str(p) for p in ref_dir.glob("*") if p.suffix.lower() in {".jpg", ".jpeg", ".png"})
    photos = sorted(str(p) for p in image_dir.glob("*.jpg"))
    return (
        "Match kindergarten photos of one child, Child. "
        "Do not send WhatsApp messages. Do not use tools other than reading images. "
        "Reply with JSON only.\n"
        f"Reference images (the child has short curly hair; other people may be in frame): {refs}\n"
        f"New photos: {photos}\n"
        "Outfit changes during a day, so clothes from an older reference are not identity. "
        "confident=true only if one child is clearly Child and forward_files lists every "
        "photo of that same child in this burst. If you are not sure, confident=false and "
        "return 2 to 4 different children, one clear photo each, with a short Hebrew note "
        "of what they are wearing. forward_files is still every photo of that child, "
        "not only the sample.\n"
        '{"confident": false, "candidates": [{"file": "one.jpg", "note": "עברית", '
        '"forward_files": ["one.jpg", "two.jpg"]}]}'
    )


def parse_same_child_files(text: str) -> list[str]:
    """Basenames from {"files": ["a.jpg", "b.jpg"]}."""
    match = re.search(r"\{.*\}", text or "", re.DOTALL)
    if not match:
        return []
    try:
        data = json.loads(match.group(0))
    except json.JSONDecodeError:
        return []
    files = data.get("files")
    if not isinstance(files, list):
        return []
    names = []
    for item in files:
        name = Path(str(item or "")).name
        if name:
            names.append(name)
    return names


async def expand_same_child(
    cfg: Any, candidate: dict[str, Any], items: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Every photo in this burst of the child they just confirmed."""
    sample = Path(str(candidate.get("path") or ""))
    if not sample.is_file():
        return items
    folder = sample.parent
    photos = sorted(p for p in folder.glob("*.jpg") if p.is_file())
    if len(photos) <= 1:
        return items
    known = {Path(str(item.get("path") or "")).name: item for item in items}

    names: list[str] = []
    if _vision_api_key():
        try:
            names = await _vision_expand_same_child(sample, photos)
        except Exception:
            log.exception("gan photos native vision same-child scan failed; falling back to agent")

    if not names:
        prompt = (
            "One child was just confirmed. Do not send WhatsApp messages. "
            "Do not use tools other than reading images. Reply with JSON only.\n"
            f"Confirmed photo: {sample}\n"
            f"Burst photos: {[str(p) for p in photos]}\n"
            "Return every burst photo that shows this same child, including the "
            "confirmed photo. The burst is a few minutes long, so the outfit matches. "
            "Leave out other children.\n"
            '{"files": ["confirmed.jpg", "another.jpg"]}'
        )
        from .agent_runner import run_agent

        try:
            result = await run_agent(
                prompt,
                chat_id=None,
                model=cfg.gemini_model_fast,
                workspace=cfg.workspace,
                timeout=8 * 60,
            )
            names = parse_same_child_files(getattr(result, "text", "") or "")
        except Exception:
            log.exception("gan photos same-child scan failed")
            return items

    if not names:
        return items
    expanded: list[dict[str, Any]] = []
    seen: set[str] = set()
    for name in names:
        if name in seen:
            continue
        path = folder / name
        if not path.is_file():
            continue
        seen.add(name)
        if name in known:
            expanded.append(known[name])
        else:
            expanded.append({"source_id": path.stem, "path": str(path)})
    log.info("gan photos same-child scan: %d photo(s) in burst folder", len(expanded))
    return expanded or items


async def plan_with_agent(
    cfg: Any, ref_dir: Path, image_dir: Path, by_name: dict[str, dict[str, str]]
) -> dict[str, Any] | None:
    # Prefer direct native Gemini Vision multimodal matching (far faster and more
    # accurate than asking a CLI agent to view 50+ files one by one).
    if _vision_api_key():
        try:
            return await _vision_plan_burst(ref_dir, image_dir, by_name)
        except Exception as e:
            msg = str(e)
            if "429" in msg or "RESOURCE_EXHAUSTED" in msg or "503" in msg:
                log.warning("gan photos native vision rate-limited/transient error; will retry later: %s", msg[:200])
                return {"transient_error": True}
            log.exception("gan photos native vision plan failed")
            return None

    from .agent_runner import run_agent

    try:
        result = await run_agent(
            _agent_prompt(ref_dir, image_dir),
            chat_id=None,
            model=cfg.gemini_model_fast,
            workspace=cfg.workspace,
            timeout=8 * 60,
        )
    except Exception:
        log.exception("gan photos agent plan failed")
        return None
    plan = parse_agent_plan(result.text or "", by_name)
    if plan and not plan.get("confident"):
        plan.pop("confident", None)
    elif plan and plan.get("confident"):
        plan["mode"] = "yes_no"
        plan.pop("confident", None)
    return plan


async def tick(
    root: Path,
    settings: Settings,
    sender: Sender,
    db_path: Path,
    cfg: Any | None = None,
    *,
    now: datetime | None = None,
    replies: list[dict[str, Any]] | None = None,
    images: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """One pass. Inject replies/images in tests; otherwise read the bridge DB."""
    root.mkdir(parents=True, exist_ok=True)
    state = load_state(root)
    now = now or datetime.now(timezone.utc)
    if state.get("queued"):
        return await deliver_queued(root, state, sender, settings.ask_jid)
    if state.get("pending"):
        if replies is None:
            replies = fetch_replies(
                db_path, settings.ask_jid, str(state["pending"].get("asked_at") or "")
            )
        state = await handle_replies(
            root, state, replies, sender, settings.ask_jid, settings.album_jid, cfg,
        )
        if state.get("queued"):
            return await deliver_queued(root, state, sender, settings.ask_jid)
        if state.get("pending"):
            through = str(state["pending"].get("burst_through") or "")
            newer = ready_images(
                images if images is not None else fetch_images(db_path, settings.source_jid, through),
                handled_through=through,
                now=now,
                quiet_sec=settings.quiet_sec,
            )
            if not newer:
                return state
            log.info("gan photos dropping an unanswered question for a newer burst")
            await sender.send_text(
                settings.ask_jid,
                f"{BOT_TAG} הסבב הקודם נשאר בלי תשובה. עובר לתמונות החדשות.",
            )
            _close_pending(state, state["pending"])
            save_state(root, state)
    if images is None:
        images = fetch_images(db_path, settings.source_jid, str(state.get("handled_through") or ""))
    fresh = ready_images(
        images,
        handled_through=str(state.get("handled_through") or ""),
        now=now,
        quiet_sec=settings.quiet_sec,
    )
    if not fresh or cfg is None:
        return state
    burst_dir = root / "inbox" / re.sub(r"[^0-9]", "", str(fresh[-1]["timestamp"]))[:14]
    paths = await download_burst(settings_bridge(cfg), settings.source_jid, fresh, burst_dir)
    by_name = {}
    usable = []
    for img in fresh:
        path = paths.get(str(img["id"]))
        if not path:
            continue
        named = {"id": str(img["id"]), "path": path, "timestamp": str(img["timestamp"])}
        by_name[Path(path).name] = named
        usable.append(img)
    if not usable:
        return state
    plan = None
    if settings.use_agent:
        plan = await plan_with_agent(cfg, root / "references", burst_dir, by_name)
    if plan and plan.get("transient_error"):
        log.warning("gan photos deferring burst due to transient API error (will retry next poll)")
        return state
    if plan and plan.get("no_children"):
        state["handled_through"] = str(usable[-1]["timestamp"])
        save_state(root, state)
        log.info("gan photos skipped non-child burst through %s", state["handled_through"])
        return state
    if not plan:
        plan = spread_question(usable, paths)
    if plan:
        plan["burst_through"] = str(usable[-1]["timestamp"])
        state["queued"] = plan
        save_state(root, state)
        return await deliver_queued(root, state, sender, settings.ask_jid)
    return state


def settings_bridge(cfg: Any) -> str:
    return str(getattr(cfg, "whatsapp_bridge_url", "http://localhost:8080/api"))


async def run_gan_photos_loop(cfg: Any, stop: asyncio.Event) -> None:
    settings = Settings.from_env()
    if not settings.source_jid or not settings.ask_jid:
        log.info("gan photos loop disabled (set GAN_SOURCE_JID and GAN_ASK_JID to enable)")
        await stop.wait()
        return
    root = Path(cfg.data_dir) / "gan_photos"
    sender = HttpSender(cfg.whatsapp_bridge_url)
    log.info(
        "gan photos loop starting (ask=%s album=%s source=%s quiet=%.0fs)",
        settings.ask_jid, settings.album_jid, settings.source_jid, settings.quiet_sec,
    )
    while not stop.is_set():
        try:
            await tick(root, settings, sender, Path(cfg.whatsapp_messages_db), cfg)
        except Exception:
            log.exception("gan photos tick failed")
        try:
            await asyncio.wait_for(stop.wait(), timeout=settings.poll_sec)
        except asyncio.TimeoutError:
            continue
    log.info("gan photos loop stopped")
