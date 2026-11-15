from datetime import date
from decimal import Decimal

import psycopg
import pytest
from tests.db.helpers import add_document

from refinery_watch.db.connect import Conn
from refinery_watch.extract.review import add_review

pytestmark = pytest.mark.integration


def test_add_review_inserts_one_row_as_given(app_db: Conn) -> None:
    doc = add_document(app_db, 501)
    candidate = {"refinery_id": "R9001", "start_date": date(2026, 9, 3), "kbd": Decimal("1.5")}
    new_id = add_review(app_db, doc, None, candidate, "evidence_not_verbatim", "not a quote")
    rows = app_db.execute(
        "SELECT id, raw_document_id, extraction_id, candidate, reason, detail, resolved_at"
        " FROM review_item WHERE raw_document_id = %s",
        (doc,),
    ).fetchall()
    assert rows == [
        {
            "id": new_id,
            "raw_document_id": doc,
            "extraction_id": None,
            "candidate": {"refinery_id": "R9001", "start_date": "2026-09-03", "kbd": "1.5"},
            "reason": "evidence_not_verbatim",
            "detail": "not a quote",
            "resolved_at": None,
        }
    ]


def test_add_review_links_the_extraction(app_db: Conn) -> None:
    doc = add_document(app_db, 502)
    row = app_db.execute(
        "INSERT INTO extraction (raw_document_id, model, prompt_version, tokens_in, tokens_out,"
        " cost_usd, status, error) VALUES (%s, 'm', 'extract_v1', 1, 1, 0, 'invalid_output',"
        " 'bad') RETURNING id",
        (doc,),
    ).fetchone()
    assert row is not None
    new_id = add_review(app_db, doc, int(row["id"]), {}, "invalid_output", "bad")
    found = app_db.execute(
        "SELECT extraction_id FROM review_item WHERE id = %s", (new_id,)
    ).fetchone()
    assert found == {"extraction_id": row["id"]}


@pytest.mark.parametrize("reason", ["Not-Valid", "has space", ""])
def test_a_bad_reason_is_refused_by_the_database(app_db: Conn, reason: str) -> None:
    doc = add_document(app_db, 503)
    with pytest.raises(psycopg.errors.CheckViolation), app_db.transaction():
        add_review(app_db, doc, None, {}, reason, "x")
