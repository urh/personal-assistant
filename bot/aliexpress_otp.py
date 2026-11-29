"""Read an AliExpress email code from the user's Gmail. The code is printed once, to stdout."""

from __future__ import annotations

import base64
import json
import re
import sys
import time
import urllib.parse
import urllib.request
from email import message_from_bytes
from email.policy import default as default_email_policy
from pathlib import Path

TOKEN_PATH = Path("/srv/secure/bot/gmail-mcp/credentials.json")
KEYS_PATH = Path("/srv/secure/bot/gmail-mcp/gcp-oauth.keys.json")

_CODE_RE = re.compile(
    r"(?:verification code|security code|your code|code is|קוד)[^\d]{0,40}(\d{4,8})",
    re.IGNORECASE,
)


def extract_code(text: str) -> str | None:
    match = _CODE_RE.search(text or "")
    if match:
        return match.group(1)
    nums = [
        n for n in re.findall(r"\b(\d{4,8})\b", text or "")
        if not (len(n) == 4 and n.startswith("20"))
    ]
    if len(nums) == 1:
        return nums[0]
    return None


def _refresh_access_token() -> str:
    creds = json.loads(TOKEN_PATH.read_text(encoding="utf-8"))
    keys = json.loads(KEYS_PATH.read_text(encoding="utf-8"))
    client = keys.get("installed") or keys.get("web") or keys
    data = urllib.parse.urlencode({
        "client_id": client.get("client_id") or "",
        "client_secret": client.get("client_secret") or "",
        "refresh_token": creds.get("refresh_token") or "",
        "grant_type": "refresh_token",
    }).encode()
    req = urllib.request.Request("https://oauth2.googleapis.com/token", data=data)
    with urllib.request.urlopen(req, timeout=20) as resp:
        body = json.loads(resp.read().decode())
    token = body.get("access_token") or ""
    if not token:
        raise RuntimeError("gmail token refresh returned no access token")
    return token


def _gmail_get(url: str, token: str, params: dict) -> dict:
    query = urllib.parse.urlencode(params)
    req = urllib.request.Request(
        f"{url}?{query}",
        headers={"Authorization": f"Bearer {token}"},
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode())


def _message_text(token: str, message_id: str) -> tuple[int, str]:
    body = _gmail_get(
        f"https://gmail.googleapis.com/gmail/v1/users/me/messages/{message_id}",
        token,
        {"format": "raw"},
    )
    raw = base64.urlsafe_b64decode((body.get("raw") or "") + "==")
    msg = message_from_bytes(raw, policy=default_email_policy)
    text = ""
    for part in msg.walk():
        if part.get_content_type() == "text/plain":
            text = part.get_content() or ""
            break
    if not text:
        for part in msg.walk():
            if part.get_content_type() == "text/html":
                text = re.sub(r"<[^>]+>", " ", part.get_content() or "")
                break
    return int(body.get("internalDate") or 0), text


def wait_for_code(after_epoch: int, timeout_s: float = 150.0) -> str:
    token = _refresh_access_token()
    started = time.time()
    query = f"from:aliexpress.com after:{after_epoch}"
    while time.time() - started < timeout_s:
        listed = _gmail_get(
            "https://gmail.googleapis.com/gmail/v1/users/me/messages",
            token,
            {"q": query, "maxResults": 5},
        )
        messages = listed.get("messages") or []
        found: list[tuple[int, str]] = []
        for message in messages:
            try:
                found.append(_message_text(token, message["id"]))
            except Exception:
                continue
        found.sort(reverse=True)
        for _, text in found:
            code = extract_code(text)
            if code:
                return code
        time.sleep(5)
    raise RuntimeError("no AliExpress email code arrived")


def main() -> None:
    after = int(sys.argv[1]) if len(sys.argv) > 1 else int(time.time()) - 120
    sys.stdout.write(wait_for_code(after))


if __name__ == "__main__":
    main()
