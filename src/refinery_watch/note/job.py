"""Builds the note at one cut-off, adds the checked summary, stores it and sends it once."""

import json
import logging
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Final, Literal

from refinery_watch.db.connect import Conn
from refinery_watch.llm.client import CallOutcome, CappedClient, CapReached
from refinery_watch.mail.resend import Email, Mailer
from refinery_watch.note import render
from refinery_watch.note.queries import Figures, cutoff, load_figures, sent_today, window
from refinery_watch.note.summary import SummaryOutput, build_request, check, facts, refusal
from refinery_watch.sources.store import RunOutcome, finish_run, start_run

JOB: Final = "note"
log = logging.getLogger("refinery_watch.note")

INSERT_SQL: Final = """
INSERT INTO note (note_date, as_of, job_run_id, status, figures, subject, body_text, body_html,
                  summary, summary_model, summary_called_at, summary_tokens_in,
                  summary_tokens_out, summary_cost_usd)
VALUES (%(note_date)s, %(as_of)s, %(job_run_id)s, 'built', %(figures)s, %(subject)s,
        %(body_text)s, %(body_html)s, %(summary)s, %(summary_model)s,
        CASE WHEN %(summary_model)s::text IS NULL THEN NULL ELSE clock_timestamp() END,
        %(tokens_in)s, %(tokens_out)s, %(cost_usd)s)
RETURNING id
"""

# The newest stored note for the date that was never marked sent, from a run that failed or was
# killed after the row was written.
UNSENT_SQL: Final = """
SELECT id, note_date, subject, body_html, body_text FROM note
WHERE note_date = %(note_date)s AND status IN ('built', 'send_failed') AND subject IS NOT NULL
ORDER BY id DESC LIMIT 1
"""
# A note run is killed after 15 minutes plus 1 (infra/cron/app.cron), so its job_run row is stale
# after 17 and the 02:20 retry can start.
STALE_AFTER: Final = timedelta(minutes=17)
# Resend's answer when the key was already used with another payload: an email went out under it.
KEY_ALREADY_USED: Final = "409 invalid_idempotent_request"

Result = Literal["sent", "already_sent", "already_running", "send_failed"]
NOTE_LOCK_KEY: Final = 7746101


@dataclass(frozen=True, slots=True)
class Built:
    note_id: int
    note: render.Note
    html: str
    text: str
    note_date: date

    def outgoing(self) -> "Outgoing":
        return Outgoing(self.note_id, self.note_date, self.note.subject, self.html, self.text)


@dataclass(frozen=True, slots=True)
class Outgoing:
    """Exactly what is mailed for one stored note row."""

    note_id: int
    note_date: date
    subject: str
    html: str
    text: str


def _jsonable(value: object) -> object:
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    return str(value)


def figures_json(figures: Figures) -> str:
    data: dict[str, Any] = {
        "as_of": figures.window.as_of,
        "prev_as_of": figures.window.prev_as_of,
        "totals": figures.totals,
        "new": figures.new,
        "ongoing": figures.ongoing,
        "restarted": figures.restarted,
        "restarting": figures.restarting,
        "eia": figures.eia,
        "flare_signal": figures.flare,
    }
    return json.dumps(data, default=_jsonable, sort_keys=True)


def summary_text(outcome: CallOutcome, data: dict[str, Any]) -> str | None:
    if outcome.status != "ok" or not isinstance(outcome.output, SummaryOutput):
        return None
    reason = refusal(outcome.output, data)
    if reason is not None:
        log.info("note summary refused by check=%s", reason)
    return check(outcome.output, data)


def _insert(
    conn: Conn,
    figures: Figures,
    job_run_id: int | None,
    summary: str | None,
    outcome: CallOutcome | None,
) -> Built:
    note = render.build(figures, summary)
    html, text = render.html_body(note), render.text(note)
    row = conn.execute(
        INSERT_SQL,
        {
            "note_date": figures.window.note_date,
            "as_of": figures.window.as_of,
            "job_run_id": job_run_id,
            "figures": figures_json(figures),
            "subject": note.subject,
            "body_text": text,
            "body_html": html,
            "summary": summary,
            "summary_model": outcome.model if outcome else None,
            "tokens_in": outcome.tokens_in if outcome else None,
            "tokens_out": outcome.tokens_out if outcome else None,
            "cost_usd": outcome.cost_usd if outcome else None,
        },
    ).fetchone()
    if row is None:
        raise RuntimeError("note insert returned no row")
    return Built(int(row["id"]), note, html, text, figures.window.note_date)


def build_note(
    conn: Conn, figures: Figures, client: CappedClient | None, job_run_id: int | None
) -> Built:
    """Stores the note row. The model call and its cost go in the same row and commit."""
    if client is None:
        built = _insert(conn, figures, job_run_id, None, None)
        conn.commit()
        return built
    data = facts(figures)
    holder: list[Built] = []

    def record(outcome: CallOutcome) -> None:
        holder.append(_insert(conn, figures, job_run_id, summary_text(outcome, data), outcome))

    def fallback(outcome: CallOutcome, exc: Exception) -> None:
        holder.append(_insert(conn, figures, job_run_id, None, outcome))

    try:
        outcome = client.call(conn, build_request(data), record, fallback=fallback)
    except CapReached:
        conn.rollback()
        log.info("note summary skipped: spend cap reached")
        return build_note(conn, figures, None, job_run_id)
    except BaseException:
        conn.rollback()
        raise
    conn.commit()
    checked = holder[-1].note.summary != render.FALLBACK
    log.info("note summary status=%s checked=%s", outcome.status, checked)
    return holder[-1]


def idempotency_key(note_date: date) -> str:
    """One key per Dubai note date. A retry after a send whose reply was lost reuses it, so the
    provider drops the second copy instead of mailing it."""
    return f"refinery-watch-note-{note_date.isoformat()}"


def send_note(conn: Conn, out: Outgoing, mailer: Mailer, sender: str, to: tuple[str, ...]) -> bool:
    email = Email(sender=sender, to=to, subject=out.subject, html=out.html, text=out.text)
    result = mailer.send(email, idempotency_key(out.note_date))
    detail = None
    if result.ok:
        conn.execute(
            "UPDATE note SET status = 'sent', sent_at = clock_timestamp(),"
            " provider_message_id = %s WHERE id = %s",
            (result.message_id, out.note_id),
        )
    elif result.error == KEY_ALREADY_USED:
        detail = "idempotent_conflict"
        conn.execute(
            "UPDATE note SET status = 'sent', sent_at = clock_timestamp(),"
            " send_detail = %s WHERE id = %s",
            (detail, out.note_id),
        )
    else:
        conn.execute("UPDATE note SET status = 'send_failed' WHERE id = %s", (out.note_id,))
    conn.commit()
    log.info(
        "note id=%d send ok=%s status=%s error=%s attempts=%d detail=%s",
        out.note_id,
        result.ok,
        result.status,
        result.error or "-",
        result.attempts,
        detail or "-",
    )
    return result.ok or detail is not None


def unsent_today(conn: Conn, note_date: date) -> Outgoing | None:
    row = conn.execute(UNSENT_SQL, {"note_date": note_date}).fetchone()
    if row is None:
        return None
    return Outgoing(
        int(row["id"]), row["note_date"], row["subject"], row["body_html"], row["body_text"]
    )


def run(
    conn: Conn,
    client: CappedClient | None,
    mailer: Mailer,
    sender: str,
    to: tuple[str, ...],
) -> Result:
    """One scheduled note: at most one sent per Dubai date.

    A session lock is held from before the sent check until the send is recorded, so two
    runs at once cannot both send. The second one returns already_running and sends nothing.
    """
    got = conn.execute("SELECT pg_try_advisory_lock(%s) AS got", (NOTE_LOCK_KEY,)).fetchone()
    conn.commit()
    if got is None or not got["got"]:
        log.info("note run already running")
        return "already_running"
    try:
        return _locked_run(conn, client, mailer, sender, to)
    finally:
        conn.rollback()
        conn.execute("SELECT pg_advisory_unlock(%s)", (NOTE_LOCK_KEY,))
        conn.commit()


def _locked_run(
    conn: Conn,
    client: CappedClient | None,
    mailer: Mailer,
    sender: str,
    to: tuple[str, ...],
) -> Result:
    as_of = cutoff(conn)
    win = window(conn, as_of)
    if sent_today(conn, win.note_date):
        conn.commit()
        log.info("note for %s already sent", win.note_date.isoformat())
        return "already_sent"
    stored = unsent_today(conn, win.note_date)
    conn.commit()
    run_id = start_run(conn, JOB, interval_min=0, stale_after=STALE_AFTER)
    if run_id is None:
        return "already_running"
    try:
        if stored is not None:
            # Same subject, html and text under the same key: the provider drops it if the
            # first attempt did go out.
            log.info("note id=%d resending the stored note", stored.note_id)
            out = stored
        else:
            figures = load_figures(conn, win)
            out = build_note(conn, figures, client, run_id).outgoing()
        ok = send_note(conn, out, mailer, sender, to)
    except Exception as exc:
        conn.rollback()
        finish_run(conn, run_id, RunOutcome("failed", 0, 0, type(exc).__name__))
        raise
    status: Literal["ok", "failed"] = "ok" if ok else "failed"
    finish_run(conn, run_id, RunOutcome(status, 1, int(ok), None if ok else "send_failed"))
    return "sent" if ok else "send_failed"


def preview(conn: Conn, out_dir: Path) -> Path:
    """Writes the note without a model call, a send or a row."""
    win = window(conn, cutoff(conn))
    figures = load_figures(conn, win)
    note = render.build(figures, None)
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "note.txt").write_text(render.text(note), encoding="utf-8")
    (out_dir / "note.html").write_text(render.html_body(note), encoding="utf-8")
    return out_dir / "note.html"
