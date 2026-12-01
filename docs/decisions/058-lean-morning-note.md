# 058: A lean first morning note

Date: 2026-11-29

## Context

The full note design has ten sections, a per-region and per-unit-type table, revision diffs, a
30-day outlook, job health and spend lines. None of it reaches a reader until something is sent.
The first goal is one real note, built from live data and emailed, that a desk can check against
its sources.

## Options

- Build the full design first, then send.
- Send a lean note now, with the same rules on numbers and sources, and add sections later.

## Decision

The second. The note is one page with:

- a header line: kb/d offline now, the outage count, and the regulator-only count;
- the two-sentence summary, or a fixed fallback line;
- new outages since the last sent note, ongoing outages, and restarts, both those reported in
  the window and those expected within 7 days, each with source links. Each chain shows in one
  list only: new in the window goes under new, with its expected restart date; else an open
  outage expected back within 7 days goes under restarts; else ongoing. An overdue one stays
  ongoing;
- the EIA weekly US utilisation line, with the change from the week before.

The rules that do not change:

- Every number comes from SQL at one cut-off, `outage_cutoff()`. Python formats and never adds.
- "Since the last note" is the window after the previous sent note, or the 24 hours before the
  cut-off when there is none.
- Regulator-only chains are left out of capacity and counted on their own. A chain is new in the
  window in which its first non-regulator source became known, so a regulator report that a
  company later confirms shows as new on that day.
- The summary model sees computed figures and reference names only, never article text. Every
  number in its two sentences must be one it was given, in digits. Number words, links, markup,
  a second sentence in one field, a rise or fall that contradicts the EIA direction, or an EIA
  sentence on utilisation without the move phrase from SQL (such as "down 1.1") give the
  fallback line.
- The call's model, tokens and cost go in the note row in the same commit, so `llm_spend` counts
  it under the daily cap.
- At most one sent note per Dubai date. A run holds a session lock from the sent check until
  the send is recorded, so a second run at the same time, or later that day, sends nothing.

Templates are plain Python with `html.escape` on every value, not Jinja2, so no new dependency.
A link is only made from an http or https URL.

## Consequences

- No region or unit-type table, revision lines, 30-day outlook, job health or spend footer yet.
  They are additions to the same queries and renderer.
- The app crontab runs the note at 02:00 UTC, with retries at 02:20 and 03:00. `make note-send`
  still runs it by hand.
- There is no separate test send. `note-preview` writes the note with no model call, no send and
  no row; `note-send` is the real send.
- A failed send leaves a `send_failed` row. The next run for the same Dubai date does not build
  a new note: it sends that stored row's subject, html and text again under the same key,
  `refinery-watch-note-<date>`, so the provider drops it if the first attempt went out. A 409
  `invalid_idempotent_request` means an email already went out under the key; the row is marked
  sent with `send_detail = idempotent_conflict`. (Amended 2026-12-01; the first version built a new
  row with a new key, which could send the note twice.)

## Amendment, 2026-12-01: one flare signal line

The note gains a FLARE SIGNAL section after the outage lists and EIA, with one line: the plants
whose `flare_day` z on the latest complete scored UTC day clears the signal threshold (record
039), with the count from SQL. For example "Flare signal (not an outage), UTC day 30 Nov: 2
plants above their own normal: X (approximate footprint), Y.", or with one plant "1 plant above
its own normal: X." A plant whose footprint is not an OSM outline is marked "approximate
footprint".

- A day is settled when it has ended and 3 hours of NRT latency have passed at the cut-off,
  `day <= ((as_of - 3 hours) at UTC)::date - 1`, and every plant row for it was scored after
  those 3 hours, `known_at >= day + 1 + 3 hours` (UTC). The line uses the latest settled day. A
  day with any row scored sooner is skipped for the one before. The live fetch scores the
  current UTC day as it goes, so at 06:00 Dubai the newest scored day is partial and would read
  as quiet, and the day the note reads was first scored 2 hours after it ended.
- The live fetch covers two days ago to today, so the morning run fetches the note's day again
  after latency. `flare_day_write` (r0012) writes a row scored inside latency again on a later
  call, live or backfill, even with the same figures, so its `known_at` moves past the 3 hours.
  The research takes a day's first flag from its earliest flagged row, so that rewrite does not
  move lead times.
- It is a signal. It is not in any outage list or total, and it is not in the summary facts, so
  the model never sees it.
- A complete scored day with no plant above normal gets a fixed line, "no plants above their own
  normal". Silence would look the same as a flare fetch that stopped, and the fixed line says
  the signal ran. When no complete day has a score yet, or no signal threshold exists as of the
  cut-off, there is no section.
- The line shows the UTC day it is about, so an old day is visible as old.
- When the section is shown, the footer adds "Flare detections: NASA FIRMS VIIRS."
