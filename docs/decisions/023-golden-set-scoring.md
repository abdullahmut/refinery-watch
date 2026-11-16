# 023: Scoring extraction against the golden set

Date: 2026-11-11

Amended: 2026-11-15. The spend limit is now a hard 2.00 USD per run, and scores are reported per
field as well as per event.

Amended: 2026-11-16. The owner decided that the 2.00 USD run cap is separate from the daily cap,
that eval spend is logged tagged as eval, and set the final field tolerances.

Amended: 2026-11-16, after review. Reports and saved responses go to a folder outside the
repository, never under `docs/specs`.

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
Reports and saved responses go to `GOLDEN_OUT_DIR`, by default a `runs` folder beside the golden
file, with `results/` and `saved/` under it. The runner refuses a folder inside the repository,
because saved responses quote publisher text. `--replay` re-scores saved responses with no API
call, for changes to matching or validation.

Spend has a hard limit of 2.00 USD per run. `--max-usd` defaults to 2.00. A value above 2.00, at
or below zero, or not a number is refused before anything else runs, and nothing can raise it.
The owner decided on 2026-11-16 that this cap is separate from the 1.50 USD daily cap: the client
holds `--max-usd` over this run's eval spend, and the daily cap is not read. Every call in the
throwaway schema is an `extraction` row tagged `eval` (record 020). Before the schema is dropped,
the run writes one summary row, with its calls, tokens, cost and cap, to `golden_run` in the main
local schema, the one `make up` migrates. `llm_spend` lists that row tagged eval, and the daily
check never counts it. A live run refuses to start if that table is missing. If the summary write
fails, the schema is kept so the spend can still be read.

An event matches when refinery id, unit code and event type agree, one to one within an article.
Precision and recall are reported at two stages: rows the model produced that passed validation,
and rows that reached `outage_event` as a row or a corroboration.

Fields are scored on a looser pairing: same refinery and same family (outage or restart), same unit
first, then the closest start date. The owner set the fields and tolerances on 2026-11-16.
Refinery, unit and event type must be exact; refinery is equal on every pair by construction and
keeps its set score. Planned against unplanned is the event type field: pairs share a family, so
the only event type error a pair can show is planned for unplanned or the reverse. It is not
scored twice. Start date is right within one day, because a source's local date can be a day
ahead of UTC. Capacity offline is right within 10 percent of the gold figure, with no floor, the
same 10 percent that makes a rate change an event. Capacity basis and expected restart date are
not on the owner's list and are no longer scored. Precision is correct values over all predicted
rows that give a value. Recall is correct values over all golden rows that have one. So a missed
event counts against every field it holds.

Exact matches, null pairs and accuracy on found events are reported beside them. Confidence is
reported as agreement only.

## Consequences

The numbers measure the real pipeline. Eval spend is logged, tagged eval, but is not counted by the
production cap; the 2.00 limit holds per run, and the workspace spend limit covers repeated runs.
Per-call eval rows go with the throwaway schema; the summary row stays. Field scores show whether
a miss is the model, the validation or the reference data. Golden labels that disagree with current
rules count against the score until the labels are corrected, and the report lists them. To undo,
delete the command.
