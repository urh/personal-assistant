"""Per-channel + global persistent memory ("channel rules").

Each box keeps a directory of markdown files under ``<data_dir>/rules/``:

  ``_global.md``          — facts/preferences true for every channel on this box
  ``<label>.md``          — one per channel (WhatsApp group)
  ``_index.json``         — ``jid -> {name, label, file}`` for known channels
  ``archive/<label>.md``  — older ``## אמלק`` threads rotated out automatically
                            so active memory stays crisp and never silently truncates

The listener injects the global + current-channel files into every prompt and
the agent edits them inline, so memory survives agent-session drops without
re-reading chat history. Cross-channel facts (a trip learned in 'health' that
'travel' should know) are written to the target channel's file or ``_global.md``.
"""
from __future__ import annotations

import json
import logging
import re
from pathlib import Path

log = logging.getLogger(__name__)

GLOBAL_FILE = "_global.md"
INDEX_FILE = "_index.json"
ARCHIVE_DIR = "archive"

# Safety cap per file when injecting into a prompt. Raised from 8k to 12k,
# paired with automatic archiving of old `## אמלק` sections above 7.5k chars.
MAX_INJECT_CHARS = 12000
COMPACT_TRIGGER_CHARS = 7500
MAX_RECENT_AMLEK = 4

_UNSAFE = re.compile(r'[/\\:*?"<>|.@\x00]')
_AMLEK_HEADING_RE = re.compile(r"^##\s+אמלק\b", re.MULTILINE)
_H2_SPLIT_RE = re.compile(r"(?=^##\s+)", re.MULTILINE)


def channel_label(name: str) -> str:
    """Friendly channel label from a group name: 'עוזר אישי - כסף' -> 'כסף'."""
    n = (name or "").strip()
    for sep in (" - ", " – ", " — ", " | ", ": "):
        if sep in n:
            tail = n.split(sep)[-1].strip()
            return tail or n
    return n


def slugify(s: str) -> str:
    """Filename-safe slug. Keeps unicode letters (Hebrew is fine), turns
    whitespace into '-', drops path-unsafe characters."""
    s = (s or "").strip()
    s = re.sub(r"\s+", "-", s)
    s = _UNSAFE.sub("", s)
    return s.strip("-")


def channel_key(name: str, jid: str, explicit_label: str | None = None) -> str:
    """Stable filename stem for a channel: an explicit configured label wins,
    else derive from the group name, else fall back to a slug of the JID."""
    base = (explicit_label or "").strip() or channel_label(name)
    return slugify(base) or slugify(jid) or "channel"


def global_file(rules_dir: Path) -> Path:
    return rules_dir / GLOBAL_FILE


def channel_file(rules_dir: Path, key: str) -> Path:
    return rules_dir / f"{key}.md"


def archive_dir(rules_dir: Path) -> Path:
    return rules_dir / ARCHIVE_DIR


_GLOBAL_TEMPLATE = (
    "# Global rules / memory (all channels on this box)\n\n"
    "Durable facts, preferences, and standing instructions that apply across\n"
    "EVERY channel. Keep concise; consolidate rather than append endlessly.\n"
)


def _channel_template(label: str) -> str:
    return (
        f"# {label} — channel rules / memory\n\n"
        "## קבוע (העדפות, עובדות, חוקים)\n\n"
        f"(durable facts, preferences, and standing rules for '{label}')\n"
    )


def ensure_files(rules_dir: Path, key: str, label: str) -> None:
    """Create the global + this-channel files with a template header if missing.
    Idempotent."""
    rules_dir.mkdir(parents=True, exist_ok=True)
    g = global_file(rules_dir)
    if not g.exists():
        g.write_text(_GLOBAL_TEMPLATE, encoding="utf-8")
    c = channel_file(rules_dir, key)
    if not c.exists():
        c.write_text(_channel_template(label), encoding="utf-8")


def write_index(rules_dir: Path, channels: dict[str, dict]) -> None:
    """Persist ``jid -> {name, label, file}`` to ``_index.json`` (overwrites)."""
    rules_dir.mkdir(parents=True, exist_ok=True)
    (rules_dir / INDEX_FILE).write_text(
        json.dumps(channels, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def compact_channel_file(
    path: Path,
    rules_dir: Path,
    *,
    max_amlek: int = MAX_RECENT_AMLEK,
    trigger_chars: int = COMPACT_TRIGGER_CHARS,
) -> int:
    """Move older ``## אמלק`` sections into ``rules/archive/<name>`` when a
    channel memory file grows too large or accumulates too many thread recaps.

    Standing sections (everything that is NOT ``## אמלק``) are always kept
    intact. Returns the number of archived ``## אמלק`` sections.
    """
    if not path.exists():
        return 0
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return 0

    parts = _H2_SPLIT_RE.split(raw)
    if len(parts) <= 1:
        return 0

    header = parts[0]
    sections = parts[1:]
    amlek_indices = [i for i, sec in enumerate(sections) if _AMLEK_HEADING_RE.match(sec)]
    if len(amlek_indices) <= max_amlek and len(raw) <= trigger_chars:
        return 0
    if len(amlek_indices) <= max_amlek:
        return 0

    # Keep the first `max_amlek` (newest, since new אמלקs are prepended at top)
    # and archive the older ones at the bottom.
    archive_set = set(amlek_indices[max_amlek:])
    kept: list[str] = []
    archived: list[str] = []
    for i, sec in enumerate(sections):
        if i in archive_set:
            archived.append(sec.strip())
        else:
            kept.append(sec)

    if not archived:
        return 0

    arch_root = archive_dir(rules_dir)
    arch_root.mkdir(parents=True, exist_ok=True)
    arch_file = arch_root / path.name
    existing_arch = arch_file.read_text(encoding="utf-8") if arch_file.exists() else f"# Archive: {path.stem}\n"
    new_arch = existing_arch.rstrip() + "\n\n" + "\n\n".join(archived) + "\n"
    arch_file.write_text(new_arch, encoding="utf-8")

    new_body = header.rstrip() + "\n\n" + "\n\n".join(s.strip() for s in kept) + "\n"
    path.write_text(new_body, encoding="utf-8")
    log.info(
        "channel_memory: archived %d old אמלק section(s) from %s (%d -> %d chars) to %s",
        len(archived), path.name, len(raw), len(new_body), arch_file,
    )
    return len(archived)


def _read(p: Path, cap: int = MAX_INJECT_CHARS) -> str:
    try:
        t = p.read_text(encoding="utf-8")
    except OSError:
        return ""
    if len(t) > int(cap * 0.85):
        log.warning(
            "channel_memory: %s is %d chars (cap=%d); consider consolidating",
            p.name, len(t), cap,
        )
    return t if len(t) <= cap else t[:cap] + "\n…(truncated)"


def load_for_prompt(
    rules_dir: Path, key: str, label: str, others: list[dict]
) -> str:
    """Render the memory block injected into the prompt: the maintenance
    instruction, the GLOBAL rules, THIS CHANNEL's rules, and an index of the
    OTHER channels with their file paths."""
    g = global_file(rules_dir)
    c = channel_file(rules_dir, key)
    compact_channel_file(c, rules_dir)

    arch_file = archive_dir(rules_dir) / c.name
    arch_hint = (
        f" Older archived threads live at {arch_file} (read it only if the user asks about older history)."
        if arch_file.exists()
        else ""
    )

    parts = [
        "## Your memory (channel rules)\n"
        "These files are your durable memory — you load them every turn instead"
        " of re-reading chat history. As the LAST step of any turn where you"
        " learned something durable (a fact, preference, plan, or an event),"
        " update the right file with your Edit/Write tool BEFORE finishing,"
        " proactively and without being asked. Keep durable preferences/facts"
        " under `## קבוע` at the top, and keep a short `## אמלק (YYYY-MM-DD, נושא)`"
        " (3-6 lines) for active threads below it: the question, the answer,"
        " and any number a follow-up may ask about. The raw agent chat is"
        " discarded once it gets long, so if it is not in this file the next"
        " turn will not know it. Routing: facts specific to THIS channel →"
        " this channel's file; facts true for ALL channels → the global file;"
        " a fact relevant to a DIFFERENT channel (e.g. a trip mentioned here"
        " that the travel channel should know) → that channel's file (or"
        " global). Keep each file concise — consolidate and prune, don't"
        f" append forever. Paths are absolute; edit them directly.{arch_hint}",
        f"\n### GLOBAL rules — file: {g}\n{_read(g) or '(empty)'}",
        f"\n### THIS CHANNEL '{label}' — file: {c}\n{_read(c) or '(empty)'}",
    ]
    if others:
        idx = "\n".join(f"- {o['label']} → {o['file']}" for o in others)
        parts.append(
            "\n### OTHER channels on this box (write to their file to share a"
            f" fact with them):\n{idx}"
        )
    return "\n".join(parts)
