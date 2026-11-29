---
description: Log and summarize the user's personal expenses in monthly markdown files. Use when User says "track this expense", "I spent X on Y", "log this charge", or asks for a monthly / weekly spend summary.
---

# Expense Tracking

## Storage

Expenses live in `~/ai/personal/` as `<month>-<year>-expenses-summary.md` (e.g. `april-2026-expenses-summary.md`). That file already exists — follow its format. If a new month starts, create a new file using the same structure.

## When to use

- "I just spent X on Y" → log it.
- "How much did I spend on food this month?" → summarize.
- "Monthly summary" → aggregate and categorize.

## Procedure (log)

1. Read the current month's file (create if missing).
2. Append the entry with: date (today if unstated), amount + currency, category, description, payment method (card/cash/bank) if known.
3. Don't reformat existing entries.
4. Report the new running total for the month.

## Procedure (summarize)

1. Read the target month's file.
2. Aggregate by category. Show: category, total, % of month.
3. Flag any unusually large single charge (> 2× category average).
4. Compare to prior month if that file exists.

## Conventions

- Currency: default ILS unless User specifies. Always show symbol.
- Categories: keep consistent with what's already in the file. Don't invent new ones without asking.
- Dates: YYYY-MM-DD.

## Boundaries

- Never commit expense files to git in this repo — they live in `~/ai/personal/`, not here.
- Don't speculate about intent ("you shouldn't have bought X") unless asked.
