# 023: Scoring extraction against the golden set

Date: 2026-11-11

Amended: 2026-11-15. The spend limit is now a hard 2.00 USD per run, and scores are reported per
field as well as per event.

## Context

Precision and recall against the 12-article golden set are the measure of the extractor. Real
numbers need real model calls, which cost money. Tests and CI never call the API. The golden labels
and articles contain publisher text, which is never committed. `outage_event` rows can never be
deleted, so golden rows must never reach the production database. A score per event alone does not
show which part of a row is wrong.

## Options

- Recorded responses only. Free and repeatable, but the first recording still needs a live run, and
  replaying old answers says nothing about a new prompt.
- Live calls through the pipeline against the production database. Real, but writes golden rows
  into an append-only table for good.
- Live calls through the full pipeline against a throwaway schema in the laptop database, saving
  each response, with a replay mode that re-scores saved responses at no cost.

## Decision

The third. `make golden-score` is an operator command. It refuses any database host that is not
loopback, creates a fresh schema, migrates it, loads the reference data, runs every golden article
through the same pre-filter, client, validation, matching and write path as production, scores the
result, and drops the schema. Live mode needs the API key in the shell and an explicit `--yes`.
Responses are saved outside the committed tree. `--replay` re-scores them with no API call, for
changes to matching or validation.

Spend has a hard limit of 2.00 USD per run. `--max-usd` defaults to 2.00. A value above 2.00, at
or below zero, or not a number is refused before anything else runs, and nothing can raise it. The
client holds the smaller of `--max-usd` and the daily cap, so the run never spends past either.

An event matches when refinery id, unit code and event type agree, one to one within an article.
Precision and recall are reported at two stages: rows the model produced that passed validation,
and rows that reached `outage_event` as a row or a corroboration.

Fields are scored on a looser pairing: same refinery and same family (outage or restart), same unit
first, then the closest start date. The fields are unit code, event type, capacity, capacity basis,
start date and expected restart date. Unit code, event type and basis must be exact. Capacity is
right within 5 percent or 0.5 kb/d, whichever is larger, which is half the 10 percent threshold
for an event. Dates are right within one day, because a source's local date can be a day ahead of
UTC. Precision is correct values over all predicted rows that give a value. Recall is correct
values over all golden rows that have one. So a missed event counts against every field it holds.
Exact matches, null pairs and accuracy on found events are reported beside them. Confidence is
reported as agreement only.

## Consequences

The numbers measure the real pipeline. Laptop spend is not seen by the production cap; the 2.00
limit holds per run, and the workspace spend limit covers repeated runs. Field scores show whether
a miss is the model, the validation or the reference data. Golden labels that disagree with current
rules count against the score until the labels are corrected, and the report lists them. To undo,
delete the command.
