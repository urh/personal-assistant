"""Token usage & USD cost tracking + daily budget advisor for Gemini / Antigravity."""
from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

log = logging.getLogger(__name__)

IL_TZ = ZoneInfo("Asia/Jerusalem")

# Standard Paid Tier pricing in USD per 1,000,000 tokens.
# Note: Gemini bills thinking/reasoning tokens at the output token rate, and
# `prompt_token_count` includes `cached_content_token_count` (which is billed
# at the discounted cached rate).
@dataclass(frozen=True)
class ModelPricing:
    input_per_m: float
    cached_per_m: float
    output_per_m: float  # applies to candidates + thoughts


# Prefix-matched in order (most specific first).
_MODEL_PRICING: tuple[tuple[str, ModelPricing], ...] = (
    # Gemini 4 family
    ("gemini-4-neon", ModelPricing(3.00, 0.15, 15.00)),
    ("gemini-4-hydrogen", ModelPricing(1.50, 0.15, 7.50)),
    # Gemini 3.x family
    ("gemini-3.8-flash", ModelPricing(0.75, 0.075, 3.75)),
    ("gemini-3.5-flash-lite", ModelPricing(0.10, 0.01, 0.40)),
    ("gemini-3.1-pro", ModelPricing(2.00, 0.20, 12.00)),
    ("gemini-3-pro", ModelPricing(2.00, 0.20, 12.00)),
    ("gemini-3-flash", ModelPricing(0.50, 0.05, 3.00)),
    # Gemini 2.5 family
    ("gemini-2.5-flash-lite", ModelPricing(0.10, 0.01, 0.40)),
    ("gemini-2.5-flash", ModelPricing(0.30, 0.03, 2.50)),
    ("gemini-2.5-pro", ModelPricing(1.25, 0.125, 10.00)),
)

_DEFAULT_PRICING = ModelPricing(2.00, 0.20, 12.00)


def normalize_model_name(model: str) -> str:
    raw = (model or "").strip().lower()
    if raw.startswith("models/"):
        raw = raw[len("models/"):]
    if ":" in raw:
        raw = raw.rpartition(":")[0].strip()
    return raw


def get_model_pricing(model: str) -> ModelPricing:
    base = normalize_model_name(model)
    for prefix, pricing in _MODEL_PRICING:
        if base.startswith(prefix):
            return pricing
    return _DEFAULT_PRICING


def compute_cost_usd(
    model: str,
    *,
    prompt_tokens: int = 0,
    cached_tokens: int = 0,
    output_tokens: int = 0,
    thought_tokens: int = 0,
) -> float:
    """Compute estimated USD cost for one Gemini API call or turn."""
    pricing = get_model_pricing(model)
    p = max(0, int(prompt_tokens or 0))
    c = min(p, max(0, int(cached_tokens or 0)))
    uncached_in = max(0, p - c)
    billable_out = max(0, int(output_tokens or 0)) + max(0, int(thought_tokens or 0))
    cost = (
        (uncached_in / 1_000_000.0) * pricing.input_per_m
        + (c / 1_000_000.0) * pricing.cached_per_m
        + (billable_out / 1_000_000.0) * pricing.output_per_m
    )
    return round(cost, 6)


def short_model_label(model: str) -> str:
    raw = (model or "").strip().lower()
    if raw.startswith("models/"):
        raw = raw[len("models/"):]
    level = ""
    if ":" in raw:
        raw, _, level = raw.rpartition(":")
    short_map = {
        "gemini-4-neon": "neon",
        "gemini-4-hydrogen": "hydrogen",
        "gemini-3.8-flash": "3.8-flash",
        "gemini-3.5-flash-lite": "3.5-lite",
        "gemini-3.1-pro": "3.1-pro",
        "gemini-2.5-flash": "2.5-flash",
        "gemini-2.5-pro": "2.5-pro",
    }
    name = short_map.get(raw, raw or "gemini")
    lvl_map = {"minimal": "min", "low": "low", "medium": "med", "high": "high", "extra_high": "xhigh"}
    if level:
        return f"{name}:{lvl_map.get(level, level)}"
    return name


def _fmt_tok(n: int) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.2f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}K"
    return str(n)


def format_usd(amount: float) -> str:
    if amount >= 1.0:
        return f"${amount:.2f}"
    if amount >= 0.01:
        return f"${amount:.3f}"
    if amount > 0:
        return f"${amount:.4f}"
    return "$0.00"


def format_action_cost_footer(
    cost_usd: float,
    *,
    model: str = "",
    prompt_tokens: int = 0,
    cached_tokens: int = 0,
    output_tokens: int = 0,
    thought_tokens: int = 0,
) -> str:
    """One-line WhatsApp footer showing the cost of a single bot action."""
    billable_out = max(0, int(output_tokens or 0)) + max(0, int(thought_tokens or 0))
    p = max(0, int(prompt_tokens or 0))
    c = min(p, max(0, int(cached_tokens or 0)))
    if p == 0 and billable_out == 0 and cost_usd <= 0:
        return ""
    bits = [f"{_fmt_tok(p)} in"]
    if c > 0 and p > 0:
        pct = int(round(100 * c / p))
        if pct >= 10:
            bits.append(f"{pct}% cache")
    bits.append(f"{_fmt_tok(billable_out)} out")
    if model:
        bits.append(short_model_label(model))
    return f"💸 {format_usd(cost_usd)} ({' · '.join(bits)})"


def resolve_data_dir(workspace: Path | None = None) -> Path:
    raw = os.environ.get("BOT_DATA_DIR", "").strip()
    if raw:
        p = Path(raw)
        if not p.is_absolute() and workspace is not None:
            p = workspace / p
        return p
    if workspace is not None:
        return workspace / "bot" / "data"
    return Path("/opt/assistant/bot/data")


def append_cost_event(data_dir: Path, record: dict[str, Any]) -> None:
    """Append a structured usage/cost record to `agent_runs.jsonl`."""
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
        audit_path = data_dir / "agent_runs.jsonl"
        line = json.dumps(record, ensure_ascii=False) + "\n"
        with audit_path.open("a", encoding="utf-8") as f:
            f.write(line)
        if audit_path.stat().st_size > 1024 * 1024:
            lines = audit_path.read_text(encoding="utf-8").splitlines()[-2000:]
            audit_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    except OSError:
        log.debug("failed appending cost event", exc_info=True)


def load_cost_events(data_dir: Path) -> list[dict[str, Any]]:
    audit_path = data_dir / "agent_runs.jsonl"
    if not audit_path.exists():
        return []
    out: list[dict[str, Any]] = []
    try:
        for line in audit_path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(rec, dict):
                out.append(rec)
    except OSError:
        return []
    return out


def _event_dt_il(rec: dict[str, Any]) -> datetime | None:
    raw = str(rec.get("ts") or "").strip()
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(IL_TZ)


def _rec_cost(rec: dict[str, Any]) -> float:
    val = rec.get("cost_usd")
    if isinstance(val, (int, float)) and val >= 0:
        return float(val)
    p = rec.get("prompt_tokens") or rec.get("in_tokens") or 0
    o = rec.get("output_tokens") or rec.get("out_tokens") or 0
    c = rec.get("cached_tokens") or 0
    th = rec.get("thought_tokens") or 0
    if p or o or th:
        return compute_cost_usd(
            str(rec.get("model") or ""),
            prompt_tokens=int(p),
            cached_tokens=int(c),
            output_tokens=int(o),
            thought_tokens=int(th),
        )
    return 0.0


def format_quick_cost_summary(
    data_dir: Path,
    *,
    now: datetime | None = None,
    monthly_target_usd: float = 10.0,
) -> str:
    """Compact one-line cost summary for `עוזרי סטטוס בוט`."""
    now_il = (now or datetime.now(IL_TZ)).astimezone(IL_TZ)
    today_date = now_il.date()
    week_cutoff = now_il - timedelta(days=7)
    today_cost = 0.0
    today_n = 0
    week_cost = 0.0
    week_days: set[Any] = set()
    for rec in load_cost_events(data_dir):
        dt = _event_dt_il(rec)
        if dt is None:
            continue
        c = _rec_cost(rec)
        if c <= 0 and not (rec.get("prompt_tokens") or rec.get("in_tokens")):
            continue
        if dt.date() == today_date:
            today_cost += c
            today_n += 1
        if dt >= week_cutoff:
            week_cost += c
            week_days.add(dt.date())
    days_n = max(1, len(week_days))
    proj_month = (week_cost / days_n) * 30.0 if week_days else today_cost * 30.0
    flag = "⚠️" if proj_month > monthly_target_usd else "✅"
    return (
        f"• עלות API: היום {format_usd(today_cost)} ({today_n} קריאות) | "
        f"7 ימים {format_usd(week_cost)} | צפי חודשי {format_usd(proj_month)} {flag}"
    )


def build_daily_cost_report(
    data_dir: Path,
    *,
    target_monthly_usd: float = 10.0,
    max_monthly_usd: float = 20.0,
    now: datetime | None = None,
    only_if_alert: bool = False,
) -> str | None:
    """Build the daily Hebrew WhatsApp cost report + budget optimization advice.

    When ``only_if_alert=True``, returns ``None`` (stay silent) unless spending
    is projected to exceed ``target_monthly_usd`` (or MTD spend already reached
    >= 80% of ``target_monthly_usd``).
    """
    now_il = (now or datetime.now(IL_TZ)).astimezone(IL_TZ)
    today = now_il.date()
    daily_target = target_monthly_usd / 30.0
    daily_max = max_monthly_usd / 30.0
    week_cutoff = now_il - timedelta(days=7)

    events = load_cost_events(data_dir)
    today_recs: list[tuple[datetime, dict[str, Any], float]] = []
    week_recs: list[tuple[datetime, dict[str, Any], float]] = []
    mtd_cost = 0.0
    mtd_tracked = 0

    for rec in events:
        dt = _event_dt_il(rec)
        if dt is None:
            continue
        c = _rec_cost(rec)
        has_usage = c > 0 or bool(rec.get("prompt_tokens") or rec.get("in_tokens"))
        if not has_usage:
            continue
        if dt.year == today.year and dt.month == today.month:
            mtd_cost += c
            mtd_tracked += 1
        if dt.date() == today:
            today_recs.append((dt, rec, c))
        if dt >= week_cutoff:
            week_recs.append((dt, rec, c))

    today_cost = sum(c for _, _, c in today_recs)
    today_proj = today_cost * 30.0

    week_by_day: dict[Any, float] = {}
    for dt, _, c in week_recs:
        week_by_day[dt.date()] = week_by_day.get(dt.date(), 0.0) + c
    active_days = max(1, len(week_by_day))
    avg_daily = sum(week_by_day.values()) / active_days if week_by_day else today_cost
    avg_proj = avg_daily * 30.0

    approaching_cap = (mtd_cost >= target_monthly_usd * 0.80) or (mtd_cost >= max_monthly_usd * 0.80)
    over_target = (today_cost > daily_target) or (avg_proj > target_monthly_usd) or approaching_cap
    over_max = (today_cost > daily_max) or (avg_proj > max_monthly_usd) or (mtd_cost >= max_monthly_usd * 0.85)

    if only_if_alert and not over_target:
        return None

    header_emoji = "🚨" if over_max else ("⚠️" if over_target else "✅")
    lines = [
        f"💰 *דוח עלות API יומי — {today.strftime('%d.%m.%Y')}* {header_emoji}",
        "",
        f"• *היום:* {format_usd(today_cost)} ({len(today_recs)} פעולות) → צפי חודשי לפי היום: *{format_usd(today_proj)}*",
        f"• *ממוצע ({active_days} ימים אחרונים):* {format_usd(avg_daily)}/יום → צפי חודשי: *{format_usd(avg_proj)}*",
        f"• *מצטבר החודש (במעקב):* {format_usd(mtd_cost)} ({mtd_tracked} פעולות)",
        f"• *יעד תקציב:* ${target_monthly_usd:.0f}/חודש (${daily_target:.2f}/יום) | תקרה מקסימלית: ${max_monthly_usd:.0f}/חודש",
    ]

    if not today_recs:
        lines.append("\nלא נרשמו היום פעולות API בעלות מדווחת.")
        return "\n".join(lines)

    # Breakdown by source
    src_labels = {
        "agent": "צ׳אט / עוזר",
        "chat": "צ׳אט / עוזר",
        "gan_photos": "תמונות גן (Vision)",
        "aviv_gan": "תמונות גן (Vision)",
        "transcribe": "תמלול קולי",
        "scheduler": "משימות מתוזמנות",
    }
    by_source: dict[str, list[float]] = {}
    by_model: dict[str, list[float]] = {}
    for _, rec, c in today_recs:
        src = src_labels.get(str(rec.get("source") or "agent"), str(rec.get("source") or "אחר"))
        by_source.setdefault(src, []).append(c)
        mdl = short_model_label(str(rec.get("model") or "unknown"))
        by_model.setdefault(mdl, []).append(c)

    lines.append("\n*פילוח לפי מקור:*")
    for src, costs in sorted(by_source.items(), key=lambda kv: sum(kv[1]), reverse=True):
        lines.append(f"• {src}: {format_usd(sum(costs))} ({len(costs)} קריאות)")

    lines.append("\n*פילוח לפי מודל:*")
    for mdl, costs in sorted(by_model.items(), key=lambda kv: sum(kv[1]), reverse=True):
        lines.append(f"• `{mdl}`: {format_usd(sum(costs))} ({len(costs)} קריאות)")

    # Top 3 costliest actions today
    top3 = sorted(today_recs, key=lambda x: x[2], reverse=True)[:3]
    lines.append("\n*הפעולות היקרות היום:*")
    for dt, rec, c in top3:
        p = int(rec.get("prompt_tokens") or rec.get("in_tokens") or 0)
        o = int(rec.get("output_tokens") or rec.get("out_tokens") or 0) + int(rec.get("thought_tokens") or 0)
        tools = rec.get("tools") or []
        src = src_labels.get(str(rec.get("source") or "agent"), "פעולה")
        label = str(rec.get("label") or "").strip()
        extra = f" · {label}" if label else (f" · {len(tools)} כלים" if tools else "")
        lines.append(
            f"• {dt.strftime('%H:%M')} — *{format_usd(c)}* ({src}{extra}, "
            f"{_fmt_tok(p)} in / {_fmt_tok(o)} out, `{short_model_label(str(rec.get('model') or ''))}`)"
        )

    # Budget advisor when projected > $10/month (> $0.33/day)
    if over_target:
        recs_for_diag = week_recs if len(week_recs) >= 5 else today_recs
        total_diag = sum(c for _, _, c in recs_for_diag) or 1e-9
        neon_cost = sum(
            c for _, r, c in recs_for_diag
            if "neon" in str(r.get("model") or "").lower()
        )
        aviv_cost = sum(
            c for _, r, c in recs_for_diag
            if str(r.get("source") or "") == "aviv_gan"
        )
        big_prompt_n = sum(
            1 for _, r, _ in recs_for_diag
            if int(r.get("prompt_tokens") or 0) > 60_000
        )
        thought_toks = sum(int(r.get("thought_tokens") or 0) for _, r, _ in recs_for_diag)
        out_toks = sum(int(r.get("output_tokens") or 0) for _, r, _ in recs_for_diag)
        simple_neon_cost = sum(
            c for _, r, c in recs_for_diag
            if "neon" in str(r.get("model") or "").lower()
            and len(r.get("tools") or []) <= 2
            and str(r.get("source") or "agent") != "aviv_gan"
        )

        tips: list[str] = []
        if neon_cost / total_diag >= 0.55:
            est_save = simple_neon_cost * 0.75
            tips.append(
                f"רוב ההוצאה ({int(100 * neon_cost / total_diag)}%) היא על `gemini-4-neon` ($3/$15 למיליון). "
                f"העברת `GEMINI_MODEL_FAST` ל-`gemini-3.8-flash:medium` ($0.75/$3.75 — זול פי 4) "
                f"תחסוך ~75% על בקשות יומיומיות"
                + (f" (חיסכון משוער {format_usd(est_save)} בתקופה שנבדקה)." if est_save >= 0.02 else ".")
            )
        if thought_toks > 0 and thought_toks > out_toks * 1.5:
            tips.append(
                f"טוקני חשיבה (`thoughts`) מהווים חלק גדול מהפלט ({_fmt_tok(thought_toks)} לעומת {_fmt_tok(out_toks)} תשובה) "
                "ומחויבים במחיר output מלא — הורדת thinking ל-`low` במודל המהיר תקצץ משמעותית."
            )
        if big_prompt_n >= 2:
            tips.append(
                f"נרשמו {big_prompt_n} ריצות עם קונטקסט כבד (>60K טוקנים) — איפוס סשן מוקדם יותר או קיצור פלטי כלים יורידו עלויות."
            )
        if aviv_cost / total_diag >= 0.30:
            tips.append(
                f"תמונות הגן מהוות {int(100 * aviv_cost / total_diag)}% מהעלות — אפשר להקטין רזולוציית סינון או להעביר גם את שלב 2 ל-`gemini-3.8-flash`."
            )

        lines.append("\n🧠 *ניתוח והמלצות (חריגה מיעד $10/חודש):*")
        for tip in tips[:3]:
            lines.append(f"• {tip}")

        eff_proj = max(avg_proj, today_proj) if active_days <= 2 else avg_proj
        if eff_proj <= max_monthly_usd:
            lines.append(
                f"• *שורה תחתונה לתקציב:* הצפי ({format_usd(eff_proj)}/חודש) בתוך הטווח של תקרת ה-${max_monthly_usd:.0f}. "
                "אם האיכות של `neon` חשובה לך — אפשר פשוט להגדיל תקרה ל-$15–$20; אם תרצה להישאר מתחת ל-$10 — העבר את `GEMINI_MODEL_FAST` ל-`gemini-3.8-flash:medium`."
            )
        else:
            lines.append(
                f"• *שורה תחתונה לתקציב:* הצפי ({format_usd(eff_proj)}/חודש) *עובר גם את תקרת ה-${max_monthly_usd:.0f}* — "
                "מומלץ ליישם את השינויים למעלה כדי לרדת בבטחה מתחת ל-$10–$20."
            )
    else:
        lines.append(
            f"\n✅ *בקצב הנוכחי עומדים ביעד של ${target_monthly_usd:.0f}/חודש* — אין צורך בשינויים או הגדלת תקציב."
        )

    return "\n".join(lines)
