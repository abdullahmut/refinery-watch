"""Review items written by extraction. The reason is stored exactly as given."""

import json
from collections.abc import Mapping
from functools import partial

from psycopg.types.json import Jsonb

from refinery_watch.db.connect import Conn
from refinery_watch.db.events import require_row

_dumps = partial(json.dumps, default=str, sort_keys=True)


def add_review(
    conn: Conn,
    raw_document_id: int,
    extraction_id: int | None,
    candidate: Mapping[str, object],
    reason: str,
    detail: str,
) -> int:
    """Inserts one review_item and returns its id. Does not commit.

    Dates and decimals in `candidate` are stored as text. A reason the table refuses raises.
    """
    row = conn.execute(
        "INSERT INTO review_item (raw_document_id, extraction_id, candidate, reason, detail)"
        " VALUES (%s, %s, %s, %s, %s) RETURNING id",
        (raw_document_id, extraction_id, Jsonb(dict(candidate), dumps=_dumps), reason, detail),
    ).fetchone()
    return int(require_row(row)["id"])
