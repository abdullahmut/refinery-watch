# 021: One schema for the extraction output

Date: 2026-11-11

Amended: 2026-11-15. The call is `messages.create` with a JSON schema, not `messages.parse`.

## Context

The extraction prompt draft wrote the output schema into the prompt text. Validation needs the same
schema in code, and the API can constrain the answer to a JSON schema. Three copies of one schema
drift apart. The current Haiku model also thinks by default unless told not to, and it refuses
sampling settings such as temperature.

## Options

- Schema in the prompt text only, parse the reply as JSON. The model can still return anything.
- Forced tool use with the schema as the tool input. Current models reject a forced `tool_choice`,
  so this is not available.
- The API's structured output, given the Pydantic model, which constrains the answer to the schema.

## Decision

Structured output only. The Pydantic models in `extract/schema.py` are the only definition. The
call is `messages.create` with `output_config.format` set to a JSON schema generated from the
model class. The client reads the text block and validates it against the same class itself.
`messages.parse` was the first choice, but in the pinned SDK it raises on a reply that does not
validate or was cut off, and the call's token usage is lost with it. A call whose cost cannot be
recorded breaks the spend cap (record 020). Every object in the generated schema lists all its
fields as required and allows no extra properties. The prompt describes what each field means and does not repeat the
schema. A reply that fails validation goes to review, never to `outage_event`.

No temperature or other sampling setting is sent. The API rejects them. Steady output comes from
the prompt, the schema and low effort.

Thinking is off, at effort `low`. Extraction is reading one article and copying facts into fixed
fields; the rules are in the prompt. Thinking tokens are billed as output and vary from call to
call, so turning it off gives the lowest and steadiest cost, keeps the whole `max_tokens` budget for
the answer, and makes a cut-off answer less likely. If the golden set shows errors that reasoning
would fix, adaptive thinking at low effort is the next thing to try, with a new prompt version and
a larger `max_tokens`.

A prompt file never changes once it has produced a stored row. A change is a new file and a new
`prompt_version`.

## Consequences

Changing a field means changing one class. A schema keyword the API does not accept is still
enforced by Pydantic on the returned object. To undo, put the schema back in the prompt and parse
the text.
