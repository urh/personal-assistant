"""One-command health check for a WhatsApp deployment.

Run via ``python -m bot.whatsapp_only --selfcheck`` (or import ``run_selfcheck``).
Verifies the things that silently break voice + group routing: the bridge DB,
the transcribe + TTS venvs/scripts, the MiniMax key, and that every configured
group resolves to a JID. Prints PASS/FAIL per check; returns 0 iff all the
*critical* checks pass (unresolved group names are a WARN, not a failure — the
bridge may just not have synced the name yet).
"""
from __future__ import annotations

import os
from pathlib import Path

from .config import Config


def _line(ok: bool | None, label: str, detail: str = "") -> bool:
    mark = {True: "PASS", False: "FAIL", None: "WARN"}[ok]
    print(f"[{mark}] {label}" + (f" — {detail}" if detail else ""))
    return ok is not False  # WARN doesn't fail the run


def run_selfcheck(cfg: Config) -> int:
    from .whatsapp_listener import resolve_group_jid

    print("== uri-assistant WhatsApp self-check ==")
    ok = True

    db = cfg.whatsapp_messages_db
    ok &= _line(db.exists(), "bridge messages.db reachable", str(db))

    for label, py, script in (
        ("transcribe (whisper)", cfg.transcribe_python, cfg.transcribe_script),
        ("text-to-speech (tts)", cfg.tts_python, cfg.tts_script),
    ):
        ok &= _line(
            py.exists() and script.exists(),
            f"{label} runner",
            f"python={py} (exists={py.exists()}) script={script} (exists={script.exists()})",
        )

    ok &= _line(
        bool(os.environ.get("MINIMAX_API_KEY", "").strip()),
        "MINIMAX_API_KEY set (needed for Hebrew/English TTS)",
    )

    # Groups: JIDs are trivially fine; names must resolve via the chats table.
    if not cfg.whatsapp_groups:
        ok &= _line(False, "WHATSAPP_GROUPS configured")
    else:
        for spec in cfg.whatsapp_groups:
            if "@" in spec:
                _line(True, "group (JID)", spec)
                continue
            jid = resolve_group_jid(db, spec) if db.exists() else None
            if jid:
                _line(True, "group (name → JID)", f"{spec!r} → {jid}")
            else:
                # WARN, not FAIL: the bridge may not have synced the name yet.
                _line(None, "group name not yet resolvable (bridge lag)", repr(spec))

    print("== " + ("ALL CRITICAL CHECKS PASSED ==" if ok else "FAILURES PRESENT =="))
    return 0 if ok else 1
