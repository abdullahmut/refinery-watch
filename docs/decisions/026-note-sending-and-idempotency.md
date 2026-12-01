# 026: Sending the note once through Resend

Date: 2026-11-11. Amended 2026-12-01 for migration r0013.

## Context

The note is sent through Resend. The firewall allows only 443 out, so SMTP is not an option. Cron
runs the note at 02:00 UTC with retries at 02:20 and 03:00, a send can time out after Resend has
accepted it, and the process can die between the send and the database update. The desk must get
one email per day.

## Options

- The official `resend` Python package. It pulls in `requests`, a second HTTP stack beside the
  `httpx` the adapters already use, for one POST.
- `httpx` posting to `https://api.resend.com/emails`.
- Either, with a status check in the database only. A lost response then means a second email.

## Decision

`httpx`, with three guards.

- At most one note row per Asia/Dubai date can be `sent`, by a partial unique index. A run that
  finds a sent row for the date does nothing.
- Every send for a date uses the same `Idempotency-Key` header, `refinery-watch-note-<date>`, where
  the date is the Dubai note date. If a response was lost, Resend drops a second request that
  carries the same key and the same payload.
- The row stores the subject (added in r0013), the HTML body and the text body. A retry that finds
  a `built` or `send_failed` row for the date resends that row's stored subject and bodies under
  the date key. It does not build a new note or call the model again, so the payload is the same.

Resend answers `409 invalid_idempotent_request` when a key comes back with a different payload.
That means an email already went out under the key, so the row is marked `sent` with
`send_detail = 'idempotent_conflict'` and no message id, and nothing is sent again. This can
happen when the sender or recipients changed between attempts, or for a row built before r0013,
which has no stored subject and is rebuilt. Errors are stored as status and error name only.

## Consequences

A retry is safe while Resend keeps the key, 24 hours. The note is built at 06:00 Dubai time, so the
retries at 06:20 and 07:00 are well inside it. The app role can update only the status columns of a
note (`status`, `sent_at`, `provider_message_id`, `send_detail`), so a built note's content cannot
change. A row marked `idempotent_conflict` may differ from the email that went out; the runbook
says to check the inbox rather than send again by hand. To undo, drop the header and go back to a
key per row.
