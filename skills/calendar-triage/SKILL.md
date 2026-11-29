---
description: Review the user's upcoming Google Calendar events — surface conflicts, prep items, and things worth declining. Use when asked about "my calendar", "what's today", "any conflicts", "upcoming meetings", or to review a specific day/week.
---

# Calendar Triage

## When to use

- "What's on my calendar today / tomorrow / this week?"
- "Any conflicts?"
- "What do I need to prep for?"
- "Should I decline X?"

## Procedure

1. **Get current time first** (`google-calendar-get-current-time`) — don't assume.
2. **List events** for the requested window (default: today + next 3 days) on `work@example.com`.
3. **For each event, note**:
   - Time, duration, title, attendees count.
   - Whether User is organizer or invitee.
   - RSVP status if invitee.
   - Conference link present? Location?
4. **Flag**:
   - **Conflicts** (overlapping events User has accepted).
   - **Back-to-back** stretches > 3 hours without a break.
   - **Low-signal meetings** (large attendee count, no agenda in description, User is optional) — suggest declining.
   - **Prep needed** (meetings with external attendees, interviews, reviews where User presents).
   - **Missing info** (no location, no link, no description for a meeting > 30 min).

## Output shape

Start with a 1-line summary ("3 meetings today, 1 conflict tomorrow, nothing critical Friday"). Then table or bulleted day-by-day breakdown. End with 1–3 recommended actions (decline X, prep notes for Y, move Z).

## Boundaries

- Do **not** decline/accept/move events without explicit confirmation from User.
- Drafting a proposed decline message is fine; sending is not.
