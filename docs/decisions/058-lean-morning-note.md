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
  the window and those expected within 7 days, each with source links;
- the EIA weekly US utilisation line, with the change from the week before.

The rules that do not change:

- Every number comes from SQL at one cut-off, `outage_cutoff()`. Python formats and never adds.
- "Since the last note" is the window after the previous sent note, or the 24 hours before the
  cut-off when there is none.
- Regulator-only chains are left out of capacity and counted on their own.
- The summary model sees computed figures and reference names only, never article text. Every
  number in its two sentences must be one it was given, with no links or markup. Anything else
  gives the fallback line.
- The call's model, tokens and cost go in the note row in the same commit, so `llm_spend` counts
  it under the daily cap.
- At most one sent note per Dubai date. A second run that day sends nothing.

Templates are plain Python with `html.escape` on every value, not Jinja2, so no new dependency.
A link is only made from an http or https URL.

## Consequences

- No region or unit-type table, revision lines, 30-day outlook, job health or spend footer yet.
  They are additions to the same queries and renderer.
- There is no separate test send. `note-preview` writes the note with no model call, no send and
  no row; `note-send` is the real send.
- A failed send leaves a `send_failed` row. The next run builds a new row and sends with a new
  idempotency key.
