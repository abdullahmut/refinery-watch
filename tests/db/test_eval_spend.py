"""r0011: eval spend is logged in llm_spend but kept out of the production cap."""

from datetime import UTC, datetime
from decimal import Decimal

import psycopg
import pytest
from tests.db.helpers import add_document

from refinery_watch.db.connect import Conn

pytestmark = pytest.mark.integration

T0 = datetime(2025, 1, 10, 6, tzinfo=UTC)
T1 = datetime(2025, 1, 11, 6, tzinfo=UTC)
AT = datetime(2025, 1, 10, 12, tzinfo=UTC)


def add_extraction(conn: Conn, doc: int, cost: str, run_kind: str | None) -> None:
    if run_kind is None:
        conn.execute(
            "INSERT INTO extraction (raw_document_id, model, prompt_version, called_at,"
            " tokens_in, tokens_out, cost_usd, status, output)"
            " VALUES (%s, 'm', 'extract_v1', %s, 1, 1, %s, 'ok', '{}')",
            (doc, AT, Decimal(cost)),
        )
        return
    conn.execute(
        "INSERT INTO extraction (raw_document_id, model, prompt_version, called_at, tokens_in,"
        " tokens_out, cost_usd, status, output, run_kind)"
        " VALUES (%s, 'm', 'extract_v1', %s, 1, 1, %s, 'ok', '{}', %s)",
        (doc, AT, Decimal(cost), run_kind),
    )


def add_golden_run(conn: Conn, cost: str, name: str = "run-1") -> int:
    row = conn.execute(
        "INSERT INTO golden_run (run_name, run_at, mode, model, prompt_version, calls,"
        " tokens_in, tokens_out, cost_usd, max_usd, stopped_by_cap)"
        " VALUES (%s, %s, 'replay', 'm', 'extract_v1', 3, 30, 9, %s, 2, false) RETURNING id",
        (name, AT, Decimal(cost)),
    ).fetchone()
    assert row is not None
    return int(row["id"])


def add_note(conn: Conn, cost: str) -> None:
    conn.execute(
        "INSERT INTO note (note_date, as_of, status, figures, body_text, body_html, summary,"
        " summary_model, summary_called_at, summary_tokens_in, summary_tokens_out,"
        " summary_cost_usd) VALUES ('2025-01-10', %s, 'built', '{}', 't', 't', 's', 'm', %s,"
        " 1, 1, %s)",
        (AT, AT, Decimal(cost)),
    )


def test_the_production_sum_leaves_out_eval_rows(db: Conn) -> None:
    add_extraction(db, add_document(db, 901), "0.40", None)
    add_extraction(db, add_document(db, 902), "1.00", "eval")
    add_note(db, "0.10")
    add_golden_run(db, "0.50")
    found = db.execute("SELECT llm_spend_usd(%s, %s) AS usd", (T0, T1)).fetchone()
    assert found == {"usd": Decimal("0.500000")}
    rows = db.execute(
        "SELECT purpose, run_kind, cost_usd FROM llm_spend WHERE called_at >= %s"
        " AND called_at < %s ORDER BY purpose, cost_usd",
        (T0, T1),
    ).fetchall()
    assert [(r["purpose"], r["run_kind"], r["cost_usd"]) for r in rows] == [
        ("extraction", "production", Decimal("0.400000")),
        ("extraction", "eval", Decimal("1.000000")),
        ("golden_eval", "eval", Decimal("0.500000")),
        ("note_summary", "production", Decimal("0.100000")),
    ]


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE golden_run SET cost_usd = 0",
        "DELETE FROM golden_run",
        "TRUNCATE golden_run",
    ],
)
def test_golden_run_is_append_only_for_the_owner(db: Conn, sql: str) -> None:
    add_golden_run(db, "0.01")
    with pytest.raises(psycopg.Error), db.transaction():
        db.execute(sql)


def test_the_app_role_reads_golden_runs_only_through_the_view(app_db: Conn) -> None:
    with pytest.raises(psycopg.errors.InsufficientPrivilege), app_db.transaction():
        app_db.execute("SELECT * FROM golden_run")
    with pytest.raises(psycopg.errors.InsufficientPrivilege), app_db.transaction():
        app_db.execute(
            "INSERT INTO golden_run (run_name, mode, model, prompt_version, calls, tokens_in,"
            " tokens_out, cost_usd, max_usd, stopped_by_cap)"
            " VALUES ('x', 'replay', 'm', 'extract_v1', 0, 0, 0, 0, 1, false)"
        )
    app_db.execute("SELECT * FROM llm_spend LIMIT 1")
    found = app_db.execute("SELECT llm_spend_usd(%s, %s) AS usd", (T0, T1)).fetchone()
    assert found is not None


def test_the_spend_function_stays_pinned_and_closed_to_public(
    db: Conn, session_schema: str
) -> None:
    row = db.execute(
        "SELECT p.proconfig, has_function_privilege('public', p.oid, 'EXECUTE') AS pub"
        " FROM pg_proc p WHERE p.pronamespace = %s::regnamespace AND p.proname = 'llm_spend_usd'",
        (session_schema,),
    ).fetchone()
    assert row is not None
    assert f"search_path=pg_catalog, {session_schema}, pg_temp" in row["proconfig"]
    assert row["pub"] is False


def test_the_app_role_cannot_tag_spend_as_eval(app_db: Conn) -> None:
    doc = add_document(app_db, 903)
    with pytest.raises(psycopg.errors.InsufficientPrivilege), app_db.transaction():
        add_extraction(app_db, doc, "0.01", "eval")
    with pytest.raises(psycopg.errors.InsufficientPrivilege), app_db.transaction():
        add_extraction(app_db, doc, "0.01", "production")
    add_extraction(app_db, doc, "0.01", None)
    row = app_db.execute(
        "SELECT run_kind FROM extraction WHERE raw_document_id = %s", (doc,)
    ).fetchone()
    assert row == {"run_kind": "production"}
