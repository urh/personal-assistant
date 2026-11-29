#!/usr/bin/env python3
"""CLI wrapper around `bot.finance_cache`.

Lets the agent ingest a scrape JSON and query the local cache without
needing to write Python inline. Designed to be piped:

    # ingest the latest scrape via stdin
    finance_mcp_call.py get_output latest \
      | python /opt/assistant/scripts/finance_cache_cli.py ingest

    # ask "what showed up in the last 7 days?"
    python /opt/assistant/scripts/finance_cache_cli.py new-since --days 7

    # ask "what changed (FX conversion, status flip, ...) in the last 7 days?"
    python /opt/assistant/scripts/finance_cache_cli.py changes-since --days 7

    # list pending non-ILS txns (waiting on bank's FX conversion)
    python /opt/assistant/scripts/finance_cache_cli.py pending-fx

    # cache health
    python /opt/assistant/scripts/finance_cache_cli.py stats

All commands print JSON to stdout for easy machine consumption.
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

# Make `bot.finance_cache` importable regardless of CWD.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bot.finance_cache import FinanceCache  # noqa: E402


def _iso_days_ago(days: int) -> str:
    return (
        datetime.now(timezone.utc) - timedelta(days=days)
    ).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def cmd_ingest(args: argparse.Namespace) -> int:
    raw = sys.stdin.read()
    if not raw.strip():
        print(json.dumps({"error": "empty stdin; pipe a scrape JSON"}), file=sys.stderr)
        return 2
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as e:
        print(json.dumps({"error": f"invalid JSON on stdin: {e}"}), file=sys.stderr)
        return 2

    # The MCP `get_output` tool wraps the scrape in {filename, path, data}.
    # Accept both raw scrape and the wrapped form.
    if isinstance(payload, dict) and "data" in payload and "results" in payload.get("data", {}):
        source_file = payload.get("path") or payload.get("filename") or args.source_file
        scrape = payload["data"]
    else:
        source_file = args.source_file
        scrape = payload

    cache = FinanceCache()
    result = cache.ingest_scrape(scrape, source_file=source_file)
    print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
    return 0


def cmd_new_since(args: argparse.Namespace) -> int:
    cache = FinanceCache()
    since = args.since or _iso_days_ago(args.days)
    rows = cache.new_since(since, provider=args.provider)
    out = {
        "since": since,
        "provider": args.provider,
        "count": len(rows),
        "transactions": rows,
    }
    print(json.dumps(out, ensure_ascii=False, indent=2, default=str))
    return 0


def cmd_changes_since(args: argparse.Namespace) -> int:
    cache = FinanceCache()
    since = args.since or _iso_days_ago(args.days)
    rows = cache.changes_since(since, provider=args.provider)
    out = {
        "since": since,
        "provider": args.provider,
        "count": len(rows),
        "changes": rows,
    }
    print(json.dumps(out, ensure_ascii=False, indent=2, default=str))
    return 0


def cmd_pending_fx(args: argparse.Namespace) -> int:
    cache = FinanceCache()
    rows = cache.pending_foreign_currency(provider=args.provider)
    out = {
        "provider": args.provider,
        "count": len(rows),
        "transactions": rows,
    }
    print(json.dumps(out, ensure_ascii=False, indent=2, default=str))
    return 0


def cmd_stats(_args: argparse.Namespace) -> int:
    cache = FinanceCache()
    print(json.dumps(cache.stats(), ensure_ascii=False, indent=2))
    return 0


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("ingest", help="ingest a scrape JSON from stdin")
    sp.add_argument(
        "--source-file",
        help="optional override for the source_file logged with this ingest",
    )
    sp.set_defaults(func=cmd_ingest)

    for name, helper, fn in (
        ("new-since", "transactions first seen since X", cmd_new_since),
        ("changes-since", "field changes since X", cmd_changes_since),
    ):
        sp = sub.add_parser(name, help=helper)
        sp.add_argument("--days", type=int, default=7,
                        help="lookback window in days (default 7); ignored if --since given")
        sp.add_argument("--since", help="explicit ISO timestamp lower bound")
        sp.add_argument("--provider", choices=["max", "isracard", "amex"],
                        help="restrict to one provider")
        sp.set_defaults(func=fn)

    sp = sub.add_parser("pending-fx",
                        help="list known transactions still in non-ILS currency")
    sp.add_argument("--provider", choices=["max", "isracard", "amex"])
    sp.set_defaults(func=cmd_pending_fx)

    sp = sub.add_parser("stats", help="print cache stats (counts, last scrape, ...)")
    sp.set_defaults(func=cmd_stats)

    args = p.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
