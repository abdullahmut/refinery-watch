"""The extraction job: pending documents to extraction rows, outage rows and review items."""

from typing import Final

from refinery_watch.db.connect import Conn
from refinery_watch.extract.prompt import DocumentText, document_text
from refinery_watch.extract.reference import load_source
from refinery_watch.objects import RawReader
from refinery_watch.sources.text import content_sha256, decode_html, page_text

MAX_API_ATTEMPTS: Final = 3


class HashMismatch(RuntimeError):  # noqa: N818
    """The text rebuilt from the stored object does not hash to the stored content_sha256."""


def pending_documents(conn: Conn, prompt_version: str, limit: int) -> list[int]:
    """Documents to send for this prompt version, oldest fetched first. Does not commit.

    A document is pending when it passed the pre-filter, is HTML, has no ok or invalid_output
    extraction and fewer than MAX_API_ATTEMPTS api_error rows for this version, and has no
    thin_page review item.
    """
    rows = conn.execute(
        "SELECT d.id FROM raw_document d"
        " WHERE d.prefilter_passed"
        " AND split_part(d.content_type, ';', 1) = 'text/html'"
        " AND NOT EXISTS (SELECT 1 FROM extraction e WHERE e.raw_document_id = d.id"
        "   AND e.prompt_version = %(v)s AND e.status IN ('ok', 'invalid_output'))"
        " AND (SELECT count(*) FROM extraction e WHERE e.raw_document_id = d.id"
        "   AND e.prompt_version = %(v)s AND e.status = 'api_error') < %(attempts)s"
        " AND NOT EXISTS (SELECT 1 FROM review_item r WHERE r.raw_document_id = d.id"
        "   AND r.reason = 'thin_page')"
        " ORDER BY d.fetched_at, d.id LIMIT %(limit)s",
        {"v": prompt_version, "attempts": MAX_API_ATTEMPTS, "limit": limit},
    ).fetchall()
    return [int(r["id"]) for r in rows]


def load_document_text(conn: Conn, store: RawReader, raw_document_id: int) -> DocumentText:
    """Rebuilds the text the hash and the pre-filter saw. No transaction is open during the read.

    The hash is checked over the page title, as the adapters take it, never the stored headline.
    """
    row = conn.execute(
        "SELECT source_id, object_key, content_sha256, headline, publication_date"
        " FROM raw_document WHERE id = %s",
        (raw_document_id,),
    ).fetchone()
    if row is None:
        conn.commit()
        raise LookupError(f"raw_document {raw_document_id} not found")
    source = load_source(conn, row["source_id"])
    conn.commit()
    data = store.get(row["object_key"])
    page = page_text(decode_html(data, None))
    if content_sha256(page.title, page.text) != row["content_sha256"]:
        raise HashMismatch(f"raw_document {raw_document_id} text does not match its hash")
    headline = row["headline"] or page.title or ""
    return document_text(raw_document_id, source, headline, page.text, row["publication_date"])
