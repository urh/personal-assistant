"""Shared WhatsApp bridge HTTP send.

Used by the scheduler to deliver a scheduled task's result back into a WhatsApp
group. The live listener has its own send path (a persistent client on the
WhatsAppListener instance); the scheduler fires once per task, so it opens a
short-lived client here. Both tag + chunk the same way via the listener's
primitives, so outgoing format stays single-source-of-truth.
"""
from __future__ import annotations

import asyncio
import logging

import httpx

from .whatsapp_listener import BOT_REPLY_TAG, CHUNK_GAP_SEC, _chunk_text

log = logging.getLogger(__name__)


async def post_plain_to_group(bridge_url: str, jid: str, text: str) -> bool:
    """Like ``post_to_group`` but without the bot reply tag (cron digests)."""
    chunks = _chunk_text(text) or ["(empty response)"]
    sent_any = False
    async with httpx.AsyncClient(
        base_url=bridge_url, timeout=httpx.Timeout(10.0, connect=5.0)
    ) as http:
        for i, chunk in enumerate(chunks, 1):
            try:
                resp = await http.post(
                    "/send", json={"recipient": jid, "message": chunk}
                )
            except httpx.HTTPError as e:
                log.error("scheduler bridge /send transport error: %s", e)
                break
            if resp.status_code >= 400:
                log.error(
                    "scheduler bridge /send rejected: status=%d body=%r",
                    resp.status_code, resp.text[:200],
                )
                break
            sent_any = True
            if i < len(chunks):
                await asyncio.sleep(CHUNK_GAP_SEC)
    return sent_any


async def post_to_group(bridge_url: str, jid: str, text: str) -> bool:
    """Send `text` to WhatsApp group `jid` via the local bridge, tagged with
    BOT_REPLY_TAG and chunked on paragraph boundaries. Returns True if at least
    the first chunk was accepted."""
    chunks = _chunk_text(text) or ["(empty response)"]
    sent_any = False
    async with httpx.AsyncClient(
        base_url=bridge_url, timeout=httpx.Timeout(10.0, connect=5.0)
    ) as http:
        for i, chunk in enumerate(chunks, 1):
            body = f"{BOT_REPLY_TAG} {chunk}" if i == 1 else chunk
            try:
                resp = await http.post(
                    "/send", json={"recipient": jid, "message": body}
                )
            except httpx.HTTPError as e:
                log.error("scheduler bridge /send transport error: %s", e)
                break
            if resp.status_code >= 400:
                log.error(
                    "scheduler bridge /send rejected: status=%d body=%r",
                    resp.status_code, resp.text[:200],
                )
                break
            sent_any = True
            if i < len(chunks):
                await asyncio.sleep(CHUNK_GAP_SEC)
    return sent_any
