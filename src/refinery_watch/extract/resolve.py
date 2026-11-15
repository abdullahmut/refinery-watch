"""Candidate rows to outage_event, only through write_event, with a commit after every call.

Lock 7746001 is held only from write_event to the commit that follows it. Nothing here takes a
model client or an object store, so no outside call can happen while the lock is held.
"""

from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Final, Literal

from refinery_watch.db.connect import Conn
from refinery_watch.db.events import (
    Confidence,
    Duplicate,
    NewEventRow,
    OutageRow,
    Review,
    SourceKind,
    Written,
    require_row,
    write_event,
)
from refinery_watch.extract.confidence import compute_confidence
from refinery_watch.extract.review import add_review
from refinery_watch.extract.validate import Candidate

RevisionKind = Literal["kept", "facts", "confidence_lift"]
RANK: Final[dict[Confidence, int]] = {"low": 0, "medium": 1, "high": 2}


@dataclass(frozen=True, slots=True)
class Corroborated:
    chain_id: int
    outage_event_id: int


@dataclass(frozen=True, slots=True)
class Revised:
    written: Written
    superseded: int
    kind: RevisionKind


@dataclass(frozen=True, slots=True)
class KeptRefused:
    chain_id: int
    review: Review


Resolution = Written | Revised | Corroborated | KeptRefused | Review


def order_for_write(cands: Sequence[Candidate]) -> list[Candidate]:
    """Outage-family rows first, then restarts, each by start_date. The sort is stable."""
    return sorted(cands, key=lambda c: (c.row.event_type == "restart", c.row.start_date))


def review_candidate(cand: Candidate) -> dict[str, object]:
    """What a review item stores for a candidate: the model's event as JSON."""
    candidate: dict[str, object] = cand.event.model_dump(mode="json")
    return candidate


def _write_review(conn: Conn, cand: Candidate, review: Review) -> None:
    """One short transaction, after the write transaction has committed."""
    add_review(
        conn,
        cand.source.raw_document_id,
        cand.source.extraction_id,
        review_candidate(cand),
        review.reason,
        review.detail,
    )
    conn.commit()


def write_candidate(conn: Conn, cand: Candidate) -> Resolution:
    """Step 1 writes the report. After a Duplicate, step 2 may write a revision of the chain."""
    result = write_event(conn, cand.row, cand.source)
    conn.commit()
    if isinstance(result, Review):
        _write_review(conn, cand, result)
        return result
    if isinstance(result, Duplicate):
        if not result.corroboration_added:
            return Corroborated(result.chain_id, result.corroborated_event_id)
        return _after_duplicate(conn, cand, result)
    return result


def cutoff(conn: Conn) -> datetime:
    """A consistent cut-off from outage_cutoff(). It takes and releases the write lock at once."""
    row = require_row(conn.execute("SELECT outage_cutoff() AS t").fetchone())
    found: datetime = row["t"]
    return found


def current_row(conn: Conn, chain_id: int, cutoff: datetime) -> OutageRow:
    row = conn.execute(
        "SELECT * FROM outage_current_as_of(%s) WHERE chain_id = %s", (cutoff, chain_id)
    ).fetchone()
    return OutageRow(**require_row(row))


def _other_documents(conn: Conn, chain_id: int, as_of: datetime, document_id: int) -> int:
    """Distinct documents linked to the chain by as_of, other than the one given."""
    row = conn.execute(
        "SELECT count(DISTINCT s.raw_document_id) AS n FROM event_source s"
        " JOIN outage_event e ON e.id = s.outage_event_id"
        " WHERE e.chain_id = %s AND s.known_at <= %s AND s.raw_document_id <> %s",
        (chain_id, as_of, document_id),
    ).fetchone()
    return int(require_row(row)["n"])


@dataclass(frozen=True, slots=True)
class _Primary:
    raw_document_id: int
    source_kind: SourceKind
    tier: int


def _primary(conn: Conn, outage_event_id: int) -> _Primary:
    row = conn.execute(
        "SELECT s.raw_document_id, s.source_kind, src.tier FROM event_source s"
        " JOIN raw_document d ON d.id = s.raw_document_id"
        " JOIN source src ON src.id = d.source_id"
        " WHERE s.outage_event_id = %s AND s.role = 'primary'",
        (outage_event_id,),
    ).fetchone()
    found = require_row(row)
    return _Primary(int(found["raw_document_id"]), found["source_kind"], int(found["tier"]))


def _source_tier(conn: Conn, raw_document_id: int) -> int:
    row = conn.execute(
        "SELECT src.tier FROM raw_document d JOIN source src ON src.id = d.source_id"
        " WHERE d.id = %s",
        (raw_document_id,),
    ).fetchone()
    return int(require_row(row)["tier"])


def _confidence(
    row: NewEventRow | OutageRow, source_kind: SourceKind, tier: int, corroborations: int
) -> Confidence:
    return compute_confidence(
        source_kind=source_kind,
        source_tier=tier,
        match_score=row.match_score,
        unit_named=row.refinery_unit_id is not None,
        whole_plant=row.whole_plant,
        capacity_basis=row.capacity_basis,
        corroborations=corroborations,
        start_unknown=row.start_unknown,
        old_start=row.old_start,
    )


def revision_of(cur: OutageRow) -> NewEventRow:
    """cur's facts, as a revision of cur."""
    return NewEventRow(
        event_type=cur.event_type,
        refinery_id=cur.refinery_id,
        refinery_unit_id=cur.refinery_unit_id,
        whole_plant=cur.whole_plant,
        start_date=cur.start_date,
        confidence=cur.confidence,
        capacity_basis=cur.capacity_basis,
        match_score=cur.match_score,
        capacity_affected_kbd=cur.capacity_affected_kbd,
        unit_label=cur.unit_label,
        start_unknown=cur.start_unknown,
        old_start=cur.old_start,
        expected_restart_date=cur.expected_restart_date,
        cause=cur.cause,
        supersedes=cur.id,
    )


def _unit_named(row: NewEventRow | OutageRow) -> bool:
    return row.refinery_unit_id is not None or row.whole_plant


def kept_row(new: NewEventRow, cur: OutageRow, confidence: Confidence) -> NewEventRow:
    """The new report's stated facts and event type. Facts it does not state come from cur."""
    row = replace(new, supersedes=cur.id, confidence=confidence, known_at=None)
    if new.capacity_basis == "not_stated":
        row = replace(
            row, capacity_basis=cur.capacity_basis, capacity_affected_kbd=cur.capacity_affected_kbd
        )
    if new.expected_restart_date is None:
        row = replace(row, expected_restart_date=cur.expected_restart_date)
    if new.start_unknown:
        row = replace(
            row, start_date=cur.start_date, start_unknown=cur.start_unknown, old_start=cur.old_start
        )
    if not _unit_named(new):
        row = replace(
            row,
            refinery_unit_id=cur.refinery_unit_id,
            whole_plant=cur.whole_plant,
            unit_label=cur.unit_label,
        )
    return row


def _outage_facts(row: NewEventRow, new: NewEventRow, cur: OutageRow, equal: bool) -> NewEventRow:
    if new.expected_restart_date is not None and (
        new.expected_restart_date != cur.expected_restart_date
    ):
        row = replace(row, expected_restart_date=new.expected_restart_date)
    if not equal:
        return row
    if _unit_named(new) and not _unit_named(cur):
        row = replace(
            row,
            refinery_unit_id=new.refinery_unit_id,
            whole_plant=new.whole_plant,
            unit_label=new.unit_label,
        )
    stated_now = cur.capacity_affected_kbd if cur.capacity_basis == "stated" else None
    if new.capacity_basis == "stated" and new.capacity_affected_kbd != stated_now:
        row = replace(row, capacity_basis="stated", capacity_affected_kbd=new.capacity_affected_kbd)
    if cur.start_unknown and not new.start_unknown:
        row = replace(row, start_date=new.start_date, start_unknown=False, old_start=new.old_start)
    return row


def facts_row(new: NewEventRow, cur: OutageRow, equal: bool) -> NewEventRow | None:
    """cur with the facts the new report adds, or None when it adds nothing.

    On an outage a newer expected restart date always wins; the other facts change only at
    equal confidence. On a restart a different start date changes at equal confidence.
    """
    base = revision_of(cur)
    if cur.event_type != "restart":
        row = _outage_facts(base, new, cur, equal)
    elif equal and not new.start_unknown and new.start_date != cur.start_date:
        row = replace(base, start_date=new.start_date, old_start=new.old_start)
    else:
        row = base
    return None if row == base else row


def _revision(
    conn: Conn, cand: Candidate, chain_id: int
) -> tuple[NewEventRow, OutageRow, RevisionKind] | None:
    """Step 2's reads, on one cut-off. Returns the revision to write, or None."""
    c = cutoff(conn)
    cur = current_row(conn, chain_id, c)
    new = cand.row
    document = cand.source.raw_document_id
    new_conf = _confidence(
        new,
        cand.source.source_kind,
        _source_tier(conn, document),
        _other_documents(conn, chain_id, c, document),
    )
    if RANK[new_conf] > RANK[cur.confidence]:
        return kept_row(new, cur, new_conf), cur, "kept"
    facts = facts_row(new, cur, equal=new_conf == cur.confidence)
    if facts is not None:
        return facts, cur, "facts"
    primary = _primary(conn, cur.id)
    lifted = _confidence(
        cur,
        primary.source_kind,
        primary.tier,
        _other_documents(conn, chain_id, c, primary.raw_document_id),
    )
    if RANK[lifted] > RANK[cur.confidence]:
        return replace(revision_of(cur), confidence=lifted), cur, "confidence_lift"
    return None


def _after_duplicate(conn: Conn, cand: Candidate, dup: Duplicate) -> Resolution:
    """The report is a corroboration. Writes a revision when it adds confidence or facts."""
    plan = _revision(conn, cand, dup.chain_id)
    if plan is None:
        conn.rollback()
        return Corroborated(dup.chain_id, dup.corroborated_event_id)
    row, cur, kind = plan
    result = write_event(conn, row, cand.source)
    conn.commit()
    if isinstance(result, Written):
        return Revised(result, cur.id, kind)
    if isinstance(result, Review):
        _write_review(conn, cand, result)
        return KeptRefused(dup.chain_id, result)
    raise RuntimeError("a revision came back as a duplicate")
