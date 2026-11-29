#!/usr/bin/env python3
"""Daily 21:00 API cost summary & budget advisor sent to the user's solo WhatsApp group.

Bypasses the LLM completely ($0 cost to run) — reads `bot/data/agent_runs.jsonl`,
computes today's spend + 7-day rolling projection against the $10/mo target
($0.33/day) and $20/mo hard cap, and sends actionable recommendations if over target.
"""
from __future__ import annotations

import argparse
import logging
import os
import sys
from pathlib import Path

import httpx

ROOT = Path("/opt/assistant")
if str(ROOT) not in sys.path and ROOT.exists():
    sys.path.insert(0, str(ROOT))
else:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bot.cost_tracker import build_daily_cost_report, resolve_data_dir  # noqa: E402

DEFAULT_TARGET_JID = os.environ.get("WHATSAPP_GROUP_JID", "")
BOT_TAG = "עוזר אישי:"
log = logging.getLogger("daily_cost_whatsapp")


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="Print report without sending")
    ap.add_argument("--jid", default=os.environ.get("COST_REPORT_JID", DEFAULT_TARGET_JID))
    ap.add_argument("--target", type=float, default=float(os.environ.get("COST_MONTHLY_TARGET_USD", "10")))
    ap.add_argument("--max-cap", type=float, default=float(os.environ.get("COST_MONTHLY_MAX_USD", "20")))
    args = ap.parse_args()

    data_dir = resolve_data_dir(ROOT)
    report = build_daily_cost_report(
        data_dir,
        target_monthly_usd=args.target,
        max_monthly_usd=args.max_cap,
    )
    if args.dry_run:
        print(report)
        return 0

    bridge_url = os.environ.get("WHATSAPP_BRIDGE_URL", "http://localhost:8080/api").rstrip("/")
    resp = httpx.post(
        f"{bridge_url}/send",
        json={"recipient": args.jid, "message": f"{BOT_TAG} {report}"},
        timeout=httpx.Timeout(20.0, connect=5.0),
    )
    if resp.status_code >= 400:
        log.error("bridge /send failed: %s %s", resp.status_code, resp.text[:300])
        return 1
    log.info("sent daily cost report to %s (%d chars)", args.jid, len(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
