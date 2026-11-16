# 020: How the daily LLM spend cap is held

Date: 2026-11-11

Status: the cap day boundary is provisional (UTC) until the operator chooses.

Amended: 2026-11-16. The owner decided that the golden eval has its own cap and does not count
against the daily cap. See the last section.

## Context

The system has a hard cap of 1.50 USD a day on model calls, enforced in code. Spend is recorded on
`extraction` rows and on `note` rows. Two jobs spend money, extraction and the note summary. The
cost of a call is only known after it returns, and a call can fail or time out after the API has
already done the work. The extraction model has two rate cards: prompts of 100,000 tokens or fewer
cost less than longer ones.

## Options

- Check spend after each call and stop once over. Simple, but one call can take the day over the
  cap.
- Reserve a pessimistic estimate in a ledger row, then settle it after the call. Exact, but needs an
  update or a second table, and `extraction` is insert-only for the app role.
- Check spend plus a pessimistic estimate of this call before it is sent, holding one advisory lock
  from the check until the call's cost is committed.

## Decision

The third. Before every call the client takes `pg_advisory_xact_lock(7746002)`, reads today's spend
with `llm_spend_usd`, and adds an upper bound for this call. Input tokens are bounded by the UTF-8
byte count of everything sent plus a fixed overhead. A token is never shorter than one byte, so
the bound holds for any tokenizer, including the current Haiku one, which counts about 30 percent
more tokens than the last. Output tokens are bounded by `max_tokens`, which also covers any
thinking tokens. If the input bound is over 100,000 tokens the estimate uses the long-prompt card.
Article bodies are cut at 30,000 characters, so for English text the bound stays far below that.
If spend plus the bound is over the cap, the call is refused and nothing is sent. Equal to the cap
is allowed. The real cost uses the card the reported prompt length selects. It is written in the
same transaction, so the lock is released only when the next check can see the spend.

An error response from the API (rate limit, 4xx, 5xx) is recorded at zero cost. A call that times
out or loses its connection is recorded at the full estimate, because the API may have done the
work. A refusal or a cut-off answer is recorded at the tokens the API reports. The SDK's own retries
are off, so every attempt is checked and recorded.

The day boundary is one setting, `SPEND_CAP_TZ`, `UTC` or `Asia/Dubai`, default `UTC`.

## Consequences

The cap cannot be passed by one call or by two jobs at once. Near the end of the day the last call
or two are refused early, by the gap between the estimate and the real cost, under one cent. A
crash between the response and the commit loses that one call's cost from the count; the workspace
spend limit at Anthropic is the backstop. To undo, remove the lock and the estimate and check after
each call.

## Amendment 2026-11-16: the golden eval budget

The owner decided that the golden eval (record 023) has its own hard cap of 2.00 USD per run, and
that its spend does not count against the 1.50 USD daily cap. Its spend is still logged in the same
place as all other spend, tagged as eval. The daily cap stays a hard cap in code for every
production call.

- `extraction` gains `run_kind`, `production` or `eval`, set at insert and never changed. The
  default is `production`, so a row written without a tag counts against the daily cap. Rows that
  existed before the change were all production calls.
- `llm_spend` gains a `run_kind` column. `llm_spend_usd`, which the daily check reads, sums only
  `production` rows. Eval rows are logged but never block a production call.
- The client takes an eval run id. With one, it checks this run's eval spend plus the call's
  bound against the run cap, under the same lock, and tags its rows `eval`. Without one, it checks
  today's production spend against the daily cap, as before. The run cap can never be set above
  2.00 and the daily cap never above 1.50. Both refuse at the constructor.
- A golden run also writes one summary row to `golden_run` in the main local schema. `llm_spend`
  lists it with purpose `golden_eval` and run kind `eval` (record 023).

The workspace spend limit at Anthropic now has to allow one day of production plus any eval runs.
To undo, drop the run id and go back to one daily check over every row.
