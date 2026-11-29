---
description: Plan trips end-to-end — search flights, compare lodging (Airbnb + hotels), check calendar conflicts, and surface a concrete recommendation. Use when User says "plan a trip", "find flights to X", "where should I stay in Y", or mentions dates + a destination.
---

# Travel Planning

## When to use

- "Plan a trip to X from D1 to D2"
- "Find me flights to X"
- "Where should I stay in Y?"
- "I'm going to X next week — what's the setup?"

## Inputs to confirm (ask once if missing)

- Destination + origin (default origin: TLV unless stated).
- Dates (or flexible range).
- Solo / with partner / with family.
- Budget sensitivity (tight / reasonable / splurge).
- Preference: Airbnb vs hotel (or "whatever's best").

## Procedure

1. **Check calendar** (`google-calendar-list-events`) for the trip window — flag any conflicts User might have forgotten. A year out, the work calendar is mostly standing meetings. Mention a real one-off. Do not list the recurring series.
2. **Search flights**. A hotel sketch is not the flight search. If the dates can move by a few days, search a grid: each plausible outbound day against each plausible return day. Read the price on the selected return, not the price printed on the outbound card.
3. **Search lodging**:
   - If Airbnb preferred or "whatever": run Airbnb + hotels in parallel, pick top 3 each.
   - Filter by rating, location proximity to likely areas of interest.
4. **Present recommendation**: one preferred flight + one preferred lodging, with runner-ups. Include total estimated cost.
5. **Offer** to create a placeholder calendar block for the trip (needs confirmation).

## Flights, so a cheap nonstop is not missed

Learned on the Thailand 2027 search. The miss was a method bug, not a missing fare.

- Round trip from the same city. Never add two one-way tickets and call it a round trip.
- The family is 2 adults + Child on a lap. Google Flights shows that as **3 passengers** and the selected total is the price for all three. It is not a per-person price and it is not 3 seats. Put the infant in the search. Do not take a 2-adult total and add a guessed 10%.
- The price on the outbound card is the cheapest return paired with that flight, often a connection. Open the return list and read the row that is actually nonstop. Quote that row, with both dates.
- Do not decide the weekly schedule from one week. El Al TLV-HKT had no nonstop return on Sunday 21 Feb 2027 and did have a nonstop both ways on Wed 3 Feb out / Thu 18 Feb back, at ₪23,412 for the three of them. A search locked to 8-21 Feb reported ₪40,110 and called ₪28,000 Etihad. Both numbers were about a different date pair.
- `searchFlights()` in the local Google Flights client currently returns no offers. The payload shape changed. Use the rendered page.

## Boundaries

- **Never** book anything without explicit confirmation including price.
- Flag non-refundable rates clearly.
- If the destination has known visa/entry requirements User might not have checked, mention once.

## Output shape

```
Summary: ~$X for flights + $Y for Z nights lodging = ~$total
Flights: [top pick], then 2-3 alternatives
Stay: [top pick], then 2-3 alternatives
Calendar: [any conflicts]
Next: shall I [book / hold / draft itinerary]?
```
