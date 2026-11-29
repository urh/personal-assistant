"""Local cache for Israeli credit-card scraper output.

Why this exists
---------------
Each call to the `finance` MCP `scrape` tool fires up Chromium, logs into
MAX/Isracard/Amex, and pulls ~2 months of transactions. That's slow (30-90s
per provider) and risks tripping CAPTCHAs / Cloudflare bot management if we
do it casually. We want to:

  1. Pull at most once a week (or on explicit demand).
  2. Persist every transaction we've ever seen so the agent can answer
     "what changed since last week?" without re-scraping or re-parsing
     three months of JSON each time.
  3. Track *changes* to known transactions — primarily so we can correctly
     handle the **pending-foreign-currency** case: a USD/EUR charge shows
     up first as `chargedAmount=originalAmount, chargedCurrency='USD'`
     (the bank hasn't converted to ILS yet). A few days later the same
     `identifier` re-appears with `chargedCurrency='ILS'` and the actual
     ILS amount. We want both states recorded so we don't miss the eventual
     ILS conversion in our weekly totals.

Storage
-------
SQLite at `bot/data/finance_cache.sqlite` (under `BOT_DATA_DIR`, i.e. the
same place as `bot.sqlite3`). Owned by the bot user (`uri`); the finance
scraper itself does NOT write here — the bot user ingests via the MCP
`get_output` tool, then calls into this module.

Schema rationale
----------------
- Primary key is `(provider, account_number, identifier)`: `israeli-bank-scrapers`
  guarantees a stable per-account `identifier` per transaction, so this is
  a true natural key. We don't trust a synthetic id because the same
  scrape can run on multiple machines.
- Storing `first_seen_at` and `last_seen_at` separately lets the weekly
  summary diff against last week's snapshot trivially: "transactions where
  first_seen_at >= 7 days ago".
- A separate `transaction_changes` audit table records every meaningful
  field flip (chargedAmount, chargedCurrency, status). Keeps the main
  table compact while still letting us answer "what got re-priced this
  week?".
- A `scrapes` log records each ingest run for observability.
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

log = logging.getLogger(__name__)

REPO_ROOT = Path(__file__).resolve().parent.parent

# Fields we persist verbatim from each transaction object. Anything not
# listed here (e.g. `accountNumber` which we lift to a column, or future
# scraper-added fields) is dropped from the row but kept in `raw_json`
# so we can re-extract later without re-scraping.
_TXN_FIELDS = (
    "type",
    "date",
    "processedDate",
    "originalAmount",
    "originalCurrency",
    "chargedAmount",
    "chargedCurrency",
    "description",
    "memo",
    "category",
    "status",
)

# Subset of fields where a change is interesting enough to log to
# `transaction_changes`. `processedDate` matters because it determines the
# billing cycle (and the bank sometimes shifts it). Currency/amount changes
# are the main reason this table exists (USD -> ILS conversion).
_CHANGE_TRACKED = (
    "processedDate",
    "chargedAmount",
    "chargedCurrency",
    "status",
    "category",
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS transactions (
    provider           TEXT NOT NULL,            -- 'max' | 'isracard' | 'amex'
    account_number     TEXT NOT NULL,            -- per-card number from the scraper
    identifier         TEXT NOT NULL,            -- stable per-account txn id
    txn_type           TEXT,                     -- 'normal' | 'installments' | ...
    txn_date           TEXT,                     -- ISO; original purchase date
    processed_date     TEXT,                     -- ISO; billing-cycle date
    original_amount    REAL,
    original_currency  TEXT,
    charged_amount     REAL,                     -- in chargedCurrency, NOT always ILS for pending FX txns
    charged_currency   TEXT,                     -- 'ILS' | 'USD' | 'EUR' | ...
    description        TEXT,
    memo               TEXT,
    category           TEXT,
    status             TEXT,                     -- 'completed' | 'pending'
    installments_n     INTEGER,                  -- current installment, NULL if not split
    installments_total INTEGER,
    raw_json           TEXT NOT NULL,            -- full original txn JSON for forensics
    first_seen_at      TEXT NOT NULL,            -- ISO UTC; never updated after insert
    last_seen_at       TEXT NOT NULL,            -- ISO UTC; bumped every ingest
    last_changed_at    TEXT,                     -- ISO UTC; set when a tracked field changed
    PRIMARY KEY (provider, account_number, identifier)
);

CREATE INDEX IF NOT EXISTS idx_txn_first_seen
    ON transactions(first_seen_at);
CREATE INDEX IF NOT EXISTS idx_txn_processed_date
    ON transactions(processed_date);
CREATE INDEX IF NOT EXISTS idx_txn_provider_date
    ON transactions(provider, txn_date);
CREATE INDEX IF NOT EXISTS idx_txn_pending_fx
    ON transactions(charged_currency)
    WHERE charged_currency IS NOT NULL AND charged_currency != 'ILS';

CREATE TABLE IF NOT EXISTS transaction_changes (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    provider        TEXT NOT NULL,
    account_number  TEXT NOT NULL,
    identifier      TEXT NOT NULL,
    field           TEXT NOT NULL,
    old_value       TEXT,                       -- stringified
    new_value       TEXT,                       -- stringified
    changed_at      TEXT NOT NULL,
    FOREIGN KEY (provider, account_number, identifier)
        REFERENCES transactions(provider, account_number, identifier)
        ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_changes_changed_at
    ON transaction_changes(changed_at);
CREATE INDEX IF NOT EXISTS idx_changes_txn
    ON transaction_changes(provider, account_number, identifier);

CREATE TABLE IF NOT EXISTS scrapes (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    scraped_at      TEXT NOT NULL,              -- ISO UTC from the scrape JSON
    ingested_at     TEXT NOT NULL,              -- ISO UTC, when this row was written
    source_file     TEXT,                       -- /srv/secure/output/scrape-*.json (if known)
    providers_run   TEXT NOT NULL,              -- comma-sep labels
    providers_ok    TEXT NOT NULL,              -- comma-sep labels that succeeded
    txn_count_total INTEGER NOT NULL,           -- across all providers in this scrape
    txn_count_new   INTEGER NOT NULL,           -- newly-seen this ingest
    txn_count_changed INTEGER NOT NULL          -- known but with a tracked field flip
);

CREATE INDEX IF NOT EXISTS idx_scrapes_scraped_at
    ON scrapes(scraped_at);
"""


def _now_utc_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _stringify(v: Any) -> str | None:
    if v is None:
        return None
    if isinstance(v, (str, int, float, bool)):
        return str(v)
    return json.dumps(v, ensure_ascii=False, sort_keys=True)


def _values_changed(old: Any, new: Any) -> bool:
    """Tolerant equality: floats compared with small epsilon, None==missing."""
    if old is None and new is None:
        return False
    if isinstance(old, float) and isinstance(new, float):
        return abs(old - new) > 0.005
    return old != new


def default_db_path() -> Path:
    """Resolve `bot/data/finance_cache.sqlite` honoring `BOT_DATA_DIR`."""
    data_dir = Path(os.environ.get("BOT_DATA_DIR", "bot/data"))
    if not data_dir.is_absolute():
        data_dir = REPO_ROOT / data_dir
    data_dir.mkdir(parents=True, exist_ok=True)
    return data_dir / "finance_cache.sqlite"


@dataclass(frozen=True)
class IngestResult:
    """Summary of one ingest_scrape() call."""

    scraped_at: str
    providers_run: tuple[str, ...]
    providers_ok: tuple[str, ...]
    txn_total: int
    new_txns: int
    changed_txns: int
    changes: list[dict[str, Any]]  # per-field change records, capped at 200 for sanity

    def to_dict(self) -> dict[str, Any]:
        return {
            "scraped_at": self.scraped_at,
            "providers_run": list(self.providers_run),
            "providers_ok": list(self.providers_ok),
            "txn_total": self.txn_total,
            "new_txns": self.new_txns,
            "changed_txns": self.changed_txns,
            "changes_sample": self.changes,
        }


class FinanceCache:
    """SQLite-backed cache of scraped credit-card transactions.

    Thread-safe (single global lock) — same pattern as `bot/db.py`. The
    workload is light enough that a finer-grained scheme isn't worth it.
    """

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or default_db_path()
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

    @contextmanager
    def conn(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            conn = self._connect()
            try:
                yield conn
            finally:
                conn.close()

    # --- ingest -----------------------------------------------------------

    def ingest_scrape(
        self,
        payload: dict[str, Any],
        *,
        source_file: str | None = None,
    ) -> IngestResult:
        """Upsert every transaction in a scrape result.

        `payload` is the parsed JSON dict from
        `/srv/secure/output/scrape-*.json` (the same shape the `scrape`
        and `get_output` MCP tools return). Idempotent: re-ingesting an
        identical file is a no-op.

        Returns counts + a list of the field changes that were detected
        (capped at 200 entries to keep the response manageable when
        thousands of pending FX txns flip currency at once).
        """
        scraped_at = str(payload.get("scrapedAt") or _now_utc_iso())
        providers_run: list[str] = []
        providers_ok: list[str] = []
        new_count = 0
        changed_count = 0
        txn_total = 0
        changes_log: list[dict[str, Any]] = []
        now = _now_utc_iso()

        results = payload.get("results") or []
        with self.conn() as c:
            for r in results:
                provider = str(r.get("label") or "").strip()
                if not provider:
                    continue
                providers_run.append(provider)
                if not r.get("success"):
                    continue
                providers_ok.append(provider)
                accounts = r.get("accounts") or []
                for a in accounts:
                    account_number = str(a.get("accountNumber") or "")
                    for t in (a.get("txns") or []):
                        txn_total += 1
                        is_new, change_records = self._upsert_one(
                            c, provider, account_number, t, now
                        )
                        if is_new:
                            new_count += 1
                        elif change_records:
                            changed_count += 1
                            for cr in change_records:
                                if len(changes_log) < 200:
                                    changes_log.append({
                                        "provider": provider,
                                        "account": account_number,
                                        "identifier": str(t.get("identifier") or ""),
                                        "description": t.get("description"),
                                        **cr,
                                    })

            c.execute(
                """INSERT INTO scrapes(
                       scraped_at, ingested_at, source_file,
                       providers_run, providers_ok,
                       txn_count_total, txn_count_new, txn_count_changed
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    scraped_at,
                    now,
                    source_file,
                    ",".join(providers_run),
                    ",".join(providers_ok),
                    txn_total,
                    new_count,
                    changed_count,
                ),
            )

        log.info(
            "finance_cache: ingested scrape scraped_at=%s providers=%s "
            "txns=%d new=%d changed=%d",
            scraped_at,
            ",".join(providers_run) or "<none>",
            txn_total,
            new_count,
            changed_count,
        )
        return IngestResult(
            scraped_at=scraped_at,
            providers_run=tuple(providers_run),
            providers_ok=tuple(providers_ok),
            txn_total=txn_total,
            new_txns=new_count,
            changed_txns=changed_count,
            changes=changes_log,
        )

    def _upsert_one(
        self,
        c: sqlite3.Connection,
        provider: str,
        account_number: str,
        t: dict[str, Any],
        now: str,
    ) -> tuple[bool, list[dict[str, Any]]]:
        identifier = str(t.get("identifier") or "")
        if not identifier:
            # Some installment children come without their own identifier
            # — synthesize one from (date, description, amount) so we still
            # capture them but dedupe them within a single account.
            synth = f"_{t.get('date','')}_{t.get('description','')}_{t.get('chargedAmount','')}"
            identifier = synth

        existing = c.execute(
            """SELECT * FROM transactions
               WHERE provider=? AND account_number=? AND identifier=?""",
            (provider, account_number, identifier),
        ).fetchone()

        installments = t.get("installments") or {}
        installments_n = installments.get("number") if isinstance(installments, dict) else None
        installments_total = installments.get("total") if isinstance(installments, dict) else None

        row = {
            "provider": provider,
            "account_number": account_number,
            "identifier": identifier,
            "txn_type": t.get("type"),
            "txn_date": t.get("date"),
            "processed_date": t.get("processedDate"),
            "original_amount": t.get("originalAmount"),
            "original_currency": t.get("originalCurrency"),
            "charged_amount": t.get("chargedAmount"),
            "charged_currency": t.get("chargedCurrency"),
            "description": t.get("description"),
            "memo": t.get("memo"),
            "category": t.get("category"),
            "status": t.get("status"),
            "installments_n": installments_n,
            "installments_total": installments_total,
            "raw_json": json.dumps(t, ensure_ascii=False, sort_keys=True),
        }

        if existing is None:
            c.execute(
                """INSERT INTO transactions(
                       provider, account_number, identifier,
                       txn_type, txn_date, processed_date,
                       original_amount, original_currency,
                       charged_amount, charged_currency,
                       description, memo, category, status,
                       installments_n, installments_total,
                       raw_json,
                       first_seen_at, last_seen_at, last_changed_at
                   ) VALUES (
                       :provider, :account_number, :identifier,
                       :txn_type, :txn_date, :processed_date,
                       :original_amount, :original_currency,
                       :charged_amount, :charged_currency,
                       :description, :memo, :category, :status,
                       :installments_n, :installments_total,
                       :raw_json,
                       :now, :now, NULL
                   )""",
                {**row, "now": now},
            )
            return True, []

        changes: list[dict[str, Any]] = []
        col_map = {
            "processedDate": ("processed_date", row["processed_date"]),
            "chargedAmount": ("charged_amount", row["charged_amount"]),
            "chargedCurrency": ("charged_currency", row["charged_currency"]),
            "status": ("status", row["status"]),
            "category": ("category", row["category"]),
        }
        for json_key in _CHANGE_TRACKED:
            col, new_v = col_map[json_key]
            old_v = existing[col]
            if _values_changed(old_v, new_v):
                changes.append({
                    "field": json_key,
                    "old": _stringify(old_v),
                    "new": _stringify(new_v),
                })
                c.execute(
                    """INSERT INTO transaction_changes(
                           provider, account_number, identifier,
                           field, old_value, new_value, changed_at
                       ) VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (
                        provider,
                        account_number,
                        identifier,
                        json_key,
                        _stringify(old_v),
                        _stringify(new_v),
                        now,
                    ),
                )

        # Always update last_seen_at + raw_json. Tracked-field columns get
        # the new values; non-tracked fields (description, memo, original_*)
        # also refreshed in case the scraper backfills better data.
        c.execute(
            """UPDATE transactions SET
                   txn_type=:txn_type,
                   txn_date=:txn_date,
                   processed_date=:processed_date,
                   original_amount=:original_amount,
                   original_currency=:original_currency,
                   charged_amount=:charged_amount,
                   charged_currency=:charged_currency,
                   description=:description,
                   memo=:memo,
                   category=:category,
                   status=:status,
                   installments_n=:installments_n,
                   installments_total=:installments_total,
                   raw_json=:raw_json,
                   last_seen_at=:now,
                   last_changed_at = CASE WHEN :had_change THEN :now ELSE last_changed_at END
               WHERE provider=:provider AND account_number=:account_number
                     AND identifier=:identifier""",
            {**row, "now": now, "had_change": 1 if changes else 0},
        )
        return False, changes

    # --- query ------------------------------------------------------------

    def new_since(
        self,
        since_iso: str,
        provider: str | None = None,
    ) -> list[dict[str, Any]]:
        """Transactions whose `first_seen_at` is >= since_iso."""
        q = "SELECT * FROM transactions WHERE first_seen_at >= ?"
        params: list[Any] = [since_iso]
        if provider:
            q += " AND provider=?"
            params.append(provider)
        q += " ORDER BY processed_date ASC, txn_date ASC, identifier ASC"
        with self.conn() as c:
            return [dict(r) for r in c.execute(q, params).fetchall()]

    def changes_since(
        self,
        since_iso: str,
        provider: str | None = None,
    ) -> list[dict[str, Any]]:
        """Field-level changes (FX conversion, status flip, ...) since X."""
        q = "SELECT * FROM transaction_changes WHERE changed_at >= ?"
        params: list[Any] = [since_iso]
        if provider:
            q += " AND provider=?"
            params.append(provider)
        q += " ORDER BY changed_at ASC, id ASC"
        with self.conn() as c:
            return [dict(r) for r in c.execute(q, params).fetchall()]

    def pending_foreign_currency(
        self,
        *,
        provider: str | None = None,
    ) -> list[dict[str, Any]]:
        """Txns whose chargedCurrency is not ILS — almost always pending FX
        purchases that haven't been priced into shekels yet. The agent
        should call them out separately so we know to revisit them after
        the next scrape converts them to ILS."""
        q = "SELECT * FROM transactions WHERE charged_currency IS NOT NULL AND charged_currency != 'ILS'"
        params: list[Any] = []
        if provider:
            q += " AND provider=?"
            params.append(provider)
        q += " ORDER BY txn_date DESC"
        with self.conn() as c:
            return [dict(r) for r in c.execute(q, params).fetchall()]

    def stats(self) -> dict[str, Any]:
        with self.conn() as c:
            row = c.execute(
                "SELECT COUNT(*) AS n, MIN(first_seen_at) AS oldest, MAX(last_seen_at) AS newest FROM transactions"
            ).fetchone()
            scrapes = c.execute(
                "SELECT COUNT(*) AS n, MAX(scraped_at) AS last_scrape FROM scrapes"
            ).fetchone()
            return {
                "txn_count": row["n"],
                "oldest_first_seen_at": row["oldest"],
                "newest_last_seen_at": row["newest"],
                "scrape_count": scrapes["n"],
                "last_scrape_at": scrapes["last_scrape"],
                "db_path": str(self.path),
            }
