import json
from collections.abc import Iterator
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from psycopg.types.json import Jsonb
from tests.db.flare_helpers import add_day, add_footprint
from tests.db.helpers import add_document, insert_raw_outage, open_in_schema, unit_id
from tests.llm.fake_api import FakeMessagesAPI, response
from tests.mail.fake_resend import CONFLICT, FakeMailer, payload_hash

from refinery_watch.db.connect import Conn
from refinery_watch.db.events import database_now
from refinery_watch.llm.client import CappedClient
from refinery_watch.llm.pricing import SUMMARY_MODEL
from refinery_watch.mail.resend import Email, SendResult
from refinery_watch.note import job, render
from refinery_watch.note.queries import load_figures, window
from refinery_watch.note.summary import facts

pytestmark = pytest.mark.integration

SENDER = "Notes <notes@example.test>"
TO = ("desk@example.test",)


@pytest.fixture
def owner(seeded_schema: str, pg_server: str) -> Iterator[Conn]:
    conn = open_in_schema(pg_server, seeded_schema)
    yield conn
    conn.rollback()
    conn.close()


@pytest.fixture
def app(seeded_schema: str, app_url: str) -> Iterator[Conn]:
    conn = open_in_schema(app_url, seeded_schema)
    yield conn
    conn.rollback()
    conn.close()


def source(
    conn: Conn,
    event_id: int,
    doc: int,
    kind: str = "company_statement",
    role: str = "primary",
) -> None:
    """Links a document with the row's own known_at, as a real write in one transaction does."""
    conn.execute("ALTER TABLE event_source DISABLE TRIGGER event_source_before_insert")
    conn.execute(
        "INSERT INTO event_source (outage_event_id, raw_document_id, role, source_kind, evidence,"
        " known_at) SELECT %s, %s, %s, %s, 'quoted text',"
        " greatest(e.known_at, CASE WHEN %s THEN now() ELSE e.known_at END)"
        " FROM outage_event e WHERE e.id = %s",
        (event_id, doc, role, kind, role == "corroboration", event_id),
    )
    conn.execute("ALTER TABLE event_source ENABLE TRIGGER event_source_before_insert")


def seed(conn: Conn) -> dict[str, int]:
    """One ongoing outage, one new, one new regulator-only, one restarted, and an EIA week."""
    now = database_now(conn)
    today = now.date()
    ids: dict[str, int] = {}
    ids["ongoing"] = insert_raw_outage(
        conn,
        start_date=today - timedelta(days=5),
        expected_restart_date=today - timedelta(days=1),
        known_at=now - timedelta(days=3),
    )
    source(conn, ids["ongoing"], add_document(conn, 1))
    ids["new"] = insert_raw_outage(
        conn,
        refinery_id="R9003",
        refinery_unit_id=unit_id(conn, "R9003", "HCU"),
        capacity_affected_kbd=Decimal("55.5"),
        start_date=today,
        expected_restart_date=today + timedelta(days=3),
        confidence="medium",
        known_at=now - timedelta(hours=1),
    )
    source(conn, ids["new"], add_document(conn, 2))
    source(conn, ids["new"], add_document(conn, 3), role="corroboration")
    ids["regulator"] = insert_raw_outage(
        conn,
        refinery_id="R9003",
        refinery_unit_id=unit_id(conn, "R9003", "CDU"),
        start_date=today,
        known_at=now - timedelta(hours=1),
    )
    source(conn, ids["regulator"], add_document(conn, 4), "regulator")
    ids["fcc"] = insert_raw_outage(
        conn,
        refinery_unit_id=unit_id(conn, "R9001", "FCC"),
        capacity_affected_kbd=80,
        start_date=today - timedelta(days=10),
        known_at=now - timedelta(days=4),
    )
    source(conn, ids["fcc"], add_document(conn, 5))
    ids["restart"] = insert_raw_outage(
        conn,
        event_type="restart",
        ends_event_id=ids["fcc"],
        refinery_unit_id=unit_id(conn, "R9001", "FCC"),
        capacity_affected_kbd=None,
        capacity_basis="not_stated",
        start_date=today - timedelta(days=1),
        known_at=now - timedelta(hours=2),
    )
    source(conn, ids["restart"], add_document(conn, 6))
    for observed, value in ((today - timedelta(days=12), "90.1"), (today - timedelta(5), "91.2")):
        conn.execute(
            "INSERT INTO price (series, observed_on, value, unit, source_id)"
            " VALUES ('eia.us_refinery_utilisation_pct', %s, %s, 'percent', 'eia_wpsr')",
            (observed, Decimal(value)),
        )
    conn.commit()
    return ids


def as_of_now(conn: Conn) -> datetime:
    now = database_now(conn)
    conn.commit()
    return now


def test_figures_split_new_ongoing_and_restarted(owner: Conn, app: Conn) -> None:
    ids = seed(owner)
    figures = load_figures(app, window(app, as_of_now(app)))
    assert [r["chain_id"] for r in figures.new] == [ids["new"]]
    assert [r["chain_id"] for r in figures.ongoing] == [ids["ongoing"]]
    assert [r["chain_id"] for r in figures.restarted] == [ids["restart"]]
    assert figures.ongoing[0]["overdue"] is True
    assert figures.restarting == []
    t = figures.totals
    assert t["offline_kbd"] == Decimal("255.5")
    assert t["open_count"] == 2
    assert t["new_count"] == 1
    assert t["new_kbd"] == Decimal("55.5")
    assert t["restarted_count"] == 1
    assert t["regulator_only_count"] == 1
    assert figures.restarted[0]["days_down"] == 9
    assert figures.source_totals[ids["new"]] == 2
    assert [s.url for s in figures.sources[ids["new"]]] == [
        "https://example.test/2",
        "https://example.test/3",
    ]
    assert figures.eia[0]["value"] == Decimal("91.2")
    assert figures.eia[0]["change"] == Decimal("1.1")
    assert figures.window.first_note is True


def test_every_number_in_the_body_is_a_database_value(owner: Conn, app: Conn) -> None:
    seed(owner)
    figures = load_figures(app, window(app, as_of_now(app)))
    body = render.text(render.build(figures, None))
    assert "255.5 kb/d across 2 outages" in body
    assert "Testville Refinery, United States. CDU, unplanned, 200 kb/d (stated)." in body
    assert "Samplebay Refinery, Singapore. HCU, unplanned, 55.5 kb/d (stated)." in body
    assert "Back " in body and "down 9 days" in body
    assert "91.2 percent, was 90.1 (+1.1)." in body
    assert "Regulator-only reports, not counted: 1." in body
    assert "[1] Fixture source" in body
    assert "https://example.test/2" in body


def summary_answer(one: str, two: str) -> dict[str, Any]:
    text = json.dumps({"sentence_one": one, "sentence_two": two})
    return response(text, model=SUMMARY_MODEL, input_tokens=900, output_tokens=60)


def client_for(*answers: dict[str, Any]) -> tuple[CappedClient, FakeMessagesAPI]:
    api = FakeMessagesAPI(*answers)
    return CappedClient(api, cap_usd=Decimal("1.50"), cap_tz="UTC", timeout_s=30.0), api


def note_row(conn: Conn) -> dict[str, Any]:
    row = conn.execute(
        "SELECT status, summary, summary_model, summary_cost_usd, provider_message_id, body_text"
        " FROM note ORDER BY id DESC LIMIT 1"
    ).fetchone()
    conn.commit()
    assert row is not None
    return dict(row)


def test_a_run_sends_once_with_a_checked_summary_and_logs_its_cost(owner: Conn, app: Conn) -> None:
    seed(owner)
    client, api = client_for(
        summary_answer(
            "Refineries have 255.5 kb/d offline across 2 outages.",
            "The largest new outage is Samplebay Refinery HCU at 55.5 kb/d.",
        )
    )
    mailer = FakeMailer()
    assert job.run(app, client, mailer, SENDER, TO) == "sent"
    row = note_row(app)
    assert row["status"] == "sent"
    assert row["summary"].startswith("Refineries have 255.5 kb/d offline")
    assert row["summary_model"] == SUMMARY_MODEL
    assert row["summary_cost_usd"] > 0
    assert row["provider_message_id"] == "msg_0001"
    email, key = mailer.sent[0]
    assert email.to == TO
    assert "255.5 kb/d offline, 1 new, 1 back" in email.subject
    assert row["summary"] in email.text
    assert key.startswith("refinery-watch-note-")
    user = api.calls[0]["messages"][0]["content"]
    assert "quoted text" not in user
    assert job.run(app, client, mailer, SENDER, TO) == "already_sent"
    assert len(mailer.sent) == 1
    spend = app.execute("SELECT llm_spend_usd(now() - interval '1 day', now()) AS usd").fetchone()
    app.commit()
    assert spend is not None and spend["usd"] == row["summary_cost_usd"]


def test_a_summary_with_an_invented_number_falls_back(owner: Conn, app: Conn) -> None:
    seed(owner)
    client, _ = client_for(
        summary_answer("About 260 kb/d is offline across 2 outages.", "Nothing else changed.")
    )
    assert job.run(app, client, FakeMailer(), SENDER, TO) == "sent"
    row = note_row(app)
    assert row["summary"] is None
    assert row["summary_model"] == SUMMARY_MODEL
    assert render.FALLBACK in row["body_text"]


def test_no_summary_and_a_failed_send(owner: Conn, app: Conn) -> None:
    seed(owner)
    failed = FakeMailer([SendResult(False, None, 422, "422 validation_error", 1)])
    assert job.run(app, None, failed, SENDER, TO) == "send_failed"
    row = note_row(app)
    assert row["status"] == "send_failed"
    assert row["summary_model"] is None
    status = app.execute(
        "SELECT status, error FROM job_run WHERE job = 'note' ORDER BY id DESC LIMIT 1"
    ).fetchone()
    app.commit()
    assert status == {"status": "failed", "error": "send_failed"}
    assert job.run(app, None, FakeMailer(), SENDER, TO) == "sent"


def test_a_retry_after_a_lost_reply_reuses_the_date_key(owner: Conn, app: Conn) -> None:
    seed(owner)
    mailer = FakeMailer()

    def lost_reply(email: Email, key: str) -> None:
        mailer.on_send = None
        raise httpx.ReadTimeout("reply lost")

    mailer.on_send = lost_reply
    with pytest.raises(httpx.ReadTimeout):
        job.run(app, None, mailer, SENDER, TO)
    assert job.run(app, None, mailer, SENDER, TO) == "sent"
    (first_email, first), (second_email, second) = mailer.sent
    note_date = window(app, as_of_now(app)).note_date
    app.commit()
    assert first == second == job.idempotency_key(note_date)
    assert first == f"refinery-watch-note-{note_date.isoformat()}"
    assert payload_hash(first_email) == payload_hash(second_email)
    rows = app.execute(
        "SELECT status, send_detail, subject FROM note WHERE note_date = %s", (note_date,)
    ).fetchall()
    app.commit()
    assert [(r["status"], r["send_detail"]) for r in rows] == [("sent", None)]
    assert rows[0]["subject"] == first_email.subject


def test_a_rebuilt_note_under_a_used_key_is_refused_by_the_fake(owner: Conn, app: Conn) -> None:
    seed(owner)
    mailer = FakeMailer()
    first = job.run(app, None, mailer, SENDER, TO)
    email, key = mailer.sent[0]
    changed = Email(email.sender, email.to, email.subject, email.html + " ", email.text)
    assert first == "sent"
    assert mailer.send(changed, key) == CONFLICT


def test_a_409_on_the_date_key_is_recorded_as_sent_with_a_detail(owner: Conn, app: Conn) -> None:
    seed(owner)
    mailer = FakeMailer([SendResult(False, None, None, "ReadTimeout", 3)])
    assert job.run(app, None, mailer, SENDER, TO) == "send_failed"
    mailer.results = []
    assert job.run(app, None, mailer, SENDER, ("other@example.test",)) == "sent"
    assert mailer.sent[-1][0].to == ("other@example.test",)
    row = note_row(app)
    detail = app.execute("SELECT send_detail FROM note ORDER BY id DESC LIMIT 1").fetchone()
    app.commit()
    assert row["status"] == "sent"
    assert row["provider_message_id"] is None
    assert detail == {"send_detail": "idempotent_conflict"}
    assert job.run(app, None, FakeMailer(), SENDER, TO) == "already_sent"


@pytest.mark.parametrize(("minutes_ago", "result"), [(20, "sent"), (10, "already_running")])
def test_a_note_run_killed_by_its_time_limit_is_swept_after_17_minutes(
    owner: Conn, app: Conn, minutes_ago: int, result: str
) -> None:
    seed(owner)
    owner.execute(
        "INSERT INTO job_run (job, started_at) VALUES ('note', clock_timestamp() - %s)",
        (timedelta(minutes=minutes_ago),),
    )
    owner.commit()
    mailer = FakeMailer()
    assert job.run(app, None, mailer, SENDER, TO) == result
    assert len(mailer.sent) == (1 if result == "sent" else 0)


def test_a_retry_after_a_timed_out_send_reuses_the_date_key(owner: Conn, app: Conn) -> None:
    seed(owner)
    mailer = FakeMailer([SendResult(False, None, None, "ReadTimeout", 3)])
    assert job.run(app, None, mailer, SENDER, TO) == "send_failed"
    mailer.results = []
    assert job.run(app, None, mailer, SENDER, TO) == "sent"
    keys = {key for _, key in mailer.sent}
    assert len(mailer.sent) == 2
    assert len(keys) == 1


def test_the_next_note_counts_from_the_last_sent_one(owner: Conn, app: Conn) -> None:
    ids = seed(owner)
    assert job.run(app, None, FakeMailer(), SENDER, TO) == "sent"
    win = window(app, as_of_now(app) + timedelta(days=1))
    app.commit()
    assert win.first_note is False
    figures = load_figures(app, win)
    assert figures.new == []
    assert [r["chain_id"] for r in figures.ongoing] == [ids["ongoing"]]
    assert [r["chain_id"] for r in figures.restarting] == [ids["new"]]
    assert figures.restarted == []


def test_preview_writes_both_parts_and_stores_nothing(
    owner: Conn, app: Conn, tmp_path: Path
) -> None:
    seed(owner)
    path = job.preview(app, tmp_path)
    assert path.read_text(encoding="utf-8").startswith("<div")
    assert "NEW OUTAGES" in (tmp_path / "note.txt").read_text(encoding="utf-8")
    count = app.execute("SELECT count(*) AS n FROM note").fetchone()
    app.commit()
    assert count == {"n": 0}


def test_a_second_run_while_one_holds_the_lock_sends_nothing(
    owner: Conn, app: Conn, seeded_schema: str, app_url: str
) -> None:
    seed(owner)
    other = open_in_schema(app_url, seeded_schema)
    try:
        other.execute("SELECT pg_advisory_lock(%s)", (job.NOTE_LOCK_KEY,))
        mailer = FakeMailer()
        assert job.run(app, None, mailer, SENDER, TO) == "already_running"
        assert mailer.sent == []
    finally:
        other.close()
    assert job.run(app, None, FakeMailer(), SENDER, TO) == "sent"


def test_a_regulator_only_chain_is_new_when_it_gains_a_company_source(
    owner: Conn, app: Conn
) -> None:
    ids = seed(owner)
    assert job.run(app, None, FakeMailer(), SENDER, TO) == "sent"
    source(owner, ids["regulator"], add_document(owner, 7), role="corroboration")
    owner.commit()
    figures = load_figures(app, window(app, as_of_now(app)))
    assert [r["chain_id"] for r in figures.new] == [ids["regulator"]]
    assert figures.totals["new_count"] == 1
    assert figures.totals["regulator_only_count"] == 0
    assert ids["regulator"] not in {r["chain_id"] for r in figures.ongoing}


def test_a_chain_restarting_soon_is_not_also_ongoing(owner: Conn, app: Conn) -> None:
    ids = seed(owner)
    now = database_now(owner)
    today = now.date()
    soon = insert_raw_outage(
        owner,
        refinery_unit_id=unit_id(owner, "R9001", "VDU"),
        capacity_affected_kbd=Decimal("30"),
        start_date=today - timedelta(days=5),
        expected_restart_date=today + timedelta(days=2),
        known_at=now - timedelta(days=3),
    )
    source(owner, soon, add_document(owner, 8))
    owner.commit()
    figures = load_figures(app, window(app, as_of_now(app)))
    assert [r["chain_id"] for r in figures.ongoing] == [ids["ongoing"]]
    assert [r["chain_id"] for r in figures.restarting] == [soon]
    t = figures.totals
    assert t["open_count"] == 3
    assert t["offline_kbd"] == Decimal("285.5")
    body = render.text(render.build(figures, None))
    assert body.count("VDU") == 1
    assert "285.5 kb/d across 3 outages" in body


def test_a_new_chain_due_back_soon_is_listed_only_as_new(owner: Conn, app: Conn) -> None:
    ids = seed(owner)
    figures = load_figures(app, window(app, as_of_now(app)))
    lists = {
        "new": figures.new,
        "ongoing": figures.ongoing,
        "restarting": figures.restarting,
    }
    found = [name for name, rows in lists.items() if ids["new"] in {r["chain_id"] for r in rows}]
    assert found == ["new"]
    restart = figures.new[0]["expected_restart_date"]
    body = render.text(render.build(figures, None))
    assert f"Restart {render.day(restart)}." in body
    assert body.count("HCU") == 1


def test_an_outage_not_yet_started_is_not_listed_as_restarting(owner: Conn, app: Conn) -> None:
    seed(owner)
    today = database_now(owner).date()
    future = insert_raw_outage(
        owner,
        refinery_unit_id=unit_id(owner, "R9001", "VDU"),
        event_type="planned",
        start_date=today + timedelta(days=3),
        expected_restart_date=today + timedelta(days=5),
        known_at=database_now(owner) - timedelta(hours=1),
    )
    source(owner, future, add_document(owner, 8))
    owner.commit()
    figures = load_figures(app, window(app, as_of_now(app)))
    assert future in {r["chain_id"] for r in figures.new}
    assert future not in {r["chain_id"] for r in figures.restarting}


def note_as_of(conn: Conn) -> datetime:
    """A cut-off one minute ahead, so rows seeded now are known by it and the flare day is fixed
    before seeding."""
    return as_of_now(conn) + timedelta(minutes=1)


def last_complete_day(conn: Conn, as_of: datetime) -> date:
    """The last UTC day that has ended and is past 3 hours of NRT latency as of `as_of`."""
    row = conn.execute(
        "SELECT ((%s::timestamptz - interval '3 hours') AT TIME ZONE 'UTC')::date - 1 AS day",
        (as_of,),
    ).fetchone()
    assert row is not None
    value: date = row["day"]
    return value


def seed_flare(conn: Conn, as_of: datetime, flagged: bool = True) -> date:
    """Scored flare days. On the latest complete day R9002 (a circle) and R9001 (an outline) are
    above normal when `flagged`. R9003 was above normal the day before only."""
    latest = last_complete_day(conn, as_of)
    circle = add_footprint(conn, "R9002", center_lat=51.9, center_lon=4.3)
    outline = add_footprint(
        conn,
        "R9001",
        kind="osm_polygon",
        radius_m=None,
        rings=Jsonb([[[29.7, -95.05], [29.78, -95.05], [29.78, -94.97]]]),
        vertex_count=3,
    )
    older = add_footprint(conn, "R9003", center_lat=1.27, center_lon=103.7)
    add_day(conn, circle, latest, "R9002", n_detections=4, z=7.2 if flagged else 1.0)
    add_day(conn, outline, latest, "R9001", n_detections=2, z=4.0 if flagged else 0.5)
    add_day(conn, outline, latest - timedelta(days=1), "R9001", n_detections=2, z=0.2)
    add_day(conn, older, latest - timedelta(days=1), "R9003", n_detections=5, z=9.0)
    conn.commit()
    return latest


def test_the_flare_line_names_plants_above_normal_and_touches_no_outage_figure(
    owner: Conn, app: Conn
) -> None:
    seed(owner)
    as_of = note_as_of(owner)
    latest = seed_flare(owner, as_of)
    figures = load_figures(app, window(app, as_of))
    assert [(r["refinery"], r["approximate"], r["flagged_count"]) for r in figures.flare] == [
        ("Old Harbour Refinery", True, 2),
        ("Testville Refinery", False, 2),
    ]
    assert figures.totals["offline_kbd"] == Decimal("255.5")
    assert figures.totals["open_count"] == 2
    note = render.build(figures, None)
    body = render.text(note)
    assert (
        f"Flare signal (not an outage), UTC day {render.day(latest)}: 2 plants above their own"
        " normal: Old Harbour Refinery (approximate footprint), Testville Refinery."
    ) in body
    assert "Samplebay Refinery (approximate" not in body
    outage_text = " ".join(line.text for s in note.sections[:3] for line in s.lines)
    assert "Old Harbour" not in outage_text
    assert "255.5 kb/d across 2 outages" in body
    assert "Old Harbour" not in str(facts(figures))


def test_the_summary_model_never_sees_the_flare_signal(owner: Conn, app: Conn) -> None:
    seed(owner)
    seed_flare(owner, note_as_of(owner))
    client, api = client_for(
        summary_answer(
            "Refineries have 255.5 kb/d offline across 2 outages.",
            "The largest new outage is Samplebay Refinery HCU at 55.5 kb/d.",
        )
    )
    mailer = FakeMailer()
    assert job.run(app, client, mailer, SENDER, TO) == "sent"
    user = api.calls[0]["messages"][0]["content"]
    assert "Old Harbour" not in user
    assert "flare" not in user.lower()
    assert "Old Harbour Refinery (approximate footprint)" in mailer.sent[0][0].text


def test_a_scored_day_with_no_plant_above_normal_says_so(owner: Conn, app: Conn) -> None:
    seed(owner)
    as_of = note_as_of(owner)
    latest = seed_flare(owner, as_of, flagged=False)
    body = render.text(render.build(load_figures(app, window(app, as_of)), None))
    assert (
        f"Flare signal (not an outage), UTC day {render.day(latest)}:"
        " no plants above their own normal."
    ) in body
    assert "Samplebay Refinery (approximate" not in body


def test_a_partial_current_day_does_not_hide_yesterdays_flags(owner: Conn, app: Conn) -> None:
    seed(owner)
    as_of = note_as_of(owner)
    latest = seed_flare(owner, as_of)
    footprint = owner.execute(
        "SELECT id FROM plant_footprint WHERE refinery_id = 'R9002'"
    ).fetchone()
    assert footprint is not None
    for offset in (1, 2):
        add_day(owner, int(footprint["id"]), latest + timedelta(days=offset), "R9002", z=-0.5)
    owner.commit()
    figures = load_figures(app, window(app, as_of))
    assert {r["flare_day"] for r in figures.flare} == {latest}
    body = render.text(render.build(figures, None))
    assert (
        f"UTC day {render.day(latest)}: 2 plants above their own normal:"
        " Old Harbour Refinery (approximate footprint), Testville Refinery."
    ) in body


def at(day: date, hour: int) -> datetime:
    return datetime.combine(day, time(hour), tzinfo=UTC)


def scored_at(
    conn: Conn,
    footprint: int,
    refinery_id: str,
    day: date,
    known_at: datetime,
    z: float,
    n_detections: int,
    available_at: datetime | None = None,
) -> None:
    """A flare_day row with a chosen known_at. The insert trigger would stamp the clock."""
    conn.execute("ALTER TABLE flare_day DISABLE TRIGGER flare_day_before_insert")
    conn.execute(
        "INSERT INTO flare_day (refinery_id, footprint_id, day, n_detections, frp_sum_mw,"
        " products, x, baseline_days, z, backfilled, available_at, known_at)"
        " VALUES (%s, %s, %s, %s, 0, %s, 0, 90, %s, %s, %s, %s)",
        (
            refinery_id,
            footprint,
            day,
            n_detections,
            ["NOAA20:NRT", "NOAA21:NRT"],
            z,
            available_at is not None,
            available_at or known_at,
            known_at,
        ),
    )
    conn.execute("ALTER TABLE flare_day ENABLE TRIGGER flare_day_before_insert")


def three_plants(conn: Conn) -> dict[str, int]:
    return {
        "R9001": add_footprint(conn, "R9001"),
        "R9002": add_footprint(conn, "R9002", center_lat=51.9, center_lon=4.3),
        "R9003": add_footprint(conn, "R9003", center_lat=1.27, center_lon=103.7),
    }


DAY_X = date(2026, 10, 20)


def test_a_backfilled_flagged_plant_is_listed(owner: Conn, app: Conn) -> None:
    fp = three_plants(owner)
    known = at(DAY_X + timedelta(days=1), 9)
    scored_at(owner, fp["R9001"], "R9001", DAY_X, known, 0.1, 0, at(DAY_X + timedelta(days=1), 3))
    scored_at(owner, fp["R9002"], "R9002", DAY_X, known, 7.2, 4, at(DAY_X, 10))
    owner.commit()
    figures = load_figures(app, window(app, at(DAY_X + timedelta(days=2), 2)))
    assert [(r["flare_day"], r["refinery"]) for r in figures.flare] == [
        (DAY_X, "Old Harbour Refinery")
    ]


def test_a_day_with_any_row_scored_inside_latency_gives_way_to_the_day_before(
    owner: Conn, app: Conn
) -> None:
    fp = three_plants(owner)
    before = DAY_X - timedelta(days=1)
    scored_at(owner, fp["R9003"], "R9003", before, at(DAY_X, 5), 9.0, 5)
    scored_at(owner, fp["R9001"], "R9001", before, at(DAY_X, 5), 0.2, 0)
    scored_at(owner, fp["R9002"], "R9002", DAY_X, at(DAY_X + timedelta(days=1), 5), 7.2, 4)
    scored_at(owner, fp["R9001"], "R9001", DAY_X, at(DAY_X + timedelta(days=1), 1), 0.1, 0)
    owner.commit()
    figures = load_figures(app, window(app, at(DAY_X + timedelta(days=2), 2)))
    assert [(r["flare_day"], r["refinery"]) for r in figures.flare] == [
        (before, "Samplebay Refinery")
    ]


def test_no_signal_threshold_means_no_flare_line(owner: Conn, app: Conn) -> None:
    seed(owner)
    as_of = note_as_of(owner)
    seed_flare(owner, as_of, flagged=False)
    owner.execute("ALTER TABLE flare_threshold DISABLE TRIGGER USER")
    owner.execute("DELETE FROM flare_threshold WHERE kind = 'signal'")
    owner.execute("ALTER TABLE flare_threshold ENABLE TRIGGER USER")
    owner.commit()
    figures = load_figures(app, window(app, as_of))
    assert figures.flare == []
    assert "FLARE SIGNAL" not in render.text(render.build(figures, None))


def test_no_scored_flare_day_means_no_flare_line(owner: Conn, app: Conn) -> None:
    seed(owner)
    figures = load_figures(app, window(app, as_of_now(app)))
    assert figures.flare == []
    assert "FLARE SIGNAL" not in render.text(render.build(figures, None))
