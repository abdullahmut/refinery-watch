"""Candidate rows to outage_event, only through write_event, with a commit after every call.

Lock 7746001 is held only from write_event to the commit that follows it. Nothing here takes a
model client or an object store, so no outside call can happen while the lock is held.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from refinery_watch.db.connect import Conn
from refinery_watch.db.events import Duplicate, Review, Written, write_event
from refinery_watch.extract.review import add_review
from refinery_watch.extract.validate import Candidate


@dataclass(frozen=True, slots=True)
class Corroborated:
    chain_id: int
    outage_event_id: int


@dataclass(frozen=True, slots=True)
class Revised:
    written: Written
    superseded: int
    kind: Literal["kept", "facts", "confidence_lift"]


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
    result = write_event(conn, cand.row, cand.source)
    conn.commit()
    if isinstance(result, Review):
        _write_review(conn, cand, result)
        return result
    if isinstance(result, Duplicate):
        return Corroborated(result.chain_id, result.corroborated_event_id)
    return result
